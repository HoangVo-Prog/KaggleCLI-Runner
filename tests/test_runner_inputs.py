import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import manifest, prepare


class InputsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / 'train.py'
        self.body = b'raise RuntimeError("this must never execute")\r\n'
        self.path.write_bytes(self.body)

    def test_original_snapshot_and_canonical_identity(self):
        refs = ['b/data', 'a/data']
        model = ['owner/encoder/pytorch/base/3', 'owner/head/pytorch/base/1']
        plan = prepare(self.path, 'cpu', refs, model, 60)
        self.assertEqual(plan['body'], self.body)
        self.assertEqual(plan['source_name'], 'train.py')
        self.assertEqual(plan['sha256'], hashlib.sha256(self.body).hexdigest())
        self.assertEqual(manifest(plan, 'example', 'run-abc'), {
            'id': 'example/run-abc', 'title': 'run-abc', 'code_file': 'work.py', 'language': 'python',
            'kernel_type': 'script', 'is_private': False, 'enable_internet': True, 'enable_tpu': False,
            'enable_gpu': False, 'dataset_sources': sorted(refs), 'model_sources': model})
        copy = self.root / 'different.py'
        copy.write_bytes(self.body)
        self.assertEqual(prepare(copy, 'cpu', refs[::-1], model, 60)['fingerprint'], plan['fingerprint'])
        for args in [('gpu', refs, model, 60), ('cpu', [], model, 60), ('cpu', refs, [], 60), ('cpu', refs, model, 61)]:
            self.assertNotEqual(prepare(copy, *args)['fingerprint'], plan['fingerprint'])
        copy.write_bytes(self.body + b'#changed')
        self.assertNotEqual(prepare(copy, 'cpu', refs, model, 60)['fingerprint'], plan['fingerprint'])

    def test_notebook_magic_and_fixed_gpu_shape(self):
        path = self.root / 'original.ipynb'
        nb = {'nbformat': 4, 'nbformat_minor': 2, 'metadata': {'language_info': {'name': 'python'}},
              'cells': [{'cell_type': 'code', 'execution_count': 1, 'metadata': {}, 'source': ['%time 1'],
                         'outputs': [{'output_type': 'stream', 'name': 'stdout', 'text': 'original'}]}]}
        path.write_text(json.dumps(nb), encoding='utf-8')
        prepared = prepare(path, 'gpu', [], [])
        self.assertEqual(json.loads(prepared['body']), nb)
        m = manifest(prepared, 'example', 'run-123')
        self.assertEqual((m['kernel_type'], m['code_file'], m['machine_shape']), ('notebook', 'work.ipynb', 'NvidiaTeslaT4'))
        self.assertIs(m['enable_gpu'], True)
        for change in ({'nbformat': 3}, {'metadata': {'kernelspec': {'language': 'R'}}}, {'cells': [{}]},
                       {'cells': [dict(nb['cells'][0], source=[1])]}):
            with self.subTest(change=change):
                path.write_text(json.dumps(nb | change))
                with self.assertRaises(RunnerError):
                    prepare(path, 'gpu', [], [])

    def test_invalid_submission_inputs(self):
        for value in ('a/b/1', 'https://example/a/b', '../b', 'a/b?version=1', 'a\\b', '', 'a//b'):
            with self.subTest(dataset=value), self.assertRaises(RunnerError):
                prepare(self.path, 'cpu', [value], [])
        for value in ('a/b/c/d', 'a/b/c/d/0', 'a/b/c/d/-1', 'a/b/c/d/latest', 'a/b/../d/1'):
            with self.subTest(model=value), self.assertRaises(RunnerError):
                prepare(self.path, 'gpu', [], [value])
        for args in [('cpu', ['a/b', 'a/b'], [], None), ('cpu', [], ['a/b/c/d/1']*2, None),
                     ('tpu', [], [], 1), ('cpu', [], [], True), ('cpu', [], [], -1)]:
            with self.subTest(args=args), self.assertRaises(RunnerError) as ctx:
                prepare(self.path, *args)
            self.assertEqual(ctx.exception.exit_code, 2)
        for name, body in [('a.py', b''), ('a.py', b'  \n'), ('a.py', b'@!'), ('a.py', b'\xff'),
                           ('a.txt', self.body), ('a.ipynb', b'null')]:
            path = self.root / name
            path.write_bytes(body)
            with self.subTest(name=name, body=body), self.assertRaises(RunnerError):
                prepare(path, 'cpu', [], [])
