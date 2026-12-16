import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import datetime
import private_inbox
import private_review
import telegram_api
from private_history import History

from test_private_history import A, B, archive
from private_memory import Memory, Conflict
from private_state import migrate
from private_global import GLOBAL, preview, run


class LedgerTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.m = Memory(Path(t.name).resolve()/'brain')
        self.m.initialize()
        self.now = 1797168660
        self.m.clock = lambda:self.now

    def approve(self, dialog):
        p = self.m.preview(dialog)['pending'][0]
        self.m.decide(dialog,'approve',p['id'],p['digest'])

    def upgrade(self):
        probe = migrate(self.m)
        self.assertEqual(1,json.loads(self.m.index.read_text())['format'])
        migrate(self.m, probe['digest'])
        self.assertEqual(2,json.loads(self.m.index.read_text())['format'])

    def test_cutover_and_no_fallback(self):
        self.m.propose(A,'demo','USER','原样保留')
        self.approve(A)
        view = self.m.preview(A)
        probe = migrate(self.m)
        self.m.propose(B,'demo','MEMORY','待审')
        with self.assertRaises(Conflict):
            migrate(self.m,probe['digest'])
        with patch('private_state.atomic', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.upgrade()
        self.assertEqual(view,self.m.preview(A))
        self.upgrade()
        self.assertEqual(view,self.m.preview(A))
        self.approve(B)
        self.assertIn('待审',self.m.select(B,''))
        self.assertNotIn('待审',self.m.select(A,''))
        (self.m.root/'state.sqlite').rename(self.m.root/'lost')
        with self.assertRaises((Conflict, FileNotFoundError)):
            self.m.preview(B)
        self.assertFalse((self.m.root/'state.sqlite').exists())

    def test_offline_review_and_source_change(self):
        self.upgrade()
        archive(self.m,A,'台灯放书房','可以放书房')
        archive(self.m,B,'周末去游泳')
        plan = preview(self.m)
        self.assertEqual(3,plan['count'])
        def inference(rows, model):
            self.assertEqual(2,len({r['dialog'] for r in rows}))
            with self.assertRaises(Conflict):
                run(self.m, plan['digest'], infer=self.fail)
            return [dict(source=rows[0]['id'],scope='MEMORY',text='台灯在书房')]
        run(self.m,plan['digest'],infer=inference)
        self.assertFalse(self.m.preview(A)['pending'])
        self.assertEqual(1,len(self.m.preview(GLOBAL)['pending']))
        self.assertEqual(0,preview(self.m)['count'])
        archive(self.m,A,'台灯退货了')
        with self.assertRaises(Conflict):
            self.approve(GLOBAL)
        self.assertEqual(1,preview(self.m)['count'])
        self.assertNotIn('书房',self.m.select(A,''))

    def test_auto_baseline_selection_backfill_and_duplicate_tick(self):
        self.upgrade()
        self.now = int(datetime.datetime(2026,12,12,21,31,tzinfo=private_review.CST).timestamp())
        archive(self.m,A,'old')
        archive(self.m,B,'excluded')
        fields = dict(mode='all',excluded=[B])
        before = preview(self.m,fields=fields)
        run(self.m,before['digest'],'enable',fields=fields)
        self.assertFalse(preview(self.m)['count'])
        self.assertEqual(preview(self.m,backfill=True)['count'],1)
        archive(self.m,A,'old','assistant','新决定')
        archive(self.m,B,'excluded','assistant','不复盘')
        calls = []
        def once(rows, model):
            calls.append(rows)
            self.assertTrue(all(r['dialog']==A for r in rows))
            self.assertNotIn('old',[r['text'] for r in rows])
            return []
        run(self.m,None,'scheduled',infer=once)
        run(self.m,None,'scheduled',infer=once)
        self.assertEqual(len(calls),1)
        self.assertEqual(preview(self.m)['count'],0)
        self.assertEqual(private_review.preview(self.m,A)['count'],1)
        plan = preview(self.m,backfill=True)
        run(self.m,plan['digest'],backfill=True,infer=lambda *_:[])
        self.assertEqual(private_review.preview(self.m,A)['count'],0)

    def test_saved_results_retry_only_commit_and_delivery(self):
        self.upgrade()
        archive(self.m,A,'周报需要原文')
        def propose(rows,model):
            return [dict(source=rows[0]['id'],scope='USER',text='周报留原文')]
        with patch('private_global.submit',side_effect=OSError('fault before commit')):
            with self.assertRaises(OSError):
                run(self.m,preview(self.m)['digest'],infer=propose)
        plan = preview(self.m)
        self.assertEqual('validated',plan['status'])
        run(self.m,plan['digest'],'retry',infer=self.fail)
        bridge = SimpleNamespace(history=History(self.m))
        self.addCleanup(bridge.history.close)
        with patch('private_inbox.send_card', side_effect=telegram_api.TelegramError('sendMessage','api',429)):
            private_inbox.deliver(bridge)
        with patch('private_inbox.send_card',return_value=877) as sent:
            self.now+=31
            private_inbox.deliver(bridge)
            private_inbox.deliver(bridge)
            self.assertEqual(sent.call_count,1)
        with self.m.locked() as db:
            self.assertEqual(tuple(db.sql.execute('select status,message,attempts from delivery').fetchone()),('sent',877,2))
            self.assertEqual(db.sql.execute('select count(*) from processed').fetchone()[0],1)
        self.approve(GLOBAL)
        self.assertIn('周报留原文',self.m.select(B,''))
        change=self.m.preview(GLOBAL)['recent'][0]
        self.m.decide(GLOBAL,'undo',change['id'],None)
        self.approve(GLOBAL)
        self.assertNotIn('周报留原文',self.m.select(B,''))
        old = bridge.history.query(dict(query='周报'))['items'][0]
        self.assertTrue(old['historical_only'])

    def test_correction_and_clarification(self):
        self.upgrade()
        self.m.propose(A,'test','USER','日报按交易所',owner='')
        self.approve(A)
        target = self.m.preview(A)['recent'][0]['target']
        archive(self.m,A,'日报按资产分组')
        def propose(rows,model):
            return [dict(source=rows[0]['id'],scope='USER',text='日报按资产',target=target,clarify=True)]
        run(self.m,preview(self.m)['digest'],infer=propose)
        with self.assertRaises(Conflict):
            self.approve(GLOBAL)
        draft=self.m.preview(GLOBAL)['pending'][0]
        self.m.decide(GLOBAL,'edit',draft['id'],draft['digest'],'日报改为按资产汇总')
        self.approve(GLOBAL)
        self.assertNotIn('日报按交易所',self.m.select(B,''))
        self.assertIn('按资产汇总',self.m.select(B,''))

    def test_legacy_host_rejected_and_disabled_by_default(self):
        with patch('private_state.old_hosts',return_value=1):
            with self.assertRaises(Conflict):
                self.upgrade()
        self.upgrade()
        self.assertFalse(preview(self.m)['policy']['enabled'])
        self.assertIsNone(run(self.m,None,'scheduled',infer=self.fail))

    def test_uncertain_no_automatic_retry(self):
        self.upgrade()
        archive(self.m,A,'本月按周写报告')
        with self.assertRaises(Conflict):
            run(self.m,preview(self.m)['digest'],infer=lambda *_: (_ for _ in ()).throw(OSError('timeout')))
        self.assertTrue(preview(self.m)['uncertain'])
        with self.assertRaises(Conflict):
            run(self.m,preview(self.m)['digest'],infer=self.fail)
        run(self.m,preview(self.m)['digest'],action='retry',infer=lambda *_:[])
        self.assertEqual(0,preview(self.m)['count'])
