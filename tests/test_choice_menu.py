"""A pick-one list on the CLI screen is reported as waiting for a choice, and blocks slash commands."""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

MENU = """Which model should I use?
  ❯ 1. Opus
    2. Haiku
    Enter to select · ↑/↓ to navigate · Esc to cancel
"""

PLAIN_PROMPT = """Done. Anything else?

❯ /model
"""


class ChoiceMenuTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        os.environ['AGENT_CHAT_HOME'] = self.home.name
        self.server = importlib.reload(importlib.import_module('server'))

    def tearDown(self):
        del os.environ['AGENT_CHAT_HOME']
        self.home.cleanup()

    def test_menu_is_detected(self):
        self.assertTrue(self.server.choice_menu(MENU))

    def test_plain_screen_is_not_a_menu(self):
        self.assertFalse(self.server.choice_menu(PLAIN_PROMPT))

    def test_status_under_the_input_box_is_not_a_menu(self):
        # Claude waiting out a usage limit, as captured from a live pane on 2026-12-06 (rules kept, as screen()
        # returns it, and as clean() leaves it).
        rule = '─' * 60
        limited = ("  ⎿  You've hit your weekly limit · resets Dec 11 at 6pm\n\n" + rule + '\n❯ 222\n' + rule + '\n'
                   '  ⚠ Usage limit reached · limit resets Dec 11 at 6pm\n'
                   '    Continuing automatically at Dec 11 at 6pm · Esc to cancel · /usage-credits to continue now\n'
                   '  ⏵⏵ bypass permissions on (shift+tab to cycle)\n' + '\n' * 12)
        self.assertTrue(self.server.input_box_open(limited, 'claude'))
        # Real lists keep their place: a permission prompt, the folder-trust prompt (its cursor row has no
        # number), the /model list under the "❯ /model" the user typed, and Codex, which draws no rules.
        permission = (rule + '\n Bash command\n   git status\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n'
                      ' Esc to cancel · Tab to amend · ctrl+e to explain\n')
        trust = rule + '\n Accessing workspace:\n Security guide\n\n ❯ No, exit\n   Yes, I trust this folder\n\n Enter to confirm · Esc to cancel\n'
        model = ('❯ /model\n' + rule + '\n  Select model\n    1.  Default (recommended)\n  ❯ 2.  Opus 5.5 ✔\n'
                 '  s to use this session only · Enter to save · Esc to cancel\n')
        for screen in (permission, trust, model, MENU):
            self.assertTrue(self.server.choice_menu(screen))
            self.assertFalse(self.server.input_box_open(screen, 'claude'))
        self.assertFalse(self.server.input_box_open(limited, 'codex'))

    def test_codex_followup_key_notice_uses_the_current_panel(self):
        panel = '  › 1. First\n    2. Other\n\n  enter submit   ⌃] skip   ⇧→ main prompt\n'
        notice = self.server.codex_answer_key_notice
        self.assertIn('按数字即提交', notice(panel, '1'))
        self.assertIn('回车已发送', notice(panel, 'Enter'))
        other = panel.replace('› 1.', '  1.').replace('  2.', '› 2.')
        self.assertIn('文字输入框', notice(other, 'Enter'))
        self.assertEqual(notice(other + PLAIN_PROMPT, 'Enter'), '')

    def test_slash_command_refused_while_menu_is_open(self):
        sent = []
        self.server.screen = lambda name: MENU
        self.server.tmux = lambda *args, **kwargs: sent.append(args)
        with self.assertRaisesRegex(RuntimeError, '选择菜单'):
            self.server.slash('sess', '/model')
        self.assertEqual(sent, [], 'nothing may be typed into the menu')


if __name__ == '__main__':
    unittest.main()
