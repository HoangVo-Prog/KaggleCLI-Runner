"""Independent offline transfer gates. No agent, real auth, or network."""
from contextlib import closing
import sqlite3
from uuid import uuid4
from kaggle_runner.kaggle import _classify
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store


class Provider:
    def __init__(self):
        self.sends = []
        self.state = 'QUEUED'

    def verify(self):
        pass

    def push(self, run, stage):
        self.sends.append(run['run_id'])
        return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': 7}

    def status(self, run):
        assert run['version'] == 7
        return self.state

    def reconcile(self, run, stage):
        return None


def worker(root, window):
    def no_network(event, args):
        if event.startswith('socket.'):
            raise AssertionError(event)
    sys.addaudithook(no_network)
    store = Store(root / 'db')
    provider = Provider()
    engine = Engine(store, lambda _: provider)

    def stop(rid):
        path = root / 'ready'
        path.with_suffix('.tmp').write_text(rid)
        path.with_suffix('.tmp').replace(path)
        time.sleep(60)  # killed by parent, never released in-band
        raise RuntimeError('parent failed to terminate child')

    if window == 'contender':
        rid = (root / 'ready').read_text()
        try:
            with store.sender_lock(store.account()['account_id'], rid):
                raise AssertionError('live sender lock was acquired')
        except RunnerError as exc:
            assert exc.code == 'BUSY'
        (root / 'contended').touch()
        time.sleep(60)
        return
    original = getattr(store, window, None)
    if window in ('reserve', 'claim', 'settle'):
        def checkpoint(*args, **kwargs):
            row = original(*args, **kwargs)
            stop(row['run_id'])
        setattr(store, window, checkpoint)
    original_push = provider.push
    def sent(run, stage):
        receipt = original_push(run, stage)
        (root / 'sent').write_text(run['run_id'])
        if window == 'push':
            stop(run['run_id'])
        return receipt
    provider.push = sent
    engine.submit(store.account(), prepare(root / 'job.py', 'cpu', [], []), key='original')


