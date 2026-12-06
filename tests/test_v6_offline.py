import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kaggle_agent.harness.codex_adapter import FakeCodexAdapter,CodexExecAdapter,CodexAppServerAdapter
from kaggle_agent.harness.controller import Controller
from kaggle_agent.harness.fixture import FixtureDomain,atomic
from kaggle_agent.harness.journal import Journal
from kaggle_agent.harness.tools import read_export
from kaggle_agent.harness.worker import Worker


class Crash(BaseException): pass


class V6(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.root=Path(tmp.name)
        self.now=1000; self.clock=lambda:self.now
        self.d=FixtureDomain(self.root,create=True); self.j=Journal(self.root/'v6'/'controller.db',create=True)
        self.a=FakeCodexAdapter(); self.c=Controller(self.j,self.d,self.a,clock=self.clock,poll_seconds=1)
        self.c.start('test','Two independent conditions'); self.c.dispatcher.dispatch_one(); self.c.tick('test')

    def approve(self,seconds=10000):
        self.c.approve('test',self.c.status('test')['runtime']['scope'],'operator',self.now+seconds)

    def tick(self,n=1):
        for _ in range(n): self.c.dispatcher.dispatch_one(); self.c.tick('test'); self.now+=30

    def restart(self):
        self.d=FixtureDomain(self.root); self.j=Journal(self.root/'v6'/'controller.db'); self.c=Controller(self.j,self.d,self.a,clock=self.clock,poll_seconds=1)

    def test_end_to_end_restart_two_conditions(self):
        self.approve(); self.tick(4); self.restart(); self.tick(40)
        s=self.c.status('test'); self.assertEqual(s['runtime']['state'],'COMPLETED'); self.assertTrue(s['progress']['phase1_complete']); self.assertTrue(s['progress']['phase2_complete']); self.assertEqual(s['progress']['settled'],2); self.assertEqual(self.a.calls,3)
        self.assertTrue(all(r['submissions']==1 for r in self.d.read()['runs']['test'].values()))

    def test_queue_reservation_and_no_extra_reasoning(self):
        self.approve(); self.tick(3); self.restart(); self.tick(1)
        runs=self.d.read()['runs']['test']; self.assertEqual(runs['0']['submissions'],1); self.assertEqual(runs['0']['reserved'],1); self.assertFalse(runs['0'].get('started',False)); self.assertEqual(self.a.calls,1)

    def test_crash_after_push(self):
        self.approve(); self.tick(); original=self.d.execute
        def crash(oid,a,i):
            original(oid,a,i)
            if a['kind']=='SUBMIT_ATTEMPT': raise Crash()
        with patch.object(self.d,'execute',side_effect=crash), self.assertRaises(Crash): self.c.tick('test')
        self.restart(); self.tick(40)
        self.assertEqual(self.c.status('test')['runtime']['state'],'COMPLETED'); self.assertEqual(self.d.read()['runs']['test']['0']['submissions'],1)

    def test_uncertain_before_submit_no_blind_retry(self):
        self.approve(); self.tick()
        with patch.object(self.d,'execute',side_effect=Crash()),self.assertRaises(Crash): self.c.tick('test')
        self.restart(); self.tick(30)
        self.assertEqual(self.d.read()['runs']['test']['0']['state'],'prepared'); self.assertNotEqual(self.c.status('test')['runtime']['state'],'COMPLETED'); self.assertIn('uncertain',[i['status'] for i in self.c.status('test')['intents']]); self.assertEqual(self.d.read()['runs']['test']['1']['state'],'prepared')

    def test_no_approval_and_expiry(self):
        self.tick(2); self.assertEqual(self.d.read()['runs']['test'],{})
        self.approve(1); self.now+=2; self.tick(); self.assertEqual(self.d.read()['runs']['test'],{})

    def test_readonly(self):
        before={p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}; self.c.status('test'); after={p:p.read_bytes() for p in self.root.rglob('*') if p.is_file()}; self.assertEqual(before,after)

    def test_pause_and_resume(self):
        self.approve(); self.tick(); self.c.pause('test'); self.tick(5); self.assertEqual(self.d.read()['runs']['test']['0']['state'],'prepared'); self.c.pause('test',False); self.tick(40); self.assertEqual(self.c.status('test')['runtime']['state'],'COMPLETED')

    def test_missing_state(self):
        self.approve(); self.d.path.unlink(); self.c.tick('test')
        with self.j.read() as db: self.assertEqual(db.execute('SELECT state FROM runtime').fetchone()[0],'BLOCKED')
        with self.assertRaises(ValueError): FixtureDomain(self.root)

    def test_tampered_artifact_after_completion(self):
        self.approve(); self.tick(40); p=self.root/'test-0-result.json'; p.write_text('{}'); self.c.tick('test'); self.assertFalse(self.c.status('test')['progress']['phase2_complete']); self.assertNotEqual(self.c.status('test')['runtime']['state'],'COMPLETED')

    def test_malformed_result_bounded(self):
        self.approve(); self.a.responder=lambda req:{}; self.tick(40); s=self.c.status('test'); self.assertFalse(s['progress']['phase2_complete']); self.assertTrue(any(j['status']=='failed' and j['attempts']==2 for j in s['jobs']))

    def test_stale_result_rejected(self):
        self.approve(); self.a.responder=lambda req:dict(FakeCodexAdapter.respond(req),binding_hash='wrong'); self.tick(40); self.assertFalse(self.c.status('test')['progress']['phase2_complete'])

    def test_wrong_protocol_even_with_matching_hash(self):
        self.approve(); self.tick(10)
        data=self.d.read(); run=data['runs']['test']['0']; p=self.root/'test-0-result.json'; v=json.loads(p.read_text()); v['protocol']='wrong'; atomic(p,v); run['artifact_hash']=hashlib.sha256(p.read_bytes()).hexdigest(); atomic(self.d.path,data); self.tick(40); self.assertFalse(self.c.status('test')['progress']['phase2_complete'])

    def test_lock_exclusion(self):
        with self.j.exclusive():
            with self.assertRaises(OSError): self.c.tick('test')

    def test_adapters_fail_closed(self):
        for a in (CodexExecAdapter(),CodexAppServerAdapter()):
            self.assertFalse(a.capabilities()['available'])
            with self.assertRaises(RuntimeError): a.start(None)

    def test_scoped_read(self):
        path=self.root/'sample'; path.write_bytes(b'hello'); refs={'sample':hashlib.sha256(b'hello').hexdigest()}; self.assertEqual(read_export(self.root,refs,'sample'),b'hello')
        with self.assertRaises(ValueError): read_export(self.root,refs,'../secret')
        path.write_bytes(b'changed'); self.assertRaises(ValueError,read_export,self.root,refs,'sample')

    def test_revoke(self):
        self.approve(); self.tick(); self.c.revoke('test'); self.tick(5); self.assertEqual(self.d.read()['runs']['test']['0']['state'],'prepared')

    def test_worker_restart(self):
        self.approve()
        Worker(self.c).run(max_ticks=3,max_seconds=2,sleep=lambda seconds:setattr(self,'now',self.now+max(1,seconds)))
        self.restart()
        Worker(self.c).run(max_ticks=100,max_seconds=5,sleep=lambda seconds:setattr(self,'now',self.now+max(1,seconds)))
        self.assertEqual(self.c.status('test')['runtime']['state'],'COMPLETED')

    def test_budget_exhaustion_blocks_submission(self):
        self.approve(); self.tick()
        data=self.d.read(); data['runs']['test']['0']['settled']=2; atomic(self.d.path,data)
        self.tick(8)
        self.assertTrue(all(r['state']=='prepared' for r in self.d.read()['runs']['test'].values()))

    def test_reasoning_result_persisted_restart(self):
        self.approve()
        for _ in range(20):
            self.c.tick('test'); self.now+=30
            with self.j.read() as db:
                if db.execute("SELECT count(*) FROM job WHERE status='queued'").fetchone()[0]: break
        self.c.dispatcher.dispatch_one(); calls=self.a.calls
        self.restart(); self.c.tick('test')
        self.assertEqual(self.a.calls,calls)
        self.assertTrue(self.d.read()['runs']['test']['0'].get('validated_hash'))

    def test_preview_binding(self):
        with self.assertRaises(ValueError): self.c.approve('test','wrong','operator',self.now+100)


if __name__=='__main__': unittest.main()
