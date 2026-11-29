import argparse
import hashlib
import json
import tempfile
import tomllib
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock
from kaggle_agent import objective as v5


class FakeRunner:
    def __init__(self, root):
        self.DATA=root/'.kaggle-agent'; self.RUNS=self.DATA/'runs'; self.RUNS.mkdir(parents=True)
        self.prepare_experiment=Mock(side_effect=AssertionError('unexpected remote call'))
        self.submit=Mock(side_effect=AssertionError('unexpected remote call'))
        self.observe=Mock(side_effect=AssertionError('unexpected remote call'))
    digest=staticmethod(lambda p:hashlib.sha256(p.read_bytes()).hexdigest())
    sanitize=staticmethod(lambda x:x)
    kernel_lock=staticmethod(lambda _:nullcontext())
    digest_experiment_settings=digest
    @staticmethod
    def read_experiment(p):
        d=tomllib.loads(p.read_text()); n=(p.parent/d['experiment']['notebook']).resolve()
        if not n.is_file(): raise ValueError('Missing notebook')
        d['experiment']['notebook']=str(n); return p,d
    @staticmethod
    def experiment_identity(p):
        return v5.hash_json(tomllib.loads(p.read_text())['experiment']['name'])[:24]
    @staticmethod
    def attempt_is_resolved(r):
        return r['state'] in ('remote_failed','remote_completed')
    @staticmethod
    def normalized_remote_state(s):
        return {'RUNNING':'running','QUEUED':'queued','ERROR':'failed','COMPLETE':'completed'}.get(s.rsplit('.',1)[-1],'unknown')
    @staticmethod
    def logs_have_content(run, output, logs): return bool(logs and logs.get('result', {}).get('stdout', '').strip())
    @staticmethod
    def output_observation_is_current(run, obs):
        if not obs or not obs.get('files') or not run.get('outputs'): return False
        root=Path(run['outputs'])
        return all((root/f['path']).is_file() and (root/f['path']).stat().st_size==f['size_bytes'] and FakeRunner.digest(root/f['path'])==f['sha256'] for f in obs['files']) and all(n in {f['path'] for f in obs['files']} for n in run.get('expected_outputs',[]))
    def save(self,r): v5.atomic_json(self.RUNS/(r['run_id']+'.json'),r)
    def load(self,i): return json.loads((self.RUNS/(i+'.json')).read_text())


class ObjectiveTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.r=FakeRunner(Path(temp.name)); self.root=self.r.DATA/'objectives'/'test-objective'; self.root.mkdir(parents=True)
        self.path=self.root/'objective.toml'; (self.root/'original.ipynb').write_text('{}')
        for n in ('alpha','bravo'):
            (self.root/(n+'.ipynb')).write_text('{}')
            (self.root/(n+'.toml')).write_text(f'[experiment]\nname="test-{n}"\nnotebook="{n}.ipynb"\ncompute="cpu"\nruntime_limit_seconds=600\nexpected_outputs=["result.json"]\n')
        self.manifest()
    def manifest(self,revision=1,names=('alpha','bravo'),approved=True,auth_revision=1):
        s=f'''[objective]
id="test-objective"
schema_version=5
revision={revision}
created_at="2026-01-01T00:00:00Z"
request="Run two conditions"
description="Test"
[source]
origin="local"
revision="snapshot"
snapshot="original.ipynb"
sha256="{self.r.digest(self.root/'original.ipynb')}"
[protocol]
invariants=["same seed"]
allowed_technical_changes=["dependency repair"]
[validation]
criteria=["inspect metric"]
[authorization]
status="{'approved' if approved else 'pending'}"
revision={auth_revision}
approved_at="2026-01-01T00:00:00Z"
approval_reference="offline fixture"
scientific_changes=false
'''
        for n in names:
            s+=f'''\n[[experiments]]
condition="{n}"
config="{n}.toml"
max_attempts=2
observation_retry_limit=1
requested={{compute="cpu"}}
estimated={{runtime_seconds=500}}
authorized={{compute="cpu",internet=false,visibility="private",runtime_limit_seconds=600,queue_timeout_seconds=600,queue_retry_limit=3,datasets=[],models=[]}}
'''
        self.path.write_text(s)
    def register(self): return v5.register(self.r,self.path)
    def plan(self): return v5.plan(self.r,v5.current(self.r,'test-objective'))
    def run_record(self,record,state='submitted',status=None,version=1):
        e=record['entries'][0]
        r={'run_id':'test-run','created_at':'2026-01-02T00:00:00Z','experiment_id':e['id'],'experiment_config':e['config'],'experiment_name':e['name'],'kernel':'tester/'+e['slug'],'version':version,'state':state,'compute':'cpu','objective_binding':v5.binding(record,e),'notebook_sha256':e['notebook'],'observations':[]}
        if status:
            r['observations'].append({'operation':'status','status':'KernelWorkerStatus.'+status,'remote_identity':{'kernel':r['kernel'],'version':version},'result':{'exit_code':0},'at':'2026-01-02T00:01:00Z'})
        self.r.save(r); return r
    def test_dry_run_and_resume(self):
        record=self.register(); self.assertEqual(v5.current(self.r,record['id']),record)
        result=v5.step(self.r,record['id'],30); self.assertIsNone(result['executed']); self.assertEqual(len(result['progress']['experiments']),2)
        self.r.prepare_experiment.assert_not_called()
    def test_invalid_inventory(self):
        for names in ((),('alpha','alpha'),('alpha','missing')):
            self.manifest(names=names)
            with self.assertRaises((ValueError,OSError)): self.register()
    def test_first_registration_rejects_unreconciled_latest_legacy_notebook(self):
        config=self.root/'alpha.toml'
        run={'run_id':'test-run','created_at':'2026-01-02T00:00:00Z',
             'experiment_id':self.r.experiment_identity(config),
             'experiment_config':str(config),'experiment_name':'test-alpha',
             'notebook_sha256':'a'*64,'state':'remote_failed','compute':'cpu'}
        self.r.save(run)
        content=self.path.read_text().replace('condition="alpha"','condition="alpha"\nlegacy_attempts=["test-run"]')
        self.path.write_text(content)
        with self.assertRaisesRegex(ValueError,'Latest historical attempt notebook differs'):
            self.register()
    def test_no_silent_removal(self):
        self.register(); self.manifest(revision=2,names=('alpha',))
        with self.assertRaisesRegex(ValueError,'remove'): self.register()
    def test_source_drift(self):
        self.register(); (self.root/'alpha.ipynb').write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError,'drift'): self.plan()
    def test_pending_and_authorization_revision(self):
        self.manifest(approved=False); self.register(); self.assertEqual(self.plan()['state'],'AWAITING_AUTHORIZATION')
        self.manifest(revision=2)
        with self.assertRaisesRegex(ValueError,'Authorization revision'): self.register()
        self.manifest(revision=2,auth_revision=2); self.register(); self.assertEqual(self.plan()['state'],'READY')
    def test_queued_not_started(self):
        record=self.register(); self.run_record(record,'remote_queued','QUEUED'); self.assertFalse(self.plan()['phase1_complete'])
        self.assertFalse(self.plan()['experiments'][0]['phase1'])
    def test_running_survives_failure(self):
        record=self.register(); r=self.run_record(record,'remote_running','RUNNING'); r['state']='remote_failed'; self.r.save(r)
        self.assertTrue(self.plan()['experiments'][0]['phase1']); self.assertFalse(self.plan()['objective_complete'])
    def test_unknown_submission_allows_independent_work(self):
        record=self.register(); self.run_record(record,'uncertain',version=None)
        self.assertEqual({x['kind'] for x in self.plan()['actions']},{'RECONCILE_ATTEMPT','PREPARE_EXPERIMENT'})
    def test_stale_action(self):
        record=self.register(); old=self.plan()['actions'][0]['action_id']; self.run_record(record)
        with self.assertRaisesRegex(ValueError,'Stale'): v5.step(self.r,record['id'],30,old,True)
        self.r.submit.assert_not_called()
    def test_execute_delegates_current_binding_to_runner_preparation(self):
        record=self.register(); self.r.prepare_experiment.side_effect=None; self.r.prepare_experiment.return_value={'run_id':'prepared-run'}
        action=self.plan()['actions'][0]
        result=v5.step(self.r,record['id'],30,action['action_id'],True)
        self.assertEqual(result['executed']['kind'],'PREPARE_EXPERIMENT')
        args=self.r.prepare_experiment.call_args.args[0]
        self.assertEqual(args.objective_binding,v5.binding(record,record['entries'][0]))
        self.assertEqual(Path(args.config),Path(record['entries'][0]['config']))
        self.r.submit.assert_not_called()
    def test_completed_attempt_retrieves_outputs_without_resubmitting(self):
        record=self.register(); run=self.run_record(record,'remote_completed','COMPLETE')
        action=next(a for a in self.plan()['actions'] if a['experiment_id']==record['entries'][0]['id'])
        self.assertEqual(action['kind'],'COLLECT_OUTPUTS')
        self.r.observe.side_effect=None; self.r.observe.return_value=run
        v5.step(self.r,record['id'],30,action['action_id'],True)
        self.assertEqual(self.r.observe.call_args.args[1],'output')
        self.r.submit.assert_not_called()
    def test_interrupted_submission_is_manual_reconciliation_only(self):
        record=self.register(); run=self.run_record(record,'submitting',version=None)
        action=next(a for a in self.plan()['actions'] if a['experiment_id']==record['entries'][0]['id'])
        self.assertEqual(action['kind'],'RECONCILE_ATTEMPT')
        self.assertIn('never repeat',action['reason'])
        self.r.submit.assert_not_called()
    def test_confirmed_queue_cancellation_uses_bounded_retry_without_science_repair(self):
        record=self.register(); run=self.run_record(record,'remote_failed','CANCEL_ACKNOWLEDGED')
        run['queue']={'timeout_reached':True,'retry_count':0,'retry_limit':2,'cancellation_status':'unavailable_session_identity'}
        self.r.save(run)
        action=next(a for a in self.plan()['actions'] if a['experiment_id']==record['entries'][0]['id'])
        self.assertEqual(action['kind'],'DIAGNOSE_AND_REPAIR')
        run['queue']['cancellation_status']='acknowledged'; self.r.save(run)
        action=next(a for a in self.plan()['actions'] if a['experiment_id']==record['entries'][0]['id'])
        self.assertEqual(action['kind'],'PREPARE_EXPERIMENT')
        run['queue']['retry_count']=2; self.r.save(run)
        action=next(a for a in self.plan()['actions'] if a['experiment_id']==record['entries'][0]['id'])
        self.assertEqual(action['kind'],'REPORT_BLOCKER')
        self.assertIn('Queue retry limit exhausted',action['reason'])
    def test_complete_without_running_or_validation(self):
        record=self.register(); self.run_record(record,'remote_completed','COMPLETE'); self.assertFalse(self.plan()['objective_complete']); self.assertFalse(self.plan()['experiments'][0]['phase1'])
    def test_wrong_version(self):
        record=self.register(); r=self.run_record(record,'remote_running','RUNNING'); r['observations'][0]['remote_identity']['version']=99; self.r.save(r)
        self.assertFalse(self.plan()['experiments'][0]['phase1'])
    def test_full_inventory_and_hash_verification(self):
        record=self.register()
        for i, e in enumerate(record['entries']):
            run_id=f'validated-{i}'
            directory=self.r.DATA/'outputs'/run_id/'download'; directory.mkdir(parents=True)
            artifact=directory/'result.json'; artifact.write_text('{"metric":1}')
            remote={'kernel':'tester/'+e['slug'],'version':1}
            obs=lambda operation, **kw: {'operation':operation,'remote_identity':remote,'at':'2026-01-02T00:01:00Z','result':{'exit_code':0,'stdout':'actual evidence'},**kw}
            run={'run_id':run_id,'created_at':'2026-01-02T00:00:00Z','experiment_id':e['id'],'experiment_config':e['config'],'experiment_name':e['name'],'kernel':remote['kernel'],'version':1,'state':'remote_completed','compute':'cpu','objective_binding':v5.binding(record,e),'notebook_sha256':e['notebook'],'outputs':str(directory),'expected_outputs':['result.json'],'observations':[obs('status',status='KernelWorkerStatus.RUNNING'),obs('status',status='KernelWorkerStatus.COMPLETE'),obs('logs'),obs('output',output_path=str(directory),files=[{'path':'result.json','size_bytes':artifact.stat().st_size,'sha256':self.r.digest(artifact)}])]}
            self.r.save(run); self.assertFalse(self.plan()['objective_complete'])
            val={'outcome':'success','logs_inspected':True,'outputs_inspected':True,'environment_verified':True,'resources_accessible':'not_applicable','unresolved_errors':[]}
            run['validation']=val
            run['objective_validation']={'science':e['science'],'validation_hash':v5.hash_json(val),'output_hash':v5.hash_json(v5.last(run,'output')),'logs_hash':v5.hash_json(v5.last(run,'logs')),'criteria':{'inspect metric':'checked actual metric'}}
            self.r.save(run)
        self.assertTrue(self.plan()['objective_complete'])
        artifact.write_text('changed')
        self.assertFalse(self.plan()['objective_complete'])
    def test_legacy_guard(self):
        record=self.register(); r=self.run_record(record,'prepared')
        with self.assertRaisesRegex(ValueError,'Managed attempt'): v5.guard_legacy(self.r,argparse.Namespace(command='submit',run_id=r['run_id']))

if __name__=='__main__': unittest.main()
