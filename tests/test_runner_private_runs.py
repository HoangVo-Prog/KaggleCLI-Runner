"""Private runs: `submit --api` is the only path to is_private=true, and it is verified end to end."""
from contextlib import redirect_stdout
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import requests

from kaggle_runner.cli import main
from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.kaggle import Adapter
from test_runner_api_datasets import SECRET, FakeAdapter, Fixture, World


class RunWorld(World):
    """Dataset service plus a kernel service."""
    def __init__(self):
        super().__init__()
        self.pushes, self.deleted_kernels = [], []
        self.kernel_private = True  # what GetKernel reports after acceptance
        self.visibility_error = None

    def adapter(self, account):
        return RunAdapter(self, account)


class RunAdapter(FakeAdapter):
    def push(self, run, folder):
        assert run['metadata']['id'].lower().startswith(self.user + '/')
        self.w.pushes.append({'account': self.user, 'metadata': run['metadata'], 'api_dataset': run.get('api_dataset')})
        return {'phase': 'TRACKED', 'ref': run['metadata']['id'], 'version': 1, 'code': 'ACCEPTED'}

    def status(self, run):
        return 'RUNNING'

    def reconcile(self, run, folder):
        return None

    def kernel_visibility(self, run):
        if self.w.visibility_error:
            raise RunnerError(self.w.visibility_error, 'Remote service', 7)
        return self.w.kernel_private

    def delete(self, run):
        self.w.deleted_kernels.append(run['run_id'])
        return {'deleted': True}


