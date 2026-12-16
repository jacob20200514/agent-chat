"""Registration exercises the actual Codex line protocol against an offline test binary.
Both OAuth grants and the vault below are synthetic in-memory objects; never access a system login."""
import base64
import json
import os
import shlex
import sys
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import account_login as login
import account_notice as alerts
import private_accounts as pa
import private_health
from private_memory import Conflict
import test_task_runtime


def fixture(slot):
    owner = 'tenant-'+slot
    claims = {'https://api.openai.com/auth':dict(chatgpt_user_id='human-'+slot,chatgpt_account_id=owner)}
    return dict(type='oauth',refresh='synthetic',access='.'+base64.urlsafe_b64encode(
        json.dumps(claims).encode()).decode()+'.',accountId=owner)


class Pairing(unittest.TestCase):
    setUpBase = test_task_runtime.TasksTest.setUpBase
    setUp = test_task_runtime.TasksTest.setUp

    def test_registration_failure_retry_and_revocation(self):
        # A new instance of the app must never inherit a partially registered account.
        self.enterContext(patch.dict(os.environ,dict(HOME=str(self.home),ZDOTDIR=str(self.home),
            PATH='/usr/bin:/bin',CODEX_HOME=str(self.home/'.codex')),clear=True))
        exe=self.home/'reader.py'
        exe.write_text("""import sys,json
slot=sys.argv[1]
assert sys.argv[2:]==['app-server','--listen','stdio://']
for line in sys.stdin:
    m=json.loads(line)
    if m['method']=='initialized': continue
    key=m['method']
    if key=='initialize': result={}
    elif key=='account/login/start':
        assert slot=='B' and m['params']==dict(type='chatgptDeviceCode')
        result=dict(type='chatgptDeviceCode',verificationUrl='https://auth.openai.com/codex/device',
                    userCode='ABCD-1234',loginId='fixture')
    elif key=='account/read':
        assert m['params']==dict(refreshToken=False)
        result=dict(userId='human-'+slot,account=dict(type='chatgpt'))
    elif key=='account/rateLimits/read':
        assert m['params']==dict(excludeResetCreditDetails=True)
        result=dict(accountId='tenant-'+slot,ordinaryUsageAllowed=True,
            rateLimits=dict(limitId='codex',primary=dict(usedPercent=9,windowDurationMins=300)))
    elif key=='model/list':
        assert m['params']['includeHidden'] is False
        result=dict(data=[],nextCursor='2') if not m['params']['cursor'] else dict(data=[dict(
            model='gpt-6.3-astra',supportedReasoningEfforts=[dict(reasoningEffort='low')])])
    else: raise RuntimeError('unexpected request')
    print(json.dumps(dict(id=m['id'],result=result)),flush=True)
    if key=='account/login/start':
        for name in ('unrelated','fixture'):
            print(json.dumps(dict(method='account/login/completed',params=dict(loginId=name,success=name=='fixture'))),flush=True)
""")
        vault={}
        def fake_vault(version,value=None,**opts):
            if value is not None:
                self.assertNotIn(version,vault)
                vault[version]=value
            return vault[version]
        def command(m,slot,generation):
            return shlex.join([sys.executable,'-IB',str(exe),slot])
        def read(m,slot,generation):
            return fixture('A') if slot=='A' else fake_vault(generation)
        gate=threading.Event()
        seen_updates=[]
        def on_update(st):
            seen_updates.append(dict(st))
            if st.get('stage')=='codex':
                gate.wait(4)
        pi_results=[fixture('A'),fixture('B')]
        def fake_login_pi(on_code=None):
            if on_code:
                on_code('https://auth.openai.com/codex/device','WXYZ-9876')
            return pi_results.pop(0)
        self.enterContext(patch.object(login,'_state',dict(running=False,stage='',note='',url='',code='')))
        self.enterContext(patch.object(login,'vault',fake_vault))
        self.enterContext(patch.object(login,'cli',command))
        self.enterContext(patch.object(login,'read',read))
        pi=self.enterContext(patch.object(login,'login_pi',side_effect=fake_login_pi))
        def launch():
            self.assertTrue(login.start(self.m,on_update=on_update)['running'])
            thread,=[t for t in threading.enumerate() if t.name=='account-login']
            self.assertTrue(login.start(self.m)['running'])
            self.assertEqual(pa.bindings(self.m),{})
            gate.set()
            thread.join(8)
            self.assertFalse(thread.is_alive())
            gate.clear()
            self.assertFalse(login.status()['running'])
        launch()
        self.assertEqual(pa.bindings(self.m),{})
        self.assertFalse(vault)
        launch()
        self.assertEqual(pi.call_count,2)
        self.assertTrue(any(u.get('stage')=='codex' and u.get('code')=='ABCD-1234' for u in seen_updates))
        self.assertTrue(any(u.get('stage')=='pi' and u.get('code')=='WXYZ-9876' for u in seen_updates))
        self.assertTrue(any(u.get('stage')=='done' and not u.get('running') for u in seen_updates))
        pair=pa.bindings(self.m)
        self.assertEqual(set(pair),set('AB'))
        self.assertEqual(len(vault),1)
        self.assertEqual(pa.check(self.m,pair['B'],'gpt-6.3-astra:xhigh',self.now).status,'unsupported')
        self.assertFalse((self.home/'.pi/agent/auth.json').exists())
        with self.m.locked() as db:
            self.assertNotIn('tenant-',str(db['accounts']))
            self.assertNotIn('synthetic',str(db['accounts']))
        pa.revoke(self.m,pair['B'].generation)
        self.assertEqual(pa.check(self.m,pair['B'],'gpt-6.3-astra:low',self.now).status,'stale')

    def test_incomplete_claims_fail_without_showing_them(self):
        grant=fixture('B')
        grant['access']='.'+base64.urlsafe_b64encode(json.dumps({'https://api.openai.com/auth':None}).encode()).decode()+'.'
        with self.assertRaises(Conflict) as issue:
            login.identity(grant,'B',7)
        self.assertNotIn(grant['access'],str(issue.exception))

    def test_foreign_url_never_opens(self):
        with patch.object(login.subprocess,'run') as open_page:
            for bad in ('http://auth.openai.com','https://auth.openai.com.example.test','https://example.test'):
                self.assertRaises(Conflict,login.browse,bad)
            open_page.assert_not_called()

    def test_alert_queue_only_telegram_and_recovery(self):
        notices=[]
        bridge=SimpleNamespace(lock=threading.RLock(),state={},persist=lambda:None)
        def fake_queue(subject,message,key):
            notices.append(dict(subject=subject,message=message,key=key))
            return 'req-'+str(len(notices))
        def check(delta,error):
            private_health.check(bridge,alerts.fault,self.now+delta,'account_A','查额 A',error)
        with patch.dict(os.environ,{'AGENT_CHAT_ALERT_CLI':'agent-chat-notify'}),              patch.object(private_health,'queue_alert',side_effect=fake_queue):
            check(0,'timeout')
            check(65,'timeout')
            check(125,'timeout')
            check(126,None)
        self.assertEqual(len(notices),2)
        self.assertEqual(sum('恢复' in n['message'] for n in notices),1)
