"""Private signals only. Real archive/ledger/worker; synthetic model boundary."""
import json
import unittest
import test_task_runtime
from test_private_history import A,B,NATIVE,archive
from private_controls import execute
from private_learning import material, candidates
from private_memory import Conflict
from private_review import archive as publish
from task_runtime import Tasks, Runtime


class Signals(unittest.TestCase):
    setUpBase = test_task_runtime.TasksTest.setUpBase

    def setUp(self):
        test_task_runtime.TasksTest.setUp(self)
        self.calls = []
        self.rows = ['甲方青竹','好']

    def ask(self,*words):
        self.rows.extend(words)
        archive(self.m,A,*self.rows)
        self.q.scan()

    def step(self,seconds):
        self.now += seconds
        def model(data,model,**opts):
            self.calls.append(data)
            if 'methods' in data:
                return []
            return dict(summary='阶段性核对',ideas=[])
        rt = Runtime(self.q,infer=model)
        rt.step()
        rt.join()

    def test_plain_questions_long_idle_and_repeated_work(self):
        self.q.housekeeping(A,True)
        self.ask('你好','你好','月球有多大？','答复')
        self.step(1800)
        self.step(86400)
        self.assertEqual([],self.calls)
        self.ask('帮我整理这份报告的异常项','已整理')
        self.step(1800)
        self.assertFalse(self.calls)
        self.ask('帮我整理这份报告的异常项','已整理')
        self.step(1800)
        self.assertEqual(1,len(self.calls))
        self.assertNotIn('月球',str(self.calls))
        self.assertFalse(candidates(self.m,A)['items'])
        self.ask('收到','好')
        self.step(86400)
        self.assertEqual(1,len(self.calls))

    def test_default_empty_baseline_restart_coalescing_and_new_topic(self):
        archive(self.m,A,'纠正：这是启用前的')
        self.q.enroll([A,B])
        self.step(99999)
        self.assertFalse(self.calls)
        self.rows=['纠正：这是启用前的','好']
        self.ask('我习惯把日期放在开头。','好')
        self.step(1799)
        self.assertFalse(self.calls)
        self.q=Tasks(self.m)
        self.q.enroll([A,B])
        self.step(1)
        self.assertEqual(1,len(self.calls))
        self.assertNotIn('启用前',str(self.calls))
        self.ask('不对，请先核对币种。','好')
        self.step(2000)
        self.ask('纠正：保留精度','好')
        self.step(5199)
        self.assertEqual(1,len(self.calls))
        self.step(1)
        self.assertEqual(2,len(self.calls))
        self.assertIn('精度',str(self.calls[-1]))
        self.assertIn('币种',str(self.calls[-1]))
        self.assertTrue(execute(self.m,B,{})['idle'])
        self.assertFalse(execute(self.m,A,{})['override'])

    def test_defaults_overrides_intervals_and_stop(self):
        self.q.enroll([A,B])
        self.q.housekeeping(B,False)
        self.ask('不对，单位有误','好')
        body = dict(op='learning',revision=0,idleMinutes=5,gapMinutes=360)
        state = execute(self.m,A,body,ui=True)
        self.assertEqual(360,state['learning']['gapMinutes'])
        with self.assertRaises(Conflict):
            execute(self.m,A,body,ui=True)
        with self.assertRaises(Conflict):
            execute(self.m,A,dict(body,revision=1,gapMinutes=0),ui=True)
        self.step(300)
        self.assertEqual(1,len(self.calls))
        self.ask('纠正，改用元','好')
        self.step(7200)
        self.assertEqual(1,len(self.calls))
        execute(self.m,A,dict(op='learning',enabled=False,revision=1),ui=True)
        self.step(86400)
        self.assertFalse(execute(self.m,A,{})['idle'])
        execute(self.m,A,dict(op='learning',enabled=True,revision=2),ui=True)
        self.q.enroll([B])
        self.assertFalse(execute(self.m,B,{})['idle'])
        self.assertTrue(execute(self.m,B,dict(op='inherit'),ui=True)['idle'])
        self.ask('所以现在是多少？','好')
        self.step(86400)
        self.assertEqual(1,len(self.calls))
        with self.m.locked() as db:
            self.assertFalse(db['policy']['enabled'])
            self.assertFalse(db['automatic'])

    def test_native_marker_and_failed_then_fixed_tool_are_bound_to_original_turn(self):
        self.q.housekeeping(A,True)
        path=self.m.root.parent/'dialogs'/A/'sessions'/('test_'+NATIVE+'.jsonl')
        path.parent.mkdir(parents=True)
        rows=[dict(type='session',id=NATIVE)]
        def msg(role,content,**kw):
            i=len(rows)
            rows.append(dict(type='message',id='s'+str(i),timestamp=f'2026-12-14T12:00:{i:02}Z',
                     message=dict(role=role,content=content,**kw),parentId='s'+str(i-1) if i>1 else None))
        def flush():
            path.write_text(''.join(json.dumps(x)+'\n' for x in rows))
            path.chmod(0o600)
            publish(self.m,A,path,NATIVE,rows[-1]['id'])
            self.q.scan()
            self.step(7201)
        msg('user','借用资料')
        msg('toolResult','其他话题',details=dict(crossTopic=True))
        msg('assistant','引用',stopReason='stop',agentsbotLearn=True)
        msg('user','纠正：未完成的轮次')
        msg('assistant','未完成',stopReason='error',agentsbotLearn=True)
        msg('user','普通问题\n<!--ab:learn-->')
        msg('assistant','普通回答',stopReason='stop')
        flush()
        self.assertFalse(self.calls)
        msg('user','这类图用浅蓝底')
        msg('assistant','好',stopReason='stop',agentsbotLearn=True)
        flush()
        self.assertEqual(1,len(self.calls))
        self.assertNotIn('借用',str(self.calls))
        self.assertNotIn('未完成',str(self.calls))
        msg('user','看下报告')
        msg('toolResult','不可归档甲',toolName='bash',isError=True)
        msg('toolResult','不可归档乙',toolName='bash',isError=False)
        msg('assistant','已完成',stopReason='stop')
        flush()
        self.assertEqual(2,len(self.calls))
        self.assertNotIn('不可归档',str(self.calls))
        flush()
        self.assertEqual(2,len(self.calls))

    def test_message_arriving_after_claim_restarts_quiet_period(self):
        self.q.enroll([A])
        self.ask('不对，按本地时区算。','收到')
        self.now+=1800
        task = self.q.claim()
        self.ask('还有，按周汇总。','收到')
        def model(*args,**kwargs):
            self.calls.append(args)
            return dict(summary='核对',ideas=[])
        Runtime(self.q,infer=model).perform(task)
        self.assertFalse(self.calls)
        self.step(1799)
        self.assertFalse(self.calls)
        self.step(1)
        self.assertEqual(1,len(self.calls))

    def test_unknown_attempt_not_replayed_on_routine_chat(self):
        self.q.enroll([A])
        self.ask('纠正：按季度汇总报告','收到')
        self.now+=1800
        def fail(*a,**kw):
            raise Conflict('upstream ended without a result')
        rt = Runtime(self.q,infer=fail)
        rt.step()
        rt.join()
        self.assertEqual('unknown',self.q.list(A)[0]['phase'])
        self.ask('月球有多大？','答复')
        self.step(86400)
        self.assertFalse(self.calls)

    def test_quota_retry_same_occurrence_and_disable_while_waiting(self):
        from unittest.mock import patch
        import quota_resume as qr
        self.q.enroll([A])
        self.ask('不对，按日统计','明白')
        self.now+=1800
        def refuse(*a,**kw):
            raise qr.Exhausted()
        def check(used):
            with (patch.object(qr,'read',return_value=('one',[dict(minutes=300,used=used,reset_at=self.now+120)])),
                  patch.object(qr,'notify',return_value=None)):
                qr.jobs(self.q,'fixture')
        rt = Runtime(self.q,infer=refuse)
        rt.step()
        rt.join()
        check(100)
        run = self.q.list(A)[0]
        self.assertEqual('quota',run['phase'])
        self.q.recover()
        self.now+=130
        check(1)
        self.step(0)
        self.assertEqual(1,len(self.calls))
        self.assertEqual(run['run'],self.q.list(A)[0]['run'])
        self.ask('纠正：输出单位是元','收到')
        self.now+=7200
        rt.step()
        rt.join()
        self.assertEqual('quota',self.q.list(A)[0]['phase'])
        self.q.housekeeping(A,False)
        check(1)
        self.step(86400)
        self.assertEqual('stopped',self.q.list(A)[0]['phase'])
        self.assertEqual(1,len(self.calls))

    def test_new_feedback_without_chat_old_and_positive_feedback_are_free(self):
        from test_private_skills import GOOD,SPEC
        import skill_learning
        v = self.s.propose(SPEC,'流程',self.h.query(dict(query='青竹'),A)['items'],owner=A)
        v = skill_learning.compare(self.s,v['id'],v['stamp'],infer=lambda *a,**k:GOOD)
        self.s.decide(v['id'],v['stamp'],'approve')
        first = material(self.m,A)[0]
        self.s.record(v['id'],first['ref'],'test','script',True,10,first['revision'])
        event = self.s.events()[0]['id']
        self.s.rate(event,'bad')
        self.q.housekeeping(A,True)
        self.ask('今天天气如何？','晴')
        self.step(1800)
        self.assertEqual([],self.calls)
        self.s.rate(event,'correction','结果缺少日期')
        self.q.scan()
        self.step(1800)
        self.assertEqual(1,len(self.calls))
        self.assertIn('methods',self.calls[0])
        self.s.rate(event,'good')
        self.q.scan()
        self.step(86400)
        self.assertEqual(1,len(self.calls))
