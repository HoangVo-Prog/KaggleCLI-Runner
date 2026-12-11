"""Offline acceptance at the production generated SaveKernel HTTP boundary."""
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from uuid import UUID


DRIVER = Path(__file__).with_name('runner_cli_http.py').resolve()


class TransportConcurrency(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.control = self.root / 'http'
        self.control.mkdir()
        self.children = []
        self.addCleanup(self.stop)
        self.env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        self.env.update(HOME=temp.name, USERPROFILE=temp.name, LOCALAPPDATA=temp.name, APPDATA=temp.name,
                        XDG_DATA_HOME=temp.name, TMP=temp.name, TEMP=temp.name, PYTHONNOUSERSITE='1',
                        PYTHONIOENCODING='utf-8', PYTHONPATH=str(DRIVER.parents[1] / 'src'),
                        KAGGLE_API_TOKEN='synthetic-transport', KAGGLE_USERNAME='wrong-ambient-principal')
        self.result(self.start('configure', '--owner', 'example'))

    def stop(self):
        (self.control / 'release').touch()
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

    def start(self, *args):
        proc = subprocess.Popen([sys.executable, str(DRIVER), str(self.control), *args, '--json'],
                                cwd=self.root, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding='utf-8')
        self.children.append(proc)
        return proc

    def result(self, proc, expected=0):
        out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, expected, (out, err))
        self.assertNotIn(self.env['KAGGLE_API_TOKEN'], out + err)
        return json.loads(out)

    def calls(self):
        return [json.loads(p.read_text(encoding='utf-8')) for p in self.control.glob('*.call')]

    def submit(self, i, pool):
        path = self.root / f'job-{i}.py'
        path.write_bytes(f'intent = {i}\n'.encode())
        return self.start('submit', str(path), '--compute', pool, '--dataset', 'owner/sample',
                          '--model', 'owner/model/pytorch/base/1', '--timeout-seconds', '300')

    def check_views(self, cpu, gpu, reserved):
        for cmd in ('slots', 'report'):
            view = self.result(self.start(cmd, '--cached'))
            for pool, held, limit in [('cpu', cpu, 5), ('gpu', gpu, 2), ('total', cpu + gpu, 7)]:
                self.assertEqual(tuple(view[pool][k] for k in ('limit','reserved','occupied','local_free')),
                                 (limit, held if reserved else 0, 0 if reserved else held, limit-held))
        return view

    def test_seven_generated_http_saves_overlap_without_ledger_lock(self):
        pools = ['cpu'] * 5 + ['gpu'] * 2
        jobs = [self.submit(i, pool) for i, pool in enumerate(pools)]
        until = time.monotonic() + 45
        while len(list(self.control.glob('SaveKernel-*.call'))) < 7:
            for job in jobs:
                if job.poll() is not None:
                    self.fail(f'Sender exited before HTTP barrier: {job.communicate()}')
            if time.monotonic() >= until:
                self.fail(f'HTTP barrier timeout: {Counter(c["rpc"] for c in self.calls())}')
            time.sleep(.025)
        pending = self.check_views(5, 2, True)
        # An EXCLUSIVE transaction would fail with *either* a reader or writer
        # left open across the simulated network call (default rollback journal).
        ledger_dir = 'KaggleCLI-Runner' if os.name == 'nt' else 'kaggle-cli-runner'
        with closing(sqlite3.connect(self.root / ledger_dir / 'ledger.sqlite3', timeout=1)) as db:
            db.execute('BEGIN EXCLUSIVE')
            db.rollback()
        overflow = [self.submit(i, pool) for i, pool in [(7, 'cpu'), (8, 'gpu')]]
        for job in overflow:
            self.assertEqual(self.result(job, 4)['reason_code'], 'LOCAL_CAPACITY')
        calls = self.calls()
        self.assertEqual(Counter(c['rpc'] for c in calls), {'IntrospectToken':9, 'SaveKernel':7})
        self.assertEqual({c['pid'] for c in calls if c['rpc']=='IntrospectToken'}, {j.pid for j in jobs+overflow})
        # Seven distinct OS processes each made exactly one SaveKernel; overflow made none.
        self.assertEqual(sorted(c['pid'] for c in calls if c['rpc']=='SaveKernel'), sorted(j.pid for j in jobs))
        refs = {}
        for i, job in enumerate(jobs):
            batch = sorted((c for c in calls if c['pid']==job.pid), key=lambda c:c['serial'])
            self.assertEqual([c['rpc'] for c in batch], ['IntrospectToken','SaveKernel'])
            save = batch[1]
            self.assertEqual(save['url'], 'https://api.kaggle.com/v1/kernels.KernelsApiService/SaveKernel')
            b = save['body']; gpu = pools[i]=='gpu'
            self.assertEqual((b['text'], b['kernelType'], b['language']), (f'intent = {i}\n','script','python'))
            self.assertEqual((b['enableGpu'],b['enableTpu'],b['enableInternet'],b['isPrivate'],b.get('machineShape')),
                             (gpu,False,True,False,'NvidiaTeslaT4' if gpu else None))
            self.assertEqual((b['sessionTimeoutSeconds'], b['datasetDataSources'], b['modelDataSources']),
                             (300,['owner/sample'],['owner/model/pytorch/base/1']))
            slug = b['newTitle']; self.assertRegex(slug, r'^run-[a-f0-9]{32}$')
            self.assertEqual(b['slug'], 'example/'+slug)
            refs[str(UUID(hex=slug[4:]))] = b['slug']
        self.assertTrue(all((c['authorized'], c['method'], c['retries'], c['proxies']) == (True,'POST',0,False) for c in calls))
        self.assertEqual(len(refs), 7)
        self.assertEqual({(r['run_id'],r['phase']) for r in pending['runs']}, {(k,'DISPATCHING') for k in refs})
        self.assertTrue(all(job.poll() is None for job in jobs))
        (self.control/'release').touch()
        self.assertEqual({self.result(job)['run_id'] for job in jobs}, set(refs))
        settled = self.check_views(5, 2, False)
        self.assertEqual({(r['run_id'],r['ref'],r['version'],r['phase']) for r in settled['runs']},
                         {(k,v,3,'TRACKED') for k,v in refs.items()})
        self.assertEqual(len(self.calls()),len(calls))

    def test_both_saturation_orders_and_once_only_replacement(self):
        (self.control/'release').touch()
        i = 0
        def admit(pool):
            nonlocal i
            i += 1
            return self.result(self.submit(i, pool))['run_id']
        ids = {pool:[] for pool in ('cpu','gpu')}
        def fill(pool, n):
            ids[pool].extend(admit(pool) for _ in range(n))
        def finish(rid):
            (self.control/('run-'+rid.replace('-',''))).touch()
            for _ in range(2):
                self.result(self.start('refresh',rid))
        def denied(pool):
            n = sum(c['rpc']=='SaveKernel' for c in self.calls())
            self.assertEqual(self.result(self.submit(100+i,pool),4)['reason_code'],'LOCAL_CAPACITY')
            self.assertEqual(sum(c['rpc']=='SaveKernel' for c in self.calls()),n)
        fill('gpu',2); self.check_views(0,2,False); denied('gpu')
        fill('cpu',5); self.check_views(5,2,False)
        for rid in ids['gpu']:
            finish(rid)
        self.check_views(5,0,False); denied('cpu'); fill('gpu',2)
        for pool,counts in [('cpu',(4,2)),('gpu',(5,1))]:
            finish(ids[pool][-1]); self.check_views(*counts,False)
            admit(pool); denied(pool); self.check_views(5,2,False)
