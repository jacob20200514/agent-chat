import test_evolution
import unittest
from unittest.mock import patch
import private_profiles as profiles
from private_memory import Conflict
import private_state


class Profiles(unittest.TestCase):
    setUp = test_evolution.Evolution.setUp

    def test_inherit_existing_private_start_in_review_and_plan(self):
        import json
        from private_review import preview
        from test_private_history import A
        from task_runtime import Tasks
        cfg = self.home/'.agent-chat/agents.json'
        cfg.parent.mkdir()
        cfg.write_text(json.dumps(dict(pi=dict(private_command='pi --model gpt-6.2-sol --thinking high'))))
        private_state.migrate(self.m,private_state.migrate(self.m)['digest'])
        self.assertEqual('gpt-6.2-sol:high',preview(self.m,A)['model'])
        tasks=Tasks(self.m)
        tasks.prepare()
        tasks.add(A,'fixture',dict(goal='汇总结果'))
        self.assertEqual('gpt-6.2-sol:high',tasks.claim()['model'])

    def test_web_change_returns_the_full_panel(self):
        from private_controls import execute
        from test_private_history import A
        with patch('private_profiles.available',return_value=True):
            result = execute(self.m,A,dict(op='profile',slot='daily',revision=0,effort='high'),ui=True)
        self.assertEqual(result['profiles']['daily'],'gpt-6.3-astra:high')
        self.assertEqual([],result['jobs'])
        self.assertEqual([],result['card']['items'])

    def test_independent_persistence_and_inheritance(self):
        private_state.migrate(self.m,private_state.migrate(self.m)['digest'])
        pre = profiles.view(self.m)
        self.assertEqual(pre['daily'],'gpt-6.3-astra:low')
        self.assertEqual(pre['light'],'')
        cmd = 'pi --tui-mode regular --model old --thinking xhigh'
        self.assertEqual(profiles.launch(self.m,cmd),cmd)
        with patch('private_profiles.available',return_value=True):
            now = profiles.change(self.m,dict(revision=pre['revision'],slot='light',model='gpt-6.2-sol',effort='high'))
            self.assertEqual(profiles.chosen(self.m,'light'),'gpt-6.2-sol:high')
            self.assertEqual(profiles.launch(self.m,cmd),cmd)
            with self.assertRaises(Conflict):
                profiles.change(self.m,dict(revision=pre['revision'],slot='daily',effort='high'))
            now = profiles.change(self.m,dict(revision=now['revision'],slot='daily',effort='high'))
            self.assertIn('--thinking high',profiles.launch(self.m,cmd))
            self.assertNotIn('old',profiles.launch(self.m,cmd))
            self.assertEqual(now['light'],'gpt-6.2-sol:high')
            profiles.change(self.m,dict(revision=now['revision'],slot='light',clear=True))
            self.assertEqual(profiles.chosen(self.m,'light'),'gpt-6.3-astra:high')
            with self.assertRaises(Conflict):
                profiles.change(self.m,dict(slot='daily',effort='impossible'))
        with patch('private_profiles.available',return_value=False),self.assertRaises(Conflict):
            profiles.change(self.m,dict(slot='daily',effort='low'))
        self.assertEqual(profiles.chosen(self.m),'gpt-6.3-astra:high')
