"""Real independent-process contention checks for Windows Runner locks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from kaggle_agent import account_state, cli


WORKER = r'''
import argparse, json, os, sys, time
from pathlib import Path
from kaggle_agent import account_state, cli

mode, root_text = sys.argv[1:3]
root = Path(root_text)
data = root / '.kaggle-agent'
cli.ROOT, cli.DATA = root, data
cli.RUNS, cli.WORK = data / 'runs', data / 'work'
cli.ENV_FILE = root / '.env'
cli.RUNS.mkdir(parents=True, exist_ok=True)
cli.WORK.mkdir(parents=True, exist_ok=True)

def signal(name):
    (root / name).write_text('ready', encoding='utf-8')

def wait_for(name, timeout=30):
    deadline = time.monotonic() + timeout
    while not (root / name).exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(name)
        time.sleep(.02)

if mode in {'hold', 'wait'}:
    lock_name, ready, go, acquired = sys.argv[3:7]
    if mode == 'hold':
        with cli.kernel_lock(lock_name):
            signal(ready)
            wait_for(go, float(sys.argv[7]) if len(sys.argv) > 7 else 30)
    else:
        signal(ready)
        wait_for(go)
        with cli.kernel_lock(lock_name):
            signal(acquired)
elif mode == 'prepare':
    config, ready, go, result = sys.argv[3:7]
    signal(ready); wait_for(go)
    cli.authenticated_owner = lambda: 'tester'
    try:
        run = cli.prepare_experiment(argparse.Namespace(config=config))
        payload = {'result': 'prepared', 'run_id': run['run_id']}
    except Exception as exc:
        payload = {'result': 'rejected', 'error': str(exc)}
    Path(result).write_text(json.dumps(payload), encoding='utf-8')
elif mode == 'submit':
    run_id, ready, go, release, marker = sys.argv[3:8]
    signal(ready); wait_for(go)
    def fake_run_cli(args, timeout):
        Path(marker).write_text('pushing', encoding='utf-8')
        wait_for(release)
        return {'exit_code': 0, 'timed_out': False,
                'stdout': 'Kernel version 1 successfully pushed', 'stderr': '',
                'elapsed_seconds': .01}
    cli.run_cli = fake_run_cli
    try:
        run = cli.submit(argparse.Namespace(run_id=run_id, local_timeout=30))
        payload = {'result': run['state'], 'run_id': run_id}
    except Exception as exc:
        payload = {'result': 'rejected', 'run_id': run_id, 'error': str(exc)}
    signal('result-' + run_id + '.json')
    (root / ('result-' + run_id + '.json')).write_text(json.dumps(payload), encoding='utf-8')
else:
    raise SystemExit('unknown worker mode')
'''


@unittest.skipUnless(os.name == 'nt', 'Windows msvcrt process-lock verification')
class WindowsProcessGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='kaggle-v5-process-')
        self.root = Path(self.temp.name)
        self.worker = self.root / 'worker.py'
        self.worker.write_text(WORKER, encoding='utf-8')
        self.env = os.environ.copy()
        source = str(Path(__file__).resolve().parents[1] / 'src')
        self.env['PYTHONPATH'] = source + os.pathsep + self.env.get('PYTHONPATH', '')
        self.cwd = Path(__file__).resolve().parents[1]

    def tearDown(self):
        self.temp.cleanup()

    def start(self, *args):
        return subprocess.Popen([sys.executable, str(self.worker), *map(str, args)],
                                cwd=self.cwd, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def wait_marker(self, name, process=None, timeout=15):
        deadline = time.monotonic() + timeout
        marker = self.root / name
        while time.monotonic() < deadline:
            if marker.exists():
                return
            if process is not None and process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(f'worker exited before {name}: {stdout}\n{stderr}')
            time.sleep(.02)
        self.fail(f'timed out waiting for {name}')

    def finish(self, process, timeout=15):
        stdout, stderr = process.communicate(timeout=timeout)
        self.assertEqual(process.returncode, 0, f'worker failed: {stdout}\n{stderr}')

    def test_objective_lock_waits_beyond_ten_seconds_without_deadlock(self):
        lock = 'local-objective-registry-v5'
        holder = self.start('hold', self.root, lock, 'holder-ready', 'release-holder', 'unused', 20)
        self.wait_marker('holder-ready', holder)
        waiter = self.start('wait', self.root, lock, 'waiter-ready', 'go-waiter', 'waiter-acquired')
        self.wait_marker('waiter-ready', waiter)
        (self.root / 'go-waiter').write_text('go')
        started = time.monotonic()
        time.sleep(10.5)
        self.assertIsNone(waiter.poll(), 'contending process should still be waiting')
        self.assertFalse((self.root / 'waiter-acquired').exists())
        (self.root / 'release-holder').write_text('release')
        self.finish(holder)
        self.wait_marker('waiter-acquired', waiter)
        self.finish(waiter)
        self.assertGreaterEqual(time.monotonic() - started, 10.5)

    def test_terminated_owner_releases_lock_and_waiter_resumes(self):
        lock = 'local-objective-registry-v5'
        holder = self.start('hold', self.root, lock, 'holder-ready', 'never-release', 'unused', 40)
        self.wait_marker('holder-ready', holder)
        waiter = self.start('wait', self.root, lock, 'waiter-ready', 'go-waiter', 'waiter-acquired')
        self.wait_marker('waiter-ready', waiter)
        (self.root / 'go-waiter').write_text('go')
        time.sleep(.2)
        holder.terminate()
        holder.communicate(timeout=5)
        self.wait_marker('waiter-acquired', waiter)
        self.finish(waiter)

    def test_interrupted_waiter_does_not_poison_lock_and_fresh_waiter_resumes(self):
        lock = 'local-objective-registry-v5'
        holder = self.start('hold', self.root, lock, 'holder-ready', 'release-holder', 'unused', 40)
        self.wait_marker('holder-ready', holder)
        interrupted = self.start('wait', self.root, lock, 'interrupted-ready', 'go-interrupted', 'never-acquired')
        self.wait_marker('interrupted-ready', interrupted)
        (self.root / 'go-interrupted').write_text('go')
        time.sleep(.2)
        interrupted.terminate()
        interrupted.communicate(timeout=5)
        self.assertFalse((self.root / 'never-acquired').exists())
        resumed = self.start('wait', self.root, lock, 'resumed-ready', 'go-resumed', 'resumed-acquired')
        self.wait_marker('resumed-ready', resumed)
        (self.root / 'go-resumed').write_text('go')
        time.sleep(.2)
        (self.root / 'release-holder').write_text('release')
        self.finish(holder)
        self.wait_marker('resumed-acquired', resumed)
        self.finish(resumed)

    def test_two_processes_cannot_prepare_the_same_kernel(self):
        data = self.root / '.kaggle-agent'
        (self.root / 'input.ipynb').write_text('{"cells":[],"nbformat":4,"nbformat_minor":5}', encoding='utf-8')
        config = self.root / 'experiment.toml'
        config.write_text('[experiment]\nname="duplicate-kernel-test"\nnotebook="input.ipynb"\ncompute="cpu"\nruntime_limit_seconds=600\nexpected_outputs=["result.json"]\n', encoding='utf-8')
        workers = [self.start('prepare', self.root, config, f'ready-{i}', 'go', self.root / f'out-{i}.json') for i in range(2)]
        for i, worker in enumerate(workers):
            self.wait_marker(f'ready-{i}', worker)
        (self.root / 'go').write_text('go')
        for worker in workers:
            self.finish(worker)
        results = [json.loads((self.root / f'out-{i}.json').read_text()) for i in range(2)]
        self.assertEqual([x['result'] for x in results].count('prepared'), 1)
        self.assertEqual([x['result'] for x in results].count('rejected'), 1)
        runs = list((data / 'runs').glob('*.json'))
        self.assertEqual(len(runs), 1)

    def test_concurrent_gpu_submissions_reserve_atomically_without_overspend(self):
        data = self.root / '.kaggle-agent'
        now = datetime.now(timezone.utc).isoformat()
        cli_old = cli.ROOT, cli.DATA, cli.RUNS, cli.WORK, cli.ENV_FILE
        cli.ROOT, cli.DATA = self.root, data
        cli.RUNS, cli.WORK, cli.ENV_FILE = data / 'runs', data / 'work', self.root / '.env'
        cli.RUNS.mkdir(parents=True); cli.WORK.mkdir(parents=True)
        try:
            account_state.write_state({
                'schema_version': 1, 'overall_status': 'verified', 'account': {}, 'sessions': {},
                'quota': {'gpu': {'status': 'verified', 'remaining_hours': 10.0,
                                  'remaining_after_reserved_hours': 10.0, 'observed_at': now}},
                'gpu_task_budgets': {'process-budget': {'authorized_device_hours': .75,
                                                       'authorization_revision': 1}},
            }, data / 'account-state.json')
            notebooks, configs = [], []
            for suffix in ('one', 'two'):
                notebook = self.root / f'{suffix}.ipynb'
                notebook.write_text('{"cells":[],"nbformat":4,"nbformat_minor":5}', encoding='utf-8')
                config = self.root / f'{suffix}.toml'
                config.write_text(
                    f'[experiment]\nname="gpu-process-{suffix}"\nnotebook="{suffix}.ipynb"\n'
                    'compute="gpu"\ngpu_type="NvidiaTeslaT4"\ngpu_device_count=2\n'
                    'runtime_limit_seconds=900\ngpu_budget_device_hours=0.75\n'
                    'gpu_budget_task_id="process-budget"\nexpected_outputs=["result.json"]\n', encoding='utf-8')
                notebooks.append(notebook); configs.append(config)
            with patch.object(cli, 'authenticated_owner', return_value='tester'):
                prepared = [cli.prepare_experiment(__import__('argparse').Namespace(config=str(p))) for p in configs]
        finally:
            cli.ROOT, cli.DATA, cli.RUNS, cli.WORK, cli.ENV_FILE = cli_old

        ids = [run['run_id'] for run in prepared]
        workers = [self.start('submit', self.root, run_id, f'submit-ready-{i}', 'go-submits',
                              'release-push', self.root / f'pushing-{run_id}') for i, run_id in enumerate(ids)]
        for i, worker in enumerate(workers):
            self.wait_marker(f'submit-ready-{i}', worker)
        (self.root / 'go-submits').write_text('go')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any((self.root / f'pushing-{run_id}').exists() for run_id in ids):
            if all(worker.poll() is not None for worker in workers):
                break
            time.sleep(.02)
        self.assertTrue(any((self.root / f'pushing-{run_id}').exists() for run_id in ids), 'no submission reserved')
        # The first process has persisted its 0.5 device-hour reservation and
        # is paused before the mocked remote response; the other must see it.
        for worker in workers:
            if worker.poll() is None:
                try:
                    worker.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        # Release whichever mocked push reached Runner; a denied submit never
        # waits on this marker.
        (self.root / 'release-push').write_text('release')
        for worker in workers:
            self.finish(worker)
        results = [json.loads((self.root / f'result-{run_id}.json').read_text()) for run_id in ids]
        self.assertEqual([x['result'] for x in results].count('submitted'), 1, results)
        self.assertEqual([x['result'] for x in results].count('rejected'), 1, results)
        saved = [json.loads((data / 'runs' / f'{run_id}.json').read_text()) for run_id in ids]
        reserved = sum((x.get('gpu_budget') or {}).get('reservation_device_hours', 0) for x in saved)
        self.assertEqual(reserved, .5)
        state = json.loads((data / 'account-state.json').read_text())
        accounting = state['gpu_budget_accounting']['task_budgets']['process-budget']
        self.assertEqual(accounting['reserved_device_hours'], .5)
        self.assertLessEqual(accounting['committed_device_hours'], .75)


if __name__ == '__main__':
    unittest.main()
