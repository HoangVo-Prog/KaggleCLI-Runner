"""Drive all twelve public commands through CLI.main with a synthetic provider."""
import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from kaggle_runner.cli import main


class CommandRoundTrip(unittest.TestCase):
    def test_complete_cli_journey(self):
        class Provider:
            def verify(self):
                pass

            def push(self, run, stage):
                self.ref = run['metadata']['id']
                return {'phase': 'TRACKED', 'ref': self.ref, 'version': 7}

            def status(self, run):
                assert (run['ref'], run['version']) == (self.ref, 7)
                return 'COMPLETE'

            def logs(self, run):
                assert run['version'] == 7
                return ''

            def output(self, run, path):
                assert run['version'] == 7
                path.mkdir()
                return []

        api = Provider()
        with tempfile.TemporaryDirectory() as tmp, patch('socket.socket.connect', side_effect=AssertionError('network')):
            root = Path(tmp) / 'ledger'
            script = Path(tmp) / 'train.py'
            script.write_bytes(b'pass\n')

            def invoke(*args):
                out = StringIO()
                with redirect_stdout(out):
                    exit_code = main([*map(str, args), '--json'], root=root, adapter_factory=lambda _: api)
                data = json.loads(out.getvalue())
                self.assertEqual(exit_code, 0, data)
                return data

            invoke('configure', '--owner', 'example')
            invoke('auth', 'check')
            self.assertEqual(invoke('validate', script, '--compute', 'cpu')['input']['sha256'],
                             hashlib.sha256(script.read_bytes()).hexdigest())
            rid = invoke('submit', script, '--compute', 'cpu')['run_id']
            self.assertEqual(invoke('slots', '--cached')['cpu']['held'], 1)
            self.assertEqual(invoke('list')['runs'][0]['run_id'], rid)
            self.assertEqual(invoke('status', rid, '--cached')['run']['version'], 7)
            self.assertEqual(invoke('refresh', rid)['run']['phase'], 'FINISHED')
            destination = Path(tmp) / 'saved.log'
            invoke('logs', rid, '--out', destination)
            self.assertEqual(destination.read_bytes(), b'')
            self.assertEqual(invoke('output', rid, '--out', Path(tmp)/'results')['retrieval']['files'], [])
            self.assertEqual(invoke('recover', rid)['recovery']['phase'], 'FINISHED')
            report = invoke('report', '--cached')
            self.assertEqual(report['history_counts']['completed'], 1)
            self.assertEqual(report['total']['held'], 0)
            self.assertEqual(set(report['runs'][0]['artifacts']), {'logs', 'output'})


