"""Activity is disposable. None of these paths should type arbitrary input or publish a transcript."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agy_session as agy
import native_commands
import reply_status
import server
import telegram_api
import telegram_bridge

A = 'abcdef00-1234-1234-1234-123456789abc'
B = 'abcdef00-1234-1234-1234-123456789def'


class ProgressTest(unittest.TestCase):
    def test_bound_rollout_incremental_rotation_nested_and_replay(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'history'

        def event(kind, turn='outer', **fields):
            return json.dumps(dict(type='event_msg', payload=dict(type=kind, turn_id=turn, **fields))) + '\n'

        def call(key, end=False):
            return json.dumps(dict(type='response_item', payload=dict(type='function_call_output' if end
                              else 'function_call', call_id=key, name='NO_LEAK', output='NO_LEAK'))) + '\n'

        def view():
            target = {}
            reply_status.codex_turn_open(path, path.stat().st_size, target)
            self.assertNotIn('NO_LEAK', str(target))
            return target.get('activity', '')

        failed = event('item_completed', 'child', item=dict(id='x', type='CommandExecution', status='failed',
                       command='NO_LEAK'), root_turn_id='outer')
        path.write_text(event('task_started') + call('x') * 2 + call('y') +
                        event('task_started', 'child', root_turn_id='outer') + failed[:-3])
        self.assertIn('并行 2 项', view())
        with path.open('a') as f:
            f.write(failed[-3:] + failed + call('x', True) + event('task_complete', 'child', root_turn_id='outer'))
        self.assertEqual(view(), '正在调用工具 · 已结束 1 步 · 1 步失败')
        with path.open('a') as f:
            f.write('{"type":"compacted"}\n' + call('y', True))
        self.assertEqual(view(), '已结束 2 步 · 1 步失败')
        path.rename(path.with_suffix('.old'))
        path.write_text(event('task_started', 'new') + call('z') * 20)
        self.assertEqual(view(), '正在调用工具')
        with path.open('a') as f:
            f.write(event('turn_aborted', 'new'))
        self.assertEqual(view(), '')

    def test_overflow_falls_back_without_finishing(self):
        turn = reply_status.CodexTurn()
        turn.accept(dict(type='event_msg', payload=dict(type='task_started', turn_id='turn')))
        for i in range(1025):
            turn.accept(dict(type='response_item', payload=dict(type='function_call', call_id=str(i))))
        session = {}
        turn.publish(session)
        self.assertEqual(session, {})
        self.assertTrue(turn.running)
        self.assertEqual(len(turn.active), 1024)

    def test_progress_only_shows_elapsed_time_not_tool_counts(self):
        host, client = Mock(), Mock()
        host.load.return_value = {}
        client.call.return_value = {'message_id': 77}
        bridge = telegram_bridge.Bridge(host, client, 42, clock=lambda: 1800000263)
        for agent in ('pi', 'codex'):
            live = {}
            bound = {'agent': agent, 'session': 'sample'}
            session = {'activity_at': 1800000000000, 'activity': '已结束 99 步 · 2 步失败'}
            seen = {'session': session, 'raw': ''}
            bridge.progress(7, bound, live, seen, 300)
            self.assertEqual(client.call.call_args.args[1]['text'], '⏳ 运行中 · 4分23秒')
            session['activity'] = '正在执行命令（并行 3 项）'
            client.call.reset_mock()
            bridge.progress(7, bound, live, seen, 304)
            client.call.assert_not_called()
            bridge.progress(7, bound, live, seen, 315)
            self.assertEqual(client.call.call_args.args[1]['text'], '⏳ 运行中 · 4分38秒')
            self.assertEqual(client.call.call_args.args[1]['message_id'], 77)

    def test_coalescing_and_flood_wait_do_not_sleep_or_edit_the_final(self):
        client = Mock()
        host = Mock()
        host.load.return_value = {}
        host.input_box_open.return_value = False
        bridge = telegram_bridge.Bridge(host, client, 42)
        client.call.return_value = {'message_id': 77}
        bound = {'agent': 'pi', 'session': 'sample', 'rev': 'first'}
        live, seen = {}, {'session': {}, 'raw': ''}
        tick = lambda t: bridge.progress(7, bound, live, seen, t)
        tick(0)
        seen['session']['activity'] = '正在取消'
        tick(2)
        self.assertEqual(client.call.call_count, 1)
        tick(3)
        self.assertIn('正在取消', client.call.call_args.args[1]['text'])
        tick(17)
        self.assertEqual(client.call.call_count, 2)
        client.call.side_effect = telegram_api.TelegramError('editMessageText', 'api', 429, 'flood', 7)
        tick(18)
        seen['raw'] = 'Enter to select'
        tick(23)
        self.assertEqual(client.call.call_count, 3)
        client.call.side_effect = None
        tick(25)
        params = client.call.call_args.args[1]
        self.assertEqual(params['message_id'], 77)
        self.assertIn('等待你选择', params['text'])
        self.assertNotIn('正在取消', params['text'])
        with patch.object(bridge, 'end') as end:
            client.call.side_effect = telegram_api.TelegramError('editMessageText', 'api', 400, 'thread not found')
            tick(40)
            end.assert_called_once_with(7, None)


class NativeTest(unittest.TestCase):
    def test_no_forwarding_or_params(self):
        def direct(text, **data):
            return native_commands.direct(dict(text=text, **data), 'compact', 'fake_bot')

        self.assertTrue(direct('/compact@fake_bot'))
        self.assertTrue(direct('/compact', reply_to_message={'forum_topic_created': {}}))
        for word in ['/compact@another', '/compact ', '/Compact', '/compact\n', ' /compact', '/compact model',
                     '/compact\n/compact', '/compact;clear', '/session']:
            self.assertFalse(direct(word))
        for field in ('reply_to_message', 'quote', 'forward_origin', 'forward_date', 'external_reply', 'voice',
                      'sender_chat', 'via_bot', 'caption', 'document', 'photo'):
            self.assertFalse(direct('/compact', **{field: {}}))

    def test_cannot_paste_native_as_text_or_voice(self):
        row = dict(agent='pi', created=1, run='r', _agent_process=(2, 3), dead=False, state='idle')
        for text in ('/compact', '/session \nmore', '  /CoMpact@bot', '/unknown'):
            with patch.object(server, 'find_session', return_value=row), patch.object(server, 'send_text') as send:
                for fields in ({}, dict(voice_session={'agent': 'pi', 'created': 1, 'run': 'r'})):
                    self.assertEqual(server.deliver_message('sample', dict(text=text, **fields), row)[0], 409)
                send.assert_not_called()

    def test_reject_shell_generation_menu_busy_or_draft(self):
        row = dict(name='sample', run='one', agent='pi', dead=False, _agent_process=(1, 2))
        host = Mock()
        for delta in (dict(agent=None), dict(run='two'), dict(dead=True), dict(_agent_process=None), {}):
            host.find_session.return_value = dict(row, **delta)
            host.screen.return_value = 'Enter to select'
            with self.assertRaises(telegram_bridge.Refused):
                native_commands.execute(host, row, 'compact')
        for raw in ('Esc to interrupt', '─' * 30 + '\nunsent\n' + '─' * 30):
            host.screen.return_value = raw
            host.busy, host.choice_menu, host.pi_picker = server.busy, server.choice_menu, server.pi_picker
            host.pi_editor_text = server.pi_editor_text
            with self.assertRaises(telegram_bridge.Refused):
                native_commands.execute(host, row, 'compact')
        host.slash.assert_not_called()


class AntigravityTest(unittest.TestCase):
    def frame(self, text, name='agent_response', ident=A, index=1):
        return dict(event='step_update', step_update=dict(conversation_id=ident, step_index=index, state='ACTIVE',
                    step_type=name, text_delta=text))

    def test_preview_boundaries(self):
        answer = agy.Answer(A)
        self.assertIsNone(answer.feed(self.frame('not initialized')))
        answer.feed(dict(event='init', conversation_id=A))
        self.assertIsNone(answer.feed(dict(event='step', step={'text_delta': 'ignore'})))
        self.assertIsNone(answer.feed(self.frame('private', 'thought')))
        self.assertEqual(answer.feed(self.frame('第一句。')), '第一句。')
        self.assertEqual(answer.feed(self.frame('第二句。')), '第一句。第二句。')
        self.assertEqual(answer.feed(self.frame('[[send-')), '')
        self.assertIsNone(answer.feed(self.frame('file: /hidden]]')))
        for frames in (['to', 'ken: private'], ['密', '码：123'], ['https:', '//example.org'], ['4/', 'x' * 32]):
            answer = agy.Answer(None)
            answer.feed(dict(event='init', conversation_id=A))
            self.assertFalse(any('private' in (answer.feed(self.frame(text)) or '') for text in frames))
            self.assertTrue(answer.hidden)

    def test_result_must_be_unique_and_match(self):
        result = dict(status='SUCCESS', conversation_id=B, response='should not commit')
        answer = agy.Answer(A)
        with self.assertRaises(ValueError):
            answer.feed(dict(event='init', conversation_id=B))
        self.assertIsNone(agy.final_result(result, '', 0, A)[0])
        self.assertIsNone(agy.final_result(result, '', 1, B)[0])
        answer.feed(dict(event='result', result=result))
        with self.assertRaises(ValueError):
            answer.feed(dict(event='result', result=result))

    def test_account_change_missing_history_and_stale_reply_keep_anchor(self):
        session = agy.Session(['agy'], Path.cwd())
        session.conversation, session.owner, session.pending = A, 'original', True
        with patch.object(agy, 'account', return_value='different'), patch.object(agy.subprocess, 'Popen') as start:
            session.run('not sent', A)
            start.assert_not_called()
        with patch.object(agy, 'account', return_value='original'), patch.object(agy, 'history', return_value=None), \
                patch.object(agy.subprocess, 'Popen') as start:
            session.run('not sent', A)
            start.assert_not_called()
        self.assertTrue(session.last['error'])
        self.assertEqual(session.dispatch({'action': 'identity'})['id'], A)
        self.assertNotIn(A, str(session.dispatch({'action': 'status'})))

    def test_cancel_terminates_stream_and_preserves_bound_conversation(self):
        script = ('import sys,json,time;sys.stdin.readline();'
                  'print(json.dumps(%r),flush=True);print(json.dumps(%r),flush=True);time.sleep(15)') % (
                      dict(event='init', conversation_id=A), self.frame('临时片段。'))
        session = agy.Session([sys.executable, '-c', script], Path.cwd())
        session.conversation, session.owner = A, 'same'
        with patch.object(agy, 'account', return_value='same'), patch.object(agy, 'terminal'):
            session.dispatch(dict(action='send', text='synthetic'))
            deadline = time.monotonic() + 3
            while not session.draft and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(session.draft)
            proc = session.proc
            session.dispatch(dict(action='cancel'))
            while session.working and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIsNotNone(proc.poll())
            self.assertFalse(session.working)
            self.assertFalse(session.draft)
            self.assertTrue(session.last['error'])
            self.assertIn('已取消', session.last['text'])
            self.assertEqual(session.conversation, A)

    def test_stalled_partial_line_does_not_escape_timeout(self):
        with subprocess.Popen([sys.executable, '-c', 'import time; print("{",end="",flush=True); time.sleep(20)'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    agy.stream(proc, 'hello', None, self.fail, timeout=.25)
            finally:
                proc.kill()


if __name__ == '__main__':
    unittest.main()
