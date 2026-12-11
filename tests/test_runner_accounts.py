"""Synthetic multi-account isolation. V1 exposes one production account; extra accounts are fixtures only."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from kaggle_runner.cli import main
from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store


class Remote:
    """Per-account synthetic provider; records which account each send/read used."""
    def __init__(self, log):
        self.log = log
        self.state = 'QUEUED'

    def bind(self, account):
        self.account = account
        return self

    def verify(self):
        return None

    def push(self, run, folder):
        assert run['account_id'] == self.account['account_id']
        assert run['metadata']['id'].startswith(self.account['username'] + '/')
        self.log.append(('save', self.account['account_id'], run['run_id']))
        return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': 1}

    def status(self, run):
        assert run['account_id'] == self.account['account_id']
        self.log.append(('status', self.account['account_id'], run['run_id']))
        return self.state

    def reconcile(self, run, folder):
        return None


class AccountIsolation(unittest.TestCase):
    N = 4

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.store = Store(self.root)
        primary = self.store.configure('primary')
        self.accounts = [primary]
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            for i in range(1, self.N):
                aid = str(uuid4())
                db.execute('INSERT INTO accounts(account_id,username,canonical,credential_ref) VALUES(?,?,?,?)',
                           (aid, f'synthetic{i}', f'synthetic{i}', f'env:SYNTHETIC_TOKEN_{i}'))
                db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)', [(aid, 'cpu', 5), (aid, 'gpu', 2)])
                self.accounts.append({'account_id': aid, 'username': f'synthetic{i}'})
        self.calls = []
        self.remotes = {a['account_id']: Remote(self.calls).bind(a) for a in self.accounts}
        self.engine = Engine(self.store, lambda account: self.remotes[account['account_id']])
        self.source = self.tmp / 'job.py'
        self.source.write_bytes(b'pass\n')

    def submit(self, account, compute, key=None):
        return self.engine.submit(account, prepare(self.source, compute, [], []), key)

    def test_independent_pools_and_no_cross_account_release(self):
        held = {}
        for a in self.accounts:
            held[a['account_id']] = [self.submit(a, c) for c in ['cpu'] * 5 + ['gpu'] * 2]
            for c in ('cpu', 'gpu'):
                with self.assertRaises(RunnerError) as full:
                    self.submit(a, c)
                self.assertEqual(full.exception.code, 'LOCAL_CAPACITY')
        self.assertEqual(sum(1 for c in self.calls if c[0] == 'save'), 7 * self.N)
        for a in self.accounts:
            s = self.store.slots(a['account_id'])
            self.assertEqual((s['cpu']['held'], s['gpu']['held'], s['total']['held']), (5, 2, 7))
        first, other = self.accounts[0], self.accounts[1]
        del self.calls[:]  # measure only the first account's refresh pass
        self.remotes[first['account_id']].state = 'COMPLETE'
        for _ in range(2):
            self.engine.refresh(first)
        self.assertEqual(self.store.slots(first['account_id'])['total']['local_free'], 7)
        self.assertEqual({c[1] for c in self.calls}, {first['account_id']})
        self.assertTrue(self.calls)
        for a in self.accounts[1:]:
            self.assertEqual(self.store.slots(a['account_id'])['total']['local_free'], 0)
            with self.assertRaises(RunnerError):
                self.submit(a, 'cpu')
        # Every run is owned by the account that submitted it; no refresh touched other accounts.
        for aid, runs in held.items():
            self.assertTrue(all(self.store.get(r['run_id'])['account_id'] == aid for r in runs))
        self.assertEqual(self.submit(first, 'gpu')['account_id'], first['account_id'])

    def test_caller_keys_and_ownership_are_account_scoped(self):
        a, b = self.accounts[:2]
        ra = self.submit(a, 'cpu', key='shared')
        rb = self.submit(b, 'cpu', key='shared')
        self.assertNotEqual(ra['run_id'], rb['run_id'])
        self.assertEqual(self.submit(a, 'cpu', key='shared')['run_id'], ra['run_id'])  # replay, no send
        self.assertEqual(sum(1 for c in self.calls if c[0] == 'save'), 2)
        for wrong, run in [(a, rb), (b, ra)]:
            with self.assertRaises(RunnerError) as owner:
                self.engine.refresh(wrong, run_id=run['run_id'])
            self.assertEqual(owner.exception.code, 'OWNER_MISMATCH')
            with self.assertRaises(RunnerError):
                self.engine.recover(wrong, run, 'ended-in-ui', 'x', 'y', '2026-01-01T00:00:00Z')
            with self.assertRaises(RunnerError):
                self.engine.retrieve(wrong, run, 'logs')
            with self.assertRaises(RunnerError):
                self.store.claim(wrong['account_id'], run['run_id'])
        self.assertEqual(sum(1 for c in self.calls if c[0] == 'save'), 2)

    def test_provider_backoff_and_capacity_gate_are_account_scoped(self):
        a, b = self.accounts[:2]
        self.store.record_rate_limit(a['account_id'], 3600)
        with self.assertRaises(RunnerError) as limited:
            self.submit(a, 'cpu')
        self.assertEqual(limited.exception.code, 'RATE_LIMIT')
        self.submit(b, 'cpu')
        self.assertTrue(self.store.slots(a['account_id'])['provider_throttle']['active'])
        self.assertIsNone(self.store.slots(b['account_id'])['provider_throttle'])
        reject = lambda run, folder: {'phase': 'REJECTED', 'code': 'CAPACITY_GPU'}
        with patch.object(self.remotes[b['account_id']], 'push', side_effect=reject):
            self.submit(b, 'gpu')
        self.assertTrue(self.store.slots(b['account_id'])['gpu']['gated'])
        c = self.accounts[2]
        self.assertFalse(self.store.slots(c['account_id'])['gpu']['gated'])
        self.submit(c, 'gpu')

    def test_snapshots_reports_and_credentials_are_account_scoped(self):
        runs = {a['account_id']: self.submit(a, 'cpu') for a in self.accounts}
        for aid, run in runs.items():
            self.assertEqual(Path(run['snapshot']).parents[2], self.root / 'runs' / aid)
            self.assertTrue(run['metadata']['id'].startswith(run['username'] + '/'))
            report = self.store.report(aid)
            self.assertEqual([r['run_id'] for r in report['runs']], [run['run_id']])
            self.assertEqual(report['history_counts']['matching_count'], 1)
        with closing(sqlite3.connect(self.store.db_path)) as db:
            refs = [r[0] for r in db.execute('SELECT credential_ref FROM accounts ORDER BY rowid')]
        self.assertEqual(len(set(refs)), self.N)
        self.assertTrue(all(r.startswith('env:') for r in refs))  # references only, never secrets

    def test_v2_cli_exposes_fleet_and_auto_routes_while_configure_preserves_conflict(self):
        foreign = self.submit(self.accounts[1], 'cpu')
        out = StringIO()
        with redirect_stdout(out):
            code = main(['report', '--cached', '--json'], root=self.root)
        data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(data['account']['account_id'], self.accounts[0]['account_id'])
        self.assertEqual(len(data['accounts']), self.N)
        self.assertEqual([r['run_id'] for r in data['runs']], [foreign['run_id']])
        out = StringIO()
        with redirect_stdout(out):
            code = main(['status', foreign['run_id'], '--cached', '--json'], root=self.root)
        status_data = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(status_data['run']['account_id'], self.accounts[1]['account_id'])
        out = StringIO()
        with redirect_stdout(out):
            code = main(['configure', '--owner', 'synthetic1', '--json'], root=self.root)
        self.assertEqual((code, json.loads(out.getvalue())['reason_code']), (5, 'ACCOUNT_CONFLICT'))


if __name__ == '__main__':
    unittest.main()
