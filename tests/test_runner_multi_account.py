"""Offline tests for v2.0 multi-account pooling, dynamic routing, failover, migration, and fleet management."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from kaggle_runner.cli import main
from kaggle_runner.credentials import resolve_credential, validate_credential_ref
from kaggle_runner.errors import RunnerError
from kaggle_runner.store import Store


class FleetProvider:
    """Per-account synthetic Kaggle provider supporting configurable rejections, quotas, logs, and outputs."""
    def __init__(self, account, state):
        self.account = account
        self.state = state
        self.aid = account['account_id']
        self.alias = account.get('alias') or account['username']

    def verify(self):
        from kaggle_runner.credentials import resolve_credential
        tok = resolve_credential(self.account.get('credential_ref') or 'env:KAGGLE_API_TOKEN')
        self.state['verifies'].append((self.alias, tok))
        if self.alias in self.state['auth_fail']:
            raise RunnerError('AUTH_FAILED', 'Synthetic auth failure', 3)
        return self.account['username']

    def push(self, run, folder):
        self.state['saves'].append((self.alias, run['run_id']))
        outcome = self.state['push_outcome'].get(self.alias)
        if callable(outcome):
            outcome = outcome(run)
        if outcome is not None:
            return outcome
        ref = run['metadata']['id']
        return {'phase': 'TRACKED', 'ref': ref, 'url': 'https://www.kaggle.com/code/' + ref, 'version': 1}

    def status(self, run):
        self.state['reads'].append((self.alias, run['run_id']))
        val = self.state['status'].get(run['run_id'], 'COMPLETE')
        if isinstance(val, RunnerError):
            raise val
        return val

    def quota(self):
        self.state['quota_calls'].append(self.alias)
        val = self.state['quota'].get(self.alias)
        if isinstance(val, RunnerError):
            raise val
        return val or {
            'total_seconds': 108000.0, 'used_seconds': 3600.0, 'reserved_seconds': 0.0,
            'minimum_seconds': 108000.0, 'refresh_at': '2026-12-20T00:00:00.000000Z',
        }

    def logs(self, run):
        return f"log:{self.alias}:{run['run_id']}:v{run['version']}\n"

    def output(self, run, path):
        if path.exists():
            raise RunnerError('FRESH_DESTINATION_REQUIRED', 'Exists', 7)
        path.mkdir(parents=True)
        payload = f"out:{self.alias}:{run['run_id']}".encode('utf-8')
        (path / 'result.txt').write_bytes(payload)
        return {'files': [{'path': 'result.txt', 'size': len(payload), 'sha256': 'abc'}], 'count': 1}


class MultiAccountTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.script = self.tmp / 'job.py'
        self.script.write_text('print("ok")\n', encoding='utf-8')
        self.state = {
            'verifies': [], 'saves': [], 'reads': [], 'quota_calls': [],
            'auth_fail': set(), 'push_outcome': {}, 'status': {}, 'quota': {},
        }
        self.env_patch = patch.dict(os.environ, {
            'KAGGLE_API_TOKEN': 'tok-a',
            'TOK_A': 'tok-a', 'TOK_B': 'tok-b', 'TOK_C': 'tok-c', 'TOK_ROT': 'tok-rot',
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        net_block = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        net_block.start()
        self.addCleanup(net_block.stop)

    def call(self, *args, expected=0, json_mode=True):
        out = StringIO()
        argv = [*map(str, args), *(['--json'] if json_mode else [])]
        with redirect_stdout(out):
            code = main(argv, root=self.root, adapter_factory=lambda acc: FleetProvider(acc, self.state))
        text = out.getvalue().strip()
        data = json.loads(text) if json_mode else text
        self.assertEqual(code, expected, text)
        return data

    def add_fleet(self):
        self.call('account', 'add', '--owner', 'userA', '--alias', 'alpha', '--credential-ref', 'env:TOK_A', '--priority', '100', '--tag', 'team1')
        self.call('account', 'add', '--owner', 'userB', '--alias', 'beta', '--credential-ref', 'env:TOK_B', '--priority', '100', '--tag', 'team1')
        self.call('account', 'add', '--owner', 'userC', '--alias', 'gamma', '--credential-ref', 'env:TOK_C', '--priority', '50', '--tag', 'overflow')

    def test_v1_to_v2_migration_preserves_runs_and_events(self):
        v1_root = self.tmp / 'v1_ledger'
        v1_root.mkdir()
        ident = str(uuid4())
        (v1_root / 'installation.id').write_text(ident, encoding='ascii')
        aid, rid = str(uuid4()), str(uuid4())
        v1_sql = """
        CREATE TABLE installation(id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, layout INTEGER NOT NULL);
        CREATE TABLE accounts(account_id TEXT PRIMARY KEY, username TEXT NOT NULL, canonical TEXT UNIQUE NOT NULL,
         credential_ref TEXT NOT NULL DEFAULT 'env:KAGGLE_API_TOKEN');
        CREATE TABLE runs(run_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, compute TEXT NOT NULL,
         fingerprint TEXT NOT NULL, key TEXT, expected_slug TEXT NOT NULL, created_at TEXT NOT NULL,
         phase TEXT NOT NULL, revision INTEGER NOT NULL, generation INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE pools(account_id TEXT NOT NULL, compute TEXT NOT NULL, budget INTEGER NOT NULL,
         generation INTEGER NOT NULL DEFAULT 0, gated INTEGER NOT NULL DEFAULT 0, rejected_run TEXT, rejected_at TEXT,
         reason TEXT, retry_at TEXT, server_until TEXT, trial TEXT, paused TEXT, PRIMARY KEY(account_id,compute));
        CREATE TABLE events(sequence INTEGER PRIMARY KEY, account_id TEXT NOT NULL,
         compute TEXT, run_id TEXT, at TEXT NOT NULL, change TEXT NOT NULL, evidence TEXT);
        """
        with closing(sqlite3.connect(v1_root / 'ledger.sqlite3')) as db, db:
            db.executescript(v1_sql)
            db.execute('INSERT INTO installation VALUES(?,1,1)', (ident,))
            db.execute('INSERT INTO accounts VALUES(?,?,?,?)', (aid, 'LegacyUser', 'legacyuser', 'env:KAGGLE_API_TOKEN'))
            db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)', [(aid, 'cpu', 5), (aid, 'gpu', 2)])
            payload = json.dumps({'username': 'LegacyUser', 'source_name': 'old.py', 'kind': 'script',
                                  'sha256': 'x', 'metadata': {'machine_shape': None}, 'ref': 'LegacyUser/run-1', 'version': 1})
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (rid, aid, 'cpu', 'fp1', 'old-key', 'run-1', '2026-12-10T00:00:00.000000Z', 'FINISHED', 2, 0, payload))
            db.execute("INSERT INTO events(account_id,compute,run_id,at,change) VALUES(?,?,?,?,?)",
                       (aid, 'cpu', rid, '2026-12-10T00:00:00.000000Z', 'TRACKED'))
        store = Store(v1_root)
        acc = store.account()
        self.assertEqual(acc['alias'], 'legacyuser')
        self.assertTrue(acc['enabled'])
        self.assertEqual(store.get(rid)['key'], 'old-key')
        self.assertEqual(store.fleet_report()['history_counts']['matching_count'], 1)
        with closing(sqlite3.connect(v1_root / 'ledger.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT schema_version FROM installation').fetchone()[0], 3)  # v1 -> v2 -> v3
            self.assertEqual(db.execute('SELECT count(*) FROM api_datasets').fetchone()[0], 0)

    def test_credential_resolver_env_file_and_validation(self):
        for bad in ('', 'raw-token-no-scheme', 'env:123bad', 'file:relative.txt', 'keyring:missing_slash', 'http:foo'):
            with self.assertRaises(RunnerError) as ctx:
                validate_credential_ref(bad)
            self.assertEqual(ctx.exception.code, 'INVALID_CREDENTIAL_REF')
        self.assertEqual(resolve_credential('env:TOK_B'), 'tok-b')
        tok_file = self.tmp / 'secret.tok'
        tok_file.write_text('file-secret-token\n', encoding='utf-8')
        if os.name != 'nt':
            os.chmod(tok_file, 0o644)
            with self.assertRaises(RunnerError) as perm:
                resolve_credential(f'file:{tok_file}')
            self.assertEqual(perm.exception.code, 'UNSAFE_CREDENTIAL_FILE')
            os.chmod(tok_file, 0o600)
        self.assertEqual(resolve_credential(f'file:{tok_file}'), 'file-secret-token')

    def test_account_lifecycle_rotate_drain_and_remove(self):
        self.add_fleet()
        listed = self.call('account', 'list', '--cached')
        self.assertEqual([a['alias'] for a in listed['accounts']], ['alpha', 'beta', 'gamma'])
        chk = self.call('account', 'check', '--all')
        self.assertEqual(len(chk['checks']), 3)
        self.assertTrue(all(c['ok'] for c in chk['checks']))

        # Update tags/priority and rotate credential
        upd = self.call('account', 'update', 'gamma', '--priority', '200', '--add-tag', 'fast', '--remove-tag', 'overflow')
        self.assertEqual((upd['accounts'][0]['priority'], upd['accounts'][0]['tags']), (200, ['fast']))
        rot = self.call('account', 'rotate', 'alpha', '--credential-ref', 'env:TOK_ROT')
        self.assertEqual(rot['accounts'][0]['credential_ref'], 'env:TOK_ROT')

        # Drain beta -> cannot be routed to
        drn = self.call('account', 'drain', 'beta', '--reason', 'rotating token')
        self.assertTrue(drn['accounts'][0]['draining'])
        self.assertIsNotNone(drn['accounts'][0]['pools']['cpu']['paused'])

        # Remove unused gamma succeeds; used account refuses with ACCOUNT_IN_USE
        sub = self.call('submit', self.script, '--compute', 'cpu', '--account', 'alpha', '--key', 'in-use')
        self.assertEqual(sub['account']['alias'], 'alpha')
        self.call('account', 'remove', 'alpha', expected=5)
        rem = self.call('account', 'remove', 'gamma')
        self.assertTrue(rem['removed'])
        self.assertEqual([a['alias'] for a in self.call('account', 'list', '--cached')['accounts']], ['alpha', 'beta'])

    def test_dynamic_slot_routing_global_key_and_auto_routed_commands(self):
        self.add_fleet()
        # Saturate alpha's GPU pool (2/2) by pinning alpha
        g1 = self.call('submit', self.script, '--compute', 'gpu', '--account', 'alpha', '--key', 'gpu-1')
        g2 = self.call('submit', self.script, '--compute', 'gpu', '--account', 'alpha', '--key', 'gpu-2')
        self.assertEqual((g1['account']['alias'], g2['account']['alias']), ('alpha', 'alpha'))

        # Next unpinned GPU submit automatically selects beta (free slots) instead of failing!
        g3 = self.call('submit', self.script, '--compute', 'gpu', '--key', 'gpu-auto-3', '--submitted-by', 'alice')
        self.assertEqual(g3['account']['alias'], 'beta')
        self.assertEqual(g3['run']['routing']['mode'], 'auto')
        self.assertEqual(g3['run']['routing']['submitted_by'], 'alice')

        # Global --key replay works across the pool with 0 new sends
        saves_before = len(self.state['saves'])
        replay = self.call('submit', self.script, '--compute', 'gpu', '--key', 'gpu-auto-3')
        self.assertEqual(replay['run_id'], g3['run_id'])
        self.assertEqual(len(self.state['saves']), saves_before)
        # Key conflict across fleet
        s2 = self.tmp / 'other.py'
        s2.write_text('print("different")\n', encoding='utf-8')
        self.call('submit', s2, '--compute', 'gpu', '--key', 'gpu-auto-3', expected=5)

        # Auto-routed status, logs, output, and multi-account download (--layout by-account + --manifest)
        st = self.call('status', '--key', 'gpu-auto-3')
        self.assertEqual(st['account']['alias'], 'beta')
        self.assertEqual(st['run']['phase'], 'FINISHED')
        dl_dir = self.tmp / 'fleet_dl'
        dl = self.call('download', g1['run_id'], g3['run_id'], '--layout', 'by-account', '--manifest', '--out', dl_dir)
        self.assertEqual(dl['summary'], {'requested': 2, 'logs_downloaded': 2, 'outputs_downloaded': 2, 'files_downloaded': 2, 'failed': 0})
        self.assertTrue((dl_dir / 'alpha' / 'logs' / f"{g1['run_id']}.log").is_file())
        self.assertTrue((dl_dir / 'beta' / 'outputs' / g3['run_id'] / 'result.txt').is_file())
        manifest = json.loads((dl_dir / 'manifest.json').read_text(encoding='utf-8'))
        self.assertEqual({d['account_alias'] for d in manifest['downloads']}, {'alpha', 'beta'})

    def test_deterministic_failover_and_no_failover_on_uncertain(self):
        self.add_fleet()
        # Alpha rejects with GPU_QUOTA, beta rejects with RATE_LIMIT -> fails over to gamma!
        self.state['push_outcome']['alpha'] = {'phase': 'REJECTED', 'code': 'GPU_QUOTA'}
        self.state['push_outcome']['beta'] = {'phase': 'REJECTED', 'code': 'RATE_LIMIT', 'retry_after': 60}
        win = self.call('submit', self.script, '--compute', 'gpu', '--key', 'failover-key')
        self.assertEqual(win['account']['alias'], 'gamma')
        self.assertEqual(win['run']['routing']['mode'], 'failover')
        self.assertEqual(win['run']['routing']['attempt_index'], 3)
        self.assertEqual([x['account_alias'] for x in win['run']['routing']['failed_over_from']], ['alpha', 'beta'])

        # Pre-dispatch auth failure on alpha -> safe failover to beta (CPU)
        self.state['push_outcome'].clear()
        self.state['auth_fail'].add('alpha')
        cpu_win = self.call('submit', self.script, '--compute', 'cpu', '--tag', 'team1', '--key', 'auth-fo')
        self.assertEqual(cpu_win['account']['alias'], 'beta')

        # UNCERTAIN receipt on beta MUST NEVER fail over to gamma!
        self.state['auth_fail'].clear()
        self.state['push_outcome'].clear()
        self.call('account', 'update', 'alpha', '--disable')
        self.state['push_outcome']['beta'] = {'phase': 'UNCERTAIN', 'code': 'LOST_RECEIPT'}
        saves_before = len(self.state['saves'])
        unc = self.call('submit', self.script, '--compute', 'cpu', '--key', 'unc-key', expected=6)
        self.assertEqual(unc['reason_code'], 'LOST_RECEIPT')
        self.assertEqual(unc['account']['alias'], 'beta')
        # Only beta was attempted; gamma was NOT called
        self.assertEqual(len(self.state['saves']) - saves_before, 1)

    def test_fleet_slots_quota_reporting_stats_audit_fencing_and_member_quotas(self):
        self.add_fleet()
        # Member quota enforcement across accounts
        self.call('quota', 'set', '--member', 'bob', '--max-cpu', '1', '--max-gpu', '1', '--weekly-gpu-hours', '10')
        qlist = self.call('quota', 'list')
        self.assertEqual(len(qlist['member_quotas']), 1)
        self.state['status'] = {}
        # Hold bob's 1 CPU slot (keep it active via QUEUED status on preflight)
        r_bob = self.call('submit', self.script, '--compute', 'cpu', '--submitted-by', 'bob')
        self.state['status'][r_bob['run_id']] = 'QUEUED'
        self.call('submit', self.script, '--compute', 'cpu', '--submitted-by', 'bob', expected=4)
        self.state['status'][r_bob['run_id']] = 'COMPLETE'

        # Fleet slots --quota with partial auth failure on gamma
        self.state['auth_fail'].add('gamma')
        slots = self.call('slots', '--quota', expected=3)
        self.assertTrue(slots['partial'])
        self.assertEqual(slots['fleet_cpu']['limit'], 15)
        self.assertEqual(slots['fleet_gpu']['limit'], 6)
        self.assertEqual(len(slots['accounts']), 3)
        self.state['auth_fail'].clear()

        # Submit for alice on tag overflow
        self.call('submit', self.script, '--compute', 'cpu', '--tag', 'overflow', '--submitted-by', 'alice')
        self.call('refresh')

        # Fleet report with --group-by and CSV/Markdown formats + stats + audit
        rep_grp = self.call('report', '--cached', '--group-by', 'user')
        self.assertEqual({g['group'] for g in rep_grp['groups']}, {'alice', 'bob'})
        csv_out = self.call('stats', '--cached', '--group-by', 'account', '--format', 'csv', json_mode=False)
        self.assertIn('group,total,accepted_ever,completed', csv_out)
        md_out = self.call('stats', '--cached', '--group-by', 'account', '--format', 'markdown', json_mode=False)
        self.assertIn('| group | total |', md_out)
        aud = self.call('audit', '--event', 'ROUTING_SELECTED')
        self.assertGreaterEqual(len(aud['events']), 2)

        # Fleet emergency fence and resume across all accounts
        p_res = self.call('recover', '--pause', 'all', '--all-accounts', '--reason', 'maintenance')
        self.assertEqual(len(p_res['recovery']['fences']), 6)
        self.call('submit', self.script, '--compute', 'cpu', expected=5)
        fenced_at = p_res['recovery']['fences'][0]['fenced_at']
        from datetime import datetime, timezone
        self.call('recover', '--resume', 'all', '--all-accounts', '--fenced-at', fenced_at,
                  '--evidence-at', datetime.now(timezone.utc).isoformat(), '--evidence', 'maintenance complete')
        self.assertEqual(self.call('slots', '--cached')['eligible_accounts']['cpu'], 3)

    def test_submit_routed_holds_sender_lock_across_adapter_init_and_concurrent_refresh(self):
        from kaggle_runner.inputs import prepare
        from kaggle_runner.operations import Engine

        self.call('account', 'add', '--owner', 'userA', '--alias', 'alpha', '--credential-ref', 'env:TOK_A')
        self.call('account', 'add', '--owner', 'userB', '--alias', 'beta', '--credential-ref', 'env:TOK_B')
        store = Store(self.root)
        prepared = prepare(self.script, 'cpu', [], [], 300)
        refreshed = []

        def racing_factory(acc):
            if not refreshed and store.active(acc['account_id'], 'cpu'):
                refreshed.append(acc['alias'])
                issues = Engine(store, lambda a: FleetProvider(a, self.state)).refresh(acc, compute='cpu')
                self.assertEqual(issues, [])
            return FleetProvider(acc, self.state)

        winner, run, failed_over = Engine(store, racing_factory).submit_routed(prepared, key='race-key')
        self.assertEqual(len(refreshed), 1)
        self.assertEqual(winner['alias'], refreshed[0])
        self.assertEqual(run['phase'], 'TRACKED')
        self.assertEqual(run['version'], 1)
        self.assertEqual(failed_over, [])


if __name__ == '__main__':
    unittest.main()
