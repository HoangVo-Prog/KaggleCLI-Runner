"""Offline public CLI and reporting contract, against persistent temporary ledgers."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from kaggle_runner.cli import default_root, main
from kaggle_runner.errors import RunnerError


class Provider:
    def __init__(self):
        self.saves = []
        self.reads = []
        self.states = {}

    def verify(self):
        return None

    def push(self, run, stage):
        self.saves.append(run['run_id'])
        ref = run['metadata']['id']
        return {'phase': 'TRACKED', 'ref': ref, 'url': 'https://www.kaggle.com/code/' + ref, 'version': 1}

    def status(self, run):
        rid = run['run_id']
        self.reads.append(rid)
        value = self.states.get(rid, 'QUEUED')
        if isinstance(value, RunnerError):
            raise value
        return value


class RunnerCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'ledger'
        self.source = Path(tmp.name) / 'train.py'
        self.source.write_text("raise AssertionError('not executed locally')", encoding='utf-8')
        self.api = Provider()
        self.factory = lambda account: self.api
        # A regression cannot contact a real server, even if adapter wiring changes.
        block = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        block.start()
        self.addCleanup(block.stop)

    def call(self, *args, expected=0, offline=False):
        def forbidden(account):
            self.fail('Unexpected adapter construction')
        out = StringIO()
        with redirect_stdout(out):
            code = main([*(str(x) for x in args), '--json'], root=self.root,
                        adapter_factory=forbidden if offline else self.factory)
        data = json.loads(out.getvalue())
        self.assertEqual(code, expected, data)
        self.assertEqual(data['success'], expected == 0)
        self.assertEqual(data['schema_version'], 1)
        return data

    def configure(self):
        return self.call('configure', '--owner', 'example', offline=True)

    def submit(self, compute, *extra):
        return self.call('submit', self.source, '--compute', compute, *extra)['run_id']

    def test_validation_offline_and_safe_bad_arguments(self):
        data = self.call('validate', self.source, '--compute', 'cpu', offline=True)
        self.assertNotIn('body', data['input'])
        self.assertNotIn('not executed locally', json.dumps(data))
        self.assertFalse(self.root.exists())
        err = self.call('validate', self.source, '--compute', 'accidental-private-string', expected=2)
        self.assertNotIn('accidental-private-string', json.dumps(err))

    def test_cached_restart_slots_and_status_by_key(self):
        self.configure()
        rid = self.submit('gpu', '--key', 'one')
        slots = self.call('slots', '--cached', '--details', offline=True)
        self.assertEqual(slots['cpu']['local_free'], 5)
        self.assertEqual(slots['gpu']['occupied'], 1)
        self.assertEqual(slots['total']['local_free'], 6)
        status = self.call('status', '--key', 'one', '--cached', offline=True)
        self.assertEqual(status['run_id'], rid)
        self.assertEqual(status['run']['phase'], 'TRACKED')
        self.assertEqual(self.call('list', offline=True)['runs'][0]['run_id'], rid)
        self.assertEqual(self.call('submit', self.source, '--compute', 'gpu', '--key', 'one', offline=True)['run_id'], rid)

    def test_report_filters_details_not_utilization_or_refresh(self):
        self.configure()
        cpu = self.submit('cpu')
        gpu = self.submit('gpu')
        self.api.reads.clear()
        self.api.states[cpu] = 'ERROR'
        self.api.states[gpu] = 'RUNNING'
        report = self.call('report', '--compute', 'gpu', '--limit', '0')
        self.assertCountEqual(self.api.reads, [cpu, gpu])
        self.assertEqual(report['matching_count'], 1)
        self.assertEqual(report['displayed_count'], 0)
        self.assertEqual(report['runs'], [])
        self.assertEqual(report['cpu']['occupied'], 0)
        self.assertEqual(report['gpu']['occupied'], 1)
        self.assertEqual(report['history_counts']['running'], 1)
        prior = self.call('report', '--cached', '--until', '2000-01-01T00:00:00Z', offline=True)
        self.assertEqual(prior['matching_count'], 0)
        self.assertEqual(prior['total']['occupied'], 1)
        self.assertEqual(self.call('status', cpu, offline=True)['run']['phase'], 'FINISHED')

    def test_half_open_history_and_accepted_ever_overlap(self):
        self.configure()
        first = self.submit('cpu')
        second = self.submit('gpu')
        self.api.states[first] = 'COMPLETE'
        self.api.states[second] = 'ERROR'
        report = self.call('report')
        self.assertEqual([r['run_id'] for r in report['runs']], [second, first])
        self.assertEqual(report['history_counts']['accepted_ever'], 2)
        self.assertEqual(report['history_counts']['completed'], 1)
        self.assertEqual(report['history_counts']['failed_execution'], 1)
        for row in report['runs']:
            self.assertIsNotNone(row['accepted_at'])
            self.assertIsNone(row['duration_seconds'])
            self.assertIsNone(row['started_at'])
            self.assertIsNone(row['ended_at'])
        boundary = report['runs'][0]['created_at']
        before = self.call('report', '--cached', '--until', boundary, offline=True)
        after = self.call('report', '--cached', '--since', boundary, offline=True)
        self.assertEqual([r['run_id'] for r in before['runs']], [first])
        self.assertEqual([r['run_id'] for r in after['runs']], [second])

    def test_report_partial_and_cached_last_good(self):
        self.configure()
        gpu = self.submit('gpu')
        self.call('refresh', gpu)
        self.api.states[gpu] = RunnerError('AUTH_FAILED', 'Synthetic auth failure', 3)
        report = self.call('report', expected=3)
        self.assertTrue(report['partial'])
        self.assertEqual(report['accounts'][0]['errors'][0]['run_id'], gpu)
        self.assertEqual(report['total']['occupied'], 1)
        cached = self.call('report', '--cached', offline=True)
        self.assertFalse(cached['partial'])
        self.assertEqual(cached['history_counts']['queued'], 1)

    def test_report_ref_only_and_timestamp_provenance(self):
        self.configure()
        with patch.object(self.api, 'push', side_effect=lambda r, s: {
                'phase': 'TRACKED', 'version': 2, 'ref': r['metadata']['id']}):
            rid = self.submit('cpu')
        report = self.call('report', '--cached', offline=True)
        row = report['runs'][0]
        self.assertEqual(row['run_id'], rid)
        self.assertEqual(row['url'], 'https://www.kaggle.com/code/' + row['ref'])
        self.assertIsNone(row['provider_url'])
        self.assertEqual(row['observation_freshness'], 'never_observed')
        self.assertEqual(row['attributed_at'], row['accepted_at'])
        self.assertIsNone(row['provider_accepted_at'])
        self.assertIsNone(row['duration_seconds'])
        self.assertEqual(row['timing_provenance'], 'no_exact_execution_endpoints')
        for key in ('queued', 'running', 'completed', 'failed_execution', 'not_sent',
                    'reserved', 'dispatching', 'uncertain', 'operator_resolved', 'rejected'):
            self.assertEqual(report['history_counts'][key], 0)
        self.api.states[rid] = 'QUEUED'
        self.call('refresh', rid)
        row = self.call('status', rid, '--cached', offline=True)['run']
        self.assertEqual(row['observation_freshness'], 'last_known')
        self.api.states[rid] = RunnerError('REMOTE_SERVICE', 'unavailable', 7)
        row = self.call('status', rid, expected=7)['run']
        self.assertEqual(row['observation_freshness'], 'stale_after_read_error')
        self.assertEqual(row['status'], 'QUEUED')

    def test_pause_and_resume_are_pool_scoped(self):
        self.configure()
        fence = self.call('recover', '--pause', 'gpu', '--reason', 'manual review', offline=True)['recovery']
        pools = self.call('slots', '--cached', offline=True)
        self.assertEqual(pools['gpu']['paused'], fence['fenced_at'])
        self.assertIsNone(pools['cpu']['paused'])
        self.call('recover', '--resume', 'gpu', '--fenced-at', fence['fenced_at'], '--evidence-at',
                  datetime.now(timezone.utc).isoformat(), '--evidence', 'UI confirmed drained', offline=True)
        self.assertIsNone(self.call('slots', '--cached', offline=True)['gpu']['paused'])

    def test_submission_reason_and_exit_match_stored_receipt(self):
        self.configure()
        with patch.object(self.api, 'push', return_value={'phase': 'REJECTED', 'code': 'CAPACITY_CPU'}):
            refused = self.call('submit', self.source, '--compute', 'cpu', '--key', 'refused', expected=4)
        replay = self.call('submit', self.source, '--compute', 'cpu', '--key', 'refused', expected=4, offline=True)
        self.assertEqual(replay['run_id'], refused['run_id'])
        self.assertEqual(replay['reason_code'], 'CAPACITY_CPU')
        self.assertTrue(self.call('slots', '--cached', offline=True)['cpu']['gated'])
        self.assertEqual(self.call('status', replay['run_id'], '--cached', offline=True)['run']['phase'], 'REJECTED')

    def test_text_includes_both_pools_and_combined_summary(self):
        self.configure()
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(['report', '--cached'], root=self.root), 0)
        for text in ('CPU 0/5 occupied', 'GPU 0/2 occupied', 'TOTAL 0/7 occupied', 'Cached ledger'):
            self.assertIn(text, out.getvalue())

    def test_default_root_windows_and_posix(self):
        abs_dir = str(self.root.parent)
        rel_dir = 'relative-dir'
        with patch.dict(os.environ, {'LOCALAPPDATA': abs_dir}, clear=True):
            self.assertEqual(default_root('nt'), Path(abs_dir) / 'KaggleCLI-Runner')
        for bad in ({}, {'LOCALAPPDATA': ''}, {'LOCALAPPDATA': rel_dir}):
            with patch.dict(os.environ, bad, clear=True), self.assertRaises(RunnerError) as ctx:
                default_root('nt')
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ('STORAGE_ROOT', 10))
        with patch.dict(os.environ, {'XDG_DATA_HOME': abs_dir, 'HOME': rel_dir}, clear=True):
            self.assertEqual(default_root('posix'), Path(abs_dir) / 'kaggle-cli-runner')
        with patch.dict(os.environ, {'XDG_DATA_HOME': '', 'HOME': abs_dir}, clear=True):
            self.assertEqual(default_root('posix'), Path(abs_dir) / '.local' / 'share' / 'kaggle-cli-runner')
        for bad in ({}, {'XDG_DATA_HOME': rel_dir, 'HOME': abs_dir}, {'HOME': rel_dir}):
            with patch.dict(os.environ, bad, clear=True), self.assertRaises(RunnerError) as ctx:
                default_root('posix')
            self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ('STORAGE_ROOT', 10))
