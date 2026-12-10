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
