import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import reply_status

STAMP = '2026-11-21T09:00:00Z'
STAMP_MS = 1795251600000
SID = '01234567-89ab-cdef-0123-456789abcdef'
CODEX_LOGS = ('CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INT, process_uuid TEXT, thread_id TEXT, target TEXT, '
              'feedback_log_body TEXT)')


def text(kind='text'):
    return [{'type': kind, 'text': 'reply body'}]


class ReplyStatusTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()

    def snapshot(self, agent, *rows, incomplete=None):
        log = self.home / f'{agent}.jsonl'
        self.journal(log, rows, incomplete)
        info = log.stat()
        return reply_status.latest_reply(log, agent, info.st_mtime_ns, info.st_size)

    def journal(self, log, rows, incomplete=None):
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(''.join(json.dumps(row) + '\n' for row in rows)
                       + (json.dumps(incomplete) if incomplete is not None else ''), encoding='utf-8')

    def test_claude_only_counts_top_level_nonempty_end_turn_text(self):
        def assistant(uuid, reason, content, **fields):
            return dict(type='assistant', uuid=uuid, timestamp=STAMP,
                        message=dict(role='assistant', stop_reason=reason, content=content), **fields)
        progress = assistant('1', 'tool_use', text())
        thinking = assistant('2', 'end_turn', text('thinking'))
        abort = assistant('3', None, text())
        final = assistant('4', 'end_turn', text())
        side = assistant('5', 'end_turn', text(), isSidechain=True)
        self.assertIsNone(self.snapshot('claude', progress, thinking, abort, side, incomplete=final))
        self.assertEqual(self.snapshot('claude', progress, thinking, final, abort, side), ('4', STAMP, 'reply body', None))
        self.assertEqual(reply_status.reply_status('c', ('4', STAMP))['at'], STAMP_MS)

    def test_codebuddy_waits_for_turn_metrics_after_assistant_output(self):
        def assistant(ident):
            return dict(type='message', role='assistant', status='completed', id=ident, content=text('output_text'))
        progress = assistant('progress')
        tool = dict(type='function_call')
        result = dict(type='function_call_result')
        final = assistant('final')
        finished = dict(type='turn-metrics', timestamp=STAMP_MS)
        self.assertIsNone(self.snapshot('codebuddy', progress, tool, result, final))
        self.assertIsNone(self.snapshot('codebuddy', progress, tool, result, finished))
        self.assertEqual(self.snapshot('codebuddy', progress, tool, result, final, finished, progress, tool), ('final', STAMP_MS, 'reply body', None))
        self.assertEqual(reply_status.reply_status('b', ('final', STAMP_MS))['at'], STAMP_MS)

    def test_codex_requires_final_answer_and_successful_turn_completion(self):
        def event(kind, **fields):
            return dict(type='event_msg', timestamp=STAMP, payload=dict(type=kind, **fields))
        def assistant(phase):
            return dict(type='response_item', payload=dict(type='message', role='assistant', phase=phase,
                                                            content=text('output_text')))
        started = event('task_started')
        aborted = event('turn_aborted')
        commentary, final = assistant('commentary'), assistant('final_answer')
        large_tool_result = dict(type='response_item', payload={'type': 'function_call_output', 'output': 'x' * 130000})
        finished = event('task_complete', turn_id='turn-1', last_agent_message='reply body')
        unanswered = (None, None, None, STAMP)  # only when the user asked
        self.assertEqual(self.snapshot('codex', started, commentary, large_tool_result, finished), unanswered)
        self.assertEqual(self.snapshot('codex', started, final, aborted), unanswered)
        self.assertEqual(self.snapshot('codex', started, final, incomplete=finished), unanswered)
        self.assertEqual(self.snapshot('codex', started, commentary, large_tool_result, final, finished),
                         ('turn-1', STAMP, 'reply body', STAMP))
        # A later turn means the user asked again: the reply stays read or unread, but its excerpt is gone.
        self.assertEqual(self.snapshot('codex', started, commentary, large_tool_result, final, finished,
                                       started, commentary, aborted), ('turn-1', STAMP, None, STAMP))

    def test_codex_memory_footer_is_not_part_of_the_card_or_telegram_reply(self):
        footer = ('<oai-mem-citation>\n<citation_entries>\nMEMORY.md:1-2|note=[test]\n</citation_entries>\n'
                  '<rollout_ids>\n' + SID + '\n</rollout_ids>\n</oai-mem-citation>')
        body = '已完成。[说明](https://example.org)\n\n[[send-file: /tmp/report.md | 报告]]'
        example = '示例\n```xml\n' + footer + '\n```'
        for raw, expected in [(body + '\n\n' + footer + '\n', body), (example, example),
                              (example + '\n' + footer, example), (footer + '\n正文', footer + '\n正文'),
                              ('未闭合\n' + footer[:-1], '未闭合\n' + footer[:-1])]:
            with self.subTest(tail=raw[-24:]):
                final = dict(type='response_item', payload=dict(type='message', role='assistant', phase='final_answer',
                             content=[dict(type='output_text', text=raw)]))
                done = dict(type='event_msg', timestamp=STAMP, payload=dict(type='task_complete', turn_id='t',
                            last_agent_message=expected))
                self.assertEqual(self.snapshot('codex', final, done), ('t', STAMP, reply_status.excerpt(expected), None))
                log = self.home / 'codex.jsonl'
                info = log.stat()
                self.assertEqual(reply_status.reply_text(log, 'codex', info.st_mtime_ns, info.st_size), ('t', expected))

    def test_excerpt_lasts_until_the_user_sends_the_next_message(self):
        markdown = '## 结论\n**已修好**，`869c97c` 已推送\n- [打开页面](https://example.com/a)看第二点'
        final = dict(type='assistant', uuid='4', timestamp=STAMP,
                     message=dict(role='assistant', stop_reason='end_turn', content=[{'type': 'text', 'text': markdown}]))
        def claude_user(content, **fields):
            return dict(type='user', message=dict(role='user', content=content), **fields)
        human = claude_user('下一条', origin={'kind': 'human'})
        tool_result = claude_user([{'type': 'tool_result', 'content': 'x'}])
        command = claude_user('<command-name>/model</command-name>')
        notice = claude_user('<task-notification>', origin={'kind': 'task-notification'})
        self.assertEqual(self.snapshot('claude', final, tool_result, command, notice)[2], '结论 已修好，869c97c 已推送 打开页面看第二点')
        self.assertEqual(self.snapshot('claude', final, human, tool_result), ('4', STAMP, None, None))

        answer = dict(type='message', role='assistant', status='completed', id='final', content=text('output_text'))
        finished = dict(type='turn-metrics', timestamp=STAMP_MS)
        def codebuddy_user(**meta):
            return dict(type='message', role='user', content=[{'type': 'input_text', 'text': '下一条'}], providerData=meta)
        for meta, expected in (({'agent': 'cli'}, None), ({'skipRun': True}, 'reply body'),
                               ({'agent': 'cli', 'isMeta': True}, 'reply body')):
            with self.subTest(meta=meta):
                self.assertEqual(self.snapshot('codebuddy', answer, finished, codebuddy_user(**meta))[:3], ('final', STAMP_MS, expected))

    def test_asked_is_when_the_users_latest_message_was_recorded(self):
        # The session list shows the message's time: the newest one the user sent, also when the reply answering it
        # came after it, and only messages the CLI marks as the user's.
        first, later = '2026-11-21T09:00:00Z', '2026-11-21T09:05:00Z'
        claude_final = dict(type='assistant', uuid='4', timestamp='2026-11-21T09:03:00Z',
                            message=dict(role='assistant', stop_reason='end_turn', content=text()))
        def claude_user(stamp, **fields):
            return dict(type='user', timestamp=stamp, message=dict(role='user', content='问'), **fields)
        human, again = claude_user(first, origin={'kind': 'human'}), claude_user(later, origin={'kind': 'human'})
        notice = claude_user(later, origin={'kind': 'task-notification'})
        self.assertEqual(self.snapshot('claude', human), (None, None, None, first))
        self.assertEqual(self.snapshot('claude', human, claude_final, notice)[3], first)
        self.assertEqual(self.snapshot('claude', human, claude_final, again)[2:], (None, later))

        answer = dict(type='message', role='assistant', status='completed', id='final', content=text('output_text'))
        finished = dict(type='turn-metrics', timestamp=STAMP_MS + 60000)
        def codebuddy_user(stamp, **meta):
            return dict(type='message', role='user', timestamp=stamp, content=[], providerData=meta)
        asked, scheduled = codebuddy_user(STAMP_MS, agent='cli'), codebuddy_user(STAMP_MS + 120000, isMeta=True)
        self.assertEqual(self.snapshot('codebuddy', asked, answer, finished, scheduled)[3], STAMP_MS)
        self.assertEqual(self.snapshot('codebuddy', asked, answer, finished, codebuddy_user(STAMP_MS + 180000))[3], STAMP_MS + 180000)

        def event(kind, stamp, **fields):
            return dict(type='event_msg', timestamp=stamp, payload=dict(type=kind, **fields))
        codex_final = dict(type='response_item', payload=dict(type='message', role='assistant', phase='final_answer',
                                                              content=text('output_text')))
        turn = (event('task_started', first), codex_final,
                event('task_complete', '2026-11-21T09:03:00Z', turn_id='a', last_agent_message='reply body'))
        self.assertEqual(self.snapshot('codex', *turn)[3], first)
        self.assertEqual(self.snapshot('codex', *turn, event('task_started', later))[3], later)

        self.assertEqual(reply_status.reply_status('c', ('4', STAMP, None, STAMP))['asked_at'], STAMP_MS)
        self.assertNotIn('asked_at', reply_status.reply_status('c', ('4', STAMP, None, None)))

    def test_codex_process_binding_ignores_other_panes_old_processes_and_subagents(self):
        root = self.home / '.codex'
        root.mkdir()
        log = root / 'sessions' / f'rollout-{SID}.jsonl'
        self.journal(log, [dict(type='response_item', payload=dict(type='message', role='assistant', phase='final_answer',
                                                                   content=text('output_text'))),
                           dict(type='event_msg', timestamp=STAMP, payload=dict(type='task_complete', turn_id='a',
                                                                                last_agent_message='reply body'))])
        with sqlite3.connect(root / 'logs_2.sqlite') as db:
            db.execute(CODEX_LOGS)
            db.executemany('INSERT INTO logs (ts, process_uuid, thread_id) VALUES (?, ?, ?)',
                           [(99, 'pid:99:old', SID), (100, 'pid:99:live', SID), (101, 'pid:99:live', 'sub'),
                            (102, 'pid:999:other', SID)])
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT)')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?)', [(SID, str(log), 'cli'), ('sub', str(log), 'subagent')])
        self.assertEqual(reply_status.native_status('codex', (99, 100), self.home),
                         (reply_status.reply_status(f'codex:{SID}', ('a', STAMP, 'reply body')), False))
        self.assertEqual(reply_status.native_status('codex', (9, 100), self.home), (None, None))
        self.assertEqual(reply_status.native_status('codex', (99, 101), self.home), (None, None))

    def test_codex_binding_skips_the_thread_shut_down_after_new_and_follows_a_resume(self):
        """2026-12-07, Codex 0.172: a minute after /new the left thread's shutdown was its newest log record,
        and the binding went back to it."""
        root, left, current = self.home / '.codex', SID, '01a24efa-b5b7-7812-9ab1-89de4e130080'
        root.mkdir()
        threads = []
        for thread, words in ((left, 'ALPHA'), (current, 'BRAVO')):
            log = root / 'sessions' / f'rollout-2026-12-07T13-29-43-{thread}.jsonl'
            self.journal(log, [dict(type='response_item', payload=dict(type='message', role='assistant', phase='final_answer',
                                                                       content=[dict(type='output_text', text=words)])),
                               dict(type='event_msg', timestamp=STAMP, payload=dict(type='task_complete', turn_id=words,
                                                                                    last_agent_message=words))])
            threads.append((thread, str(log), 'cli'))
        with sqlite3.connect(root / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT)')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?)', threads)
        handlers = 'codex_core::session::handlers'
        loop = 'session_loop{thread_id=%s}' % left

        def logged(*rows):
            with sqlite3.connect(root / 'logs_2.sqlite') as db:
                db.execute(CODEX_LOGS.replace('TABLE', 'TABLE IF NOT EXISTS'))
                db.executemany('INSERT INTO logs (ts, process_uuid, thread_id, target, feedback_log_body) VALUES (100, ?, ?, ?, ?)',
                               [('pid:99:live', *row) for row in rows])
            return reply_status.native_status('codex', (99, 100), self.home, full=True)[0]['text']

        self.assertEqual(logged((left, 'codex_core::session::turn', loop + ':submission_dispatch{otel.name="op.dispatch.turn_input"}')), 'ALPHA')
        self.assertEqual(logged((current, 'codex_core::session::turn', 'turn')), 'BRAVO')
        self.assertEqual(logged((left, 'codex_app_server::thread_state', 'clearing thread listener during thread-state teardown'),
                                (left, handlers, loop + ':submission_dispatch{otel.name="op.dispatch.shutdown"}: Shutting down Codex instance'),
                                (left, handlers, loop + ': Agent loop exited')), 'BRAVO')
        self.assertEqual(logged((left, 'codex_core::shell_snapshot', 'app_server.request{otel.name="thread/resume"}')), 'ALPHA')

    def test_codex_binding_reads_a_wal_database_no_codex_process_holds_open(self):
        # Codex 0.172 keeps state_5.sqlite in WAL mode but opens it only briefly; after the last close SQLite
        # removes the -wal/-shm files and a plain read-only connection can no longer open the file.
        root = self.home / '.codex'
        root.mkdir()
        log = root / 'sessions' / f'rollout-{SID}.jsonl'
        self.journal(log, [dict(type='response_item', payload=dict(type='message', role='assistant', phase='final_answer',
                                                                   content=text('output_text'))),
                           dict(type='event_msg', timestamp=STAMP, payload=dict(type='task_complete', turn_id='a',
                                                                                last_agent_message='reply body'))])
        for name, schema, rows in [
                ('logs_2.sqlite', CODEX_LOGS.split(' TABLE ')[1],
                 [(1, 100, 'pid:99:live', SID, None, None)]),
                ('state_5.sqlite', 'threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT)', [(SID, str(log), 'cli')])]:
            db = sqlite3.connect(root / name)
            db.execute('PRAGMA journal_mode=WAL')
            db.execute(f'CREATE TABLE {schema}')
            db.executemany(f'INSERT INTO {schema.split()[0]} VALUES ({", ".join("?" * len(rows[0]))})', rows)
            db.commit()
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            db.close()
            # Apple's SQLite keeps the emptied files after close; Codex's own SQLite deletes them.
            for suffix in ('-wal', '-shm'):
                (root / f'{name}{suffix}').unlink(missing_ok=True)
            self.assertEqual((root / name).read_bytes()[18:20], b'\x02\x02')  # still a WAL-mode file
        self.assertEqual(reply_status.native_status('codex', (99, 100), self.home),
                         (reply_status.reply_status(f'codex:{SID}', ('a', STAMP, 'reply body')), False))
        self.assertEqual(sorted(p.name for p in root.glob('*.sqlite*')), ['logs_2.sqlite', 'state_5.sqlite'])

    def test_claude_and_codebuddy_are_bound_by_process_registry_not_latest_file(self):
        for agent in ('claude', 'codebuddy'):
            with self.subTest(agent=agent):
                root = self.home / f'.{agent}'
                (root / 'sessions').mkdir(parents=True)
                (root / 'sessions/99.json').write_text(json.dumps(dict(pid=99, kind='interactive', sessionId=SID, startedAt=200000)))
                chosen = root / 'projects' / 'one' / f'{SID}.jsonl'
                self.journal(chosen, [])
                if agent == 'claude':
                    final = dict(type='assistant', uuid='reply', timestamp=STAMP,
                                 message=dict(role='assistant', stop_reason='end_turn', content=text()))
                    self.journal(chosen.parent / 'other.jsonl', [final])
                self.assertEqual(reply_status.native_status(agent, (99, 199), self.home),
                                 (reply_status.reply_status(f'{agent}:{SID}'), None))
                self.assertEqual(reply_status.native_status(agent, (98, 199), self.home), (None, None))
                self.assertEqual(reply_status.native_status(agent, (99, 201), self.home), (None, None))

    def test_codebuddy_follows_its_process_traces_to_the_conversation_after_clear(self):
        """2026-12-07: after /clear CodeBuddy 2.187 answered into a new transcript while its registry still
        named the old one, and Telegram reported each later turn as ending without a reply."""
        root, cleared = self.home / '.codebuddy', '01a24eaf-cd78-72ca-a3f4-7d3b6070d420'
        (root / 'sessions').mkdir(parents=True)
        (root / 'sessions/99.json').write_text(json.dumps(dict(pid=99, kind='interactive', sessionId=SID, startedAt=200000)))

        def answered(session, words):
            reply = dict(type='message', role='assistant', id=words, status='completed',
                         content=[dict(type='output_text', text=words)])
            self.journal(root / 'projects/Users-someone' / f'{session}.jsonl', [reply, dict(type='turn-metrics', timestamp=STAMP_MS)])

        def trace(name, session, started, kind='main', purpose='conversation', end='\n'):
            folder = root / 'traces/99'
            folder.mkdir(parents=True, exist_ok=True)
            agent = dict(kind=kind, name='cli' if kind == 'main' else purpose, sessionId=session, purpose=purpose)
            (folder / f'trace_{name}.jsonl').write_text(json.dumps(dict(type='trace_start', trace=dict(agent=agent, startedAt=started))) + end)

        def status():
            return reply_status.native_status('codebuddy', (99, 199), self.home, full=True)[0]

        answered(SID, 'before clear')
        answered(cleared, 'after clear')
        self.assertEqual(status()['text'], 'before clear')  # no turn traced yet: the registry's session
        trace('a', SID, '1970-01-01T00:03:30.000Z')
        trace('b', cleared, '1970-01-01T00:03:00.000Z')  # an earlier process with pid 99 had this conversation
        self.assertEqual(status()['text'], 'before clear')
        trace('c', cleared, '1970-01-01T00:04:00.000Z', end='')  # created, first record not finished
        trace('d', SID, '1970-01-01T00:05:00.000Z', kind='auxiliary', purpose='prompt_suggestion')
        self.assertEqual(status()['text'], 'before clear')
        trace('c', cleared, '1970-01-01T00:04:00.000Z')
        self.assertEqual(status(), reply_status.reply_status(f'codebuddy:{cleared}', ('after clear', STAMP_MS, 'after clear', None, 'after clear')))


    def test_claude_turn_state_comes_from_its_registry_status(self):
        root = self.home / '.claude'
        (root / 'sessions').mkdir(parents=True)
        for status, working in [('busy', True), ('idle', False), ('waiting', False), ('shell', False), (None, None),
                                ('future-state', None)]:
            with self.subTest(status=status):
                record = dict(pid=99, kind='interactive', sessionId=SID, startedAt=200000)
                if status:
                    record['status'] = status
                (root / 'sessions/99.json').write_text(json.dumps(record))
                self.assertEqual(reply_status.native_status('claude', (99, 199), self.home)[1], working)
        # Another process's record never decides this pane's state.
        self.assertEqual(reply_status.native_status('claude', (98, 199), self.home), (None, None))

    def test_codex_turn_is_open_from_start_until_complete_or_abort(self):
        def event(kind, turn, root=None):
            return dict(type='event_msg', timestamp=STAMP, payload=dict(type=kind, turn_id=turn, root_turn_id=root or turn))

        def open_turn(*rows, incomplete=None):
            log = self.home / f'codex-turns-{next(names)}.jsonl'
            self.journal(log, rows, incomplete)
            return reply_status.codex_turn_open(log, log.stat().st_size)

        names = iter(range(100))

        filler = dict(type='response_item', payload=dict(type='reasoning', summary=[]))
        self.assertFalse(open_turn())
        self.assertTrue(open_turn(event('task_started', 'a'), filler, filler))
        self.assertFalse(open_turn(event('task_started', 'a'), filler, event('task_complete', 'a')))
        self.assertFalse(open_turn(event('task_started', 'a'), event('turn_aborted', 'a')))
        self.assertTrue(open_turn(event('task_started', 'a'), event('task_complete', 'a'), event('task_started', 'b')))
        # A nested turn ending does not end the root turn around it.
        self.assertTrue(open_turn(event('task_started', 'a'), event('task_started', 'c', 'a'), event('task_complete', 'c', 'a')))
        # The record still being written is not read yet.
        self.assertFalse(open_turn(event('task_started', 'a'), event('task_complete', 'a'), incomplete=event('task_started', 'b')))
        # Message text that mentions an event name is not an event.
        said = dict(type='response_item', payload=dict(type='message', role='assistant', content=text('task_started')))
        self.assertFalse(open_turn(event('task_started', 'a'), event('task_complete', 'a'), said))
        # A start whose end was never written is superseded by the next root turn.
        self.assertFalse(open_turn(event('task_started', 'a'), event('task_started', 'b'), event('task_complete', 'b')))

    def test_codex_turn_state_reads_only_appended_records(self):
        def event(kind, turn):
            return json.dumps(dict(type='event_msg', payload=dict(type=kind, turn_id=turn, root_turn_id=turn))) + '\n'

        log = self.home / 'codex-append.jsonl'
        log.write_text(event('task_started', 'a') + '{"type": "event_msg", "payload": {"type": "task_comp')
        self.assertTrue(reply_status.codex_turn_open(log, log.stat().st_size))
        with log.open('a') as out:
            out.write('lete", "turn_id": "a", "root_turn_id": "a"}}\n')
        self.assertFalse(reply_status.codex_turn_open(log, log.stat().st_size))
        with log.open('a') as out:
            out.write(event('task_started', 'b'))
        self.assertTrue(reply_status.codex_turn_open(log, log.stat().st_size))
        self.assertEqual(reply_status.codex_turns[log][0], log.stat().st_size)
        with patch.object(Path, 'open', side_effect=AssertionError('unchanged file was read')):
            self.assertTrue(reply_status.codex_turn_open(log, log.stat().st_size))


if __name__ == '__main__':
    unittest.main()
