"""Native AGY is a work session, not an implicit upgrade of a text-only pane."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server
import telegram_bridge as telegram
import agy_status
import agy_native as native
import agy_turns as turns
import model_catalogs


CID = '01234567-1234-4567-8901-234567890123'


def row(index, kind, **fields):
    return dict(step_index=index, type=kind, source='USER_EXPLICIT' if kind == 'USER_INPUT' else 'MODEL',
                created_at='2026-12-12T15:01:16Z', status='DONE', **fields)


class NativeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / 'project'
        self.project.mkdir()
        root = self.home / '.gemini/antigravity-cli'
        self.log = root / 'brain' / CID / '.system_generated/logs/transcript.jsonl'
        self.log.parent.mkdir(parents=True)
        db = root / 'conversations' / (CID + '.db')
        db.parent.mkdir()
        self.conn = sqlite3.connect(db)
        self.addCleanup(self.conn.close)
        self.conn.executescript('create table trajectory_meta(cascade_id);'
                                'create table steps(idx,step_type,status,error_details,step_payload,step_format);')
        self.conn.execute('insert into trajectory_meta values(?)', (CID,))
        self.conn.commit()

    def record(self, *entries):
        with self.log.open('a') as f:
            for x in entries:
                f.write(json.dumps(x) + '\n')
                self.conn.execute('insert into steps values(?,?,?,null,?,0)',
                                  (x['step_index'], 15 if x['type']=='PLANNER_RESPONSE' else 14, 3, b''))
        self.conn.commit()

    def test_project_confirmation_and_legacy_creation(self):
        self.assertEqual(native.project(str(self.project)), self.project)
        self.assertEqual(native.project('~'), Path.home().resolve())
        self.assertEqual(native.project(str(Path.home().resolve())), Path.home().resolve())
        for path in ('', '.', '/', str(self.project / 'missing')):
            with self.assertRaises(ValueError):
                native.project(path)
        self.assertIn('agy_native.py', native.launcher(self.home, ['agy'], self.project))
        with patch.object(server, 'tmux') as tm, patch.object(server, 'remember'):
            server.create_session('agy', 'old')
        self.assertIn('agy_session.py', tm.call_args.args[-1])

    def test_claim_only_official_final_never_tool_or_partial(self):
        reader = turns.Turns(self.home)
        self.record(row(0, 'USER_INPUT', content='<USER_REQUEST>\nhello\n</USER_REQUEST>\n<ADDITIONAL_METADATA>'),
                    row(1, 'PLANNER_RESPONSE', tool_calls=[{'name':'read_file'}], content='tool text'),
                    row(2, 'GENERIC', content='tool output'))
        reader.refresh(CID, idle=True)
        self.assertFalse(reader.finals)
        self.record(row(3, 'PLANNER_RESPONSE', content='answer'))
        reader.refresh(CID, idle=False)
        self.assertFalse(reader.finals)
        reader.refresh(CID, idle=True)
        self.assertEqual([r['text'] for r in reader.finals], ['answer'])
        self.assertEqual(reader.preview, 'hello')
        self.record(row(4, 'USER_INPUT', content='another'), row(5, 'PLANNER_RESPONSE', content='answer'))
        reader.refresh(CID, idle=True)
        self.assertEqual(len({r['id'] for r in reader.finals}), 2)
        for key in ('id', 'at', 'text', 'excerpt', 'error'):
            self.assertIn(key, reader.finals[-1])
        self.record(row(6, 'USER_INPUT', content='cancel'))
        self.log.write_text(self.log.read_text()+'{"step_index":7')
        reader.refresh(CID, idle=True)
        self.assertEqual(len(reader.finals), 2)

    def test_wrong_db_wrong_source_and_link_are_not_replies(self):
        self.record(row(0,'USER_INPUT',content='a'),row(1,'PLANNER_RESPONSE',content='a'))
        reader = turns.Turns(self.home)
        self.conn.execute("update trajectory_meta set cascade_id='other'")
        self.conn.commit()
        with self.assertRaises(ValueError):
            reader.refresh(CID, idle=True)
        self.conn.execute('update trajectory_meta set cascade_id=?',(CID,))
        self.conn.commit()
        self.log.write_text(self.log.read_text().replace('"MODEL"', '"TOOL"'))
        reader.refresh(CID, idle=True)
        self.assertFalse(reader.finals)
        self.log.rename(self.log.with_suffix('.saved'))
        self.log.symlink_to(self.log.with_suffix('.saved'))
        with self.assertRaises(ValueError):
            reader.refresh(CID, idle=True)

    def test_draft_and_menu_fence(self):
        bar = '─'*100
        def screen(line, footer='? for shortcuts   accept-edits · Gemini', marker='Agent Chat · r1'):
            return '\n'.join(['Welcome',bar,line,bar,footer,marker,''])
        self.assertTrue(native.editor(screen('>'), 'r1', 2, 2))
        self.assertTrue(native.editor(screen('> Accept-edits mode: file edits auto-approved (shift+tab to cycle)'), 'r1',2,2))
        self.assertTrue(native.editor(screen('> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)', '? for shortcuts   turbo · Gemini'), 'r1', 2, 2))
        self.assertTrue(native.editor(screen('> hello', 'turbo · Gemini'), 'r1', 7, 2, 'hello'))
        self.assertFalse(native.editor(screen('> draft'), 'r1', 2, 2))
        self.assertFalse(native.editor(screen('>','Enter Confirm'), 'r1', 2, 2))
        self.assertFalse(native.editor(screen('>'), 'other', 2, 2))
        self.assertFalse(native.editor(screen('>'), 'r1', 2, 3))
        self.assertTrue(native.editor(screen('> hello','accept-edits · Gemini'), 'r1', 7, 2, 'hello'))
        self.assertFalse(native.editor(screen('> not mine','accept-edits · Gemini'), 'r1', 7, 2, 'hello'))
        for text in (' !pwd',' /new','\n!foo', 'say\n  /login', 'a\x1b[201~', 'foo\r!pwd', '\x00', '?'):
            self.assertFalse(native.plain(text))
        for text in ('/restart没成功，你看看', '？怎么回事', '路径 /Users/demo 可以看吗'):
            self.assertTrue(native.plain(text))

    def test_cancelled_turn_and_mismatched_db_are_not_finals(self):
        reader = turns.Turns(self.home)
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.record(row(0, 'USER_INPUT', content='cancel'))
        reader.refresh(CID, idle=False)
        reader.suppressed = reader.user
        self.record(row(1, 'PLANNER_RESPONSE', content='[[send-file: /test | not sent]]'))
        reader.refresh(CID, idle=True)
        self.assertFalse(reader.finals)
        self.record(row(2, 'USER_INPUT', content='next'), row(3, 'PLANNER_RESPONSE', content='next answer'))
        self.conn.execute('update steps set step_type=7 where idx=2')
        self.conn.commit()
        reader.refresh(CID, idle=True)
        self.assertFalse(reader.finals)
        self.conn.execute('update steps set step_type=14 where idx=2')
        self.conn.commit()
        reader.refresh(CID, idle=True)
        self.assertEqual([r['text'] for r in reader.finals], ['next answer'])

    def test_file_confirmation_pins_original_identity_and_scope(self):
        project = self.project
        target = project / 'report.txt'
        target.write_bytes(b'first')
        before = telegram.agy_file(project, str(target))
        self.assertEqual(telegram.read_outgoing(str(target), expected=before), b'first')
        new = project / 'other.txt'
        new.write_bytes(b'other')
        new.replace(target)
        with self.assertRaises(ValueError):
            telegram.read_outgoing(str(target), expected=before)
        (project / 'link.txt').symlink_to(target)
        (project / '.env').write_text('fixture')
        for path in (project / '.env', project / 'link.txt', self.log, 'relative', project):
            with self.assertRaises(ValueError):
                telegram.agy_file(project, str(path))
        with patch.object(telegram, 'SEND_FILE_LIMIT', 1), self.assertRaises(ValueError):
            telegram.agy_file(project, str(target))
        os.link(target, project / 'alias')
        with self.assertRaises(ValueError):
            telegram.agy_file(project, str(target))

    def test_callback_keeps_identity_but_not_private_fields(self):
        path = self.home / 'state'
        agy_status.publish(dict(conversation_id=CID, agent_state='idle', email='fake@example.invalid',
                                model={'id':'model'}, title='secret-title', quota='do not copy',
                                tool_confirmation_pending=True, task_count=1), path, 'test')
        out = json.loads(path.read_text())
        self.assertTrue(out['pending'] and out['review'] and out['owner'])
        self.assertEqual((out['generation'], out['id']), ('test', CID))
        self.assertNotRegex(path.read_text(), r'example|title|quota|do not copy')
        for rule in ({'toolPermission':'unknown-mode'}, {'permissions':'bad'}, {'permissions':{'allow':'bad'}},
                     {'statusLine':{'command':'example'}}, {'hooks':['x']}):
            with self.assertRaises(ValueError):
                native.check_settings(rule, self.project)
        saved = {'toolPermission': 'always-proceed', 'enableTerminalSandbox': False,
                 'permissions': {'allow': ['command(launchctl kickstart)'], 'deny': ['read_file(.env)']},
                 'trustedWorkspaces': ['/tmp/other']}
        native.check_settings(saved, self.project)
        merged = native.merge_permissions(saved, self.project / 'inbox')
        self.assertEqual(merged['deny'], ['read_file(.env)'])
        self.assertEqual(merged['allow'], ['command(launchctl kickstart)', f'read_file({self.project / "inbox"})'])
        self.assertEqual(native.merge_trusted_workspaces(saved, self.project), ['/tmp/other', str(self.project)])
        self.assertNotIn('accounts.google.com', server.agy_display({}, 'https://accounts.google.com/login'))
        self.assertNotIn('not-for-chat', server.agy_display({}, '> code: 4/fixture-private-code-not-for-chat'))

    def test_unmanaged_window_and_approval_cannot_receive_terminal_input(self):
        with patch.object(server, 'send_text') as paste:
            status, _ = server.deliver_message('outside', {'text':'!pwd'}, {'agent':None, 'read_only':True})
            self.assertEqual(status, 409)
            paste.assert_not_called()
        agent = object.__new__(native.Native)
        for key in ('pending', 'review'):
            state = {'state':'idle', 'pending':False, 'review':False, key:True}
            with patch.object(agent, 'state', return_value=state), patch.object(agent, 'tm') as tm:
                for action in ('send', 'new', 'select', 'cancel'):
                    self.assertIn('error', agent.dispatch({'action':action, 'text':'yes'}))
                tm.assert_not_called()

    def test_only_confirmed_display_fields_for_preview(self):
        def field(tag,value):
            return bytes([tag*8+2,len(value)])+value
        def payload(body):
            return b'\x08\x0f\x20\x08\xa2\x01'+bytes([len(body)])+body
        visible = field(1,b'Hello world ')+field(8,b'Hello world ')
        self.assertEqual(turns.preview(payload(visible+field(14,b'not for display'))),'Hello world')
        for raw in (b'\xff',payload(field(1,b'private')),payload(visible+field(7,b'tool')),
                    payload(field(1,b'wrong')+field(8,b'other')),payload(field(1,b'[file]')+field(8,b'[file]'))):
            self.assertFalse(turns.preview(raw))

    def test_1531_model_id_resolution_and_stderr_filter(self):
        tsv = '\n'.join([
            'gemini-4-neon-high\tGemini 4 Neon (High)',
            'gemini-pro-orchestrator-neon\tOrchestrator (Neon)',
            'gemini-pro-orchestrator\tOrchestrator (Carbon)',
            'gemini-pro-orchestrator-argon\tOrchestrator (Argon)',
            'claude-opus-5-5-medium\tClaude Opus 5.5 (Medium)',
            'claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)',
        ])
        labels = model_catalogs.agy_label_map(tsv)
        agent = object.__new__(native.Native)
        agent.command = []
        agent.catalog = {}
        agent._catalog_lock = native.threading.Lock()
        agent._catalog_loading = agent._catalog_loaded = False
        # Even before catalog loads, hyphenated version numbers resolve cleanly.
        self.assertEqual(agent.resolve_model('Claude Opus 5.5 (Medium)'), 'claude-opus-5-5')
        self.assertEqual(agent.resolve_model('Gemini 4 Neon (High)'), 'gemini-4-neon')
        # With catalog loaded, display names that diverge from CLI IDs resolve accurately.
        agent.catalog.update(labels)
        agent._catalog_loaded = True
        self.assertEqual(agent.resolve_model('Orchestrator (Neon)'), 'gemini-pro-orchestrator-neon')
        self.assertEqual(agent.resolve_model('Orchestrator (Carbon)'), 'gemini-pro-orchestrator')
        self.assertEqual(agent.resolve_model('Orchestrator (Argon)'), 'gemini-pro-orchestrator-argon')
        self.assertEqual(agent.resolve_model('Claude Sonnet 5.5 (High)'), 'claude-sonnet-5-5')
        # Benign glog warnings do not fail plugin/mcp list verification; errors still fail closed.
        self.assertTrue(native.benign_stderr(b''))
        self.assertTrue(native.benign_stderr(b'W1215 23:00:00.000000 1 foo.go:10] notice\nI1215 23:00:00.000001 1 bar.go:2] ok\n'))
        self.assertFalse(native.benign_stderr(b'E1215 23:00:00.000000 1 foo.go:10] failed\n'))
        self.assertFalse(native.benign_stderr(b'unexpected warning\n'))

    def test_1531_select_waits_for_async_model_catalog_convergence(self):
        agent = object.__new__(native.Native)
        agent.command = []
        agent.ident = None
        agent.model, agent.effort = 'gemini-4-neon', 'high'
        agent.submitted = agent.submitted_index = agent.cancelled = agent.unconfirmed = None
        agent.catalog = {}
        agent._catalog_lock = native.threading.Lock()
        agent._catalog_loading = agent._catalog_loaded = False
        agent.failure = None
        # First two checks after launch simulate 1.5.31 Phase 1 (idle with stale default model & no effort);
        # third check simulates Phase 2 after fetchAvailableModels applies --model / --effort.
        frames = iter([
            ('gemini-4-neon', 'high'),  # pre-switch check 1
            ('gemini-4-neon', 'high'),  # pre-switch check 2
            ('gemini-4-neon', None),    # post-launch Phase 1
            ('gemini-4-neon', None),    # post-launch Phase 1
            ('gemini-pro-orchestrator-neon', None),  # post-launch Phase 2
        ])
        def fake_check():
            agent.model, agent.effort = next(frames)
        with (patch.object(agent, 'check', side_effect=fake_check),
              patch.object(agent, 'shutdown'), patch.object(agent, 'launch'),
              patch.object(native.time, 'sleep')):
            res = agent.handle({
                'action': 'select', 'model': 'gemini-pro-orchestrator-neon', 'effort': None,
                'catalog': {'orchestrator (neon)': 'gemini-pro-orchestrator-neon'},
            })
        self.assertEqual(res, {})
        self.assertEqual(agent.catalog.get('orchestrator (neon)'), 'gemini-pro-orchestrator-neon')

        # If model never converges before deadline, select still reports mismatch instead of hanging or passing.
        def stuck_check():
            agent.model, agent.effort = 'gemini-4-neon', None
        clock = iter([0.0, 0.0, 10.0, 25.0])
        with (patch.object(agent, 'check', side_effect=stuck_check),
              patch.object(agent, 'shutdown'), patch.object(agent, 'launch'),
              patch.object(native.time, 'sleep'),
              patch.object(native.time, 'monotonic', side_effect=lambda: next(clock, 30.0))):
            with self.assertRaisesRegex(ValueError, '新模型或档位未生效'):
                agent.handle({'action': 'select', 'model': 'claude-opus-5-5', 'effort': 'medium'})

    def test_review_key_action_and_clear_send_errors(self):
        agent = object.__new__(native.Native)
        agent.pane = '%1'
        agent.generation = 'r1'
        agent.submitted = None
        agent.queue = native.deque()
        prompt_screen = 'Run this command?\n  launchctl kickstart -k gui/501/com.example.service\n> 1. Yes, allow tool call\n  2. No, deny permission\nEnter Confirm · Esc Cancel\nAgent Chat · r1\n'
        bar = '─' * 40
        idle_screen = '\n'.join(['Welcome', bar, '>', bar, '? for shortcuts   accept-edits · Gemini', 'Agent Chat · r1', ''])
        # Allowed key during review sends through tmux even if terminal is attached.
        with (patch.object(agent, 'state', return_value={'state': 'reviewing', 'pending': False, 'review': True}),
              patch.object(agent, 'foreground', return_value=['1', '0', '123', '2', '4']),
              patch.object(agent, 'tm', side_effect=[prompt_screen, '']) as tm):
            self.assertEqual(agent.dispatch({'action': 'key', 'key': '1'}), {})
            self.assertEqual(tm.call_args_list[-1].args, ('send-keys', '-t', '%1', '1'))
        # Disallowed key is rejected without touching tmux.
        with patch.object(agent, 'tm') as tm:
            self.assertIn('error', agent.dispatch({'action': 'key', 'key': 'C-z'}))
            tm.assert_not_called()
        # Idle empty prompt rejects key presses so nothing leaks into the editor.
        with (patch.object(agent, 'state', return_value={'state': 'idle', 'pending': False, 'review': False}),
              patch.object(agent, 'foreground', return_value=['0', '0', '123', '2', '2']),
              patch.object(agent, 'tm', return_value=idle_screen) as tm):
            res = agent.dispatch({'action': 'key', 'key': '1'})
            self.assertIn('没有待确认', res['error'])
            self.assertEqual(tm.call_count, 1)
        # Clear distinction between review, busy check(), and queued follow-up send().
        with patch.object(agent, 'state', return_value={'state': 'reviewing', 'pending': False, 'review': True}):
            self.assertEqual(agent.dispatch({'action': 'send', 'text': 'hi'})['error'], native.REVIEW)
        with patch.object(agent, 'state', return_value={'state': 'working', 'pending': False, 'review': False}):
            with self.assertRaisesRegex(ValueError, native.BUSY):
                agent.check()
            self.assertEqual(agent.dispatch({'action': 'send', 'text': 'follow-up 1'}), {'queued': 1})
            self.assertEqual(agent.dispatch({'action': 'send', 'text': 'follow-up 2'}), {'queued': 2})
        # Once idle, status() drains queued follow-ups combined into one turn without dropping them.
        agent.ident = None
        agent.scope = 'sc'
        agent.model = 'gemini-4-neon'
        agent.effort = 'high'
        agent.preview = 'prev'
        agent.asked = 100
        agent.cancelled = None
        agent.unconfirmed = None
        agent.submitted_index = None
        agent.turns = native.types.SimpleNamespace(finals=[], user=None, index=0, asked=None, preview=None, draft='') if hasattr(native, 'types') else __import__('types').SimpleNamespace(finals=[], user=None, index=0, asked=None, preview=None, draft='')
        delivered = []
        with (patch.object(agent, 'state', return_value={'state': 'idle', 'pending': False, 'review': False}),
              patch.object(agent, '_deliver', side_effect=lambda txt: (delivered.append(txt), setattr(agent, 'submitted', 1.0)))):
            st = agent.status(False)
        self.assertEqual(delivered, ['follow-up 1\n\nfollow-up 2'])
        self.assertEqual(list(agent.queue), [])
        self.assertTrue(st['working'])
        agent.submitted = None
        # Attached terminal with clean idle editor passes check().
        with (patch.object(agent, 'state', return_value={'state': 'idle', 'pending': False, 'review': False}),
              patch.object(agent, 'foreground', return_value=['1', '0', '123', '2', '2']),
              patch.object(agent, 'tm', return_value=idle_screen)):
            agent.check()

    def test_server_and_telegram_expose_agy_review_and_buttons(self):
        prompt_raw = 'Run this command?\n  curl http://127.0.0.1:8080/health\n> 1. Yes, allow tool call\n  2. No, deny permission\nEnter Confirm · Esc Cancel\nAgent Chat · r1\n'
        session = {'name': 'agy-1', 'agent': 'agy', 'agy_native': True, 'state': 'busy', '_agent_process': (99,)}
        fake_status = {'scope': 's1', 'working': True, 'preview': 'fix', 'asked': 1000, 'last': None,
                       'model': 'gemini-4-neon', 'effort': 'high', 'review': True, 'warning': None,
                       'draft': '', 'finals': [], 'cancelling': False}
        with patch.object(server, 'ask_agy', return_value=fake_status):
            shown = server.session_snapshot(session, prompt_raw)
        self.assertTrue(session['choice'])
        self.assertTrue(session['agy_review'])
        self.assertEqual(session['activity'], '等待你确认')
        self.assertIn('Run this command?', shown)
        self.assertIn('Yes, allow tool call', shown)
        self.assertNotIn('Agent Chat · r1', shown)

        # Compatibility fallback for already-running pre-update agy_native wrapper.
        with (patch.object(server, 'ask_agy', side_effect=[{'error': '不支持的原生操作。'}, {'review': True}]),
              patch.object(server, 'send_keys') as sk):
            self.assertEqual(server.agy_send_key(session, 'agy-1', '1'), {})
            sk.assert_called_once_with('agy-1', '1', pause=0)

        # Telegram bridge pushes an interactive button card for AGY confirmation prompts and clears it once handled.
        bridge = object.__new__(telegram.Bridge)
        bridge.host = server
        sent = []
        edited = []
        bridge.button = lambda label, **kw: {'text': label, 'data': kw}
        bridge.say = lambda thread, text, buttons=None, **kw: (sent.append((thread, text, buttons)), 777)[1]
        bridge.edit = lambda mid, text, buttons=None: edited.append((mid, text, buttons))
        bound = {'agent': 'agy', 'session': 'agy-1', 'phase': 'active'}
        live = {}
        bridge.update_menu(10, bound, prompt_raw, live, session=session)
        self.assertEqual(len(sent), 1)
        self.assertIn('Antigravity 需要你确认', sent[0][1])
        self.assertIn('Run this command?', sent[0][1])
        self.assertEqual([[b['text'] for b in row] for row in sent[0][2]],
                         [['1', '2', '3', '4', '5'], ['↑', '↓', '空格', '回车', 'Esc']])
        self.assertEqual(live['menu'], 777)

        # Once review completes and editor returns, the card is marked handled.
        session['agy_review'] = False
        idle_raw = '─' * 40 + '\n>\n' + '─' * 40 + '\n? for shortcuts   accept-edits\nAgent Chat · r1\n'
        bridge.update_menu(10, bound, idle_raw, live, session=session)
        self.assertEqual(edited[-1], (777, '（菜单已处理）', None))
        self.assertNotIn('menu', live)

        # Working banners like `Thinking... (Enter/Esc to cancel)` or prose mentioning prompts must NOT trigger buttons.
        for noisy in (
            'Working on fix\nRun this command?\nThinking... (Enter/Esc to cancel)\nAgent Chat · r1\n',
            'Answer:\n> 1. Run this command?\n  2. Another bullet\nRunning tool... (Enter/Esc to cancel)\nAgent Chat · r1\n',
            'Discussion about Enter Confirm in prose\n> 1. Quoted item\nDone reading files\nAgent Chat · r1\n',
        ):
            self.assertFalse(native.choice_open(noisy))
            bridge.update_menu(10, bound, noisy, live, session=session)
            self.assertEqual(len(sent), 1)
            self.assertNotIn('menu', live)


if __name__ == '__main__':
    unittest.main()
