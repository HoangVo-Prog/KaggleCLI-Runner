"""Offline generated-client wire contract tests; the HTTP adapter never opens a socket."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import requests
from kaggle_runner.errors import RunnerError
from kaggle_runner.kaggle import Adapter, _classify


class AdapterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.owner = 'sample'
        self.ref = 'sample/run-test'
        self.adapter = Adapter(dict(username=self.owner, account_id='a'))
        self.meta = dict(id=self.ref, title='run-test', language='python', kernel_type='script',
                         code_file='work.py', is_private=False, enable_gpu=False, enable_internet=True,
                         enable_tpu=False, dataset_sources=['a/b'], model_sources=['a/b/c/d/1'])
        self.run = dict(metadata=self.meta, compute='CPU', expected_slug='run-test', account_id='a')
        (self.folder/'work.py').write_text('pass\n', encoding='utf-8')
        self.calls = []
        self.replies = [(200, {'active': True, 'username': self.owner.upper()})]
        env = patch.dict(os.environ, {'SystemRoot': os.environ.get('SystemRoot', r'C:\Windows'),
                                     'KAGGLE_API_TOKEN': 'synthetic-one', 'KAGGLE_USERNAME': 'wrong',
                                     'KAGGLE_API_ENVIRONMENT': 'TEST', 'HTTPS_PROXY': 'https://invalid'}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        def send(adapter, request, **kwargs):
            self.calls.append((request, kwargs))
            self.assertFalse(kwargs['proxies'])
            self.assertEqual(adapter.max_retries.total, 0)
            status, payload = self.replies.pop(0)
            response = requests.Response()
            response.url = request.url
            response.status_code = status
            response._content = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
            response._content_consumed = True
            if status == 307:
                response.headers['Location'] = 'https://invalid.invalid/redirect'
            return response
        p = patch('requests.adapters.HTTPAdapter.send', send)
        p.start()
        self.addCleanup(p.stop)

    def test_no_auth_on_import_across_processes(self):
        code = ("import sys; from kaggle_runner.kaggle import Adapter; "
                "Adapter({'username':'x','account_id':'x'}); "
                "assert not {'kaggle','kagglesdk'}.intersection(sys.modules)")
        result = subprocess.run([sys.executable, '-c', code], env={**os.environ, 'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')}, capture_output=True)
        self.assertEqual(result.returncode, 0)

    def test_two_verified_processes_never_switch_principals(self):
        code = '''
import os, sys, json, requests
from unittest.mock import patch
from kaggle_runner.kaggle import Adapter
owner = sys.argv[1]
expected = 'Bearer synthetic-' + owner
calls = []
def fake(adapter, req, **options):
    assert req.headers['Authorization'] == expected and not options['proxies']
    assert req.url.startswith('https://api.kaggle.com/v1/')
    calls.append(req.url.rsplit('/', 1)[-1])
    r = requests.Response(); r.status_code = 200; r.url = req.url
    r._content = json.dumps({'username':owner,'active':True} if len(calls)==1 else {'status':'RUNNING'}).encode(); r._content_consumed = True
    return r
with patch('requests.adapters.HTTPAdapter.send', fake):
    a = Adapter(dict(username=owner,account_id=owner)); a.verify()
    os.environ['KAGGLE_API_TOKEN'] = 'other'
    assert a.status(dict(expected_slug='run-a',ref=owner+'/run-a',version=1)) == 'RUNNING'
assert calls == ['IntrospectToken','GetKernelSessionStatus'] and 'kaggle' not in sys.modules
'''
        processes = [subprocess.Popen([sys.executable, '-c', code, owner], env={**os.environ,
                     'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src'),
                     'KAGGLE_API_TOKEN':'synthetic-'+owner}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for owner in ('first', 'second')]
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual((process.returncode, stdout, stderr), (0, b'', b''))

    def test_no_ambient_or_fallback(self):
        self.replies[0][1]['username'] = 'wrong'
        with self.assertRaisesRegex(RunnerError, 'Principal mismatch'):
            self.adapter.push(self.run, self.folder)
        del os.environ['KAGGLE_API_TOKEN']
        with self.assertRaises(RunnerError):
            self.adapter.verify()
        self.assertEqual(len(self.calls), 1)

    def test_public_gpu_notebook_bound_to_verified_token(self):
        self.adapter.verify()
        os.environ['KAGGLE_API_TOKEN'] = 'synthetic-two'
        self.run.update(compute='GPU', timeout_seconds=300)
        self.meta.update(kernel_type='notebook', code_file='work.ipynb', enable_gpu=True, machine_shape='NvidiaTeslaT4')
        original = {'cells': [{'cell_type':'code', 'source':['1', '+2'], 'outputs':[1]}]}
        (self.folder/'work.ipynb').write_text(json.dumps(original))
        self.replies.append((200, dict(ref=self.ref, versionNumber=1, invalidDatasetSources=['private'], kernelId=42,
                                      url='https://www.kaggle.com/code/'+self.ref+'?signature=secret')))
        result = self.adapter.push(self.run, self.folder)
        self.assertEqual((result['phase'], result['kernel_id'], result['mismatch']), ('TRACKED',42,True))
        self.assertNotIn('signature', str(result))
        self.assertNotIn('private', str(result))
        self.assertEqual(len(self.calls), 2)
        req = self.calls[-1][0]
        self.assertEqual(req.url, 'https://api.kaggle.com/v1/kernels.KernelsApiService/SaveKernel')
        self.assertEqual(req.headers['Authorization'], 'Bearer synthetic-one')
        body = json.loads(req.body)
        for key, value in dict(isPrivate=False, enableGpu=True, enableInternet=True, enableTpu=False,
                               machineShape='NvidiaTeslaT4', sessionTimeoutSeconds=300, slug=self.ref,
                               datasetDataSources=['a/b'], modelDataSources=['a/b/c/d/1']).items():
            self.assertEqual(body[key], value)
        cell = json.loads(body['text'])['cells'][0]
        self.assertEqual((cell['source'], cell['outputs']), ('1+2', []))
        self.assertEqual(json.loads((self.folder/'work.ipynb').read_text()), original)

    def test_save_redirect_service_failure_and_malformed_uncertain(self):
        for status, reply in [(307, {}), (500, {}), (200, b'not JSON'), (200, {'ref':'other/slug','versionNumber':1})]:
            self.adapter.verify()
            before = len(self.calls)
            self.replies.append((status, reply))
            self.assertEqual(self.adapter.push(self.run, self.folder)['phase'], 'UNCERTAIN')
            self.assertEqual(len(self.calls), before + 1)

    def test_classification(self):
        for resource in ('CPU','GPU'):
            error = 'Maximum batch '+resource+' session count of 5 reached.'
            r = _classify({'error':error}, self.ref, resource)
            self.assertEqual((r['phase'], r['code']), ('REJECTED', 'CAPACITY_'+resource))
            self.assertEqual(_classify({'error':error,'versionNumber':2}, self.ref, resource)['phase'], 'UNCERTAIN')
        self.replies.append((429, {}))
        self.assertEqual(self.adapter.push(self.run, self.folder)['code'], 'RATE_LIMIT')

    def test_exact_version_reads_and_output(self):
        self.run.update(ref=self.ref, version=3)
        url = 'https://storage.googleapis.com/b/file?secret=signed'
        self.replies.extend([(200, {'status':'COMPLETE'}), (200, {'log':'remote log'}),
                             (200, {'files':[{'fileName':'d/x.bin','url':url}], 'nextPageToken':'next'}),
                             (200, b'data'), (200, {'files':[]})])
        self.assertEqual(self.adapter.status(self.run), 'COMPLETE')
        self.assertEqual(self.adapter.logs(self.run), 'remote log')
        dest = self.folder/'out'
        manifest = self.adapter.output(self.run, dest)
        self.assertNotIn('signed', str(manifest))
        self.assertEqual((dest/'d/x.bin').read_bytes(), b'data')
        self.assertIn(hashlib.sha256(b'data').hexdigest(), str(manifest))
        for req, _ in self.calls[1:]:
            if req.method == 'POST':
                self.assertEqual(json.loads(req.body)['versionLabel'], 'v3')
            else:
                self.assertNotIn('Authorization', req.headers)
        self.assertEqual(json.loads(self.calls[-1][0].body)['pageToken'], 'next')

    def test_partial_collision_or_unsafe_download_never_published(self):
        self.run.update(ref=self.ref, version=1)
        url = 'https://storage.googleapis.com/b/file?secret=signed'
        for bad in ('File', '../escape', 'con.txt', 'file:ads', 'dir\\escape', 'end.', '/absolute', 'x//a'):
            self.replies.extend([(200, {'files':[{'fileName':'file','url':url},{'fileName':bad,'url':url}]}), (200,b'first')])
            with self.assertRaises(RunnerError):
                self.adapter.output(self.run, self.folder/'out')
            self.assertFalse((self.folder/'out').exists())
        self.replies.extend([(200, {'files':[{'fileName':'ok','url':url}]}), (403, b'signed error')])
        with self.assertRaises(RunnerError) as caught:
            self.adapter.output(self.run, self.folder/'out')
        self.assertNotIn('signed', str(caught.exception))
        self.assertFalse((self.folder/'out').exists())

    def test_recovery_requires_unique_candidate_code_and_settings(self):
        remote = dict(currentVersionNumber=1, id=1, ref=self.ref, title='run-test', kernelType='script',
                      language='python', isPrivate=False, enableGpu=False, enableInternet=True, enableTpu=False,
                      datasetDataSources=['a/b'], modelDataSources=['a/b/c/d/1'])
        self.replies.append((200, {'metadata':remote | {'currentVersionNumber':2}}))
        self.assertIsNone(self.adapter.reconcile(self.run, self.folder))
        for text in ('other\n', 'pass\n'):
            self.replies.extend([(200, {'metadata':remote}), (200, {'metadata':remote, 'blob':{'slug':'run-test','source':text}})])
            result = self.adapter.reconcile(self.run, self.folder)
            self.assertEqual(result is not None, text == 'pass\n')
            self.assertEqual(json.loads(self.calls[-1][0].body)['versionLabel'], 'v1')
