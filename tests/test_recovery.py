"""Native history and write-ahead fences for topic recovery; no real agent home."""
import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import recovery
import server
import telegram_bridge


class HistoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.enterContext(patch.object(server, 'DATA', self.home / 'chat'))
        self.sid = str(uuid.uuid4())
        self.pi = self.home / '.pi/agent/sessions/demo' / f'test_{self.sid}.jsonl'
        self.codex = self.home / '.codex/sessions/day' / f'rollout-{self.sid}.jsonl'
        self.pi.parent.mkdir(parents=True)
        self.codex.parent.mkdir(parents=True)
        header = dict(id=self.sid, cwd=str(self.home))
        self.append(self.pi, dict(type='session', version=3, **header),
                    dict(id='old', parentId=None, type='message', message={'role': 'user'}))
        self.append(self.codex, dict(type='session_meta', payload=dict(source='cli', **header)),
                    dict(type='event_msg', payload=dict(type='task_started', turn_id='a')),
                    dict(type='event_msg', payload=dict(type='item_completed', item={'type': 'UserMessage'})))
        self.bridge = telegram_bridge.Bridge(server, None, 42, home=self.home)
        self.t = dict(session='demo', agent='codex', created=1, pane='old', run='oldpid', title='Fixture',
                      phase='offline', rev='rev1', interrupted='a', anchor=recovery.record(self.home, 'codex', self.codex))
        self.bridge.state['topics']['7'] = self.t

    @staticmethod
    def append(path, *rows):
        with path.open('a') as out:
            for row in rows:
                out.write(json.dumps(row) + '\n')

    def actions(self):
        card = self.bridge.recovery.card(self.t)
        return card['actions'] if card else {}

    def test_missing_replaced_truncated_and_linked_files_are_not_recovery(self):
        original = self.pi.read_bytes()
        anchor = recovery.record(self.home, 'pi', self.pi)
        self.assertTrue(recovery.validate(self.home, 'pi', anchor))
        self.pi.write_bytes(original + b'{"partial":')
        self.assertFalse(recovery.validate(self.home, 'pi', anchor))
        self.pi.write_bytes(b'')
        self.assertFalse(recovery.validate(self.home, 'pi', anchor))
        moved = self.pi.with_suffix('.old')
        self.pi.rename(moved)
        self.assertFalse(recovery.validate(self.home, 'pi', anchor))
        self.pi.write_bytes(original)
        self.assertFalse(recovery.validate(self.home, 'pi', anchor))
        self.pi.unlink()
        moved.write_bytes(original)
        self.pi.symlink_to(moved)
        self.assertFalse(recovery.validate(self.home, 'pi', anchor))

    def test_pi_branch_and_late_final(self):
        anchor = recovery.record(self.home, 'pi', self.pi)
        self.t.update(agent='pi', anchor=anchor, interrupted='old')
        self.assertNotIn('continue', self.actions())  # a user message alone is not proof of execution
        anchor['observed_busy'] = True
        self.assertIn('continue', self.actions())
        self.append(self.pi, dict(id='final', parentId='old', type='message',
                                  message=dict(role='assistant', stopReason='stop')))
        self.assertIn('resume', self.actions())
        self.assertNotIn('continue', self.actions())
        self.append(self.pi, dict(id='fork', parentId='old', type='message', message=dict(role='user')))
        self.assertNotIn('resume', self.actions())

    def test_pi_abort_and_unsettled_tool_are_not_safe(self):
        self.append(self.pi, dict(id='call', parentId='old', type='message', message=dict(
            role='assistant', stopReason='toolUse', content=[dict(type='toolCall', id='missing')])))
        self.assertEqual(recovery.pi_turn(self.pi)[1], 'unknown')
        self.append(self.pi, dict(id='res', parentId='call', type='message', message=dict(role='toolResult', toolCallId='missing')),
                    dict(id='stop', parentId='res', type='message', message=dict(role='assistant', stopReason='aborted')))
        self.assertEqual(recovery.pi_turn(self.pi)[1], 'cancelled')

    def test_codex_interruption_guards_and_newer_history(self):
        self.assertIn('continue', self.actions())
        for field in ('consumed', 'cancelled'):
            self.t[field] = 'a'
            self.assertNotIn('continue', self.actions())
            self.t.pop(field)
        self.append(self.codex, dict(type='response_item', payload=dict(type='function_call', call_id='unsettled')))
        self.assertEqual(recovery.codex_turn(self.codex)[1], 'unknown')
        self.assertNotIn('continue', self.actions())
        self.append(self.codex, dict(type='event_msg', payload=dict(type='task_complete', turn_id='a')))
        self.assertEqual(recovery.codex_turn(self.codex)[1], 'done')
        self.assertIn('resume', self.actions())
        self.assertNotIn('continue', self.actions())
        self.append(self.codex, dict(type='event_msg', payload=dict(type='task_started', turn_id='b')))
        self.assertNotIn('continue', self.actions())

    def test_active_claim_blocks_same_history_and_hidden_candidate(self):
        twin = dict(self.t, phase='restoring', operation='candidate', rev='rev2')
        self.bridge.state['topics']['8'] = twin
        with patch.object(server, 'create_session') as spawn:
            with self.assertRaises(telegram_bridge.Refused):
                self.bridge.recovery.perform('rev1', 'resume')
            spawn.assert_not_called()
        self.assertEqual(self.bridge.recovery.visible([{'candidate': 'candidate'}, {'candidate': ''}]), [{'candidate': ''}])
        self.assertNotIn(self.sid, json.dumps(self.bridge.recovery.cards()))
        self.assertNotIn(str(self.home), json.dumps(self.bridge.recovery.cards()))

    def test_old_close_confirm_rejected_and_write_failure_aborts_before_spawn(self):
        for action in ('forget', 'fresh'):
            with self.assertRaises(telegram_bridge.Refused):
                self.bridge.recovery.perform('rev1', action)
        with patch.object(server, 'save', side_effect=OSError('disk full')), patch.object(server, 'create_session') as spawn:
            with self.assertRaises(telegram_bridge.Refused):
                self.bridge.recovery.perform('rev1', 'resume')
            spawn.assert_not_called()
        self.assertEqual((self.t['phase'], self.t['rev']), ('offline', 'rev1'))

    def test_service_restart_in_reservation_never_spawns_again(self):
        self.t.update(phase='restoring', rev='candidate', operation='candidate')
        with patch.object(server, 'list_sessions', return_value=[]), patch.object(server, 'create_session') as spawn:
            with self.assertRaises(telegram_bridge.Refused):
                self.bridge.recovery.restore(self.t, restart=True)
            spawn.assert_not_called()
        self.assertEqual(self.t['phase'], 'offline')
        self.assertEqual(self.t['anchor']['id'], self.sid)
        self.assertNotEqual(self.t['rev'], 'candidate')

    def test_unknown_tmux_or_same_second_replacement_never_deletes(self):
        self.t.update(phase='active')
        with patch.object(server, 'list_sessions', side_effect=subprocess.TimeoutExpired('tmux', 1)):
            self.bridge.watch_topic(7, self.t)
            self.bridge.watch_topic(7, self.t)
        self.assertEqual(self.t['phase'], 'active')
        with (patch.object(server, 'list_sessions', return_value=[dict(name='demo', created=1, pane='new', run='newpid')]),
              patch.object(self.bridge, 'say', return_value=67), patch.object(self.bridge, 'drop_topic') as drop):
            self.bridge.watch_topic(7, self.t)
            self.assertEqual(self.t['phase'], 'active')
            self.bridge.watch_topic(7, self.t)
            self.assertEqual(self.t['phase'], 'offline')
            drop.assert_not_called()

    def test_crash_after_sending_permit_is_consumed_does_not_replay(self):
        self.t.update(phase='active')
        row = dict(name='demo', pane='old', run='oldpid', agent='codex', created=1,
                   state='idle', dead=False, _agent_process=(1, 1))
        self.enterContext(patch.object(server, 'find_session', return_value=row))
        self.enterContext(patch.object(server, 'screen', return_value='› Ask Codex to do anything'))
        self.enterContext(patch.object(recovery, 'capture', return_value=self.t['anchor']))
        with patch.object(server, 'deliver_message', side_effect=TimeoutError) as send:
            with self.assertRaisesRegex(telegram_bridge.Refused, '未确认'):
                self.bridge.recovery.perform('rev1', 'continue')
            restarted = telegram_bridge.Bridge(server, None, 42, home=self.home)
            self.assertTrue(restarted.topic(7)['sending'])
            self.assertNotIn('continue', restarted.recovery.cards()[0]['actions'])
            with self.assertRaises(telegram_bridge.Refused):
                restarted.recovery.perform('rev1', 'continue')
            self.assertEqual(send.call_count, 1)
            self.assertNotIn(recovery.CONTINUE, json.dumps(restarted.state, ensure_ascii=False))

    def test_new_and_cancel_invalidate_previous_task(self):
        self.t.update(phase='active')
        self.bridge.recovery.before_input(self.t, 'cancel')
        self.assertNotIn('continue', self.actions())
        self.bridge.recovery.before_input(self.t, 'new')
        self.assertIsNone(self.t['anchor'])
        self.assertNotEqual(self.t['rev'], 'rev1')

    def test_editor_and_command_rules(self):
        self.assertFalse(recovery.ready(server, 'codex', '› draft'))
        self.assertFalse(recovery.ready(server,'codex','  Resuming session…\n› Ask Codex to do anything\n  ? for shortcuts'))
        self.assertFalse(recovery.ready(server, 'codex', '› 1. Confirm\nEnter to select'))
        self.assertFalse(recovery.ready(server, 'pi', '──────────\ndraft\n──────────'))
        launch = recovery.resume_command('wrapper && codex --no-alt-screen --model new -c model_reasoning_effort=high',
                                         'codex', dict(id=self.sid, effort='low', model='original'), self.codex)
        self.assertEqual(launch, 'wrapper && codex --no-alt-screen --model original -c model_reasoning_effort=low resume ' + self.sid)
        self.assertNotIn('--last', launch)

    def test_pi_leaf_matches_after_idle_metadata_change_only(self):
        p = self.home / 'pi-meta.jsonl'
        p.write_text('\n'.join(json.dumps(x) for x in [
            {'type': 'session', 'id': self.sid, 'cwd': str(self.home)},
            {'type': 'message', 'id': 'msg1', 'parentId': None, 'message': {'role': 'assistant', 'stopReason': 'stop'}},
            {'type': 'thinking_level_change', 'id': 'meta1', 'parentId': 'msg1', 'thinkingLevel': 'high'},
            {'type': 'model_change', 'id': 'meta2', 'parentId': 'meta1', 'modelId': 'gpt-6.3-astra'},
            {'type': 'message', 'id': 'msg2', 'parentId': 'meta2', 'message': {'role': 'user'}},
        ]) + '\n')
        self.assertTrue(recovery.pi_leaf_matches(p, 'msg1', 'msg1'))
        self.assertTrue(recovery.pi_leaf_matches(p, 'msg1', 'meta1'))
        self.assertTrue(recovery.pi_leaf_matches(p, 'msg1', 'meta2'))
        # A real new message or unrelated branch must NOT match the stale leaf.
        self.assertFalse(recovery.pi_leaf_matches(p, 'msg1', 'msg2'))
        self.assertFalse(recovery.pi_leaf_matches(p, 'other', 'meta2'))
