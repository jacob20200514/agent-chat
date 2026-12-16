"""Tests for AGY quota error detection, usage group matching, email+TG alerts, and auto-resume."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import agy_session
import agy_turns
import model_catalogs
import quota_resume
import recovery
import server
import telegram_bridge


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _field_varint(tag, val):
    return _varint((tag << 3) | 0) + _varint(val)


def _field_bytes(tag, data):
    return _varint((tag << 3) | 2) + _varint(len(data)) + data


def build_agy_error_step(*, ts_sec=1797359372, reason='QUOTA_EXHAUSTED', model='gemini-4-neon-high',
                         reset_iso='2026-12-15T19:54:00Z', code=429, status='RESOURCE_EXHAUSTED',
                         message='Individual quota reached.'):
    info = {
        '@type': 'type.googleapis.com/google.rpc.ErrorInfo',
        'reason': reason,
        'domain': 'cloudcode-pa.googleapis.com',
        'metadata': {'model': model, 'quotaResetTimeStamp': reset_iso},
    }
    err_json = json.dumps({'error': {'code': code, 'status': status, 'message': message, 'details': [info]}}).encode()
    err_blob = (
        _field_bytes(1, message.encode())
        + _field_bytes(5, err_json)
        + _field_varint(7, code)
        + _field_bytes(10, json.dumps(info).encode())
    )
    meta = _field_bytes(1, _field_varint(1, ts_sec) + _field_varint(2, 0))
    payload = _field_varint(1, 17) + _field_varint(4, 3) + _field_bytes(5, meta) + _field_bytes(24, _field_bytes(3, err_blob))
    return meta, payload


def create_agy_db(path, ident, rows):
    con = sqlite3.connect(path)
    con.execute('CREATE TABLE trajectory_meta (trajectory_id text, cascade_id text, trajectory_type integer, source integer)')
    con.execute('CREATE TABLE steps (idx integer primary key, step_type integer, status integer, metadata blob, step_payload blob)')
    con.execute('INSERT INTO trajectory_meta VALUES (?, ?, 0, 0)', (ident, ident))
    con.executemany('INSERT INTO steps VALUES (?, ?, ?, ?, ?)', rows)
    con.commit()
    con.close()


class AgyQuotaResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.ident = '76290d7c-fea0-41ce-ace7-e6a34fe621ae'
        self.db_path = self.home / '.gemini/antigravity-cli/conversations' / f'{self.ident}.db'
        self.db_path.parent.mkdir(parents=True)
        self.log_path = self.home / '.gemini/antigravity-cli/brain' / self.ident / '.system_generated/logs/transcript.jsonl'
        self.log_path.parent.mkdir(parents=True)
        self.log_path.write_text('{"step_index":0,"type":"USER_INPUT"}\n')
        self.cwd = self.home / 'work'
        self.cwd.mkdir()
        self.enterContext(patch.object(server, 'DATA', self.home / 'chat'))

    def test_quota_error_parses_exhausted_and_rejects_non_quota_or_unfinished(self):
        meta, payload = build_agy_error_step()
        create_agy_db(self.db_path, self.ident, [
            (10, 14, 3, b'', b''),
            (11, 15, 3, b'', b''),
            (12, 132, 3, b'', b''),
            (13, 17, 3, meta, payload),
        ])
        parsed = agy_turns.quota_error(self.db_path, self.ident)
        self.assertEqual(parsed, {
            'turn': 'agy:10',
            'quota_at': 1797359372000,
            'quota_model': 'gemini-4-neon',
            'quota_reset': 1797364440,
        })

        # Unfinished intermediate tool step (status=8) must not auto-continue.
        con = sqlite3.connect(self.db_path)
        con.execute('UPDATE steps SET status=8 WHERE idx=12')
        con.commit()
        con.close()
        self.assertIsNone(agy_turns.quota_error(self.db_path, self.ident))

        # Generic 429 without QUOTA_EXHAUSTED must not trigger quota recovery.
        meta2, payload2 = build_agy_error_step(reason='RATE_LIMIT_EXCEEDED')
        con = sqlite3.connect(self.db_path)
        con.execute('UPDATE steps SET status=3 WHERE idx=12')
        con.execute('UPDATE steps SET metadata=?, step_payload=? WHERE idx=13', (meta2, payload2))
        con.commit()
        con.close()
        self.assertIsNone(agy_turns.quota_error(self.db_path, self.ident))

        # Subsequent USER_INPUT supersedes an earlier error step.
        con = sqlite3.connect(self.db_path)
        con.execute('UPDATE steps SET metadata=?, step_payload=? WHERE idx=13', (meta, payload))
        con.execute('INSERT INTO steps VALUES (14, 14, 3, ?, ?)', (b'', b''))
        con.commit()
        con.close()
        self.assertIsNone(agy_turns.quota_error(self.db_path, self.ident))

    def test_agy_limits_matches_model_group_and_normalizes_buckets(self):
        sample = {
            'groups': [
                {
                    'name': 'Gemini Models',
                    'description': 'Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Orchestrator (Neon)',
                    'buckets': [
                        {'id': 'gemini-weekly', 'window': 'weekly', 'remaining_fraction': 0.73, 'reset_time': '2026-12-22T14:54:00Z'},
                        {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.0, 'reset_time': '2026-12-15T19:54:00Z'},
                    ],
                },
                {
                    'name': 'Claude and GPT models',
                    'description': 'Models within this group: Claude Opus 5.5, Claude Sonnet 5.5',
                    'buckets': [
                        {'id': '3p-weekly', 'window': 'weekly', 'remaining_fraction': 1},
                        {'id': '3p-5h', 'window': '5h', 'remaining_fraction': 0.5},
                    ],
                },
            ]
        }
        with patch.object(model_catalogs, 'agy_query', return_value=sample):
            gem = model_catalogs.agy_limits('agy', self.home, 'gemini-4-neon')
            cld = model_catalogs.agy_limits('agy', self.home, 'claude-opus-5-5')
        self.assertEqual([w['minutes'] for w in gem], [10080, 300])
        self.assertEqual(gem[1]['used'], 100.0)
        self.assertEqual(int(gem[1]['reset_at']), 1797364440)
        self.assertEqual([w['minutes'] for w in cld], [10080, 300])
        self.assertEqual(cld[1]['used'], 50.0)

    def test_agy_quota_hit_notifies_email_and_auto_resumes_after_reset(self):
        meta, payload = build_agy_error_step(ts_sec=1797359372, reset_iso='2026-12-15T19:54:00Z')
        create_agy_db(self.db_path, self.ident, [
            (10, 14, 3, b'', b''),
            (11, 15, 3, b'', b''),
            (12, 17, 3, meta, payload),
        ])
        _, _, stamps = agy_turns.records(self.home, self.ident)
        now = 1797359375
        client = Mock()
        client.call.return_value = {'message_id': 90}
        b = telegram_bridge.Bridge(server, client, 42, home=self.home, private=False, clock=lambda: now)
        b.verified.set()
        t = dict(phase='active', session='agy-abc', run='run1', rev='rev0', agent='agy', pane='p1',
                 created=1, bound_at=1797359000000, title='AGY · 开发', anchor=None, last_reply=None)
        b.state['topics']['7'] = t
        row = dict(name='agy-abc', run='run1', agent='agy', pane='p1', created=1, dead=False, state='idle',
                   attached=False, agy_native=True, project=str(self.cwd), _agent_process=(100, 1))
        ident_state = dict(id=self.ident, scope='sc1', owner='owner-hash', model='gemini-4-neon', effort='high',
                           cwd=str(self.cwd), native=True, records=stamps, working=False)

        ready_flag = {'ready': True}
        def ask_agy(_row, action, **_kw):
            return ident_state if action == 'identity' else ready_flag

        # Even when remaining_fraction is 0.004 (sub-1% residue), hint_reset from QUOTA_EXHAUSTED schedules wait & alert!
        limits_state = {'windows': [{'minutes': 10080, 'used': 27.0, 'reset_at': 1797951240},
                                    {'minutes': 300, 'used': 99.6, 'reset_at': 1797364440}]}

        with patch.object(server, 'ask_agy', side_effect=ask_agy), \
             patch.object(server, 'find_session', return_value=row), \
             patch.object(server, 'screen', return_value=''), \
             patch.object(server, 'busy', return_value=False), \
             patch.object(server, 'choice_menu', return_value=False), \
             patch.object(server, 'deliver_message', return_value=(200, {})) as deliver, \
             patch('agent_restart.pane', return_value='%1'), \
             patch.object(agy_session, 'account', return_value='owner-hash'), \
             patch.object(model_catalogs, 'agy_limits', side_effect=lambda *a: limits_state['windows']), \
             patch.object(quota_resume, 'notify', return_value='queued') as notify:
            b.recovery.track(t, dict(session=row, raw='', working=False), 'rev0')
            self.assertEqual(t['interrupted'], 'agy:10')
            self.assertIsNotNone(t['quota'])
            self.assertEqual(t['quota']['owner'], 'owner-hash')
            self.assertEqual(t['quota']['hint_reset'], 1797364440)
            self.assertEqual(t['quota']['model'], 'gemini-4-neon')

            # First tick checks AGY usage, schedules exact reset timer, and sends TG + email wait notice!
            quota_resume.tick(b)
            self.assertTrue(t['quota']['full'])
            self.assertEqual(t['quota']['reset'], 1797364440)
            self.assertEqual(t['quota']['check'], 1797364445)
            notify.assert_called_once()
            self.assertIn('agy', notify.call_args.args[0])
            self.assertIn('03:54:00', notify.call_args.args[2])
            deliver.assert_not_called()

            # At reset+5s while AGY terminal is NOT ready, do not consume or send.
            now = 1797364446
            limits_state['windows'] = [{'minutes': 10080, 'used': 27.0, 'reset_at': 1797951240},
                                       {'minutes': 300, 'used': 0.0, 'reset_at': 1797382440}]
            ready_flag['ready'] = False
            quota_resume.tick(b)
            deliver.assert_not_called()
            self.assertIsNotNone(t['quota'])

            # Once ready, next due check submits recovery.CONTINUE exactly once and sends resume notice!
            now = t['quota']['check'] + 1
            ready_flag['ready'] = True
            quota_resume.tick(b)
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.args[1]['text'], recovery.CONTINUE)
            self.assertIsNone(t['quota'])
            self.assertEqual(notify.call_count, 2)
            self.assertIn('已向原话题提交继续指令', notify.call_args.args[2])

    def test_agy_owner_change_holds_without_resuming(self):
        q = quota_resume.initial('rev1', owner='owner-a', hint_reset=1797364440, model='gemini-4-neon')
        with patch.object(agy_session, 'account', return_value='owner-b'), \
             patch.object(model_catalogs, 'agy_limits', return_value=[{'minutes': 300, 'used': 0.0, 'reset_at': None}]):
            out = quota_resume.probe(q, self.home, 'agy', 'agy', 1797364500)
        self.assertTrue(out['held'])
        self.assertFalse(out['ready'])

    def test_non_quota_agy_errors_show_specific_card_and_manual_continue_without_email(self):
        # 1. Classify diverse non-quota errors without leaking raw payload text.
        cases = [
            (dict(code=429, status='RESOURCE_EXHAUSTED', reason='RATE_LIMIT_EXCEEDED', message='Too many requests secret-token'), '429 临时限流'),
            (dict(code=503, status='UNAVAILABLE', reason='BACKEND_ERROR', message='Service unavailable'), 'HTTP 503'),
            (dict(code=401, status='UNAUTHENTICATED', reason='AUTH_ERROR', message='Not signed in'), '登录或权限校验失败'),
            (dict(code=400, status='INVALID_ARGUMENT', reason='', message='Input exceeds maximum context length'), '上下文超限'),
            (dict(code=0, status='', reason='', message='connection reset by peer'), '网络连接中断'),
        ]
        for kw, expected in cases:
            meta, payload = build_agy_error_step(**kw)
            parsed = agy_turns._parse_error_step(meta, payload)
            self.assertFalse(parsed['quota'])
            self.assertIn(expected, parsed['error_note'])
            self.assertNotIn('secret-token', parsed['error_note'])

        # 2. Non-quota 429 rate-limit triggers recovery card with specific note & manual '继续任务' button, no quota timer/email.
        meta, payload = build_agy_error_step(code=429, status='RESOURCE_EXHAUSTED', reason='RATE_LIMIT_EXCEEDED',
                                             message='Rate limit reached')
        create_agy_db(self.db_path, self.ident, [
            (10, 14, 3, b'', b''),
            (11, 15, 3, b'', b''),
            (12, 17, 3, meta, payload),
        ])
        _, _, stamps = agy_turns.records(self.home, self.ident)
        client = Mock()
        client.call.return_value = {'message_id': 91}
        b = telegram_bridge.Bridge(server, client, 42, home=self.home, private=False, clock=lambda: 1797359375)
        b.verified.set()
        t = dict(phase='active', session='agy-abc', run='run1', rev='rev0', agent='agy', pane='p1',
                 created=1, bound_at=1797359000000, title='AGY · 开发', anchor=None, last_reply=None)
        b.state['topics']['7'] = t
        row = dict(name='agy-abc', run='run1', agent='agy', pane='p1', created=1, dead=False, state='idle',
                   attached=False, agy_native=True, project=str(self.cwd), _agent_process=(100, 1))
        ident_state = dict(id=self.ident, scope='sc1', owner='owner-hash', model='gemini-4-neon', effort='high',
                           cwd=str(self.cwd), native=True, records=stamps, working=False)

        with patch.object(server, 'ask_agy', side_effect=lambda _r, act, **_k: ident_state if act == 'identity' else {'ready': True}), \
             patch.object(server, 'find_session', return_value=row), \
             patch.object(server, 'screen', return_value=''), \
             patch.object(server, 'busy', return_value=False), \
             patch.object(server, 'choice_menu', return_value=False), \
             patch.object(server, 'deliver_message', return_value=(200, {})) as deliver, \
             patch.object(quota_resume, 'notify') as notify:
            b.recovery.track(t, dict(session=row, raw='', working=False), 'rev0')
            self.assertEqual(t['interrupted'], 'agy:10')
            self.assertIsNone(t.get('quota'))
            notify.assert_not_called()
            card = b.recovery.card(t)
            self.assertIn('429 临时限流', card['note'])
            self.assertEqual(card['actions'], {'continue': '继续任务'})

            # User clicks '继续任务' manually -> submits recovery.CONTINUE once.
            b.recovery.perform(card['id'], 'continue')
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.args[1]['text'], recovery.CONTINUE)

        # 3. Unfinished intermediate tool step during 503 preserves error_note but does NOT allow blind continue.
        meta503, payload503 = build_agy_error_step(code=503, status='UNAVAILABLE', reason='BACKEND_ERROR', message='down')
        con = sqlite3.connect(self.db_path)
        con.execute('UPDATE steps SET status=8 WHERE idx=11')
        con.execute('UPDATE steps SET metadata=?, step_payload=? WHERE idx=12', (meta503, payload503))
        con.commit()
        con.close()
        err = agy_turns.terminal_error(self.db_path, self.ident)
        self.assertFalse(err['continuable'])
        self.assertIn('HTTP 503', err['error_note'])
        self.assertIsNone(agy_turns.quota_error(self.db_path, self.ident))


if __name__ == '__main__':
    unittest.main()
