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
        (self.folder/'work.py').write_bytes(b'pass\n')  # exact bytes; no CRLF translation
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
            status, payload, *headers = self.replies.pop(0)
            response = requests.Response()
            response.url = request.url
            response.status_code = status
            if headers:
                response.headers.update(headers[0])
            response._content = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
            response._content_consumed = True
            if status == 307:
                response.headers['Location'] = 'https://invalid.invalid/redirect'
            return response
        p = patch('requests.adapters.HTTPAdapter.send', send)
        p.start()
        self.addCleanup(p.stop)

    def push_snapshot(self):
        import hashlib
        body = (self.folder/self.meta['code_file']).read_bytes()
        return self.adapter.push({**self.run,'sha256':hashlib.sha256(body).hexdigest(),'_snapshot_bytes':body}, self.folder)

    def test_transport_sends_verified_bytes_after_snapshot_mutation(self):
        import hashlib
        body = b'print(123)\r\n'
        run = {**self.run, 'sha256':hashlib.sha256(body).hexdigest(), '_snapshot_bytes':body}
        (self.folder/'work.py').write_bytes(b'print(999)')
        self.replies.append((200, {'ref':self.ref, 'versionNumber':1}))
        self.assertEqual(self.adapter.push(run,self.folder)['phase'],'TRACKED')
        self.assertEqual(json.loads(self.calls[-1][0].body)['text'], body.decode())
        run['_snapshot_bytes'] = b'different'
        with self.assertRaises(RunnerError):
            self.adapter.push(run,self.folder)
        self.assertEqual(len(self.calls),2)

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
            self.push_snapshot()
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
        result = self.push_snapshot()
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
            self.assertEqual(self.push_snapshot()['phase'], 'UNCERTAIN')
            self.assertEqual(len(self.calls), before + 1)

    def test_durable_account_throttle_after_auth_429(self):
        from kaggle_runner.operations import Engine
        from kaggle_runner.store import Store
        from uuid import uuid4
        root = self.folder / 'ledger'
        store = Store(root)
        a = store.configure(self.owner)
        b = {'account_id': str(uuid4()), 'username': 'other'}
        with store._tx(True) as db:
            db.execute('INSERT INTO accounts(account_id,username,canonical) VALUES(?,?,?)',
                       (b['account_id'], 'other', 'other'))
            db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)',
                           [(b['account_id'], 'cpu', 5), (b['account_id'], 'gpu', 2)])
        self.replies[:] = [(429, {}, {'Retry-After': 'Thu, 03 Dec 2026 00:00:00 GMT',
                                      'Date': 'Tue, 01 Dec 2026 00:00:00 GMT'}),
                           (200, {'active': True, 'username': 'other'})]
        with patch('kaggle_runner.store.now', return_value='2026-12-01T00:00:00.000000Z'):
            with self.assertRaisesRegex(RunnerError, 'Rate limit'):
                Engine(store).verify(a)
            Engine(store).verify(b)
            store.record_rate_limit(a['account_id'], 30)  # A shorter concurrent reply cannot lift backoff.
        reopened = Store(root)
        with patch('kaggle_runner.store.now', return_value='2026-12-02T23:59:59.999999Z'):
            eng = Engine(reopened)
            for call in (eng.verify, eng.quota):
                with self.assertRaisesRegex(RunnerError, 'provider backoff'):
                    call(a)
            report = reopened.report(a['account_id'])
            self.assertTrue(report['provider_throttle']['active'])
            self.assertFalse(report['cpu']['gated'] or report['gpu']['gated'])
            self.assertEqual(report['total']['local_free'], 7)
            self.assertIsNone(reopened.slots(b['account_id'])['provider_throttle'])
            self.assertEqual(len(self.calls), 2)
        with patch('kaggle_runner.store.now', return_value='2026-12-03T00:00:00.000000Z'):
            self.replies.append((200, {'active': True, 'username': self.owner}))
            eng.verify(a)
            self.assertEqual(len(self.calls), 3)

    def test_generic_and_capacity_backoff_on_wire(self):
        from kaggle_runner.kaggle import _retry_seconds
        for value, expected in [('0', 0), ('360000', 360000), ('-7', None), ('0.5', None), ('bad', None)]:
            self.assertEqual(_retry_seconds({'Retry-After': value}), expected)
        checks, delays = [], []
        self.adapter.bind_provider_limits(lambda: checks.append(True), delays.append)
        self.run.update(ref=self.ref, version=1)
        self.replies.extend([(429, {}, {'Retry-After': 'broken'}),
                             (429, {'message':'Maximum batch CPU session count of 5 reached.'}, {'Retry-After':'900'}),
                             (429, {'ref':self.ref}, {'Retry-After':'900'}),
                             (200, {'files':[{'fileName':'a','url':'https://storage.googleapis.com/b/a'}]}),
                             (429, b'', {'Retry-After': '321'})])
        with self.assertRaises(RunnerError):
            self.adapter.status(self.run)
        self.assertEqual(self.push_snapshot()['code'], 'CAPACITY_CPU')
        self.assertEqual(self.push_snapshot()['phase'], 'UNCERTAIN')
        with self.assertRaisesRegex(RunnerError, 'Rate limit'):
            self.adapter.output(self.run, self.folder/'out')
        self.assertEqual(delays, [60, 900, 321])
        self.assertEqual(len(checks), len(self.calls))
        self.assertFalse((self.folder/'out').exists())

    def test_classification(self):
        for resource in ('CPU','GPU'):
            error = 'Maximum batch '+resource+' session count of 5 reached.'
            r = _classify({'error':error}, self.ref, resource)
            self.assertEqual((r['phase'], r['code']), ('REJECTED', 'CAPACITY_'+resource))
            self.assertEqual(_classify({'error':error,'versionNumber':2}, self.ref, resource)['phase'], 'UNCERTAIN')
        self.replies.append((429, {}))
        self.assertEqual(self.push_snapshot()['code'], 'RATE_LIMIT')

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
        body = b'pass\n'
        self.run.update(sha256=hashlib.sha256(body).hexdigest(), _snapshot_bytes=body)
        (self.folder/'work.py').write_bytes(b'mutated staging copy is never compared\n')
        with self.assertRaises(RunnerError):  # unverified bytes are refused before any read
            self.adapter.reconcile({**self.run, '_snapshot_bytes': b'other'}, self.folder)
        self.assertEqual(self.calls, [])
        remote = dict(currentVersionNumber=1, id=1, ref=self.ref, title='run-test', kernelType='script',
                      language='python', isPrivate=False, enableGpu=False, enableInternet=True, enableTpu=False,
                      datasetDataSources=['a/b'], modelDataSources=['a/b/c/d/1'],
                      kernelDataSources=[], competitionDataSources=[])
        # Absence of a repeated field equals an empty list only; a requested attachment must be read back.
        for key, bad in [('kernelDataSources', None), ('datasetDataSources', 'absent'),
                         ('competitionDataSources', {}), ('datasetDataSources', [1, 'a/b']),
                         ('modelDataSources', ['a/b/c/d/2']), ('machineShape', 'NvidiaTeslaT4'),
                         ('machineShape', False), ('currentVersionNumber', True), ('ref', 42)]:
            candidate = dict(remote)
            if bad == 'absent':
                del candidate[key]
            else:
                candidate[key] = bad
            self.replies.extend([(200, {'metadata':remote}), (200, {'metadata':candidate,
                                 'blob':{'slug':'run-test','source':'pass\n'}})])
            self.assertIsNone(self.adapter.reconcile(self.run, self.folder), key)
        self.replies.append((200, {'metadata':remote | {'currentVersionNumber':2}}))
        self.assertIsNone(self.adapter.reconcile(self.run, self.folder))
        for text in ('other\n', 'pass\n'):
            self.replies.extend([(200, {'metadata':remote}), (200, {'metadata':remote, 'blob':{'slug':'run-test','source':text}})])
            result = self.adapter.reconcile(self.run, self.folder)
            self.assertEqual(result is not None, text == 'pass\n')
            self.assertEqual(json.loads(self.calls[-1][0].body)['versionLabel'], 'v1')

    def test_recovery_accepts_live_getkernel_shapes(self):
        """Shapes observed on 2026-12-10 for public runs: empty repeated fields omitted,
        CPU machineShape "None", framework case normalized, timeout not readable."""
        body = b'pass\n'
        self.run.update(sha256=hashlib.sha256(body).hexdigest(), _snapshot_bytes=body, timeout_seconds=300)
        live = dict(currentVersionNumber=1, id=150966692, ref=self.ref, title='run-test', kernelType='script',
                    language='python', isPrivate=False, enableGpu=False, enableInternet=True, enableTpu=False,
                    machineShape='None', datasetDataSources=['A/B'], modelDataSources=['a/b/C/d/1'])
        self.replies.extend([(200, {'metadata':live}), (200, {'metadata':live, 'blob':{'slug':'run-test','source':'pass\n'}})])
        result = self.adapter.reconcile(self.run, self.folder)
        self.assertEqual((result['phase'], result['ref'], result['version'], result['kernel_id']),
                         ('TRACKED', self.ref, 1, 150966692))
        self.meta.update(dataset_sources=[], model_sources=[])
        bare = {k: v for k, v in live.items() if k not in ('datasetDataSources', 'modelDataSources')}
        self.replies.extend([(200, {'metadata':bare}), (200, {'metadata':bare, 'blob':{'slug':'run-test','source':'pass\n'}})])
        self.assertIsNotNone(self.adapter.reconcile(self.run, self.folder))
        self.meta.update(enable_gpu=True, machine_shape='NvidiaTeslaT4')  # GPU request: "None" is a mismatch
        gpu = bare | {'enableGpu': True}
        self.replies.extend([(200, {'metadata':gpu}), (200, {'metadata':gpu, 'blob':{'slug':'run-test','source':'pass\n'}})])
        self.assertIsNone(self.adapter.reconcile(self.run, self.folder))

    def test_save_receipt_path_form_ref(self):
        r = _classify({'ref':'/code/'+self.ref, 'versionNumber':1, 'kernelId':7,
                       'url':'https://www.kaggle.com/code/'+self.ref}, self.ref, 'CPU')
        self.assertEqual((r['phase'], r['ref'], r['version'], r['kernel_id']), ('TRACKED', self.ref, 1, 7))
        for ref in ('/code/other/slug', '/datasets/'+self.ref, 'code/'+self.ref+'/x'):
            self.assertEqual(_classify({'ref':ref, 'versionNumber':1}, self.ref, 'CPU')['phase'], 'UNCERTAIN', ref)

    def test_status_proto3_empty_is_queued_and_delete_kernel(self):
        self.run.update(ref=self.ref, version=1)
        self.replies.extend([
            (200, {}),
            (200, {}),
            (200, {'errorMessage': 'cannot delete'}),
        ])
        self.assertEqual(self.adapter.status(self.run), 'QUEUED')
        self.assertEqual(self.adapter.delete(self.run), {'deleted': True, 'ref': self.ref})
        self.assertEqual(json.loads(self.calls[-1][0].body), {'userName': 'sample', 'kernelSlug': 'run-test'})
        with self.assertRaises(RunnerError) as exc:
            self.adapter.delete(self.run)
        self.assertEqual(exc.exception.code, 'CANCEL_FAILED')
