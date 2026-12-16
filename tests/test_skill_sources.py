"""Source-specific coverage. Never point a test writer at a real installation."""
from pathlib import Path
import tempfile
import unittest
import json
from unittest.mock import patch

from test_private_history import A, archive
from test_private_skills import SPEC, GOOD
from private_memory import Conflict, Memory
from private_history import History
from private_skills import Skills
import skill_card
import skill_learning

TEXT = '---\nname: "demo-voice"\ndescription: 语音说明\nmetadata:\n  engine: Pi\n---\n\n语音旧流程\n'
PATCH = [dict(oldText='语音旧流程',newText='语音新流程')]
NAME = 'demo-voice'


class Sources(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.h = Path(t.name).resolve()
        (self.h/'.agentsbot').mkdir()
        self.memory = Memory(self.h/'.agentsbot/brain')
        self.memory.initialize()
        self.s = Skills(self.memory)
        self.s.initialize()
        self.history = History(self.memory)
        self.addCleanup(self.history.close)
        archive(self.memory,A,'请改进这个流程')
        self.evidence = skill_learning.sample(self.history,'')['rows']
        self.folder = self.h/'.pi/agent/skills'/NAME
        self.folder.mkdir(parents=True)
        self.file = self.folder/'SKILL.md'
        self.file.write_text(TEXT)
        self.file.chmod(0o600)
        (self.folder/'voice.py').write_text('unchanged')
        self.spec = dict(SPEC,name=NAME,files={},description='语音说明',body='\n升级流程\n')

    def shared(self):
        self.folder.rename(self.h/'project')
        self.folder = self.h/'project'
        self.file = self.folder/'SKILL.md'
        self.index = self.h/'.agents/library/skills'/NAME
        self.index.parent.mkdir(parents=True)
        self.index.symlink_to(self.folder)
        self.route = self.h/'.agents/skills'/NAME
        self.route.mkdir(parents=True)
        (self.route/'SKILL.md').write_text('router only')
        self.rules = self.h/'.agents/library'
        self.rules.mkdir(parents=True, exist_ok=True)
        self.mirror = self.h/'mirror'
        self.mirror.mkdir()
        (self.mirror/'SKILL.md').write_text(TEXT)
        (self.rules/'library.json').write_text(json.dumps({'mirrors':{'project':'mirror'}}))

    def approve(self, p):
        result = skill_learning.compare(self.s,p['id'],p['stamp'],infer=lambda *a,**k:GOOD)
        self.s.decide(result['id'],result['stamp'],'approve')

    def test_native_proposal_resolves_instead_of_name_collision(self):
        p = self.s.propose(self.spec,'改进',self.evidence,live=True)
        self.assertIsNotNone(p['base'])
        self.assertEqual(TEXT,self.file.read_text())
        self.assertEqual([],self.s.catalog())
        self.approve(p)
        self.assertEqual(TEXT.replace('语音旧流程','升级流程'),self.file.read_text())
        self.assertEqual('unchanged',(self.folder/'voice.py').read_text())
        self.assertEqual(0o600,self.file.stat().st_mode & 0o777)
        self.assertEqual([],self.s.catalog())
        old = self.s.version(p['base'])
        self.s.decide(old['id'],old['stamp'],'rollback')
        self.assertEqual(TEXT,self.file.read_text())
        self.assertEqual([],self.s.catalog())

    def test_explicit_edit_no_inference_no_archive_no_duplicate(self):
        with patch('private_review.subprocess.run',side_effect=AssertionError('unexpected call')):
            v = self.s.source(NAME,edits=PATCH)
        self.assertIn('语音新流程',self.file.read_text())
        self.assertEqual(v['id'],self.s.source(NAME)['id'])
        self.assertFalse(self.s.catalog())
        self.assertFalse(skill_learning.preview(self.history,self.s,'')['assets'])
        self.assertEqual(2,len(self.s.list()))
        with self.assertRaises(Conflict): self.s.source(NAME,edits=PATCH)
        with self.s.transaction() as db:
            self.assertEqual(0,db.execute('select count(*) from runs').fetchone()[0])

    def test_document_paths_and_asset_ids_but_no_password_assignment(self):
        self.file.write_text(TEXT+'用 /Users/demo/data 中的资产编号 %token:USD。\n')
        orig = self.s.source(NAME)
        self.assertEqual(orig['spec']['body'].splitlines()[-1],'用 /Users/demo/data 中的资产编号 %token:USD。')
        with self.assertRaises(Conflict):
            self.s.source(NAME,edits=[dict(oldText='语音旧流程',newText='password=unsafe')])
        self.assertNotIn('unsafe',self.file.read_text())
        self.assertEqual(self.s.source(NAME)['id'],orig['id'])

    def test_library_bindings_checked_and_existing_local_registration_refreshed(self):
        rules = self.h/'.agents/library'
        rules.mkdir(parents=True, exist_ok=True)
        registry = self.h/'.local/state/agent-chat/library.json'
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({str(self.folder.relative_to(self.h)):'prior'}))
        audit = rules/'sync_library.py'
        audit.write_text("import sys, pathlib\npathlib.Path(__file__).with_suffix('.args').write_text(' '.join(sys.argv[1:]))")
        self.s.source(NAME,edits=PATCH)
        self.assertEqual('--local '+str(self.folder),audit.with_suffix('.args').read_text())
        self.shared()
        (self.mirror/'SKILL.md').write_text(self.file.read_text())
        self.s.source(NAME,edits=[dict(oldText='语音新流程',newText='新版')])
        self.assertEqual('--check',audit.with_suffix('.args').read_text())

    def test_existing_native_not_a_duplicate_of_unrelated_personal_title(self):
        self.s.propose(SPEC,'新笔记',self.evidence)
        proposal = dict(self.spec,description=SPEC['description'])
        v = self.s.propose(proposal,'同简介不等于同一原件',self.evidence)
        self.assertEqual('Pi 专属',v['origin']['kind'])
        with self.assertRaises(Conflict):
            self.s.propose(proposal,'重复提议',self.evidence)

    def test_public_real_file_wins_over_router_and_keeps_links(self):
        self.shared()
        old = self.s.source(NAME)
        self.assertIn('公共',str(old['origin']))
        v = self.s.source(NAME,edits=PATCH,base=old['id'])
        self.assertTrue(self.index.is_symlink())
        self.assertEqual('router only',(self.route/'SKILL.md').read_text())
        self.assertEqual(self.file.read_text(),(self.mirror/'SKILL.md').read_text())
        self.assertIn('语音新流程',self.file.read_text())
        self.assertEqual(v['id'],Skills(self.memory).source(NAME)['id'])
        previous = self.s.version(old['id'])
        self.s.decide(previous['id'],previous['stamp'],'rollback')
        self.assertEqual(TEXT,(self.mirror/'SKILL.md').read_text())
        self.assertEqual(TEXT,self.file.read_text())

    def test_other_agent_changed_text_no_lost_update_or_stale_approval(self):
        v = self.s.source(NAME)
        p = self.s.propose(self.spec,'改进',self.evidence,v['id'])
        checked = skill_learning.compare(self.s,p['id'],p['stamp'],infer=lambda *a,**k:GOOD)
        new = TEXT+'其他 Agent 修正\n'
        self.file.write_text(new)
        with self.assertRaises(Conflict): self.s.decide(p['id'],checked['stamp'],'approve')
        with self.assertRaises(Conflict): self.s.source(NAME,edits=PATCH,base=v['id'])
        self.assertEqual(new,self.file.read_text())
        latest = self.s.source(NAME)
        self.assertNotEqual(v['id'],latest['id'])
        self.assertEqual('其他 Agent 修正',latest['spec']['body'].strip().splitlines()[-1])
        fresh = self.s.source(NAME,edits=PATCH)
        before = self.s.version(latest['id'])
        self.file.write_text(new+'再次变更')
        with self.assertRaises(Conflict): self.s.decide(latest['id'],before['stamp'],'rollback')
        self.assertTrue(self.file.read_text().endswith('再次变更'))
        self.assertNotEqual(fresh['id'],self.s.source(NAME)['id'])

    def test_changed_link_or_different_mirror_does_not_get_overwritten(self):
        self.shared()
        v = self.s.source(NAME)
        (self.mirror/'SKILL.md').write_text('existing manual edit')
        with self.assertRaises(Conflict): self.s.source(NAME,edits=PATCH)
        self.assertEqual(TEXT,self.file.read_text())
        self.index.unlink()
        self.index.symlink_to(self.mirror)
        (self.mirror/'SKILL.md').write_text(TEXT)
        with self.assertRaises(Conflict): self.s.source(NAME,edits=PATCH,base=v['id'])
        self.assertEqual(TEXT,(self.mirror/'SKILL.md').read_text())

    def test_mirror_write_failure_restores_first_file_and_head(self):
        self.shared()
        before = self.s.source(NAME)
        import os
        real = os.replace
        def fail(src,dst):
            if Path(dst).parent==self.mirror:
                raise OSError('disk full')
            real(src,dst)
        with patch('os.replace',side_effect=fail),self.assertRaises((OSError,Conflict)):
            self.s.source(NAME,edits=PATCH)
        self.assertEqual(TEXT,self.file.read_text())
        self.assertEqual(before['id'],self.s.source(NAME)['id'])

    def test_public_card_search_save_and_approval(self):
        self.shared()
        def act(**fields):
            return skill_card.execute(self.history,fields)
        self.assertIn(NAME,str(act(query='语音')))
        panel = act(action='source',name=NAME)
        self.assertIn('公共',panel['text'])
        editor = panel['sourceEdit']
        act(action='save-source',name=NAME,base=editor['base'],text=editor['text'].replace('语音旧流程','网页修改'))
        with self.assertRaises(Conflict):
            act(action='save-source',name=NAME,base=editor['base'],text=editor['text'].replace('语音旧流程','过期网页'))
        self.assertIn('网页修改',self.file.read_text())
        p = self.s.propose(self.spec,'进一步改进',self.evidence)
        self.approve(p)
        self.assertIn('升级流程',self.file.read_text())
        self.assertTrue(self.index.is_symlink())
        self.assertEqual(self.file.read_text(),(self.mirror/'SKILL.md').read_text())
        self.assertFalse(self.s.catalog())
        self.assertEqual('router only',(self.route/'SKILL.md').read_text())
