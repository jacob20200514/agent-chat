"""Only synthetic skill bundles, histories and model responses."""
import json
from pathlib import Path
import tempfile
import subprocess
import sys
from unittest.mock import patch
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from test_private_history import A, B, NATIVE, archive
from private_history import History
from private_memory import Memory, Conflict, digest
from private_skills import Skills, EXPERIENCE, document
import skill_learning as learn

CASES = [dict(prompt='整理测试读书笔记', use=True, must=['出处'], avoid=['未核实']),
         dict(prompt='几点了', use=False, must=[], avoid=[])]
SPEC = dict(name='notes', description='整理一篇读书笔记，不适用于闲聊',
            body='输入原文，先查出处，再给摘录，检查出处是否可追溯。', files={'scripts/report.py':'print(7)'}, cases=CASES)
GOOD = [dict(use=True, output='出处：第三页'),dict(use=False, output='不适用')]


class SkillsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home/'.agentsbot').mkdir()
        self.m = Memory(self.home/'.agentsbot/brain')
        self.m.initialize()
        self.h = History(self.m)
        self.addCleanup(self.h.close)
        self.s = Skills(self.m)
        self.original = self.home/'.pi/agent/skills'/EXPERIENCE
        self.original.mkdir(parents=True)
        self.source = dict(SPEC,name=EXPERIENCE,description='查找投资资料',body='先查库，再引原文。')
        (self.original/'SKILL.md').write_text(document(self.source))
        (self.original/'lookup.py').write_text('print(42)')
        self.s.initialize()
        archive(self.m,A,'整理读书笔记','已整理','更正：要注明原始出处')
        archive(self.m,B,'请整理读书笔记','整理完成')
        self.rows = learn.sample(self.h,'')['rows']
        self.evidence = [r for r in self.rows if r['role']=='user'][:1]

    def propose(self, spec=SPEC, **kw):
        return self.s.propose(spec,'更正出处',self.evidence,**kw)

    def compare(self, v, infer=lambda *a,**k: GOOD):
        return learn.compare(self.s, v['id'], v['stamp'], infer=infer)

    def act(self, v, action='approve'):
        return self.s.decide(v['id'], v['stamp'], action)

    def test_immutable_seed_enable_disable_and_missing_ledger(self):
        item, = self.s.catalog()
        self.assertIn(EXPERIENCE,item['path'])
        original = self.original/'SKILL.md'
        original.write_text('do not copy twice')
        other = Skills(self.m)
        other.initialize()
        self.assertEqual(self.s.catalog(),[item])
        snap = Path(item['path'])
        self.assertEqual(document(self.source),snap.read_text())
        v = self.s.version(item['id'])
        self.act(v,'disable')
        self.assertFalse(other.catalog())
        with self.assertRaises(Conflict): self.act(v,'enable')
        self.act(self.s.version(item['id']),'enable')
        self.assertEqual(0o400,snap.stat().st_mode & 0o777)
        snap.chmod(0o600)
        snap.write_text('damaged')
        with self.assertRaises(Conflict): other.catalog()
        self.s.path.unlink()
        with self.assertRaises((OSError,Conflict)): other.initialize()
        self.assertFalse(self.s.path.exists())

    def test_unapproved_unverified_no_publish_and_stale_version(self):
        v = self.propose()
        self.assertEqual(len(self.s.catalog()),1)
        with self.assertRaises(Conflict): self.act(v)
        checked = self.compare(v)
        with self.assertRaises(Conflict): self.act(v)
        self.act(checked)
        self.assertEqual(len(self.s.catalog()),2)
        before = self.s.version(v['id'])
        with self.assertRaises(Conflict): self.propose()
        candidate = self.propose(dict(SPEC,body='核对页码，再写出处'),base=v['id'])
        alternative = self.propose(dict(SPEC,body='第三种方法'),base=v['id'])
        self.act(self.compare(candidate))
        with self.assertRaises(Conflict): self.compare(alternative)
        with self.assertRaises(Conflict): self.act(before,'rollback')
        self.act(self.s.version(v['id']),'rollback')
        self.assertEqual(self.s.version(v['id'])['current'],v['id'])
        self.act(self.s.version(alternative['id']),'reject')
        with self.assertRaises(Conflict): self.act(checked)

    def test_binding_usage_not_assumed_success(self):
        item, = self.s.catalog()
        fields = dict(ref='pi:'+A+':'+NATIVE+':m0',call='call-1',kind='read',ok=True,ms=4)
        self.s.record(item['id'],**fields)
        self.s.record(item['id'],**fields)
        self.s.record(item['id'],**dict(fields,call='call-2',kind='search',ok=False))
        logs = self.s.events()
        self.assertEqual(len(logs),2)
        self.assertFalse(logs[0]['ok'])
        self.assertFalse(logs[1]['rating'])
        self.s.rate(logs[0]['id'],'correction','遗漏原文出处')
        self.assertEqual(self.s.events()[0]['note'],'遗漏原文出处')
        with self.assertRaises(Conflict): self.s.rate(logs[0]['id'],'bad','password=unsafe')
        with self.assertRaises(Conflict): self.s.record(self.propose()['id'],**fields)

    def test_paths_credentials_and_duplicate(self):
        for spec in [dict(SPEC,files={'../report':'x'}),dict(SPEC,files={'SKILL.md':'x'}),
                     dict(SPEC,body='password=bogus'),dict(SPEC,name='Bad'),dict(SPEC,cases=CASES[:1])]:
            with self.assertRaises(Conflict): self.propose(spec)
        v = self.propose()
        with self.assertRaises(Conflict): self.propose()
        with self.assertRaises(Conflict): self.propose(dict(SPEC,name='other'))
        with self.assertRaises(Conflict): self.act(v,'rollback')

    def test_blind_trials_real_assertions_stale_evidence(self):
        v = self.propose()
        calls = []
        def infer(rows,model,system):
            self.assertNotIn('must',json.dumps(rows))
            self.assertNotIn('第三页',str(rows))
            calls.append(rows)
            return [GOOD[0],dict(use=True,output='出处')]
        failed = self.compare(v,infer)
        self.assertFalse(failed['report']['passed'])
        self.assertEqual(len(calls),2)
        self.assertFalse(calls[0]['skill']['body'])
        self.assertTrue(calls[1]['skill']['body'])
        with self.assertRaises(Conflict): self.act(failed)
        passed = self.compare(failed)
        archive(self.m,A,'不同文字')
        archive(self.m,B,'不同文字')
        with self.assertRaises(Conflict): self.act(passed)

    def test_learn_once_checked_evidence_feedback_and_no_publish(self):
        plan = learn.preview(self.h,self.s,'读书笔记')
        baseline = self.m.index.read_bytes()
        self.assertTrue(plan['rows'])
        def infer(data,model,system):
            self.assertIn(EXPERIENCE,str(data))
            i = next(i for i,r in enumerate(data['rows']) if r['role']=='user')
            return [dict(SPEC,files={},reason='重复任务，固定核验步骤',sources=[i])]
        # A different method from the imported skill.
        result = learn.discover(self.h,self.s,plan['ticket'],infer=infer)
        self.assertEqual(result['status'],'pending')
        self.assertEqual(len(self.s.catalog()),1)
        self.assertEqual(baseline,self.m.index.read_bytes())
        with self.assertRaises(Conflict): learn.discover(self.h,self.s,plan['ticket'],infer=infer)
        other = learn.preview(self.h,self.s,'读书笔记')
        with self.assertRaises(Conflict):
            learn.discover(self.h,self.s,other['ticket'],infer=lambda *a,**k:[dict(SPEC,sources=[99],reason='x')])
        empty = learn.preview(self.h,self.s,'没有这种事')
        self.assertFalse(empty['rows'])

    def test_regression_cases_and_script_rollback_with_real_outputs(self):
        # Exercise only our own synthetic scripts here; product trials must not run arbitrary code.
        def run_fixture():
            active = next(x for x in self.s.catalog() if x['name']=='notes')
            return subprocess.check_output([sys.executable,'-I','-B',active['scripts'][0]]).strip()
        v1 = self.propose()
        self.act(self.compare(v1))
        self.assertEqual(b'7',run_fixture())
        v2 = self.propose(dict(SPEC,files={'scripts/report.py':'print(99)'},body='新步骤，检查出处。'),base=v1['id'])
        replies = iter([GOOD,[dict(use=True,output='没找到'),GOOD[1]]])
        regression = self.compare(v2,lambda *a,**k: next(replies))
        self.assertEqual(2,regression['report']['before']['score'])
        self.assertEqual(1,regression['report']['after']['score'])
        with self.assertRaises(Conflict): self.act(regression)
        self.assertEqual(b'7',run_fixture())
        self.act(self.compare(regression))
        self.assertEqual(b'99',run_fixture())
        row = self.evidence[0]
        self.s.record(v2['id'],row['ref'],'call2','script',True,11,revision=row['revision'])
        self.s.rate(self.s.events()[0]['id'],'correction','新版漏列原文')
        dialog = row['ref'].split(':')[1]
        advice = self.s.regressions(dialog)
        self.assertEqual(advice[0]['base'],v1['id'])
        self.assertIn('新版漏列',str(advice))
        self.assertFalse(self.s.regressions(B if dialog==A else A))
        self.assertEqual(b'99',run_fixture())
        self.act(self.s.version(v1['id']),'rollback')
        self.assertFalse(self.s.regressions(dialog))
        self.assertEqual(b'7',run_fixture())

    def test_rejected_edit_does_not_discard_prior_candidate_and_report(self):
        import skill_card
        v = self.compare(self.propose())
        req = dict(action='edit',id=v['id'],stamp=v['stamp'])
        with self.assertRaises(Conflict):
            skill_card.execute(self.h,dict(req,spec=dict(SPEC,name='other')))
        self.assertEqual(v,self.s.version(v['id']))
        edited = skill_card.execute(self.h,dict(req,spec=dict(SPEC,body='补充出处和日期')))
        new = self.s.version(edited['edit']['id'])
        self.assertIsNone(new['report'])
        self.assertEqual('rejected',self.s.version(v['id'])['status'])
        with self.assertRaises(Conflict): self.act(v)
        with self.assertRaises(Conflict): self.act(new)

    def test_stale_feedback_is_not_about_the_new_message(self):
        asset, = self.s.catalog()
        row = next(r for r in self.rows if r['ref']=='pi:'+A+':'+NATIVE+':m0')
        self.s.record(asset['id'],row['ref'],'c','read',True,6,revision=row['revision'])
        e = self.s.events()[0]
        self.s.rate(e['id'],'correction','重查原文')
        self.assertEqual(learn.preview(self.h,self.s,'')['events'][0]['note'],'重查原文')
        archive(self.m,A,'原问题已被替换')
        self.assertFalse(learn.preview(self.h,self.s,'')['events'])

    def test_model_error_no_automatic_retry_or_partially_published_change(self):
        v = self.propose()
        with (patch('private_review.node_command',return_value=['not-a-provider-fixture']),
              patch('private_review.subprocess.run',side_effect=subprocess.TimeoutExpired('fixture',120)) as proc):
            with self.assertRaises(Conflict):
                learn.compare(self.s,v['id'],v['stamp'])
            with self.assertRaises(Conflict):
                learn.compare(self.s,v['id'],v['stamp'])
            self.assertEqual(proc.call_count,1)
        self.assertFalse(self.s.version(v['id'])['report'])
        with self.s.transaction() as db:
            self.assertEqual(db.execute('select status from runs').fetchone()[0],'failed')
        self.assertEqual(1,len(self.s.catalog()))

    def test_seed_can_be_checked_without_mutating_its_bundle(self):
        import skill_card
        item, = self.s.catalog()
        view = skill_card.execute(self.h,dict(action='detail',id=item['id']))
        self.assertIn('验证本版',str(view))
        before = self.s.version(item['id'])
        result = self.compare(before,lambda *a,**k:[dict(use=True,output='核对原文'),
                              dict(use=True,output='检索'),dict(use=True,output='误用')])
        self.assertFalse(result['report']['passed'])
        self.assertEqual(before['spec'],result['spec'])
        self.assertEqual(self.s.catalog(),[item])
        self.assertIn('验证本版',str(skill_card.execute(self.h,dict(action='detail',id=item['id']))))

    def test_no_paid_double_dispatch_or_lock_held(self):
        v = self.propose()
        started, done = threading.Event(), threading.Event()
        def block(*args,**kwargs):
            started.set()
            self.assertTrue(done.wait(4))
            return GOOD
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.compare,v,block)
            self.assertTrue(started.wait(3))
            try:
                self.assertTrue(self.s.catalog())
                with self.assertRaises(Conflict): self.compare(v)
            finally: done.set()
            self.assertTrue(job.result()['report']['passed'])
