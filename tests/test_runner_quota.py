"""GPU quota lifecycle: synthetic clocks and mocked provider replies; never a socket."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from kaggle_runner import cli
from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.kaggle import Adapter, _classify, parse_quota
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store

# Raw GetAcceleratorQuotaStatistics body observed live (2026-12-10, read-only).
LIVE = {'quotaRefreshTime': '2026-12-12T00:00:00Z',
        'gpuQuota': {'timeUsed': '99017.006s', 'timeReserved': '0s', 'totalTimeAllowed': '108000s',
                     'minimumTimeAllowed': '108000s', 'hasEverRun': True},
        'tpuQuota': {'timeUsed': '0s', 'timeReserved': '0s', 'totalTimeAllowed': '72000s',
                     'minimumTimeAllowed': '72000s'}}
REFRESH = '2026-12-12T00:00:00.000000Z'


def body(used, total='108000s', refresh='2026-12-12T00:00:00Z'):
    return {'quotaRefreshTime': refresh, 'gpuQuota': {'timeUsed': used, 'timeReserved': '0s',
                                                      'totalTimeAllowed': total, 'minimumTimeAllowed': total}}


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class Provider:
    def __init__(self):
        self.sends, self.quota_calls, self.replies = [], 0, []
        self.delay = 0

    def verify(self):
        pass

    def quota(self):
        self.quota_calls += 1
        time.sleep(self.delay)
        if getattr(self, 'during_read', None):
            self.during_read()
        reply = self.replies.pop(0)
        if isinstance(reply, RunnerError):
            raise reply
        return parse_quota(reply)

    def push(self, run, stage):
        self.sends.append(run['compute'])
        return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': 1}

    def status(self, run):
        return 'RUNNING'

    def reconcile(self, run, stage):
        return None


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / 'db')
        self.account = self.store.configure('fixture')
        self.aid = self.account['account_id']
        (self.root / 'job.py').write_text('pass\n')
        self.provider = Provider()
        self.adapters = 0
        def factory(_):
            self.adapters += 1
            return self.provider
        self.engine = Engine(self.store, factory)
        self.clock = Clock('2026-12-10T08:00:00.000000Z')
        p = patch('kaggle_runner.store.now', self.clock)
        p.start()
        self.addCleanup(p.stop)

    def submit(self, compute, account=None):
        return self.engine.submit(account or self.account, prepare(self.root / 'job.py', compute, [], []))

    def observe(self, reply):
        self.provider.replies.append(reply)
        return self.engine.quota(self.account)

    def assertGated(self, code='GPU_QUOTA_EXHAUSTED'):
        sends = list(self.provider.sends)
        with self.assertRaises(RunnerError) as denied:
            self.submit('gpu')
        self.assertEqual(denied.exception.code, code)
        self.assertEqual(self.provider.sends, sends)

    def test_live_wire_shape_parsed_without_sdk_duration_corruption(self):
        q = parse_quota(LIVE)
        self.assertEqual(q, {'total_seconds': 108000.0, 'used_seconds': 99017.006, 'reserved_seconds': 0.0,
                             'minimum_seconds': 108000.0, 'refresh_at': REFRESH})
        adapter = Adapter({'account_id': 'a', 'username': 'x'})
        adapter._api = type('Api', (), {'get_accelerator_quota_statistics': lambda self: LIVE})()
        self.assertEqual(adapter.quota(), q)  # no 30-hour constant: values come from the reply

    def test_missing_or_malformed_responses(self):
        self.assertEqual(parse_quota({}), dict.fromkeys(('total_seconds', 'used_seconds', 'reserved_seconds',
                                                         'minimum_seconds', 'refresh_at')))
        for bad in (None, [], {'gpuQuota': 'x'}, body('12617.6.0s'), body('-1s'), body(5),
                    body('1s', refresh='Saturday'), body('1s', refresh='2026-12-12T00:00:00')):
            with self.subTest(bad=bad), self.assertRaises(RunnerError) as e:
                parse_quota(bad)
            self.assertEqual(e.exception.code, 'MALFORMED_QUOTA')
        snap = self.observe({'quotaRefreshTime': '2026-12-12T00:00:00Z'})
        self.assertEqual((snap['availability'], snap['remaining_seconds'], snap['refresh_at']), ('unknown', None, REFRESH))
        self.submit('gpu')  # unknown never blocks; SaveKernel remains authoritative
        self.provider.replies.append(body('bad'))
        with self.assertRaises(RunnerError):
            self.engine.quota(self.account)
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((q['availability'], q['last_read_error']['code']), ('unknown', 'MALFORMED_QUOTA'))

    def test_fresh_available_and_stale_observations(self):
        snap = self.observe(LIVE)
        self.assertEqual((snap['availability'], snap['freshness'], snap['queried'], snap['source']),
                         ('available', 'fresh', True, 'GetAcceleratorQuotaStatistics'))
        self.assertAlmostEqual(snap['remaining_seconds'], 8982.994)
        self.submit('gpu')
        self.clock.value = '2026-12-10T08:05:00.000001Z'
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((q['freshness'], q['availability']), ('stale', 'available'))
        self.submit('gpu')  # stale available is reported, not a block
        self.assertEqual((self.provider.sends, self.provider.quota_calls), (['gpu', 'gpu'], 1))

    def test_exhausted_with_free_slots_never_contacts_provider_and_cpu_continues(self):
        self.observe(body('108000s'))
        self.assertEqual(self.store.slots(self.aid)['gpu']['local_free'], 2)
        adapters = self.adapters
        self.assertGated()
        self.assertEqual(self.adapters, adapters)  # no token introspection either
        self.submit('cpu')
        self.assertEqual(self.provider.sends, ['cpu'])

    def test_available_quota_with_saturated_slots(self):
        self.observe(LIVE)
        self.submit('gpu'); self.submit('gpu')
        self.assertGated('LOCAL_CAPACITY')
        self.assertEqual(self.store.gpu_quota(self.aid)['availability'], 'available')

    def test_refresh_boundary_one_recheck_and_replenishment(self):
        self.observe(body('108000s'))
        self.clock.value = '2026-12-11T23:59:59.999999Z'
        self.assertGated()
        self.assertEqual(self.provider.quota_calls, 1)  # before the boundary: cached only
        self.clock.value = REFRESH
        cached = self.store.slots(self.aid)['gpu_quota']
        self.assertEqual((cached['availability'], cached['refresh_due'], cached['recheck_due']), ('exhausted', True, True))
        self.provider.replies.append(body('108000s'))  # provider has not replenished yet
        self.assertGated()
        self.assertGated()
        self.assertEqual(self.provider.quota_calls, 2)  # one targeted recheck per boundary
        self.provider.replies.append(body('0s', refresh='2026-12-19T00:00:00Z'))
        self.assertTrue(self.engine.quota(self.account)['queried'])  # explicit user refresh
        self.submit('gpu')
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((q['availability'], q['refresh_at'], q['refresh_due']),
                         ('available', '2026-12-19T00:00:00.000000Z', False))

    def test_recheck_replenishes_automatically_only_from_provider(self):
        self.observe(body('108000s'))
        self.clock.value = '2026-12-12T00:00:01.000000Z'
        self.provider.replies.append(body('0s', refresh='2026-12-19T00:00:00Z'))
        self.submit('gpu')
        self.assertEqual((self.provider.quota_calls, self.provider.sends), (2, ['gpu']))

    def test_failed_refresh_retains_exhaustion(self):
        self.observe(body('108000s'))
        self.clock.value = '2026-12-13T00:00:00.000000Z'
        self.provider.replies.append(RunnerError('REMOTE_SERVICE', 'down', 7))
        self.assertGated()
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((q['availability'], q['last_read_error']['code'], q['recheck_due']),
                         ('exhausted', 'REMOTE_SERVICE', False))
        self.assertGated()
        self.assertEqual(self.provider.quota_calls, 2)

    def test_restart_persistence_and_cli_consistency(self):
        self.observe(body('108000s'))
        def run(*argv, factory=None):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(list(argv), root=self.root / 'db', adapter_factory=factory)
            return code, out.getvalue()
        def forbid(_):
            raise AssertionError('cached command built an adapter')
        for op in (['slots', '--cached'], ['report', '--cached'], ['list']):
            code, text = run(*op, '--json', factory=forbid)
            data = json.loads(text)
            self.assertEqual((code, data['gpu_quota']['availability']), (0, 'exhausted'))
            self.assertEqual(data['accounts'][0]['gpu_quota'], data['gpu_quota'])
            code, text = run(*op, factory=forbid)
            self.assertIn('GPU quota exhausted (fresh, source GetAcceleratorQuotaStatistics', text)
            self.assertIn('remaining 0.00h', text)
        provider = Provider()
        code, text = run('refresh', '--json', factory=lambda _: provider)
        self.assertEqual((code, provider.quota_calls, json.loads(text)['gpu_quota']['availability']), (0, 0, 'exhausted'))
        provider.replies.append(LIVE)
        code, text = run('slots', '--quota', '--json', factory=lambda _: provider)
        data = json.loads(text)
        self.assertEqual((code, provider.quota_calls, data['quota']['queried']), (0, 1, True))
        self.assertEqual((data['gpu_quota']['availability'], data['gpu_quota']['total_seconds']), ('available', 108000.0))
        reopened = Store(self.root / 'db')
        self.assertEqual(reopened.gpu_quota(self.aid)['availability'], 'available')

    def test_concurrent_quota_queries_single_flight(self):
        self.provider.delay = .5
        self.provider.replies.extend([LIVE] * 6)
        barrier, results, errors = threading.Barrier(6), [], []
        def worker():
            barrier.wait()
            try:
                results.append(self.engine.quota(self.account)['queried'])
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads: t.start()
        for t in threads: t.join(30)
        self.assertEqual((errors, sorted(results), self.provider.quota_calls), ([], [False] * 5 + [True], 1))

    def test_account_isolation(self):
        b = str(uuid4())
        with closing(sqlite3.connect(self.store.db_path)) as db, db:
            db.execute('INSERT INTO accounts(account_id,username,canonical) VALUES(?,?,?)', (b, 'other', 'other'))
            db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)', [(b, 'cpu', 5), (b, 'gpu', 2)])
        other = {'account_id': b, 'username': 'other'}
        self.observe(body('108000s'))
        self.assertGated()
        self.submit('gpu', other)
        self.assertEqual(self.store.gpu_quota(b)['availability'], 'unknown')
        self.store.record_quota(b, parse_quota(LIVE))
        self.assertEqual(self.store.gpu_quota(self.aid)['availability'], 'exhausted')

    def test_quota_rejection_vs_rate_limit(self):
        def reject(message):
            return lambda run, stage: _classify({'error': message}, run['metadata']['id'], run['compute'])
        with patch.object(self.provider, 'push', side_effect=reject('GPU quota exceeded for this week')):
            row = self.submit('gpu')
        self.assertEqual((row['phase'], row['code']), ('REJECTED', 'GPU_QUOTA'))
        slots = self.store.slots(self.aid)
        self.assertIsNone(slots['provider_throttle'])
        self.assertEqual((slots['gpu_quota']['availability'], slots['gpu_quota']['source'],
                          slots['gpu_quota']['exhausted_by']['run_id'], slots['gpu']['gated']),
                         ('exhausted', 'SaveKernel', row['run_id'], False))
        self.assertGated()
        self.submit('cpu')  # quota is GPU-only
        self.clock.value = '2026-12-10T08:00:00.000001Z'  # a tie with the refusal fails closed
        self.observe(LIVE)  # a later provider observation supersedes the rejection
        self.submit('gpu')
        self.store.record_rate_limit(self.aid, 60)
        for compute in ('cpu', 'gpu'):  # rate limiting is account-wide and leaves quota untouched
            with self.assertRaises(RunnerError) as e:
                self.submit(compute)
            self.assertEqual(e.exception.code, 'RATE_LIMIT')
        self.assertEqual(self.store.gpu_quota(self.aid)['availability'], 'available')
        with self.assertRaises(RunnerError) as e:
            self.engine.quota(self.account)  # no quota read during backoff, nothing recorded
        self.assertEqual((e.exception.code, self.store.gpu_quota(self.aid)['last_read_error']), ('RATE_LIMIT', None))

    # Final release verification: quota semantics and recovery edge cases.

    def test_reserved_is_reported_separately_and_long_durations_exact(self):
        reply = {'quotaRefreshTime': '2026-12-12T00:00:00.123456789+07:00',
                 'gpuQuota': {'timeUsed': '172800.5s', 'timeReserved': '90000s', 'totalTimeAllowed': '259200s',
                              'minimumTimeAllowed': '108000s'}}
        snap = self.observe(reply)
        self.assertEqual((snap['total_seconds'], snap['used_seconds'], snap['reserved_seconds'], snap['minimum_seconds'],
                          snap['refresh_at']), (259200.0, 172800.5, 90000.0, 108000.0, '2026-12-11T17:00:00.123456Z'))
        # remaining is total - used only; reserved is exposed, never subtracted or added.
        self.assertEqual((snap['remaining_seconds'], snap['availability']), (86399.5, 'available'))
        self.provider.replies.append(body('108000s'))
        snap = self.engine.quota(self.account)
        self.provider.replies.append({'quotaRefreshTime': '2026-12-12T00:00:00Z', 'gpuQuota': {
            'timeUsed': '108000s', 'timeReserved': '3600s', 'totalTimeAllowed': '108000s'}})
        snap = self.engine.quota(self.account)
        self.assertEqual((snap['availability'], snap['remaining_seconds'], snap['reserved_seconds']), ('exhausted', 0.0, 3600.0))

    def test_failed_recheck_is_retried_later_and_recovery_proceeds(self):
        self.observe(body('108000s'))
        self.clock.value = REFRESH
        self.provider.replies.append(RunnerError('REMOTE_SERVICE', 'down', 7))
        self.assertGated()
        self.clock.value = '2026-12-12T00:04:59.999999Z'
        self.assertGated()  # bounded: no second read within QUOTA_FRESH_SECONDS of a failure
        self.assertEqual(self.provider.quota_calls, 2)
        self.clock.value = '2026-12-12T00:05:00.000000Z'
        self.assertTrue(self.store.gpu_quota(self.aid)['recheck_due'])
        self.provider.replies.append(body('0s', refresh='2026-12-19T00:00:00Z'))
        self.submit('gpu')
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((self.provider.quota_calls, self.provider.sends, q['availability'], q['last_read_error']),
                         (3, ['gpu'], 'available', None))

    def test_still_exhausted_after_refresh_waits_for_next_provider_boundary(self):
        self.observe(body('108000s'))
        self.clock.value = REFRESH
        self.provider.replies.append(body('108000s', refresh='2026-12-19T00:00:00Z'))
        self.assertGated()
        self.clock.value = '2026-12-15T00:00:00.000000Z'
        self.assertGated()
        self.assertEqual(self.provider.quota_calls, 2)  # no polling inside the new window
        self.clock.value = '2026-12-19T00:00:00.000000Z'
        self.provider.replies.append(body('0s', refresh='2026-12-26T00:00:00Z'))
        self.submit('gpu')
        self.assertEqual((self.provider.quota_calls, self.provider.sends), (3, ['gpu']))

    def test_absent_refresh_time_never_auto_rechecks(self):
        self.observe(body('108000s', refresh=None))
        self.clock.value = '2027-12-10T00:00:00.000000Z'
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((q['availability'], q['refresh_at'], q['refresh_due'], q['recheck_due']),
                         ('exhausted', None, False, False))
        self.assertGated()
        self.assertEqual(self.provider.quota_calls, 1)  # local time alone never restores quota
        self.observe(body('0s', refresh=None))  # explicit read confirms replenishment
        self.submit('gpu')

    def test_outdated_window_cannot_overwrite_newer_evidence(self):
        self.observe(body('108000s', refresh='2026-12-19T00:00:00Z'))
        self.provider.replies.append(body('0s', refresh='2026-12-12T00:00:00Z'))  # earlier window
        with self.assertRaises(RunnerError) as e:
            self.engine.quota(self.account)
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((e.exception.code, q['availability'], q['refresh_at'], q['used_seconds'], q['last_read_error']['code']),
                         ('OUTDATED_QUOTA', 'exhausted', '2026-12-19T00:00:00.000000Z', 108000.0, 'OUTDATED_QUOTA'))
        self.assertGated()

    def test_read_requested_before_savekernel_refusal_cannot_clear_it(self):
        def refused_during_read():
            self.provider.during_read = None
            self.clock.value = '2026-12-10T08:00:01.000000Z'
            reject = lambda run, stage: _classify({'error': 'GPU quota exceeded'}, run['metadata']['id'], run['compute'])
            with patch.object(self.provider, 'push', side_effect=reject):
                self.assertEqual(self.submit('gpu')['code'], 'GPU_QUOTA')
            self.clock.value = '2026-12-10T08:00:02.000000Z'
        self.provider.during_read = refused_during_read
        self.provider.replies.append(LIVE)  # reflects the account before the refusal
        snap = self.engine.quota(self.account)
        self.assertEqual((snap['availability'], snap['source']), ('exhausted', 'SaveKernel'))
        self.assertGated()
        self.clock.value = '2026-12-10T08:00:03.000000Z'
        self.observe(LIVE)  # requested after the refusal: newer provider evidence wins
        self.submit('gpu')

    def test_simultaneous_rechecks_share_one_provider_read(self):
        self.observe(body('108000s'))
        self.clock.value = REFRESH
        self.provider.delay = .5
        self.provider.replies.extend([body('0s', refresh='2026-12-19T00:00:00Z')] * 6)
        barrier, errors = threading.Barrier(6), []
        def worker():
            barrier.wait()
            try:
                self.engine._gpu_quota_gate(self.account, self.provider)
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads: t.start()
        for t in threads: t.join(30)
        self.assertEqual((errors, self.provider.quota_calls, self.store.gpu_quota(self.aid)['availability']),
                         ([], 2, 'available'))

    def test_retry_after_defers_recheck_without_recording_a_failure(self):
        self.observe(body('108000s'))
        self.clock.value = REFRESH
        self.store.record_rate_limit(self.aid, 60)
        with self.assertRaises(RunnerError) as e:
            self.submit('gpu')
        q = self.store.gpu_quota(self.aid)
        self.assertEqual((e.exception.code, self.provider.quota_calls, q['last_read_error'], q['recheck_due']),
                         ('RATE_LIMIT', 1, None, True))
        self.clock.value = '2026-12-12T00:01:00.000000Z'
        self.provider.replies.append(body('0s', refresh='2026-12-19T00:00:00Z'))
        self.submit('gpu')
        self.assertEqual((self.provider.quota_calls, self.provider.sends), (2, ['gpu']))


if __name__ == '__main__':
    unittest.main()
