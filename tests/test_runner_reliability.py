"""P1-02 / P1-04 / P1-07 offline regressions: corruption, stale revisions, retrieval and deadlines."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import types
import unittest
from unittest.mock import patch

from kaggle_runner.cli import main
from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.kaggle import save_log
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store


class Remote:
    def __init__(self):
        self.saves, self.reads = [], []
        self.lost = False
        self.status_value = 'QUEUED'
        self.reconciled = None
        self.log = 'line\n'
        self.on_status = None

    def verify(self):
        return None

    def push(self, run, folder):
        self.saves.append(run['run_id'])
        if self.lost:
            raise TimeoutError()
        return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': 1}

    def status(self, run):
        self.reads.append(run['run_id'])
        if self.on_status:
            self.on_status(run)
        value = self.status_value
        if isinstance(value, Exception):
            raise value
        return value

    def reconcile(self, run, folder):
        value = self.reconciled
        if isinstance(value, Exception):
            raise value
        return value(run) if callable(value) else value

    def logs(self, run):
        if isinstance(self.log, Exception):
            raise self.log
        return self.log


class Reliability(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.store = Store(self.root)
        self.account = self.store.configure('example')
        self.aid = self.account['account_id']
        self.remote = Remote()
        self.engine = Engine(self.store, lambda _: self.remote)
        self.source = self.tmp / 'job.py'
        self.source.write_bytes(b'print(1)\r\n')

    def submit(self, compute='cpu', key=None):
        return self.engine.submit(self.account, prepare(self.source, compute, [], []), key)

    # ---- P1-02: malformed reconciliation and corrupt snapshots ----
    def test_malformed_reconciliation_is_recorded_and_hold_retained(self):
        self.remote.lost = True
        run = self.submit()
        for bad in ('not a dict', {'phase': 'TRACKED', 'ref': 'someone/else', 'version': 1},
                    {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': True},
                    TypeError('shape'), KeyError('metadata'), AttributeError('get')):
            with self.subTest(bad=repr(bad)):
                self.remote.reconciled = bad
                issues = self.engine.refresh(self.account, run_id=run['run_id'])
                self.assertEqual(issues[0]['code'], 'INVALID_REMOTE_RESPONSE')
                current = self.store.get(run['run_id'])
                self.assertEqual((current['phase'], current['read_error']), ('UNCERTAIN', 'INVALID_REMOTE_RESPONSE'))
                self.assertEqual(self.store.slots(self.aid)['cpu']['held'], 1)
        self.assertEqual(len(self.remote.saves), 1)

    def test_corrupt_ledger_payload_and_snapshot_fail_closed_with_envelope(self):
        self.remote.lost = True
        run = self.submit()
        (Path(run['snapshot'])).write_bytes(b'print(2)\r\n')  # post-send local mutation
        issues = self.engine.refresh(self.account, run_id=run['run_id'])
        self.assertEqual(issues[0]['code'], 'SNAPSHOT_CHANGED')
        self.assertEqual(self.store.slots(self.aid)['cpu']['held'], 1)
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute('UPDATE runs SET payload=? WHERE run_id=?', ('[]', run['run_id']))
        out = StringIO()
        with redirect_stdout(out):
            code = main(['status', run['run_id'], '--cached', '--json'], root=self.root,
                        adapter_factory=lambda a: self.fail('no adapter'))
        data = json.loads(out.getvalue())
        self.assertEqual((code, data['reason_code'], data['success']), (10, 'STORAGE_INTEGRITY', False))

    def test_unexpected_exception_still_emits_json_envelope(self):
        out = StringIO()
        with patch('kaggle_runner.store.Store.slots', side_effect=ZeroDivisionError('secret detail')), redirect_stdout(out):
            code = main(['slots', '--cached', '--json'], root=self.root)
        data = json.loads(out.getvalue())
        self.assertEqual((code, data['reason_code']), (1, 'INTERNAL_ERROR'))
        self.assertNotIn('secret', out.getvalue())

    # ---- P1-04: stale revision correctness ----
    def test_competing_observation_wins_over_delayed_read(self):
        run = self.submit()
        def newer(current):
            self.store.observe(self.aid, run['run_id'], current['revision'], 'RUNNING')
        self.remote.on_status = newer
        self.remote.status_value = 'QUEUED'
        self.engine.refresh(self.account, run_id=run['run_id'])
        current = self.store.get(run['run_id'])
        self.assertEqual(current['status'], 'RUNNING')  # the delayed QUEUED read was discarded
        with self.assertRaises(RunnerError) as stale:
            self.store.settle(self.aid, run['run_id'], 'TRACKED', revision=run['revision'],
                              ref=run['metadata']['id'], version=1)
        self.assertEqual(stale.exception.code, 'STALE_REVISION')

    def test_orphan_stage_before_reserve_is_discarded(self):
        with patch.object(self.store, 'reserve', side_effect=RunnerError('LOCAL_CAPACITY', 'full', 4)):
            with self.assertRaises(RunnerError):
                self.submit()
        self.assertEqual(list((self.root / 'runs' / self.aid).iterdir()), [])
        self.assertEqual(self.remote.saves, [])

    # ---- P1-07: retrieval and observation reliability ----
    def test_log_absent_empty_and_destination_policy(self):
        run = self.submit()
        self.engine.refresh(self.account, run_id=run['run_id'])
        self.remote.log = ''
        self.assertEqual(self.engine.retrieve(self.account, self.store.get(run['run_id']), 'logs'),
                         {'text': '', 'available': True, 'empty': True})
        self.remote.log = RunnerError('LOG_ABSENT', 'absent', 7)
        with self.assertRaises(RunnerError) as absent:
            self.engine.retrieve(self.account, self.store.get(run['run_id']), 'logs', self.tmp / 'l.txt')
        self.assertEqual(absent.exception.code, 'LOG_ABSENT')
        self.assertFalse((self.tmp / 'l.txt').exists())
        self.remote.log = 'hello\n'
        manifest = self.engine.retrieve(self.account, self.store.get(run['run_id']), 'logs', self.tmp / 'l.txt')
        self.assertEqual((manifest['size'], manifest['version'], manifest['ref']), (6, 1, run['metadata']['id']))
        with self.assertRaises(RunnerError) as exists:
            save_log(self.tmp / 'l.txt', 'x')
        self.assertEqual(exists.exception.code, 'FRESH_DESTINATION_REQUIRED')
        for bad in ('..\\escape.txt', 'con.txt'):
            with self.assertRaises(RunnerError):
                save_log(self.tmp / bad, 'x')
        stored = self.store.get(run['run_id'])['artifacts']['logs']
        self.assertEqual(stored['manifest']['sha256'], manifest['sha256'])
        # Concurrent refresh changed the revision: registration still succeeds idempotently.
        self.remote.status_value = 'RUNNING'
        self.engine.refresh(self.account, run_id=run['run_id'])
        again = self.store.record_artifact(self.aid, run['run_id'], 'logs', manifest['path'], dict(stored['manifest']))
        self.assertEqual(again['artifacts']['logs'], stored)

    def test_refresh_deadline_skips_rows_without_changing_holds(self):
        runs = [self.submit() for _ in range(3)]
        self.remote.reads.clear()  # submit preflight reads are not part of the measured pass
        clock = {'t': 1000.0}
        fake = types.SimpleNamespace(monotonic=lambda: clock['t'], sleep=lambda s: None)
        def slow(run):
            clock['t'] += 31  # first read consumes the entire 30 second foreground budget
        self.remote.on_status = slow
        with patch('kaggle_runner.operations.time', fake):
            issues = self.engine.refresh(self.account)
        skipped = [i for i in issues if i['skipped']]
        self.assertEqual(len(self.remote.reads), 1)
        self.assertEqual(len(skipped), 2)
        self.assertTrue(all(i['code'] == 'REFRESH_DEADLINE' and i['at'] for i in skipped))
        self.assertEqual(self.store.slots(self.aid)['cpu']['held'], 3)
        self.assertEqual({self.store.get(r['run_id'])['phase'] for r in runs}, {'TRACKED'})

    def test_rate_limit_stops_pass_and_annotates_remaining(self):
        for _ in range(3):
            self.submit()
        self.remote.reads.clear()
        self.remote.status_value = RunnerError('RATE_LIMIT', 'slow down', 7)
        issues = self.engine.refresh(self.account)
        self.assertEqual(len(self.remote.reads), 1)
        self.assertEqual([i['skipped'] for i in issues], [False, True, True])
        self.assertEqual({i['code'] for i in issues}, {'RATE_LIMIT'})
        self.assertEqual(self.store.slots(self.aid)['cpu']['held'], 3)


if __name__ == '__main__':
    unittest.main()
