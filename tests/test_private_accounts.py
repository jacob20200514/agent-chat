"""Synthetic read-only Codex account replies. No user login, model, or sender."""
import concurrent.futures
import dataclasses
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import model_catalogs
import private_accounts as accounts


class Accounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.now = 1800000000
        self.a = accounts.Binding('A', 1, accounts.fingerprint('personal-one'), accounts.fingerprint('workspace-one'), 'codex')
        self.b = accounts.Binding('B', 1, accounts.fingerprint('personal-two'), accounts.fingerprint('workspace-two'), 'codex')
        self.first = dict(usedPercent=100, windowDurationMins=300, resetsAt=self.now+900)
        self.week = dict(usedPercent=100, windowDurationMins=10080, resetsAt=self.now+36000)
        self.report = dict(accountId='workspace-one', ordinaryUsageAllowed=False,
                           rateLimits=dict(limitId='codex', primary=self.first, secondary=self.week))
        self.login = dict(account=dict(type='chatgpt', email='private@example.test'), userId='personal-one')

    def observe(self, report=None, *, current=None, binding=None):
        tag = binding or self.a
        with patch('model_catalogs.codex_server') as rpc:
            result = Mock()
            rpc.return_value.__enter__.return_value = (Mock(), result)
            result.side_effect = [self.login, self.report if report is None else report]
            return accounts.observe(tag, current or (lambda: tag), 'fixture', self.home, self.now)

    def test_usage_owner_is_the_server_not_a_label_or_the_last_login(self):
        view = self.observe()
        self.assertEqual((view.status, view.reset), ('exhausted', self.now+36000))
        self.assertEqual([w['minutes'] for w in view.windows], [300, 10080])
        for name in ('private', 'example.test', 'workspace-one', 'personal-one'):
            self.assertNotIn(name, repr(view))
        for owner in (None, '', 'workspace-two', 24):
            with self.subTest(owner=owner):
                bad = self.observe(dict(self.report, accountId=owner))
                self.assertEqual((bad.status, bad.windows, bad.reset), ('unknown', (), None))
        self.login['userId'] = 'someone-else'
        self.assertEqual(self.observe().status, 'unknown')
        self.login['account'] = None
        self.assertEqual(self.observe().status, 'login')

    def test_no_untrusted_text_in_the_display_projection(self):
        self.first['resetsAt'] = 'do-not-display'
        view = self.observe()
        self.assertIsNone(view.reset)
        self.assertNotIn('do-not-display', repr(view))
        self.assertEqual(self.observe(['bad']).status, 'unknown')

    def test_generation_changes_or_was_already_obsolete(self):
        changed = dataclasses.replace(self.a, generation=2)
        with patch('model_catalogs.codex_server') as rpc:
            view = accounts.observe(self.a, lambda: changed, 'fixture', self.home, self.now)
            self.assertEqual(view.status, 'stale')
            rpc.assert_not_called()
        bindings = iter([self.a, changed])
        self.assertEqual(self.observe(current=lambda: next(bindings)).status, 'stale')

    def test_permission_is_not_a_percentage_or_a_reset(self):
        self.first.update(usedPercent=3)
        self.week.update(usedPercent=12)
        for permission in (False, None, 1, 'true'):
            self.assertEqual(self.observe(dict(self.report, ordinaryUsageAllowed=permission)).status, 'unknown')
        self.report['ordinaryUsageAllowed'] = True
        self.assertEqual(self.observe().status, 'available')
        self.report['rateLimits']['spendControlReached'] = True
        self.assertNotEqual(self.observe().status, 'available')
        self.report['rateLimits']['spendControlReached'] = False
        self.first.update(usedPercent=100)
        self.assertEqual(self.observe().status, 'unknown')

    def test_scope_and_incomplete_snapshots(self):
        for data in (dict(self.report, rateLimitsByLimitId={'other': self.report['rateLimits']}),
                     dict(self.report, rateLimits=dict(self.report['rateLimits'], limitId='other')),
                     dict(self.report, rateLimits={}), dict(self.report, ordinaryUsageAllowed=None)):
            self.assertEqual(self.observe(data).status, 'unknown')
        self.report['rateLimitsByLimitId'] = {'codex': self.report['rateLimits']}
        self.week['resetsAt'] = self.now - 1
        view = self.observe()
        self.assertEqual((view.status, view.reset), ('exhausted', None))
        for invalid in (-1, 101, True, None, float('nan')):
            self.week['usedPercent'] = invalid
            self.assertEqual(self.observe().status, 'unknown')

    def test_two_accounts_are_distinct_and_the_display_never_promises_recovery(self):
        a = self.observe()
        self.login['userId'] = 'personal-two'
        b = self.observe(dict(self.report, accountId='workspace-two',
                              rateLimits=dict(limitId='codex', primary=self.first)), binding=self.b)
        self.assertEqual(accounts.shared_wait(a, b), (True, self.now+900))
        self.assertEqual(accounts.shared_wait(a, dataclasses.replace(b, reset=None)), (True, None))
        for other in (a, dataclasses.replace(b, binding=dataclasses.replace(self.b, owner=self.a.owner)),
                      dataclasses.replace(b, binding=dataclasses.replace(self.b, user=self.a.user)),
                      dataclasses.replace(b, status='available'), dataclasses.replace(b, status='unknown'),
                      dataclasses.replace(b, binding=dataclasses.replace(self.b, scope='other'))):
            self.assertEqual(accounts.shared_wait(a, other), (False, None))

    def test_shared_display_does_not_cross_generations_or_reuse_an_expired_report(self):
        cache = accounts.DisplayCache()
        current = [self.a]
        def read(*args):
            return cache.view(self.a, lambda: current[0], 'fixture', self.home, self.now)
        with patch('model_catalogs.codex_limits', return_value=(None,'personal-one',self.report)) as rpc:
            first = read()
            first.windows[0]['used'] = 4
            self.now += 29
            self.assertEqual(read().windows[0]['used'], 100)
            self.assertEqual(rpc.call_count, 1)
            current[0] = dataclasses.replace(self.a, generation=2)
            self.assertEqual(read().status, 'stale')
            current[0] = self.a
            self.now += 1
            rpc.side_effect = RuntimeError('fixture outage')
            with self.assertRaisesRegex(RuntimeError, 'fixture outage'):
                read()
            self.assertEqual(rpc.call_count, 2)
            rpc.side_effect = None
            cache.view(dataclasses.replace(self.a,generation=2), lambda:dataclasses.replace(self.a,generation=2),
                       'fixture', self.home, self.now)
            self.assertEqual(rpc.call_count, 3)

    def test_real_pipes_parallel_read_only_and_public_projection(self):
        # All subprocesses have a disposable HOME; use the real line protocol, not a mocked CLI.
        mock = self.home/'fake.py'
        mock.write_text("""import json,sys
from pathlib import Path
base=Path(sys.argv[1])
assert sys.argv[2:] == ['app-server','--listen','stdio://']
answers=json.loads(base.read_text())
for line in sys.stdin:
    data=json.loads(line)
    with base.with_suffix('.log').open('a') as out: print(data['method'],file=out)
    if data['method']=='initialized': continue
    if data['method']=='account/read': assert data['params']=={'refreshToken':False}
    print(json.dumps(dict(id=data['id'],result=answers[data['method']])),flush=True)
""")
        def command(tag, name):
            path = self.home/tag.slot
            login = dict(self.login, userId='personal-'+name.split('-')[1])
            path.write_text(json.dumps({'initialize': {}, 'account/read': login,
                             'account/rateLimits/read': dict(self.report, accountId=name)}))
            return shlex.join([sys.executable, '-IB', str(mock), str(path)])
        commands = {self.a: command(self.a,'workspace-one'), self.b: command(self.b,'workspace-two')}
        with patch.dict(os.environ, dict(HOME=str(self.home), ZDOTDIR=str(self.home), PATH=os.environ['PATH']), clear=True):
            cache = accounts.DisplayCache()
            with concurrent.futures.ThreadPoolExecutor(10) as pool:
                jobs = [pool.submit(cache.view, tag, lambda tag=tag:tag, cmd, self.home, self.now)
                        for _ in range(100) for tag, cmd in commands.items()]
                self.assertEqual([j.result().binding for j in jobs], [self.a, self.b]*100)
                self.assertTrue(all(j.result().status == 'exhausted' for j in jobs))
            for tag in commands:
                self.assertEqual((self.home/(tag.slot+'.log')).read_text().splitlines(),
                                 ['initialize','initialized','account/read','account/rateLimits/read'])
            view = model_catalogs.codex_usage(commands[self.a], self.home)
            self.assertEqual(set(view), {'windows', 'reset_count', 'account_label'})
            self.assertEqual(view['account_label'], 'pr***@example.test')
