"""Fresh-process V5 lifecycle rehearsal against a stateful mocked Kaggle CLI."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kaggle_agent import objective as v5


MOCK_CLI = r'''
import json, os, re
from pathlib import Path
from kaggle_agent import cli

state_path = Path(os.environ['KAGGLE_MOCK_STATE'])
def read_state():
    return json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {'attempts': {}, 'targets': {}}
def write_state(state):
    state_path.write_text(json.dumps(state, indent=2), encoding='utf-8')
def fake_run_cli(args, timeout=90):
    args = list(args)
    if args[:2] == ['config', 'view']:
        return {'exit_code': 0, 'timed_out': False, 'stdout': '- username: tester\n- auth_method: ACCESS_TOKEN\n', 'stderr': ''}
    if args[:2] == ['datasets', 'files']:
        return {'exit_code': 0, 'timed_out': False, 'stdout': '{"files":[]}', 'stderr': ''}
    state = read_state()
    if len(args) >= 2 and args[:2] == ['kernels', 'push']:
        work = Path(args[args.index('--path') + 1])
        kernel = json.loads((work / 'kernel-metadata.json').read_text(encoding='utf-8'))['id']
        n = state['attempts'].get(kernel, 0) + 1
        state['attempts'][kernel] = n
        dataset = 'CUHK-PEDES' if 'cuhk' in kernel else 'ICFG-PEDES'
        statuses = ['QUEUED', 'RUNNING', 'ERROR'] if 'cuhk' in kernel and n == 1 else ['QUEUED', 'RUNNING', 'COMPLETE']
        state['targets'][kernel] = {'version': n, 'statuses': statuses, 'index': 0, 'dataset': dataset}
        write_state(state)
        if 'icfg' in kernel and n == 1:
            return {'exit_code': 1, 'timed_out': True, 'stdout': '', 'stderr': 'simulated interrupted push', 'elapsed_seconds': .1}
        return {'exit_code': 0, 'timed_out': False, 'stdout': f'Kernel version {n} successfully pushed', 'stderr': '', 'elapsed_seconds': .1}
    if len(args) >= 3 and args[:2] == ['kernels', 'status']:
        target = args[2].rsplit('/', 1)
        kernel = target[0]
        item = state['targets'][kernel]
        index = min(item['index'], len(item['statuses']) - 1)
        status = item['statuses'][index]
        item['index'] += 1
        write_state(state)
        return {'exit_code': 0, 'timed_out': False, 'stdout': f'Kernel has status "KernelWorkerStatus.{status}"', 'stderr': ''}
    if len(args) >= 3 and args[:2] == ['kernels', 'logs']:
        return {'exit_code': 0, 'timed_out': False, 'stdout': 'mocked training log: epoch=1 metric=0.5', 'stderr': ''}
    if len(args) >= 3 and args[:2] == ['kernels', 'output']:
        kernel = args[2].rsplit('/', 1)[0]
        output = Path(args[args.index('--path') + 1])
        output.mkdir(parents=True, exist_ok=True)
        output.joinpath('result.json').write_text(json.dumps({'dataset': state['targets'][kernel]['dataset'], 'metric': 0.5}), encoding='utf-8')
        return {'exit_code': 0, 'timed_out': False, 'stdout': 'output retrieved', 'stderr': ''}
    return {'exit_code': 0, 'timed_out': False, 'stdout': '{}', 'stderr': ''}

cli.run_cli = fake_run_cli
cli.dotenv_auth = lambda: ('offline-test-token', 'tester')
'''


@unittest.skipUnless(os.name == 'nt', 'Windows fresh-process rehearsal')
class ObjectiveProcessLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='kaggle-v5-lifecycle-')
        self.root = Path(self.temp.name)
        self.objective_id = 'offline-irra-two-dataset'
        self.objdir = self.root / '.kaggle-agent' / 'objectives' / self.objective_id
        (self.objdir / 'experiments').mkdir(parents=True)
        (self.objdir / 'source').mkdir()
        self.mock_dir = self.root / 'mock'
        self.mock_dir.mkdir()
        (self.mock_dir / 'sitecustomize.py').write_text(MOCK_CLI, encoding='utf-8')
        self.remote_state = self.root / 'mock-remote.json'
        self.env = os.environ.copy()
        source = str(Path(__file__).resolve().parents[1] / 'src')
        self.env['PYTHONPATH'] = source + os.pathsep + str(self.mock_dir)
        self.env['KAGGLE_MOCK_STATE'] = str(self.remote_state)
        self.manifest = self.objdir / 'objective.toml'
        self.configs = {}
        self.notebooks = {}
        self.criteria = 'The final artifact records the requested dataset and metric.'
        (self.objdir / 'source' / 'original.ipynb').write_text('{"cells":[],"nbformat":4,"nbformat_minor":5}', encoding='utf-8')
        for key in ('cuhk', 'icfg'):
            name = f'irra-{key}-pedes'
            notebook = self.objdir / f'{key}.ipynb'
            notebook.write_text(json.dumps({'cells': [], 'nbformat': 4, 'nbformat_minor': 5, 'metadata': {'variant': key}}), encoding='utf-8')
            self.notebooks[key] = notebook
            config = self.objdir / 'experiments' / f'{key}.toml'
            config.write_text(
                f'[experiment]\nname="{name}"\nnotebook="../{key}.ipynb"\ncompute="cpu"\n'
                'runtime_limit_seconds=900\nqueue_timeout_seconds=900\nqueue_retry_limit=1\n'
                'visibility="private"\ninternet=false\nexpected_outputs=["result.json"]\n'
                '\n[[datasets]]\nurl="https://www.kaggle.com/datasets/hoanggv/tbps-benchmark"\n', encoding='utf-8')
            self.configs[key] = config
        self.write_manifest(1)

    def tearDown(self):
        self.temp.cleanup()

    def write_manifest(self, revision, repair=None):
        source = self.objdir / 'source' / 'original.ipynb'
        snapshot_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        body = f'''[objective]
schema_version=5
id="{self.objective_id}"
revision={revision}
request="Run the IRRA baseline for CUHK-PEDES and ICFG-PEDES"
description="Offline orchestration rehearsal"
created_at="2026-11-29T00:00:00Z"
[source]
origin="offline pinned fixture"
revision="fixture-revision"
snapshot="source/original.ipynb"
sha256="{snapshot_hash}"
[protocol]
invariants=["Keep the same training protocol"]
allowed_technical_changes=["Repair only a documented technical failure"]
[validation]
criteria=["{self.criteria}"]
[authorization]
status="approved"
revision=1
approval_reference="offline test fixture"
approved_at="2026-11-29T00:00:00Z"
scientific_changes=false
'''
        for key in ('cuhk', 'icfg'):
            body += f'''
[[experiments]]
condition="{key.upper()}-PEDES"
config="experiments/{key}.toml"
max_attempts=2
observation_retry_limit=2
requested={{compute="cpu"}}
estimated={{runtime_seconds=600}}
authorized={{compute="cpu",internet=false,visibility="private",runtime_limit_seconds=900,queue_timeout_seconds=900,queue_retry_limit=1,datasets=["https://www.kaggle.com/datasets/hoanggv/tbps-benchmark"],models=[]}}
'''
            if key == 'cuhk' and repair:
                body += f'''repair={{previous_run_id="{repair['run_id']}",old_sha256="{repair['old_sha256']}",new_sha256="{repair['new_sha256']}",root_cause="Mocked shape compatibility failure",description="Apply a same-science technical repair",modified_files=["cuhk.ipynb"],invariants_affected="No scientific invariant changed",verification="Offline unit fixture verifies the corrected invocation",uncertainty="Remote dependency behavior remains unverified"}}
'''
        self.manifest.write_text(body, encoding='utf-8')

    def invoke(self, *args, allowed=(0, 2)):
        result = subprocess.run([sys.executable, '-c', 'from kaggle_agent.cli import main; main()', *map(str, args)],
                                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn(result.returncode, allowed, f'command failed: {args}\n{result.stdout}\n{result.stderr}')
        return result

    def json_result(self, *args, allowed=(0, 2)):
        result = self.invoke(*args, allowed=allowed)
        self.assertTrue(result.stdout.strip(), f'empty JSON result for {args}: {result.stderr}')
        return json.loads(result.stdout)

    def objective(self, *args, allowed=(0, 2)):
        return self.json_result('objective', *args, allowed=allowed)

    def drain_automatic_actions(self):
        return self.invoke('objective', 'run', self.objective_id, '--execute', '--max-steps', '80', '--poll-seconds', '1', '--timeout', '1')

    def find_attempts(self):
        rows = []
        for path in (self.root / '.kaggle-agent' / 'runs').glob('*.json'):
            run = json.loads(path.read_text(encoding='utf-8'))
            if (run.get('objective_binding') or {}).get('objective_id') == self.objective_id:
                rows.append(run)
        return rows

    def attest_successes(self):
        while True:
            report = self.objective('next', self.objective_id)
            actions = [a for a in report['actions'] if a['kind'] == 'INSPECT_AND_VALIDATE']
            if not actions:
                return report
            action = actions[0]
            run = json.loads(Path(action['evidence']).read_text(encoding='utf-8'))
            evidence = {
                'action_id': action['action_id'], 'run_id': run['run_id'],
                'objective_revision': report['revision'], 'output_hash': action['output_hash'],
                'outcome': 'success', 'notes': 'Mocked logs, environment, attachment and actual result.json inspected.',
                'logs_inspected': True, 'outputs_inspected': True, 'environment_verified': True,
                'resources_accessible': True, 'criteria': {self.criteria: 'result.json contains the requested dataset and metric.'},
            }
            proof = self.root / f'attest-{run["run_id"]}.json'
            proof.write_text(json.dumps(evidence), encoding='utf-8')
            self.invoke('objective', 'attest', self.objective_id, run['run_id'], '--evidence', proof)

    def test_two_condition_objective_resumes_across_processes_and_reaches_both_dods(self):
        registered = self.objective('register', self.manifest, allowed=(0,))
        self.assertEqual(registered['revision'], 1)
        planned = self.objective('next', self.objective_id)
        self.assertEqual(len(planned['experiments']), 2)
        self.assertEqual({a['kind'] for a in planned['actions']}, {'PREPARE_EXPERIMENT'})
        self.assertEqual({x['name'] for x in planned['experiments']}, {'irra-cuhk-pedes', 'irra-icfg-pedes'})

        drained = self.drain_automatic_actions()
        attempts = self.find_attempts()
        self.assertEqual(len(attempts), 2, f'{drained.stdout}\n{drained.stderr}')
        uncertain = next(run for run in attempts if run['state'] == 'uncertain')
        self.assertIsNone(uncertain['version'])
        self.assertEqual(uncertain['submission']['outcome'], 'unknown')
        # Operator supplied the version after inspecting the mocked remote
        # state; V5 itself did not repeat the ambiguous push.
        self.invoke('reconcile', uncertain['run_id'], '--version', '1')
        self.drain_automatic_actions()
        attempts = self.find_attempts()
        cuhk_failure = next(run for run in attempts if run['experiment_name'] == 'irra-cuhk-pedes')
        self.assertEqual(cuhk_failure['state'], 'remote_failed')
        self.assertTrue(any(o.get('status') == 'KernelWorkerStatus.RUNNING' for o in cuhk_failure['observations']))
        self.assertTrue(any(o.get('operation') == 'logs' for o in cuhk_failure['observations']))
        report = self.objective('next', self.objective_id)
        self.assertIn('DIAGNOSE_AND_REPAIR', {a['kind'] for a in report['actions']})

        old_hash = cuhk_failure['notebook_sha256']
        (self.objdir / 'cuhk-repaired.ipynb').write_text(
            json.dumps({'cells': [], 'nbformat': 4, 'nbformat_minor': 5, 'metadata': {'variant': 'cuhk-technical-repair'}}), encoding='utf-8')
        self.configs['cuhk'].write_text(self.configs['cuhk'].read_text(encoding='utf-8').replace('../cuhk.ipynb', '../cuhk-repaired.ipynb'), encoding='utf-8')
        repair = {'run_id': cuhk_failure['run_id'], 'old_sha256': old_hash,
                  'new_sha256': hashlib.sha256((self.objdir / 'cuhk-repaired.ipynb').read_bytes()).hexdigest()}
        self.write_manifest(2, repair)
        revision = self.objective('register', self.manifest, allowed=(0,))
        self.assertEqual(revision['revision'], 2)
        self.drain_automatic_actions()
        final = self.attest_successes()
        self.assertTrue(final['phase1_complete'], final)
        self.assertTrue(final['phase2_complete'], final)
        self.assertTrue(final['objective_complete'], final)
        by_name = {item['name']: item for item in final['experiments']}
        self.assertEqual(set(by_name), {'irra-cuhk-pedes', 'irra-icfg-pedes'})
        self.assertTrue(all(item['phase1'] and item['phase2'] for item in by_name.values()))
        attempts = self.find_attempts()
        self.assertEqual(len(attempts), 3)
        self.assertLessEqual(sum(run['experiment_name'] == 'irra-cuhk-pedes' for run in attempts), 2)
        mock_state = json.loads(self.remote_state.read_text(encoding='utf-8'))
        self.assertEqual(mock_state['attempts']['tester/irra-icfg-pedes'], 1)
        self.assertEqual(mock_state['attempts']['tester/irra-cuhk-pedes'], 2)


if __name__ == '__main__':
    unittest.main()
