"""Offline tests for v2.1.0 --env-file, account sync, cancel[--resubmit], and queue-timeout watch."""
from datetime import datetime, timedelta, timezone
from io import StringIO
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from kaggle_runner.cli import main
from kaggle_runner.credentials import discover_env_accounts, load_env_file
from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store


class CancelSyncProvider:
    """In-memory provider supporting verifiable delete, sequential status transitions, and quotas."""
    def __init__(self, account, state):
        self.account = account
        self.state = state
        self.alias = account.get('alias') or account['username']

    def verify(self):
        from kaggle_runner.credentials import resolve_credential
        tok = resolve_credential(self.account.get('credential_ref') or 'env:KAGGLE_API_TOKEN')
        if self.alias in self.state['auth_fail'] or tok == 'bad-token':
            raise RunnerError('AUTH_FAILED', 'Synthetic auth failure.', 3)
        return self.account['username']

    def push(self, run, folder):
        self.state['saves'].append((self.alias, run['run_id'], run['expected_slug'], run.get('key')))
        ref = run['metadata']['id']
        return {'phase': 'TRACKED', 'ref': ref, 'url': 'https://www.kaggle.com/code/' + ref, 'version': 1}

    def status(self, run):
        rid = run['run_id']
        self.state['status_calls'].append((self.alias, rid))
        handler = self.state.get('on_status')
        if callable(handler):
            return handler(self, run)
        seq = self.state['sequences'].get(rid)
        if seq:
            val = seq.pop(0) if len(seq) > 1 else seq[0]
            if isinstance(val, Exception):
                raise val
            return val
        return self.state['statuses'].get(rid, 'COMPLETE')

    def delete(self, run):
        self.state['deletes'].append((self.alias, run['run_id'], run['expected_slug']))
        if self.alias in self.state.get('delete_fail', ()):
            raise RunnerError('CANCEL_FAILED', 'Remote delete failed.', 7)
        return {'deleted': True, 'ref': run['ref']}

    def quota(self):
        return {
            'total_seconds': 108000.0, 'used_seconds': 0.0, 'reserved_seconds': 0.0,
            'minimum_seconds': 108000.0, 'refresh_at': '2026-12-20T00:00:00.000000Z',
        }

    def logs(self, run):
        return f"ok:{self.alias}:{run['run_id']}\n"

    def output(self, run, path):
        if path.exists():
            raise RunnerError('FRESH_DESTINATION_REQUIRED', 'Destination exists.', 7)
        path.mkdir(parents=True)
        (path / 'out.txt').write_text('ok', encoding='utf-8')
        return {'files': [{'path': 'out.txt', 'size': 2, 'sha256': 'abc'}], 'count': 1}


class CancelAndSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.script = self.tmp / 'job.py'
        self.script.write_text('print("hello")\n', encoding='utf-8')
        self.state = {
            'saves': [], 'status_calls': [], 'deletes': [],
            'auth_fail': set(), 'delete_fail': set(),
            'sequences': {}, 'statuses': {},
        }
        net_block = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        net_block.start()
        self.addCleanup(net_block.stop)

    def call(self, *args, expected=0, json_mode=True):
        out = StringIO()
        argv = [*map(str, args), *(['--json'] if json_mode else [])]
        with redirect_stdout(out):
            code = main(argv, root=self.root, adapter_factory=lambda acc: CancelSyncProvider(acc, self.state))
        text = out.getvalue().strip()
        data = json.loads(text) if json_mode else text
        self.assertEqual(code, expected, text)
        return data

    def test_load_env_discover_account_sync_and_env_isolation(self):
        env_path = self.tmp / '.env'
        env_path.write_text(
            "# comment\n"
            "export KAGGLE_OWNER=ownerOne\n"
            "KAGGLE_API_TOKEN='tok-one'\n"
            "KAGGLE_ALIAS=primary\n"
            "KAGGLE_PRIORITY=120\n"
            "KAGGLE_OWNER_2=ownerTwo\n"
            "KAGGLE_API_TOKEN_2=tok-two\n"
            "KAGGLE_OWNER_3=emptyOwner\n"
            "KAGGLE_API_TOKEN_3=\n"
            "KAGGLE_OWNER_4=\n"
            "KAGGLE_API_TOKEN_4=\n",
            encoding='utf-8',
        )
        parsed = load_env_file(env_path)
        self.assertEqual(parsed['KAGGLE_OWNER'], 'ownerOne')
        discovered, skipped = discover_env_accounts(parsed)
        self.assertEqual([d['owner'] for d in discovered], ['ownerOne', 'ownerTwo'])
        self.assertEqual(discovered[0]['priority'], 120)
        self.assertEqual([(s['slot'], s['reason']) for s in skipped], [('3', 'missing_token'), ('4', 'empty')])

        # Dry run touches nothing
        dry = self.call('account', 'sync', '--env-file', env_path, '--tag', 'team', '--dry-run')
        self.assertEqual(len(dry['sync']['added']), 2)
        self.assertEqual(dry['accounts'], [])
        self.assertNotIn('KAGGLE_API_TOKEN', os.environ)

        # Real sync registers & verifies without leaking secrets into os.environ afterwards
        synced = self.call('account', 'sync', '--env-file', env_path, '--tag', 'team')
        self.assertEqual(len(synced['sync']['added']), 2)
        self.assertEqual(len(synced['sync']['skipped']), 2)
        self.assertNotIn('KAGGLE_API_TOKEN', os.environ)
        self.assertNotIn('tok-one', json.dumps(synced))
        self.assertNotIn('tok-two', json.dumps(synced))

        # Re-sync is idempotent and picks up an updated slot 3
        env_path.write_text(
            env_path.read_text(encoding='utf-8').replace('KAGGLE_API_TOKEN_3=', 'KAGGLE_API_TOKEN_3=tok-three'),
            encoding='utf-8',
        )
        resync = self.call('account', 'sync', '--env-file', env_path, '--tag', 'team')
        self.assertEqual(len(resync['sync']['existing']), 2)
        self.assertEqual([a['owner'] for a in resync['sync']['added']], ['emptyOwner'])

        # Failed token rolls back cleanly without partial account left in ledger
        env_path.write_text(
            env_path.read_text(encoding='utf-8') + "\nKAGGLE_OWNER_5=badUser\nKAGGLE_API_TOKEN_5=bad-token\n",
            encoding='utf-8',
        )
        bad_sync = self.call('account', 'sync', '--env-file', env_path, expected=3)
        self.assertEqual(len(bad_sync['sync']['failed']), 1)
        self.assertEqual(len(self.call('account', 'list', '--cached')['accounts']), 3)

        # Opt-in --env-file works on top-level commands and restores os.environ afterwards
        os.environ['KAGGLE_API_TOKEN'] = 'sentinel'
        try:
            chk = self.call('--env-file', env_path, 'account', 'check', 'primary')
            self.assertTrue(chk['checks'][0]['ok'])
            self.assertEqual(os.environ['KAGGLE_API_TOKEN'], 'sentinel')
        finally:
            os.environ.pop('KAGGLE_API_TOKEN', None)

    def test_cancel_and_manual_resubmit_on_same_slot(self):
        with patch.dict(os.environ, {'TOK_A': 'ta', 'TOK_B': 'tb'}):
            self.call('account', 'add', '--owner', 'userA', '--alias', 'alpha', '--credential-ref', 'env:TOK_A')
            self.call('account', 'add', '--owner', 'userB', '--alias', 'beta', '--credential-ref', 'env:TOK_B')
            sub = self.call('submit', self.script, '--compute', 'cpu', '--key', 'exp-cancel-1', '--account', 'alpha')
            rid = sub['run_id']
            self.assertEqual(self.call('slots', '--cached')['accounts'][0]['pools']['cpu']['occupied'], 1)

            # Cancel & resubmit must cancel rid on Kaggle and resubmit on alpha (same slot!)
            res = self.call('cancel', '--key', 'exp-cancel-1', '--resubmit', '--reason', 'stuck manually')
            self.assertEqual(res['cancelled_run']['phase'], 'FINISHED')
            self.assertEqual(res['cancelled_run']['status'], 'CANCELLED')
            self.assertEqual(res['cancelled_run']['cancel_method'], 'delete_kernel')
            self.assertEqual(res['resubmitted_run']['account_alias'], 'alpha')
            self.assertEqual(res['resubmitted_run']['phase'], 'TRACKED')
            self.assertEqual(res['resubmitted_run']['routing']['attempt_index'], 2)
            self.assertEqual(self.state['deletes'], [('alpha', rid, sub['run']['expected_slug'])])

            # Cancel the replacement run standalone -> frees alpha slot back to 0
            rid2 = res['resubmitted_run']['run_id']
            c2 = self.call('cancel', rid2, '--reason', 'done testing')
            self.assertEqual(c2['cancelled_run']['status'], 'CANCELLED')
            self.assertEqual(self.call('slots', '--cached')['fleet_cpu']['occupied'], 0)

            # Idempotent cancel on already cancelled run returns OK with no extra delete RPC
            deletes_before = len(self.state['deletes'])
            c2_again = self.call('cancel', rid2)
            self.assertEqual(c2_again['cancelled_run']['status'], 'CANCELLED')
            self.assertEqual(len(self.state['deletes']), deletes_before)

            # Terminal COMPLETE run cannot be cancelled
            done_run = self.call('submit', self.script, '--compute', 'cpu', '--key', 'done-run')
            self.state['statuses'][done_run['run_id']] = 'COMPLETE'
            self.call('refresh', done_run['run_id'])
            self.call('cancel', done_run['run_id'], expected=5)

    def test_queue_timeout_auto_cancel_and_resubmit_on_same_slot(self):
        with patch.dict(os.environ, {'TOK_A': 'ta', 'TOK_B': 'tb'}):
            self.call('account', 'add', '--owner', 'userA', '--alias', 'alpha', '--credential-ref', 'env:TOK_A')
            self.call('account', 'add', '--owner', 'userB', '--alias', 'beta', '--credential-ref', 'env:TOK_B')
            store = Store(self.root)
            eng = Engine(store, lambda acc: CancelSyncProvider(acc, self.state))
            prep = prepare(self.script, 'cpu', [], [], 300)

            clock = [datetime(2026, 12, 11, 8, 0, 0, tzinfo=timezone.utc)]
            def fake_now():
                return clock[0]
            def fake_now_iso():
                return clock[0].isoformat(timespec='microseconds').replace('+00:00', 'Z')
            def fake_sleep(seconds):
                clock[0] = clock[0] + timedelta(seconds=seconds)

            with patch('kaggle_runner.store.now', side_effect=fake_now_iso):
                # Run stays QUEUED -> after 300s it cancels & resubmits on same account; replacement runs -> COMPLETE
                def on_status(prov, run):
                    # First run stays QUEUED every time; second attempt runs then completes
                    if (run.get('attempt_index') or 1) == 1:
                        return 'QUEUED'
                    seq = self.state['sequences'].setdefault(run['run_id'], ['QUEUED', 'RUNNING', 'COMPLETE'])
                    return seq.pop(0) if len(seq) > 1 else seq[0]
                self.state['on_status'] = on_status

                winner, run1, _ = eng.submit_routed(prep, key='queue-watch-key', account_ref='alpha')
                watch_res = eng.watch(
                    [run1['run_id']], poll_interval=60, queue_timeout=300,
                    max_queue_retries=2, resubmit=True, timeout=1800,
                    sleep_fn=fake_sleep, now_fn=fake_now,
                )
                self.assertFalse(watch_res['timed_out'])
                self.assertEqual(len(watch_res['queue_actions']), 1)
                act = watch_res['queue_actions'][0]
                self.assertEqual(act['action'], 'cancelled_and_resubmitted')
                self.assertEqual(act['cancelled_run_id'], run1['run_id'])
                self.assertEqual(act['account_alias'], 'alpha')
                self.assertGreaterEqual(act['queued_seconds'], 300.0)
                new_id = act['new_run_id']
                self.assertEqual(watch_res['runs'][0]['run_id'], new_id)
                self.assertEqual(watch_res['runs'][0]['account_id'], winner['account_id'])
                self.assertEqual(watch_res['runs'][0]['status'], 'COMPLETE')
                self.assertEqual(store.get(run1['run_id'])['status'], 'CANCELLED')

                # RUNNING run past 300s must NEVER be cancelled by queue_timeout!
                running_limit = clock[0] + timedelta(minutes=20)
                self.state['on_status'] = lambda prov, r: 'RUNNING' if clock[0] < running_limit else 'COMPLETE'
                w2, run_running, _ = eng.submit_routed(prep, key='running-long-key', account_ref='beta')
                watch_running = eng.watch(
                    [run_running['run_id']], poll_interval=120, queue_timeout=300,
                    max_queue_retries=2, resubmit=True, timeout=1800,
                    sleep_fn=fake_sleep, now_fn=fake_now,
                )
                self.assertEqual(watch_running['queue_actions'], [])
                self.assertEqual(watch_running['runs'][0]['status'], 'COMPLETE')

                # Queue retry cap stops after max_queue_retries
                self.state['on_status'] = lambda prov, r: 'QUEUED'
                clock[0] = datetime(2026, 12, 11, 9, 0, 0, tzinfo=timezone.utc)
                w3, run_cap, _ = eng.submit_routed(prep, key='cap-key', account_ref='alpha')
                # Step clock by 350s on each sleep so queue_timeout=300 triggers quickly
                w_cap = eng.watch(
                    [run_cap['run_id']], poll_interval=350, queue_timeout=300,
                    max_queue_retries=1, resubmit=True, timeout=2000,
                    sleep_fn=fake_sleep, now_fn=fake_now,
                )
                self.assertEqual([a['action'] for a in w_cap['queue_actions']], ['cancelled_and_resubmitted', 'cancelled_retry_exhausted'])
                self.assertEqual(store.slots(w3['account_id'])['cpu']['held'], 0)

    def test_submit_with_watch_and_refresh_queue_timeout_cli(self):
        with patch.dict(os.environ, {'TOK_A': 'ta'}):
            self.call('account', 'add', '--owner', 'userA', '--alias', 'alpha', '--credential-ref', 'env:TOK_A')
            # Queue forever once queued_since > 300s
            sub = self.call('submit', self.script, '--compute', 'cpu', '--key', 'cli-q-1')
            rid = sub['run_id']
            store = Store(self.root)
            with store._tx(True) as db:
                r = store._run(db, sub['account']['account_id'], rid)
                old = (datetime.now(timezone.utc) - timedelta(seconds=350)).isoformat().replace('+00:00', 'Z')
                store._change(db, r, 'TRACKED', status='QUEUED', queued_since=old)
            self.state['statuses'][rid] = 'QUEUED'
            rf = self.call('refresh', '--max-queue-seconds', '300', '--resubmit-on-queue-timeout')
            self.assertEqual(rf['queue_actions'][0]['action'], 'cancelled_and_resubmitted')
            new_id = rf['queue_actions'][0]['new_run_id']

            # Complete new_id via submit --watch path check
            self.state['statuses'][new_id] = 'COMPLETE'
            self.call('refresh')
            self.state['on_status'] = lambda prov, r: 'COMPLETE'
            sub_w = self.call('submit', self.script, '--compute', 'cpu', '--key', 'cli-watch-sub', '--watch', '--queue-timeout', '300')
            self.assertEqual(sub_w['run']['status'], 'COMPLETE')
            self.assertEqual(sub_w['watch']['queue_actions'], [])


if __name__ == '__main__':
    unittest.main()
