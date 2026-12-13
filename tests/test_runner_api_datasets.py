"""Private API-key datasets: strict offline validation, slot-aware creation, URL registration, wire contract."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import requests

from kaggle_runner.apidata import ApiDatasets, classify_source, collect_files, dataset_names, parse_dataset_url
from kaggle_runner.cli import main
from kaggle_runner.errors import RunnerError
from kaggle_runner.kaggle import Adapter, _dataset_status
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store

SECRET = 'sk-synthetic-provider-key-0123456789'


class World:
    """Synthetic Kaggle dataset service shared by every account adapter."""
    def __init__(self):
        self.datasets, self.calls = {}, []
        self.create_public = False
        self.pending_polls = 0

    def adapter(self, account):
        return FakeAdapter(self, account)


class FakeAdapter:
    def __init__(self, world, account):
        self.w, self.user = world, account['username'].lower()

    def verify(self):
        self.w.calls.append(('verify', self.user))

    def get_dataset(self, owner, slug):
        ref = f'{owner}/{slug}'.lower()
        self.w.calls.append(('get', self.user, ref))
        d = self.w.datasets.get(ref)
        if d is None:
            return None
        if self.user not in d['readers']:
            raise RunnerError('PERMISSION_DENIED', 'Permission denied', 3)
        return {'ref': ref, 'is_private': d['private'], 'url': 'https://www.kaggle.com/datasets/' + ref}

    def dataset_status(self, owner, slug):
        d = self.w.datasets[f'{owner}/{slug}'.lower()]
        if d['polls'] > 0:
            d['polls'] -= 1
            return 'pending'
        return d.get('status', 'ready')

    def create_private_dataset(self, owner, slug, title, files):
        ref = f'{owner}/{slug}'.lower()
        assert owner.lower() == self.user and slug.startswith('kgr-api-') and 6 <= len(title) <= 50
        self.w.calls.append(('create', self.user, ref, tuple(f['name'] for f in files)))
        self.w.datasets[ref] = {'private': not self.w.create_public, 'polls': self.w.pending_polls,
                                'readers': {self.user}}
        return {'ref': ref}

    def delete_dataset(self, owner, slug):
        ref = f'{owner}/{slug}'.lower()
        self.w.calls.append(('delete', self.user, ref))
        return self.w.datasets.pop(ref, None) is not None


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'ledger'
        self.store = Store(self.root)
        self.store.configure('alpha')
        self.store.add_account('beta', 'beta', 'env:KAGGLE_API_TOKEN_BETA')
        self.store.add_account('gamma', 'gamma', 'env:KAGGLE_API_TOKEN_GAMMA')
        self.world = World()
        self.clock = Clock()
        self.manager = ApiDatasets(self.store, Engine(self.store, self.world.adapter),
                                   sleep=self.clock.sleep, clock=self.clock)
        self.keys = self.tmp / 'keys'
        self.keys.mkdir()
        (self.keys / 'openai.json').write_text(json.dumps({'OPENAI_API_KEY': SECRET}))
        (self.keys / 'hf.txt').write_bytes(b'hf_synthetic_token\n')

    def creates(self):
        return [c for c in self.world.calls if c[0] == 'create']

    def raises(self, code, fn, *args, **kwargs):
        with self.assertRaises(RunnerError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        self.assertNotIn(SECRET, ctx.exception.message)
        return ctx.exception


class OfflineValidation(Fixture):
    def test_fingerprint_is_stable_and_content_addressed(self):
        files, fp = collect_files(self.keys, environ={})
        self.assertEqual([f['name'] for f in files], ['hf.txt', 'openai.json'])
        self.assertEqual(collect_files(self.keys, environ={})[1], fp)
        slug, title = dataset_names(fp)
        self.assertEqual((slug, len(slug)), ('kgr-api-' + fp[:16], 24))
        self.assertTrue(6 <= len(title) <= 50)
        (self.keys / 'hf.txt').write_text('rotated\n')
        self.assertNotEqual(collect_files(self.keys, environ={})[1], fp)
        single, _ = collect_files(self.keys / 'openai.json', environ={})
        self.assertEqual(len(single), 1)

    def test_rejects_unsafe_file_sets(self):
        cases = {
            'hidden': lambda d: (d / '.env').write_text('A=1'),
            'nested': lambda d: (d / 'sub').mkdir(),
            'empty_file': lambda d: (d / 'blank.txt').write_bytes(b''),
            'too_big': lambda d: (d / 'big.bin').write_bytes(b'x' * (1024 * 1024 + 1)),
            'too_many': lambda d: [(d / f'k{i}.txt').write_text('v') for i in range(21)],
        }
        for name, build in cases.items():
            with self.subTest(name):
                folder = self.tmp / ('case-' + name)
                folder.mkdir()
                build(folder)
                self.raises('API_FILES_INVALID', collect_files, folder, environ={})
        empty = self.tmp / 'empty-dir'
        empty.mkdir()
        self.raises('API_FILES_INVALID', collect_files, empty, environ={})

    def test_never_uploads_kaggle_credentials(self):
        token = 'KGAT_' + 'z' * 30
        cases = [
            ('kaggle.json', '{"a": 1}', {}, ()),
            ('notes.txt', 'KAGGLE_API_TOKEN=whatever', {}, ()),
            ('creds.json', json.dumps({'username': 'u', 'key': 'k'}), {}, ()),
            ('copy.txt', 'token: ' + token, {'KAGGLE_API_TOKEN_BETA': token}, ()),
            ('custom.txt', 'token: ' + token, {'MY_TOKEN': token}, ('MY_TOKEN',)),
        ]
        for i, (name, body, environ, names) in enumerate(cases):
            with self.subTest(name):
                folder = self.tmp / f'cred-{i}'
                folder.mkdir()
                (folder / name).write_text(body)
                err = self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', collect_files, folder,
                                  environ=environ, credential_env_names=names)
                self.assertNotIn(token, err.message)
        env_file = self.tmp / 'kgr.env'
        env_file.write_text('X=1')
        self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', collect_files, env_file, env_file=env_file, environ={})

    def test_source_classification_is_strict(self):
        self.assertEqual(classify_source('https://www.kaggle.com/datasets/beta/shared-keys/'),
                         ('url', ('beta', 'shared-keys')))
        self.assertEqual(parse_dataset_url('https://kaggle.com/datasets/Beta/keys_1'), ('Beta', 'keys_1'))
        for bad in ('http://www.kaggle.com/datasets/a/b', 'https://www.kaggle.com/datasets/a/b?x=1',
                    'https://www.kaggle.com/datasets/a/b/versions/2', 'https://evil.com/datasets/a/b',
                    'https://www.kaggle.com/code/a/b', 'https://user@www.kaggle.com/datasets/a/b'):
            with self.subTest(bad):
                self.raises('API_SOURCE_INVALID', classify_source, bad)
        self.raises('API_SOURCE_AMBIGUOUS', classify_source, 'nobody-here/kgr-missing-keys')
        self.raises('API_SOURCE_INVALID', classify_source, str(self.tmp / 'missing'))
        self.assertEqual(classify_source(str(self.keys))[0], 'files')


class CreateAndReuse(Fixture):
    def test_creates_on_account_with_free_slot_then_reuses(self):
        self.store.update_account('alpha', cpu_limit=0)
        view = self.manager.add(str(self.keys), compute='cpu')
        self.assertEqual((view['action'], view['account_alias'], view['origin'], view['state']),
                         ('created', 'beta', 'created', 'READY'))
        self.assertTrue(view['ref'].startswith('beta/kgr-api-'))
        self.assertEqual(view['files'], [{'name': 'hf.txt', 'size': 19}, {'name': 'openai.json', 'size': len(
            json.dumps({'OPENAI_API_KEY': SECRET}))}])
        self.assertEqual(len(self.creates()), 1)
        again = self.manager.add(str(self.keys), compute='cpu')
        self.assertEqual((again['action'], again['ref']), ('reused', view['ref']))
        self.assertEqual(len(self.creates()), 1)
        with closing(sqlite3.connect(self.store.db_path)) as db:
            dump = '\n'.join(db.iterdump())
        self.assertNotIn(SECRET, dump)  # ledger keeps references and fingerprints only

    def test_prefers_free_account_already_holding_the_files(self):
        self.manager.add(str(self.keys), account_ref='gamma')
        view = self.manager.add(str(self.keys), compute='gpu')
        self.assertEqual((view['account_alias'], view['action']), ('gamma', 'reused'))
        self.store.update_account('gamma', gpu_limit=0)
        view = self.manager.add(str(self.keys), compute='gpu')
        self.assertEqual((view['account_alias'], view['action']), ('alpha', 'created'))

    def test_no_free_slot_means_no_remote_call(self):
        for alias in ('alpha', 'beta', 'gamma'):
            self.store.update_account(alias, cpu_limit=0)
        err = self.raises('LOCAL_CAPACITY', self.manager.add, str(self.keys), compute='cpu')
        self.assertEqual(err.exit_code, 4)
        self.assertEqual(self.world.calls, [])
        self.raises('INVALID_INPUT', self.manager.add, str(self.keys))  # neither --compute nor --account
        self.store.update_account('beta', enabled=False)
        self.raises('ACCOUNT_UNAVAILABLE', self.manager.add, str(self.keys), account_ref='beta')
        self.assertEqual(self.world.calls, [])

    def test_public_result_is_deleted_and_quarantined(self):
        self.world.create_public = True
        err = self.raises('SECRET_DATASET_NOT_PRIVATE', self.manager.add, str(self.keys), account_ref='alpha')
        self.assertEqual(err.exit_code, 9)
        self.assertIn(('delete', 'alpha', self.creates()[0][2]), self.world.calls)
        self.assertEqual(self.world.datasets, {})
        self.assertEqual([r['state'] for r in self.store.api_datasets()], ['EXPOSED'])
        self.world.create_public = False
        self.raises('API_DATASET_EXPOSED', self.manager.add, str(self.keys), account_ref='beta')
        self.assertEqual(len(self.creates()), 1)
        self.manager.remove(self.store.api_datasets()[0]['ref'])  # explicit acknowledgement clears it
        self.assertEqual(self.manager.add(str(self.keys), account_ref='alpha')['action'], 'created')

    def test_processing_timeout_leaves_resumable_row(self):
        self.world.pending_polls = 10**6
        err = self.raises('DATASET_NOT_READY', self.manager.add, str(self.keys), account_ref='alpha', wait_seconds=7)
        self.assertEqual(err.exit_code, 5)
        [row] = self.store.api_datasets()
        self.assertEqual((row['state'], row['origin']), ('CREATING', 'created'))
        checks, errors = self.manager.check()
        self.assertEqual(errors[0]['code'], 'DATASET_NOT_READY')
        self.world.datasets[row['ref']]['polls'] = 0
        checks, errors = self.manager.check()
        self.assertEqual((errors, checks[0]['state']), ([], 'READY'))
        view = self.manager.add(str(self.keys), account_ref='alpha')
        self.assertEqual(view['action'], 'reused')
        self.assertEqual(len(self.creates()), 1)

    def test_crash_after_create_is_recovered_without_second_create(self):
        _, fp = collect_files(self.keys, environ={}, salt=self.store.identity)
        slug, _ = dataset_names(fp)
        self.world.datasets['alpha/' + slug] = {'private': True, 'polls': 0, 'readers': {'alpha'}}
        view = self.manager.add(str(self.keys), account_ref='alpha')
        self.assertEqual((view['action'], view['state']), ('recovered', 'READY'))
        self.assertEqual(self.creates(), [])

    def test_interrupted_creation_is_reported_by_check(self):
        _, fp = collect_files(self.keys, environ={}, salt=self.store.identity)
        alpha = self.store.account_by_ref('alpha')
        self.store.begin_api_dataset(alpha['account_id'], 'alpha/' + dataset_names(fp)[0], fp, [])
        _, errors = self.manager.check()
        self.assertEqual((errors[0]['code'], errors[0]['exit_code']), ('DATASET_NOT_CREATED', 5))


class RegisterExisting(Fixture):
    def setUp(self):
        super().setUp()
        self.world.datasets['beta/shared-keys'] = {'private': True, 'polls': 0, 'readers': {'beta', 'gamma'}}

    def test_owner_is_taken_from_url_and_nothing_is_created(self):
        view = self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        self.assertEqual((view['action'], view['origin'], view['account_alias']), ('registered', 'external', 'beta'))
        self.assertEqual(self.creates(), [])
        again = self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        self.assertEqual(again['action'], 'verified')
        self.raises('INVALID_INPUT', self.manager.add, 'https://www.kaggle.com/datasets/beta/shared-keys',
                    compute='cpu')

    def test_foreign_owner_needs_an_account_that_can_read_it(self):
        self.world.datasets['stranger/keys'] = {'private': True, 'polls': 0, 'readers': {'gamma'}}
        url = 'https://www.kaggle.com/datasets/stranger/keys'
        self.raises('API_ACCOUNT_REQUIRED', self.manager.add, url)
        self.assertEqual(self.manager.add(url, account_ref='gamma')['account_alias'], 'gamma')
        err = self.raises('SECRET_DATASET_UNAVAILABLE', self.manager.add, url, account_ref='alpha')
        self.assertEqual(err.exit_code, 3)
        self.raises('SECRET_DATASET_UNAVAILABLE', self.manager.add, 'https://www.kaggle.com/datasets/beta/missing')

    def test_public_external_dataset_is_refused_and_untouched(self):
        self.world.datasets['beta/shared-keys']['private'] = False
        err = self.raises('SECRET_DATASET_NOT_PRIVATE', self.manager.add,
                          'https://www.kaggle.com/datasets/beta/shared-keys')
        self.assertEqual(err.exit_code, 9)
        self.assertNotIn('delete', [c[0] for c in self.world.calls])
        self.assertIn('beta/shared-keys', self.world.datasets)
        self.assertEqual(self.store.api_datasets(), [])

    def test_remove_deletes_only_kgr_created_datasets(self):
        external = self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        created = self.manager.add(str(self.keys), account_ref='beta')
        out = self.manager.remove('https://www.kaggle.com/datasets/beta/shared-keys')
        self.assertIsNone(out['remote_deleted'])
        self.assertIn('beta/shared-keys', self.world.datasets)
        out = self.manager.remove(created['ref'])
        self.assertTrue(out['remote_deleted'])
        self.assertNotIn(created['ref'], self.world.datasets)
        self.assertEqual(self.store.api_datasets(), [])
        self.raises('API_DATASET_NOT_FOUND', self.manager.remove, external['ref'])

    def test_check_flags_a_dataset_that_became_public(self):
        self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        self.world.datasets['beta/shared-keys']['private'] = False
        checks, errors = self.manager.check()
        self.assertEqual((checks[0]['ok'], errors[0]['code'], errors[0]['exit_code']),
                         (False, 'SECRET_DATASET_NOT_PRIVATE', 9))

    def test_account_with_api_datasets_cannot_be_removed(self):
        self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        self.raises('ACCOUNT_IN_USE', self.store.remove_account, 'beta')



class StressRegressions(Fixture):
    """Findings from the adversarial stress pass; each must stay fixed."""
    def test_failed_delete_of_public_dataset_still_exits_9_and_stays_tracked(self):
        self.world.create_public = True
        def broken_delete(adapter_self, owner, slug):
            raise RunnerError('RATE_LIMIT', 'Rate limit', 7)
        with patch.object(FakeAdapter, 'delete_dataset', broken_delete):
            err = self.raises('SECRET_DATASET_NOT_PRIVATE', self.manager.add, str(self.keys), account_ref='alpha')
        self.assertEqual(err.exit_code, 9)
        self.assertIn('could NOT be deleted', err.message)
        [row] = self.store.api_datasets()
        self.assertEqual(row['state'], 'EXPOSED')
        self.raises('API_DATASET_EXPOSED', self.manager.add, str(self.keys), compute='cpu')  # no re-upload anywhere
        _, errors = self.manager.check()
        self.assertEqual(errors[0]['code'], 'API_DATASET_EXPOSED')
        out = self.manager.remove(row['ref'])  # remove deletes the kgr-created public dataset
        self.assertTrue(out['remote_deleted'])
        self.assertEqual(self.world.datasets, {})
        events = [e['event'] for e in self.store.audit(limit=50)]
        self.assertIn('API_DATASET_NOT_PRIVATE', events)

    def test_check_deletes_kgr_created_public_dataset(self):
        view = self.manager.add(str(self.keys), account_ref='alpha')
        self.world.datasets[view['ref']]['private'] = False
        _, errors = self.manager.check()
        self.assertEqual((errors[0]['code'], errors[0]['exit_code']), ('SECRET_DATASET_NOT_PRIVATE', 9))
        self.assertNotIn(view['ref'], self.world.datasets)
        self.assertEqual(self.store.api_datasets()[0]['state'], 'EXPOSED')

    def test_check_quarantines_public_dataset_without_deleting(self):
        self.world.datasets['beta/shared-keys'] = {'private': True, 'polls': 0, 'readers': {'beta'}}
        self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        self.world.datasets['beta/shared-keys']['private'] = False
        self.manager.check()
        self.assertEqual(self.store.api_datasets()[0]['state'], 'EXPOSED')
        self.assertIn('beta/shared-keys', self.world.datasets)
        self.raises('API_DATASET_EXPOSED', self.manager.add, 'https://www.kaggle.com/datasets/beta/shared-keys')

    def test_retry_resumes_on_account_with_unfinished_creation(self):
        self.world.pending_polls = 10**6
        self.raises('DATASET_NOT_READY', self.manager.add, str(self.keys), account_ref='alpha', wait_seconds=0)
        self.store.update_account('beta', priority=500)
        self.world.datasets[self.store.api_datasets()[0]['ref']]['polls'] = 0
        view = self.manager.add(str(self.keys), compute='cpu')
        self.assertEqual((view['account_alias'], view['action']), ('alpha', 'recovered'))
        self.assertEqual(len(self.creates()), 1)

    def test_recreate_marks_row_creating_first(self):
        view = self.manager.add(str(self.keys), account_ref='alpha')
        del self.world.datasets[view['ref']]  # deleted in the UI
        def failing_create(adapter_self, *args):
            raise RunnerError('REMOTE_SERVICE', 'Remote service', 7)
        with patch.object(FakeAdapter, 'create_private_dataset', failing_create):
            self.raises('REMOTE_SERVICE', self.manager.add, str(self.keys), account_ref='alpha')
        self.assertEqual(self.store.api_datasets()[0]['state'], 'CREATING')

    def test_check_never_reinserts_a_removed_row(self):
        self.world.datasets['beta/shared-keys'] = {'private': True, 'polls': 0, 'readers': {'beta'}}
        self.manager.add('https://www.kaggle.com/datasets/beta/shared-keys')
        beta = self.store.account_by_ref('beta')
        self.raises('API_DATASET_NOT_FOUND', self.store.mark_api_dataset_ready, beta['account_id'], 'beta/other',
                    origin='external', existing_only=True)

    def test_url_mode_refuses_disabled_account(self):
        self.world.datasets['beta/shared-keys'] = {'private': True, 'polls': 0, 'readers': {'beta'}}
        self.store.update_account('beta', enabled=False)
        self.raises('ACCOUNT_UNAVAILABLE', self.manager.add, 'https://www.kaggle.com/datasets/beta/shared-keys')

    def test_fingerprint_is_salted_per_installation(self):
        _, plain = collect_files(self.keys, environ={})
        _, salted = collect_files(self.keys, environ={}, salt=self.store.identity)
        self.assertNotEqual(plain, salted)
        self.assertEqual(self.manager.add(str(self.keys), account_ref='alpha')['fingerprint'], salted)


class CredentialScanRegressions(Fixture):
    def folder(self, name, data):
        folder = self.tmp / ('scan-' + name.replace('.', '_'))
        folder.mkdir()
        (folder / name).write_bytes(data)
        return folder

    def test_registered_file_and_keyring_style_tokens_are_scanned(self):
        token_file = self.tmp / 'beta.token'
        token_file.write_text('raw-kaggle-token-value-123456')
        self.store.rotate_account('beta', 'file:' + str(token_file))
        folder = self.folder('copy.txt', b'x=raw-kaggle-token-value-123456')
        self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', self.manager.add, str(folder), account_ref='alpha')
        same = self.tmp / 'same'
        same.mkdir()
        os.link(token_file, same / 'linked.txt')
        self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', self.manager.add, str(same), account_ref='alpha')
        self.assertEqual(self.creates(), [])

    def test_encoded_nested_and_raw_token_evasions(self):
        cases = {
            'utf16.txt': 'KAGGLE_API_TOKEN=abc'.encode('utf-16'),
            'utf32.txt': ('t=' + 'KGAT_' + 'a1' * 12).encode('utf-32'),
            'raw.txt': ('KGAT_' + 'q' * 24).encode(),
            'nested.json': json.dumps({'kaggle': [{'username': 'u', 'key': 'k'}]}).encode(),
            'creds.yaml': b'username: someone\nkey: ' + b'0123456789abcdef' * 2,
            'broken.json': b'{"username": "u", "key": "' + b'ab' * 16 + b'",}',
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', collect_files, self.folder(name, data), environ={})
        for name in ('access_token', 'Kaggle.JSON.bak'):
            with self.subTest(name):
                self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', collect_files, self.folder(name, b'v'), environ={})
        token = 'KGAT_' + 'n' * 24
        self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', collect_files, self.folder(token + '.txt', b'v'), environ={})

    def test_local_kaggle_config_is_scanned(self):
        config = self.tmp / 'kcfg'
        config.mkdir()
        (config / 'kaggle.json').write_text(json.dumps({'username': 'u', 'key': 'legacy-key-value-xyz'}))
        with patch.dict(os.environ, {'KAGGLE_CONFIG_DIR': str(config)}):
            self.raises('KAGGLE_CREDENTIAL_IN_API_FILES', self.manager.add,
                        str(self.folder('k.txt', b'legacy-key-value-xyz')), account_ref='alpha')

    def test_names_size_and_strict_url(self):
        self.raises('API_FILES_INVALID', collect_files, self.folder('trail_', b'v'), environ={})
        big = self.tmp / 'big'
        big.mkdir()
        (big / 'huge.bin').write_bytes(b'x' * (1024 * 1024 + 1))
        with patch('pathlib.Path.open', side_effect=AssertionError('read before size check')):
            self.raises('API_FILES_INVALID', collect_files, big, environ={})
        for bad in ('https://www.kaggle.com/datasets/a/b?', 'https://www.kaggle.com/datasets/a/b#',
                    'https://www.kaggle.com:/datasets/a/b', 'https://www.kaggle.com/datasets/a/\tb'):
            with self.subTest(bad):
                self.raises('API_SOURCE_INVALID', classify_source, bad)

class LedgerMigration(unittest.TestCase):
    def test_v2_ledger_upgrades_to_v3(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            Store(root).configure('alpha')
            with closing(sqlite3.connect(root / 'ledger.sqlite3')) as db, db:
                db.execute('DROP TABLE api_datasets')
                db.execute('UPDATE installation SET schema_version=2')
            store = Store(root)
            self.assertEqual(store.api_datasets(), [])
            with closing(sqlite3.connect(root / 'ledger.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT schema_version FROM installation').fetchone()[0], 3)


class CommandLine(Fixture):
    def run_cli(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = main([*argv, '--json'], root=self.root, adapter_factory=self.world.adapter)
        text = out.getvalue()
        self.assertNotIn(SECRET, text)
        return code, json.loads(text)

    def test_add_list_check_remove_envelopes(self):
        code, data = self.run_cli('api', 'add', str(self.keys), '--compute', 'cpu')
        self.assertEqual((code, data['operation'], data['api_dataset']['action']), (0, 'api', 'created'))
        ref = data['api_dataset']['ref']
        code, data = self.run_cli('api', 'list')
        self.assertEqual([d['ref'] for d in data['api_datasets']], [ref])
        code, data = self.run_cli('api', 'check')
        self.assertEqual((code, data['partial']), (0, False))
        code, data = self.run_cli('info')
        self.assertEqual(data['fleet_summary']['api_datasets'], 1)
        code, data = self.run_cli('api', 'remove', ref)
        self.assertEqual((code, data['removed']), (0, True))
        code, data = self.run_cli('api', 'add', 'nobody-here/kgr-missing-keys')
        self.assertEqual((code, data['reason_code']), (2, 'API_SOURCE_AMBIGUOUS'))

    def test_public_dataset_exit_and_hint(self):
        self.world.datasets['beta/open'] = {'private': False, 'polls': 0, 'readers': {'beta'}}
        code, data = self.run_cli('api', 'add', 'https://www.kaggle.com/datasets/beta/open')
        self.assertEqual((code, data['reason_code'], data['next_action']['action']),
                         (9, 'SECRET_DATASET_NOT_PRIVATE', 'rotate_keys'))


class WireContract(unittest.TestCase):
    """Real Adapter and SDK serializers; only the HTTP send is substituted."""
    def setUp(self):
        self.calls, self.replies = [], [(200, {'active': True, 'username': 'sample'})]
        env = patch.dict(os.environ, {'SystemRoot': os.environ.get('SystemRoot', r'C:\Windows'),
                                     'KAGGLE_API_TOKEN': 'synthetic-one'}, clear=True)
        env.start()
        self.addCleanup(env.stop)

        def send(adapter, request, **kwargs):
            self.calls.append(request)
            self.assertFalse(kwargs['proxies'])
            self.assertEqual(adapter.max_retries.total, 0)
            status, payload = self.replies.pop(0)
            response = requests.Response()
            response.url, response.status_code = request.url, status
            response._content, response._content_consumed = json.dumps(payload).encode(), True
            return response
        p = patch('requests.adapters.HTTPAdapter.send', send)
        p.start()
        self.addCleanup(p.stop)
        self.adapter = Adapter(dict(username='sample', account_id='a'))

    def test_create_uploads_without_bearer_and_requests_private(self):
        upload = 'https://storage.googleapis.com/kaggle-uploads/x?upload_id=1'
        self.replies += [(200, {'token': 'blob-token', 'createUrl': upload}), (200, {}),
                         (200, {'ref': 'sample/kgr-api-abc', 'url': 'https://www.kaggle.com/datasets/sample/kgr-api-abc'})]
        data = SECRET.encode()
        self.adapter.create_private_dataset('sample', 'kgr-api-abc', 'kgr api abc', [{'name': 'k.txt', 'data': data}])
        start, put, create = self.calls[1:]
        self.assertTrue(start.url.endswith('/blobs.BlobApiService/StartBlobUpload'))
        self.assertEqual(json.loads(start.body), {'type': 'DATASET', 'name': 'k.txt', 'contentLength': len(data),
                                                  'lastModifiedEpochSeconds': json.loads(start.body)['lastModifiedEpochSeconds']})
        self.assertEqual((put.method, put.url, put.body), ('PUT', upload, data))
        self.assertNotIn('Authorization', put.headers)
        self.assertTrue(create.url.endswith('/datasets.DatasetApiService/CreateDataset'))
        body = json.loads(create.body)
        self.assertEqual((body['isPrivate'], body['ownerSlug'], body['slug'], body['files'], body['licenseName']),
                         (True, 'sample', 'kgr-api-abc', [{'token': 'blob-token'}], 'unknown'))
        self.assertNotIn(SECRET, create.body.decode() if isinstance(create.body, bytes) else create.body)

    def test_unsafe_upload_url_stops_before_any_upload_or_create(self):
        self.replies.append((200, {'token': 't', 'createUrl': 'https://evil.example/upload'}))
        with self.assertRaises(RunnerError) as ctx:
            self.adapter.create_private_dataset('sample', 'kgr-api-abc', 'kgr api abc', [{'name': 'k', 'data': b'v'}])
        self.assertEqual(ctx.exception.code, 'UNSAFE_UPLOAD_URL')
        self.assertEqual(len(self.calls), 2)

    def test_other_owner_is_refused_offline(self):
        with self.assertRaises(RunnerError) as ctx:
            self.adapter.create_private_dataset('other', 'kgr-api-abc', 'kgr api abc', [{'name': 'k', 'data': b'v'}])
        self.assertEqual(ctx.exception.code, 'RUN_IDENTITY_MISMATCH')
        self.assertEqual(self.calls, [])

    def test_absent_is_private_means_public_and_404_means_absent(self):
        self.replies += [(200, {'ref': 'sample/keys'}), (200, {'ref': '/datasets/sample/keys', 'isPrivate': True}),
                         (404, {'error': 'nope'})]
        self.assertFalse(self.adapter.get_dataset('sample', 'keys')['is_private'])
        self.assertTrue(self.adapter.get_dataset('sample', 'keys')['is_private'])
        self.assertIsNone(self.adapter.get_dataset('sample', 'keys'))

    def test_backslash_and_parser_confusion_never_upload(self):
        for url in ('https://evil.com\\.storage.googleapis.com/u', 'https://storage.googleapis.com./u',
                    'https://a%2E.storage.googleapis.com/u', 'https://storage.googleapis.com/u x'):
            with self.subTest(url):
                self.calls.clear()
                self.replies[:] = [(200, {'active': True, 'username': 'sample'}), (200, {'token': 't', 'createUrl': url})]
                self.adapter = Adapter(dict(username='sample', account_id='a'))
                with self.assertRaises(RunnerError) as ctx:
                    self.adapter.create_private_dataset('sample', 'kgr-api-abc', 'kgr api abc',
                                                        [{'name': 'k', 'data': SECRET.encode()}])
                self.assertEqual(ctx.exception.code, 'UNSAFE_UPLOAD_URL')
                self.assertEqual([c.method for c in self.calls], ['POST', 'POST'])

    def test_unidentified_reply_is_malformed_not_public(self):
        self.replies += [(200, {}), (200, {'isPrivate': True}), (200, {'ref': '/'})]
        for _ in range(3):
            with self.assertRaises(RunnerError) as ctx:
                self.adapter.get_dataset('sample', 'keys')
            self.assertEqual(ctx.exception.code, 'MALFORMED_DATASET')

    def test_status_names(self):
        for raw, expected in [(None, 'pending'), ('READY', 'ready'), ('ready', 'ready'),
                              ('DATABUNDLE_VERSION_STATUS_FAILED', 'failed'), ('BLOBS_RECEIVED', 'pending'),
                              ('NOT_READY', 'pending'), ('ALREADY_READY', 'pending'), ('NOT_FAILED', 'pending')]:
            self.assertEqual(_dataset_status(raw), expected)
        with self.assertRaises(RunnerError):
            _dataset_status('bad value!')


if __name__ == '__main__':
    unittest.main()