class DownloadCommandTests(unittest.TestCase):
    def test_download_separates_logs_and_output_files_and_handles_filters_and_errors(self):
        from kaggle_runner.errors import RunnerError

        class BatchProvider:
            def __init__(self):
                self.verifies = 0
                self.seq = 0
                self.fail_logs_for = set()

            def verify(self):
                self.verifies += 1

            def push(self, run, stage):
                self.seq += 1
                return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': self.seq}

            def status(self, run):
                return 'COMPLETE'

            def logs(self, run):
                if run['run_id'] in self.fail_logs_for:
                    raise RunnerError('LOG_ABSENT', 'Log absent', 7)
                return f"log for {run['run_id']} v{run['version']}\n"

            def output(self, run, path):
                if path.exists():
                    raise RunnerError('FRESH_DESTINATION_REQUIRED', 'Destination exists', 7)
                path.mkdir(parents=True)
                (path / 'nested').mkdir()
                data = f"data-{run['run_id']}".encode('utf-8')
                target = path / 'nested' / 'result.txt'
                target.write_bytes(data)
                return {'files': [{'path': 'nested/result.txt', 'size': len(data),
                                   'sha256': hashlib.sha256(data).hexdigest()}], 'count': 1}

        api = BatchProvider()
        with tempfile.TemporaryDirectory() as tmp, patch('socket.socket.connect', side_effect=AssertionError('network')):
            root = Path(tmp) / 'ledger'
            s1 = Path(tmp) / 'cpu1.py'
            s2 = Path(tmp) / 'gpu1.py'
            s1.write_bytes(b'x = 1\n')
            s2.write_bytes(b'x = 2\n')

            def invoke(*args, expected=0):
                out = StringIO()
                with redirect_stdout(out):
                    exit_code = main([*map(str, args), '--json'], root=root, adapter_factory=lambda _: api)
                data = json.loads(out.getvalue())
                self.assertEqual(exit_code, expected, data)
                return data

            invoke('configure', '--owner', 'example')
            # Empty --all download makes no network calls
            empty = invoke('download', '--all', '--out', Path(tmp) / 'empty')
            self.assertEqual(empty['summary']['requested'], 0)
            self.assertEqual(api.verifies, 0)

            r1 = invoke('submit', s1, '--compute', 'cpu', '--key', 'k-cpu')['run_id']
            r2 = invoke('submit', s2, '--compute', 'gpu', '--key', 'k-gpu')['run_id']
            api.verifies = 0

            # Multi-run --type all separates logs/ and outputs/ with single verify()
            all_dir = Path(tmp) / 'all_out'
            res_all = invoke('download', r1, r2, '--out', all_dir)
            self.assertEqual(api.verifies, 1)
            self.assertEqual(res_all['summary'], {
                'requested': 2, 'logs_downloaded': 2, 'outputs_downloaded': 2, 'files_downloaded': 2, 'failed': 0,
            })
            self.assertTrue((all_dir / 'logs' / f'{r1}.log').is_file())
            self.assertTrue((all_dir / 'logs' / f'{r2}.log').is_file())
            self.assertTrue((all_dir / 'outputs' / r1 / 'nested' / 'result.txt').is_file())
            self.assertTrue((all_dir / 'outputs' / r2 / 'nested' / 'result.txt').is_file())

            # Re-downloading r1 into the same --out fails safely without overwriting
            dup = invoke('download', r1, '--out', all_dir, expected=7)
            self.assertEqual(dup['reason_code'], 'FRESH_DESTINATION_REQUIRED')
            self.assertIn(f'log for {r1}', (all_dir / 'logs' / f'{r1}.log').read_text(encoding='utf-8'))

            # Incremental new run into the same --out succeeds
            s3 = Path(tmp) / 'cpu2.py'
            s3.write_bytes(b'x = 3\n')
            r3 = invoke('submit', s3, '--compute', 'cpu', '--key', 'k-cpu-2')['run_id']
            inc = invoke('download', '--key', 'k-cpu-2', '--out', all_dir)
            self.assertEqual(inc['summary']['logs_downloaded'], 1)
            self.assertTrue((all_dir / 'logs' / f'{r3}.log').is_file())
            self.assertTrue((all_dir / 'outputs' / r3 / 'nested' / 'result.txt').is_file())

            # --type logs creates only logs/
            logs_dir = Path(tmp) / 'only_logs'
            res_logs = invoke('download', '--key', 'k-cpu', '--key', 'k-gpu', '--type', 'logs', '--out', logs_dir)
            self.assertEqual(res_logs['summary']['logs_downloaded'], 2)
            self.assertEqual(res_logs['summary']['outputs_downloaded'], 0)
            self.assertTrue((logs_dir / 'logs' / f'{r1}.log').is_file())
            self.assertFalse((logs_dir / 'outputs').exists())

            # --type files + --compute filter creates only outputs/
            files_dir = Path(tmp) / 'only_files'
            res_files = invoke('download', '--compute', 'gpu', '--limit', '5', '--type', 'files', '--out', files_dir)
            self.assertEqual(res_files['summary'], {
                'requested': 1, 'logs_downloaded': 0, 'outputs_downloaded': 1, 'files_downloaded': 1, 'failed': 0,
            })
            self.assertFalse((files_dir / 'logs').exists())
            self.assertTrue((files_dir / 'outputs' / r2 / 'nested' / 'result.txt').is_file())

            # Mutual exclusion / missing selector validation
            invoke('download', r1, '--all', '--out', Path(tmp) / 'bad1', expected=2)
            invoke('download', '--out', Path(tmp) / 'bad2', expected=2)

            # Partial failure saves healthy run while returning exit 7
            api.fail_logs_for.add(r1)
            part_dir = Path(tmp) / 'partial_out'
            partial = invoke('download', r1, r2, '--out', part_dir, expected=7)
            self.assertTrue(partial['partial'])
            self.assertEqual(partial['summary']['logs_downloaded'], 1)
            self.assertEqual(partial['summary']['outputs_downloaded'], 2)
            self.assertEqual(partial['summary']['failed'], 1)
            self.assertFalse((part_dir / 'logs' / f'{r1}.log').exists())
            self.assertTrue((part_dir / 'logs' / f'{r2}.log').is_file())
            self.assertTrue((part_dir / 'outputs' / r1 / 'nested' / 'result.txt').is_file())