class TransferTests(unittest.TestCase):
    def setup_ledger(self, root):
        self.store = Store(root / 'db')
        self.account = self.store.configure('fixture')
        self.aid = self.account['account_id']
        self.source = root / 'job.py'
        self.source.write_text('pass\n')
        self.provider = Provider()
        self.engine = Engine(self.store, lambda _: self.provider)

    def submit(self, compute, key=None):
        return self.engine.submit(self.account, prepare(self.source, compute, [], []), key)

    def test_historical_fixture_measures_six_not_seven_running(self):
        import json
        from datetime import datetime
        fixtures = Path(__file__).parent / 'fixtures'
        data = json.loads((fixtures/'mixed_capacity_test_a_partial.json').read_bytes())
        runs = data['concurrent_execution_intervals']
        start = max(datetime.fromisoformat(r['start_at']) for r in runs)
        end = min(datetime.fromisoformat(r['end_at']) for r in runs)
        self.assertLess(start, end)
        self.assertEqual((start.isoformat(), end.isoformat()), (data['actual_overlap']['start_at'], data['actual_overlap']['end_at']))
        self.assertCountEqual([r['compute'] for r in runs], ['cpu'] * 5 + ['gpu'])
        queued, = data['queued_attempts_excluded_from_execution_count']
        self.assertIsNone(queued['execution_interval'])
        self.assertNotIn(queued['run_id'], [r['run_id'] for r in runs])
        for c in ['cpu', 'gpu']:
            msg = (fixtures/f'kaggle_{c}_commit_limit_stdout.txt').read_text().strip().removeprefix('Kernel push error: ')
            row = _classify({'error': msg}, 'fixture/job', c)
            self.assertEqual((row['phase'], row['code']), ('REJECTED', 'CAPACITY_' + c.upper()))

    def test_admission_matrix_overflow_and_exact_terminal_reuse(self):
        for cpu, gpu in [(0, 0), (3, 1), (5, 0), (0, 2), (4, 1), (5, 2)]:
            with self.subTest(cpu=cpu, gpu=gpu), tempfile.TemporaryDirectory() as temp:
                self.setup_ledger(Path(temp))
                runs = {c: [self.submit(c) for _ in range(n)] for c, n in [('cpu', cpu), ('gpu', gpu)]}
                slots = self.store.slots(self.aid)
                self.assertEqual((slots['cpu']['local_free'], slots['gpu']['local_free']), (5-cpu, 2-gpu))
                for c, free in [('gpu', 2-gpu), ('cpu', 5-cpu)]:
                    runs[c].extend(self.submit(c) for _ in range(free))
                    with self.assertRaises(RunnerError) as denied:
                        self.submit(c)
                    self.assertEqual(denied.exception.code, 'LOCAL_CAPACITY')
                self.assertEqual(len(self.provider.sends), 7)
                for c, other, terminal in [('cpu', 'gpu', 'COMPLETE'), ('gpu', 'cpu', 'ERROR')]:
                    self.provider.state = terminal
                    rid = runs[c][0]['run_id']
                    for _ in range(2):
                        self.engine.refresh(self.account, run_id=rid)
                    slots = self.store.slots(self.aid)
                    self.assertEqual((slots[c]['local_free'], slots[other]['local_free']), (1, 0))
                    self.provider.state = 'QUEUED'
                    self.assertNotEqual(self.submit(c)['run_id'], rid)
                self.assertEqual(self.store.slots(self.aid)['total']['held'], 7)

    def test_capacity_feedback_isolation_and_quota_not_slots(self):
        for compute, other in [('cpu', 'gpu'), ('gpu', 'cpu')]:
            with self.subTest(compute=compute), tempfile.TemporaryDirectory() as temp:
                self.setup_ledger(Path(temp))
                b = str(uuid4())
                with closing(sqlite3.connect(self.store.db_path)) as db, db:
                    db.execute('PRAGMA foreign_keys=ON')
                    db.execute('INSERT INTO accounts(account_id,username,canonical) VALUES(?,?,?)', (b, 'other', 'other'))
                    db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)', [(b,'cpu',5),(b,'gpu',2)])
                second = {'account_id': b, 'username': 'other'}
                plan = prepare(self.source, compute, [], [])
                foreign = self.engine.submit(second, plan)
                def reject(message):
                    return lambda r, s: _classify({'error':message}, r['metadata']['id'], compute)
                for message in ['GPU quota exhausted', 'Maximum batch '+other.upper()+' session count of 9 reached.']:
                    with patch.object(self.provider, 'push', side_effect=reject(message)):
                        row = self.submit(compute)
                    self.assertEqual(row['phase'], 'REJECTED')
                    self.assertFalse(self.store.slots(self.aid)[compute]['gated'])
                    if compute == 'gpu' and 'quota' in message:
                        # Quota exhaustion gates GPU admission, not slots; only a fresh
                        # provider observation of availability reopens it.
                        with self.assertRaises(RunnerError) as gated:
                            self.submit(compute)
                        self.assertEqual(gated.exception.code, 'GPU_QUOTA_EXHAUSTED')
                        self.store.record_quota(self.aid, dict(total_seconds=10.0, used_seconds=1.0, reserved_seconds=0.0,
                                                               minimum_seconds=10.0, refresh_at=None))
                with patch.object(self.provider, 'push', side_effect=reject('Maximum batch '+compute.upper()+' session count of 9 reached.')):
                    row = self.submit(compute)
                pool = self.store.slots(self.aid)[compute]
                self.assertEqual((pool['held'], pool['limit'], pool['rejected_run']), (0, 5 if compute=='cpu' else 2, row['run_id']))
                self.assertTrue(pool['gated'])
                self.submit(other)
                self.engine.submit(second, plan)
                self.provider.state = 'COMPLETE'
                self.engine.refresh(second, run_id=foreign['run_id'])
                with self.assertRaises(RunnerError) as denied:
                    self.submit(compute)
                self.assertEqual(denied.exception.code, 'CAPACITY_GATE')
                with self.assertRaises(RunnerError) as wrong:
                    self.engine.refresh(self.account, run_id=foreign['run_id'])
                self.assertEqual(wrong.exception.code, 'OWNER_MISMATCH')

    def test_nonterminal_observations_never_cancel_or_release(self):
        with tempfile.TemporaryDirectory() as temp:
            self.setup_ledger(Path(temp))
            run = self.submit('gpu')
            for state in ['QUEUED', 'CANCEL_REQUESTED', 'CANCEL_ACKNOWLEDGED', 'RUNNING', 'NEW_SCRIPT', 'UNKNOWN']:
                self.provider.state = state
                self.engine.refresh(self.account, run_id=run['run_id'])
                current = self.store.get(run['run_id'])
                self.assertEqual((current['phase'], current['raw_status']), ('TRACKED', state))
                self.assertEqual(self.store.slots(self.aid)['gpu']['held'], 1)
            self.assertEqual(self.provider.sends, [run['run_id']])

    def test_staged_source_and_manifest_drift_never_dispatch(self):
        for filename in ('work.py', 'kernel-metadata.json'):
            with self.subTest(filename=filename), tempfile.TemporaryDirectory() as temp:
                self.setup_ledger(Path(temp))
                reserve = self.store.reserve
                def corrupt(*args, **kwargs):
                    row = reserve(*args, **kwargs)
                    (Path(row['snapshot']).parent / filename).write_text('{}')
                    return row
                with patch.object(self.store, 'reserve', side_effect=corrupt), self.assertRaises(RunnerError):
                    self.submit('cpu', 'bad')
                self.assertEqual(self.provider.sends, [])
                self.assertEqual(self.store.by_key(self.aid, 'bad')['phase'], 'NOT_SENT')
                self.assertEqual(self.store.slots(self.aid)['cpu']['held'], 0)

    @unittest.skipUnless(os.name == 'nt', 'native Windows byte-lock acceptance')
    def test_process_death_across_dispatch_checkpoints(self):
        for window, before, after, count in [('reserve','RESERVED','NOT_SENT',0), ('claim','DISPATCHING','UNCERTAIN',0),
                                             ('push','DISPATCHING','UNCERTAIN',1), ('settle','TRACKED','TRACKED',1)]:
            with self.subTest(window=window), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                self.setup_ledger(root)
                env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'PATH') if k in os.environ}
                env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'), TEMP=temp, TMP=temp,
                           LOCALAPPDATA=temp, USERPROFILE=temp, HOME=temp, PYTHONDONTWRITEBYTECODE='1')
                def launch(mode):
                    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), temp, mode], cwd=temp, env=env)
                def wait_marker(name, child):
                    end = time.monotonic() + 15
                    while not (root/name).exists():
                        self.assertIsNone(child.poll(), 'checkpoint child exited early')
                        self.assertLess(time.monotonic(), end, 'checkpoint not reached: '+name)
                        time.sleep(.02)
                child = launch(window)
                try:
                    wait_marker('ready', child)
                    rid = (root/'ready').read_text()
                    self.assertEqual(self.store.get(rid)['phase'], before)
                    contender = launch('contender')
                    try:
                        wait_marker('contended', contender)
                    finally:
                        contender.kill(); contender.wait(5)
                    with self.assertRaises(RunnerError) as busy, self.store.sender_lock(self.aid, rid):
                        self.fail('live sender lock was acquired')
                    self.assertEqual(busy.exception.code, 'BUSY')
                    if before != 'TRACKED':
                        self.engine.refresh(self.account, run_id=rid)
                        self.assertEqual(self.store.get(rid)['phase'], before)
                finally:
                    child.kill(); child.wait(5)
                with self.store.sender_lock(self.aid, rid):
                    pass  # actual lock is available only after the owner died
                store = Store(root/'db')
                restart = Engine(store, lambda _: self.provider)
                restart.refresh(self.account, run_id=rid)
                self.assertEqual(store.get(rid)['phase'], after)
                self.assertEqual(store.slots(self.aid)['cpu']['held'], int(after != 'NOT_SENT'))
                self.assertEqual(int((root/'sent').exists()), count)
                if count:
                    self.assertEqual((root/'sent').read_text(), rid)
                self.assertEqual(self.submit('cpu', 'original')['run_id'], rid)
                if after == 'UNCERTAIN':
                    with self.assertRaises(RunnerError):
                        self.submit('cpu', 'another')
                self.assertEqual(self.provider.sends, [])


if __name__ == '__main__':
    worker(Path(sys.argv[1]), sys.argv[2])
