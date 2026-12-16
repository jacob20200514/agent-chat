"""Tests for global one-click account switching (Work + Private Bot, Pi + Codex) and unbinding."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import account_handoff as handoff
import account_login as login
import agent_restart
import bot_channels
import private_accounts as pa
from private_memory import Conflict
import recovery
import server
import telegram_bridge
import test_handoff


class GlobalAccountSwitchTest(unittest.TestCase):
    setUpBase = test_handoff.Handoff.setUpBase

    def setUp(self):
        test_handoff.Handoff.setUp(self)
        self.enterContext(patch.object(server, 'DATA', self.home / 'chat'))

    def test_switch_all_unbind_and_non_creating_lookup(self):
        # Empty home must never create ~/.agentsbot when checking active_ref_if_exists.
        with tempfile.TemporaryDirectory() as empty:
            empty_home = Path(empty)
            self.assertIsNone(pa.active_ref_if_exists(empty_home))
            self.assertFalse((empty_home / '.agentsbot').exists())

        self.assertEqual(pa.active_slot(self.m), 'A')
        self.assertEqual(pa.active_ref(self.m), 'A:1')
        pa.remember(self.m, test_handoff.A, 'B:1')
        self.assertEqual(pa.preference(self.m, test_handoff.A), 'B:1')

        # Global switch to B updates active slot and clears per-dialog overrides.
        self.assertEqual(pa.switch_all(self.m, 'B'), 'B:1')
        self.assertEqual(pa.active_slot(self.m), 'B')
        self.assertEqual(pa.active_ref(self.m), 'B:1')
        self.assertEqual(pa.preference(self.m, 'other-dialog'), 'B:1')

        # Global switch back to A unifies all dialogs back to A.
        self.assertEqual(pa.switch_all(self.m, 'A'), 'A:1')
        self.assertEqual(pa.preference(self.m, test_handoff.A), 'A:1')

        # Unbind removes slots, bumps revision, and clears active ref.
        rev = pa.unbind(self.m)
        self.assertGreaterEqual(rev, 2)
        self.assertEqual(pa.bindings(self.m), {})
        self.assertIsNone(pa.active_slot(self.m))
        self.assertIsNone(pa.active_ref(self.m))
        self.assertRaises(Conflict, pa.switch_all, self.m, 'B')
        self.assertRaises(Conflict, pa.unbind, self.m)

    def test_codex_and_pi_command_helpers_and_codex_home_isolation(self):
        codex_dir = self.home / '.codex'
        codex_dir.mkdir(parents=True)
        (codex_dir / 'config.toml').write_text('model = "gpt-6.3-astra"\n')
        (codex_dir / 'AGENTS.md').write_text('# rules\n')
        (codex_dir / 'auth.json').write_text('{"secret": true}\n')

        folder = self.home / '.agentsbot/accounts/B-1'
        folder.mkdir(parents=True)
        base_cmd = 'source ~/.zshrc && fnm exec --using=default codex --no-alt-screen --model gpt-6.3-astra'
        self.assertEqual(login.codex_command(self.m, base_cmd, 'A:1'), base_cmd)

        patched = login.codex_command(self.m, base_cmd, 'B:1')
        self.assertIn('export CODEX_HOME=', patched)
        self.assertIn(str(folder), patched)
        self.assertIn('codex -c cli_auth_credentials_store="keyring" --no-alt-screen', patched)
        self.assertTrue((folder / 'config.toml').is_symlink())
        self.assertTrue((folder / 'AGENTS.md').is_symlink())
        self.assertFalse((folder / 'auth.json').exists())

        pi_args = login.pi_command('pi --tui-mode regular --model gpt-6.3-astra', 'B:1')
        self.assertIn('account_terminal.mjs', ' '.join(map(str, pi_args)))
        self.assertIn('B:1', pi_args)
        self.assertEqual(pi_args[-2:], ['--model', 'gpt-6.3-astra'])

        # Recovery journal resolves B codex sessions inside B-1/sessions.
        self.assertEqual(recovery.journal(self.home, 'codex', account='B:1'), folder / 'sessions')
        self.assertEqual(recovery.journal(self.home, 'codex', account='A:1'), self.home / '.codex/sessions')

    def test_detect_agent_recognizes_account_terminal(self):
        row = {'tty': '/dev/ttys009'}
        fake_ps = f" 12345 00:05 S+ /opt/homebrew/bin/node {server.ROOT / 'account_terminal.mjs'} B:1 python3 --tui-mode regular\n"
        with patch.object(server.subprocess, 'run', return_value=SimpleNamespace(stdout=fake_ps)):
            self.assertEqual(server.detect_agent(row), 'pi')
        self.assertEqual(row['_agent_process'][0], 12345)

    def test_restarts_switch_account_scopes_both_bots_and_supports_web_and_telegram(self):
        work_client, priv_client = Mock(), Mock()
        work_client.call.return_value = {'message_id': 101}
        priv_client.call.return_value = {'message_id': 202}
        work = telegram_bridge.Bridge(server, work_client, 42, home=self.home, private=False, clock=lambda: self.now)
        priv = telegram_bridge.Bridge(server, priv_client, 42, home=self.home, private=True, clock=lambda: self.now)
        for b in (work, priv):
            b.verified.set()
            b.ready.set()
            b.state['owner'] = ['bot', 42]
        priv.history.memory.clock = self.m.clock
        channels = bot_channels.Channels(server, work)
        channels.personal = priv

        # Work has: Pi on A:1 (should switch), Pi already on B:1 (ignore), anchored Codex (skip), Claude (ignore).
        work.state['topics']['10'] = dict(phase='active', agent='pi', session='pi-w1', run='r1', rev='v1', title='W-Pi')
        work.state['topics']['11'] = dict(phase='active', agent='pi', session='pi-w2', run='r2', rev='v2', title='W-Pi-B')
        work.state['topics']['12'] = dict(phase='active', agent='codex', session='cdx-1', run='r3', rev='v3',
                                          title='W-Codex', anchor={'id': 'tid'})
        work.state['topics']['13'] = dict(phase='active', agent='claude', session='cld-1', run='r4', rev='v4', title='W-Claude')
        # Private has: Pi on A:1 (should switch).
        priv.state['topics']['20'] = dict(phase='active', private=True, agent='pi', session='assistant-1', run='r5', rev='v5', title='P-Pi')

        live_rows = [
            {'name': 'pi-w1', 'agent': 'pi', 'account': 'A:1'},
            {'name': 'pi-w2', 'agent': 'pi', 'account': 'B:1'},
            {'name': 'cdx-1', 'agent': 'codex', 'account': 'A:1'},
            {'name': 'cld-1', 'agent': 'claude', 'account': None},
            {'name': 'assistant-1', 'agent': 'pi', 'private': True, 'account': 'A:1'},
        ]
        with patch.object(server, 'list_sessions', return_value=live_rows), \
             patch.object(agent_restart.Restarts, 'launch') as launch:
            res = handoff.switch_all(channels, 'B', memory=self.m)
        self.assertEqual(res['active'], 'B')
        self.assertEqual(res['ref'], 'B:1')
        self.assertEqual(res['queued'], 2)  # pi-w1 + assistant-1
        self.assertEqual(res['skipped'], 1)  # anchored codex
        launch.assert_called_once()
        saved = server.load(agent_restart.FILE, None)
        self.assertEqual(saved['label'], '账号切换到 B')
        self.assertIsNone(saved['card'])
        threads = {(t['private'], t['thread'], t['status']) for t in saved['targets']}
        self.assertEqual(threads, {(False, 10, 'wait'), (False, 12, 'skip'), (True, 20, 'wait')})

        # Unbind requires confirmation, then revokes and queues recovery back to single account.
        self.assertRaises(Conflict, handoff.unbind_all, channels, memory=self.m, confirmed=False)
        server.save(agent_restart.FILE, None)
        live_rows[0]['account'] = 'B:1'
        with patch.object(server, 'list_sessions', return_value=live_rows), \
             patch.object(agent_restart.Restarts, 'launch') as launch2:
            res2 = handoff.unbind_all(channels, memory=self.m, confirmed=True)
        self.assertFalse(res2['paired'])
        self.assertIsNone(pa.active_slot(self.m))
        launch2.assert_called_once()

    def test_telegram_usage_and_callbacks_work_on_both_bots(self):
        client = Mock()
        client.call.return_value = {'message_id': 77}
        work = telegram_bridge.Bridge(server, client, 42, home=self.home, private=False, clock=lambda: self.now)
        work.verified.set()
        work.ready.set()
        work.state['owner'] = ['bot', 42]
        channels = bot_channels.Channels(server, work)

        # Work Bot main chat /usage should keep Claude + AGY AND include dual-account Codex + inline switch/unbind buttons.
        def fake_check(mem, binding, spec, now):
            return pa.Report(binding, now, 'available', ({'minutes': 300, 'used': 15, 'reset_at': now + 3600},))

        with patch.object(pa, 'check', side_effect=fake_check), \
             patch.object(work, 'usage_text', side_effect=lambda a: f'<b>{a}</b>'), \
             patch.object(server, 'list_sessions', return_value=[]):
            handoff._views.clear()
            work.show_usage(None, None)
        edit_calls = [c for c in client.call.call_args_list if c.args[0] == 'editMessageText']
        self.assertEqual(len(edit_calls), 1)
        payload = edit_calls[0].args[1]
        self.assertIn('全站默认账号 A', payload['text'])
        self.assertIn('<b>claude</b>', payload['text'])
        self.assertIn('<b>agy</b>', payload['text'])
        kb = payload['reply_markup']['inline_keyboard']
        labels = [row[0]['text'] for row in kb]
        self.assertEqual(labels, ['一键切到 B（全站）', '解绑账号 B'])

        # Click switch button -> switches global active slot to B!
        switch_cb = kb[0][0]['callback_data']
        with patch.object(server, 'list_sessions', return_value=[]):
            work.handle_callback(None, {'id': 'cb1', 'data': switch_cb, 'message': {'message_id': 77}})
        self.assertEqual(pa.active_slot(self.m), 'B')

        # Click unbind button -> asks confirmation first (does not unbind yet).
        unbind_cb = kb[1][0]['callback_data']
        work.handle_callback(None, {'id': 'cb2', 'data': unbind_cb, 'message': {'message_id': 77}})
        self.assertEqual(pa.active_slot(self.m), 'B')
        confirm_calls = [c for c in client.call.call_args_list if c.args[0] == 'sendMessage' and '确认解绑' in c.args[1].get('text', '')]
        self.assertEqual(len(confirm_calls), 1)
        confirm_cb = confirm_calls[0].args[1]['reply_markup']['inline_keyboard'][0][0]['callback_data']
        with patch.object(server, 'list_sessions', return_value=[]):
            work.handle_callback(None, {'id': 'cb3', 'data': confirm_cb, 'message': {'message_id': 78}})
        self.assertIsNone(pa.active_slot(self.m))

        # After unbinding, /account shows the add-account-B button, and /account b works when paired.
        client.call.reset_mock()
        work.show_account(None, None, '')
        edits = [c for c in client.call.call_args_list if c.args[0] == 'editMessageText']
        self.assertEqual(len(edits), 1)
        self.assertIn('添加账号 B', edits[0].args[1]['reply_markup']['inline_keyboard'][0][0]['text'])

        # Re-publish and verify /account b shortcut switches directly to B.
        pa.publish(self.m, dict(A=pa.Binding('A', 3, 'uA', 'oA', 'codex'),
                                B=pa.Binding('B', 3, 'uB', 'oB', 'codex')), 2)
        with patch.object(server, 'list_sessions', return_value=[]):
            work.show_account(None, None, 'b')
        self.assertEqual(pa.active_slot(self.m), 'B')


if __name__ == '__main__':
    unittest.main()