class PrivateRuns(Fixture):
    def setUp(self):
        super().setUp()
        self.world = RunWorld()
        self.job = self.tmp / 'job.py'
        self.job.write_bytes(b'import os\nprint(1)\n')

    def cli(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = main([*argv, '--json'], root=self.root, adapter_factory=self.world.adapter)
        text = out.getvalue()
        self.assertNotIn(SECRET, text)
        return code, json.loads(text)

    def submit_api(self, *extra, key='k1', source=None):
        return self.cli('submit', str(self.job), '--compute', 'cpu', '--api', source or str(self.keys),
                        '--key', key, '--timeout-seconds', '600', *extra)

    def test_files_mode_runs_private_on_the_dataset_account(self):
        self.store.update_account('alpha', cpu_limit=0)
        code, data = self.submit_api()
        self.assertEqual(code, 0, data)
        run, api = data['run'], data['api_dataset']
        self.assertEqual((run['visibility'], run['visibility_verified'], run['api_dataset']), ('private', True, api['ref']))
        self.assertEqual((data['account']['alias'], api['account_alias']), ('beta', 'beta'))
        [push] = self.world.pushes
        self.assertIs(push['metadata']['is_private'], True)
        self.assertIn(api['ref'], push['metadata']['dataset_sources'])
        self.assertEqual((push['account'], push['api_dataset']), ('beta', api['ref']))
        self.assertTrue(self.world.datasets[api['ref']]['private'])

    def test_url_mode_pins_to_owner_and_creates_nothing(self):
        self.world.datasets['gamma/team-keys'] = {'private': True, 'polls': 0, 'readers': {'gamma'}}
        code, data = self.submit_api(source='https://www.kaggle.com/datasets/gamma/team-keys')
        self.assertEqual((code, data['account']['alias'], data['run']['visibility']), (0, 'gamma', 'private'))
        self.assertEqual(self.creates(), [])

    def test_without_api_runs_stay_public_and_cannot_attach_key_datasets(self):
        code, data = self.cli('submit', str(self.job), '--compute', 'cpu', '--key', 'pub', '--timeout-seconds', '60')
        self.assertEqual((code, data['run']['visibility']), (0, 'public'))
        self.assertIs(self.world.pushes[0]['metadata']['is_private'], False)
        code, data = self.cli('api', 'add', str(self.keys), '--account', 'alpha')
        ref = data['api_dataset']['ref']
        code, data = self.cli('submit', str(self.job), '--compute', 'cpu', '--dataset', ref)
        self.assertEqual((code, data['reason_code'], data['next_action']['action']),
                         (2, 'SECRET_DATASET_REQUIRES_API', 'use_submit_api'))
        self.assertEqual(len(self.world.pushes), 1)

    def test_strict_arguments_fail_before_any_remote_call(self):
        cases = [
            (('submit', str(self.job), '--compute', 'cpu', '--api', str(self.keys), '--timeout-seconds', '60'), 'INVALID_INPUT'),
            (('submit', str(self.job), '--compute', 'cpu', '--api', str(self.keys), '--key', 'x'), 'INVALID_INPUT'),
            (('submit', str(self.job), '--compute', 'cpu', '--api', str(self.keys), '--key', 'x',
              '--timeout-seconds', '60', '--tag', 't'), 'INVALID_INPUT'),
            (('submit', str(self.job), '--compute', 'cpu', '--api', 'owner/slug', '--key', 'x',
              '--timeout-seconds', '60'), 'API_SOURCE_AMBIGUOUS'),
        ]
        for argv, reason in cases:
            with self.subTest(argv[-1]):
                code, data = self.cli(*argv)
                self.assertEqual((code, data['reason_code']), (2, reason))
        self.assertEqual((self.world.calls, self.world.pushes), ([], []))

    def test_api_dataset_cannot_also_be_passed_as_dataset(self):
        code, data = self.cli('api', 'add', str(self.keys), '--account', 'alpha')
        code, data = self.submit_api('--account', 'alpha', '--dataset', data['api_dataset']['ref'])
        self.assertEqual((code, data['reason_code']), (2, 'INVALID_INPUT'))
        self.assertEqual(self.world.pushes, [])

    def test_public_kernel_after_acceptance_is_deleted_with_exit_9(self):
        self.world.kernel_private = False
        code, data = self.submit_api('--account', 'alpha')
        self.assertEqual((code, data['reason_code'], data['next_action']['action']), (9, 'VISIBILITY_MISMATCH', 'rotate_keys'))
        self.assertEqual(self.world.deleted_kernels, [data['run_id']])
        run = self.store.get(data['run_id'])
        self.assertEqual((run['phase'], run['status']), ('FINISHED', 'CANCELLED'))

    def test_unreadable_visibility_is_reported_not_assumed(self):
        self.world.visibility_error = 'REMOTE_SERVICE'
        code, data = self.submit_api('--account', 'alpha')
        self.assertEqual((code, data['run']['visibility_verified']), (0, False))
        self.assertIn('VISIBILITY_UNVERIFIED', [e['event'] for e in self.store.audit(limit=50)])

    def test_keys_never_mix_public_and_private_runs(self):
        self.cli('submit', str(self.job), '--compute', 'cpu', '--account', 'alpha', '--key', 'shared',
                 '--timeout-seconds', '600')
        code, data = self.submit_api('--account', 'alpha', key='shared')
        self.assertEqual((code, data['reason_code']), (5, 'KEY_CONFLICT'))
        code, first = self.submit_api('--account', 'alpha', key='private-1')
        code, again = self.submit_api('--account', 'alpha', key='private-1')
        self.assertEqual((code, again['run_id']), (0, first['run_id']))
        self.assertEqual(sum(1 for p in self.world.pushes if p['metadata']['is_private']), 1)

    def test_resubmit_reverifies_the_api_dataset(self):
        code, data = self.submit_api('--account', 'alpha')
        ref = data['api_dataset']['ref']
        code, again = self.cli('cancel', '--key', 'k1', '--resubmit', '--reason', 'stuck')
        self.assertEqual(code, 0, again)
        self.assertEqual(again['resubmitted_run']['visibility'], 'private')
        self.assertEqual(len(self.world.pushes), 2)
        self.world.datasets[ref]['private'] = False  # keys leaked meanwhile
        code, data = self.cli('cancel', again['resubmitted_run']['run_id'], '--resubmit', '--reason', 'stuck')
        self.assertEqual((code, data['reason_code']), (9, 'SECRET_DATASET_NOT_PRIVATE'))
        self.assertEqual(len(self.world.pushes), 2)  # never resubmitted with exposed keys
        self.assertEqual(self.store.api_datasets()[0]['state'], 'EXPOSED')

    def test_api_dataset_in_use_cannot_be_removed(self):
        code, data = self.submit_api('--account', 'alpha')
        code, out = self.cli('api', 'remove', data['api_dataset']['ref'])
        self.assertEqual((code, out['reason_code']), (5, 'API_DATASET_IN_USE'))
        self.assertIn(data['api_dataset']['ref'], self.world.datasets)

    def test_validate_api_is_offline(self):
        code, data = self.cli('validate', str(self.job), '--compute', 'cpu', '--api', str(self.keys))
        self.assertEqual((code, data['input']['visibility'], data['input']['api']['mode']), (0, 'private', 'files'))
        self.assertEqual([f['name'] for f in data['input']['api']['files']], ['hf.txt', 'openai.json'])
        code, data = self.cli('validate', str(self.job), '--compute', 'cpu')
        self.assertEqual(data['input']['visibility'], 'public')
        self.assertEqual(self.world.calls, [])


class PrivateInputs(unittest.TestCase):
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.job = Path(tmp.name) / 'job.py'
        self.job.write_bytes(b'pass\n')

    def test_private_requires_exactly_its_api_dataset(self):
        for kwargs in ({'private': True}, {'api_dataset': 'a/b'}, {'private': True, 'api_dataset': 'bad ref'}):
            with self.subTest(kwargs), self.assertRaises(RunnerError):
                prepare(self.job, 'cpu', [], [], 60, **kwargs)
        public = prepare(self.job, 'cpu', [], [], 60)
        private = prepare(self.job, 'cpu', [], [], 60, private=True, api_dataset='Alpha/Keys')
        self.assertNotEqual(public['fingerprint'], private['fingerprint'])
        self.assertEqual((private['datasets'], private['api_dataset']), (['alpha/keys'], 'alpha/keys'))


class PrivateWire(unittest.TestCase):
    """Real Adapter: manifest invariants and the SaveKernel / GetKernel wire bodies."""
    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.calls, self.replies = [], [(200, {'active': True, 'username': 'sample'})]
        env = patch.dict(os.environ, {'SystemRoot': os.environ.get('SystemRoot', r'C:\Windows'),
                                     'KAGGLE_API_TOKEN': 'synthetic-one'}, clear=True)
        env.start()
        self.addCleanup(env.stop)

        def send(adapter, request, **kwargs):
            self.calls.append(request)
            status, payload = self.replies.pop(0)
            response = requests.Response()
            response.url, response.status_code = request.url, status
            response._content, response._content_consumed = json.dumps(payload).encode(), True
            return response
        p = patch('requests.adapters.HTTPAdapter.send', send)
        p.start()
        self.addCleanup(p.stop)
        self.adapter = Adapter(dict(username='sample', account_id='a'))
        self.body = b'print(1)\n'

    def run_for(self, private, api_dataset, sources):
        meta = dict(id='sample/run-test', title='run-test', language='python', kernel_type='script',
                    code_file='work.py', is_private=private, enable_gpu=False, enable_internet=True,
                    enable_tpu=False, dataset_sources=sources, model_sources=[])
        run = dict(metadata=meta, compute='CPU', expected_slug='run-test', account_id='a',
                   sha256=hashlib.sha256(self.body).hexdigest(), _snapshot_bytes=self.body)
        if api_dataset is not None:
            run['api_dataset'] = api_dataset
        return run

    def test_visibility_must_match_the_api_dataset_offline(self):
        for private, api, sources in ((True, None, ['sample/keys']), (False, 'sample/keys', ['sample/keys']),
                                      (True, 'sample/keys', []), (True, 'sample/keys', ['sample/other'])):
            with self.subTest((private, api, sources)):
                with self.assertRaises(RunnerError) as ctx:
                    self.adapter.push(self.run_for(private, api, sources), self.folder)
                self.assertEqual(ctx.exception.code, 'INVALID_MANIFEST')
        self.assertEqual(self.calls, [])

    def test_private_save_kernel_body_and_visibility_read(self):
        self.replies += [(200, {'ref': 'sample/run-test', 'versionNumber': 1}),
                         (200, {'metadata': {'ref': 'sample/run-test', 'isPrivate': True}}),
                         (200, {'metadata': {'ref': 'sample/run-test'}}),
                         (200, {'metadata': {'ref': 'sample/other', 'isPrivate': True}})]
        run = self.run_for(True, 'sample/keys', ['sample/keys'])
        self.assertEqual(self.adapter.push(run, self.folder)['phase'], 'TRACKED')
        body = json.loads(self.calls[-1].body)
        self.assertEqual((body['isPrivate'], body['datasetDataSources']), (True, ['sample/keys']))
        self.assertTrue(self.adapter.kernel_visibility(run))
        self.assertFalse(self.adapter.kernel_visibility(run))  # absent isPrivate is public
        with self.assertRaises(RunnerError):
            self.adapter.kernel_visibility(run)  # another kernel's metadata is never trusted


if __name__ == '__main__':
    unittest.main()
