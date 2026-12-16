import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server


class SessionNames(unittest.TestCase):
    def test_blank_nickname_uses_lowercase_agent_name_and_three_letters(self):
        for agent, prefix in [('codex', 'codex'), ('claude', 'claude'), ('codebuddy', 'codebuddy'),
                              ('pi', 'pi'), ('shell', 'zsh')]:
            with self.subTest(agent=agent), patch.object(server, 'tmux') as tmux, \
                    patch.object(server, 'remember') as remember, patch.object(server.threading, 'Thread'):
                name = server.create_session(agent, '  ')
                self.assertRegex(name, rf'^{prefix}-[a-z]{{3}}$')
                self.assertEqual(tmux.call_args.args[:4], ('new-session', '-d', '-s', name))
                self.assertEqual(remember.call_args.kwargs['nickname'], name)

    def test_display_nickname_cannot_make_the_pane_unaddressable(self):
        for nickname in ('AGY-验收-1212', 'demo/bug', 'test?1'):
            with self.subTest(nickname=nickname), patch.object(server, 'tmux') as tmux, \
                    patch.object(server, 'remember') as remember:
                name = server.create_session('agy', nickname)
                self.assertIsNotNone(server.NAME_RE.fullmatch(name), name)
                self.assertEqual(tmux.call_args.args[3], name)
                self.assertEqual(remember.call_args.kwargs['nickname'], nickname)

    def test_every_agent_starts_100_columns_wide(self):
        for agent in server.AGENTS:
            with self.subTest(agent=agent), patch.object(server, 'tmux') as tmux, \
                    patch.object(server, 'remember'), patch.object(server.threading, 'Thread'):
                server.create_session(agent, '')
                args = tmux.call_args.args
                self.assertEqual(args[args.index('-x') + 1], '100')

    def test_generated_name_retries_a_tmux_collision(self):
        with patch.object(server.secrets, 'choice', side_effect='abcdef'), \
                patch.object(server, 'tmux', side_effect=[RuntimeError('duplicate session: zsh-abc'), '']) as tmux, \
                patch.object(server, 'remember') as remember:
            self.assertEqual(server.create_session('shell', None), 'zsh-def')
        self.assertEqual([call.args[3] for call in tmux.call_args_list], ['zsh-abc', 'zsh-def'])
        remember.assert_called_once_with('zsh-def', nickname='zsh-def')

    def test_supplied_nickname_is_preserved_and_duplicate_is_rejected(self):
        with patch.object(server, 'tmux', side_effect=['', RuntimeError('duplicate session: release-plan')]) as tmux, \
                patch.object(server, 'remember') as remember, patch.object(server.secrets, 'choice') as choice:
            self.assertEqual(server.create_session('shell', 'release plan'), 'release-plan')
            with self.assertRaisesRegex(RuntimeError, '已有同名 tmux 会话'):
                server.create_session('shell', 'release plan')
        self.assertEqual([call.args[3] for call in tmux.call_args_list], ['release-plan', 'release-plan'])
        remember.assert_called_once_with('release-plan', nickname='release plan')
        choice.assert_not_called()
