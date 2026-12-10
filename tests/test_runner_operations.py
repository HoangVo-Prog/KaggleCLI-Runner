"""Restart and receipt-loss scenarios using persisted snapshots, never Kaggle."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaggle_runner.errors import RunnerError
from kaggle_runner.inputs import prepare
from kaggle_runner.operations import Engine
from kaggle_runner.store import Store


class Transport:
    def __init__(self):
        self.calls = []
        self.lost = False
        self.found = False
        self.remote_status = 'QUEUED'
        self.read_error = False

    def verify(self):
        return None

    def receipt(self, run):
        return {'phase':'TRACKED', 'version':1, 'ref':run['metadata']['id'],
                'url':'https://www.kaggle.com/code/'+run['metadata']['id'], 'code':'ACCEPTED'}

    def push(self, run, folder):
        self.calls.append(run['run_id'])
        assert {p.name for p in folder.iterdir()} == {'work.py', 'kernel-metadata.json'}
        assert json.loads((folder/'kernel-metadata.json').read_bytes()) == run['metadata']
        if self.lost:
            raise TimeoutError()
        return self.receipt(run)

    def status(self, run):
        if self.read_error:
            raise RunnerError('STATUS_READ_FAILED', 'read failed', 7)
        return self.remote_status

    def reconcile(self, run, folder):
        return self.receipt(run) if self.found else None


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)/'ledger'
        self.store = Store(self.root)
        self.account = self.store.configure('example')
        self.aid = self.account['account_id']
        self.remote = Transport()
        self.engine = Engine(self.store, lambda _: self.remote)
        self.source = Path(tmp.name)/'hello.py'
        self.source.write_text('print(123)', encoding='utf-8')
        self.prepared = prepare(self.source,'cpu',[],[])

    def test_interrupted_save_and_offline_replay(self):
        self.remote.lost = True
        first = self.engine.submit(self.account,self.prepared,'a')
        self.assertEqual(first['phase'],'UNCERTAIN')
        offline = Engine(Store(self.root), lambda _: self.fail('authenticated on replay'))
        self.assertEqual(offline.submit(self.account,self.prepared,'a')['run_id'], first['run_id'])
        with self.assertRaises(RunnerError):
            self.engine.submit(self.account,self.prepared,'b')
        self.assertEqual(len(self.remote.calls),1)
        self.assertEqual(self.store.slots(self.aid)['cpu']['reserved'],1)
        self.remote.found = True
        self.remote.remote_status = 'COMPLETE'
        self.assertFalse(self.engine.refresh(self.account))
        self.assertEqual(self.store.get(first['run_id'])['phase'],'FINISHED')
        self.assertEqual(self.store.slots(self.aid)['cpu']['local_free'],5)
        self.assertEqual(len(self.remote.calls),1)

    def test_corrupt_manifest_before_claim_is_not_sent(self):
        from unittest.mock import patch
        reserve = self.store.reserve
        def corrupt(*args):
            row = reserve(*args)
            Path(row['snapshot']).with_name('kernel-metadata.json').write_bytes(b'{')
            return row
        with patch.object(self.store,'reserve',side_effect=corrupt), self.assertRaises(RunnerError) as error:
            self.engine.submit(self.account,self.prepared,'corrupt')
        self.assertEqual((error.exception.code,error.exception.exit_code),('SNAPSHOT_CHANGED',10))
        self.assertEqual(self.store.by_key(self.aid,'corrupt')['phase'],'NOT_SENT')
        self.assertFalse(self.remote.calls)

    def test_missing_package_after_send_requires_audited_resolution(self):
        import shutil
        from kaggle_runner.store import now
        self.remote.lost = True
        run = self.engine.submit(self.account,self.prepared)
        shutil.rmtree(Path(run['snapshot']).parent.parent)
        issues = self.engine.refresh(self.account,run_id=run['run_id'])
        self.assertEqual(issues[0]['code'],'SNAPSHOT_CHANGED')
        self.assertEqual(self.store.slots(self.aid)['cpu']['held'],1)
        current = self.engine.recover(self.account,run,'ended-in-ui','exact support record','reviewed original run',now())
        self.assertEqual(current['phase'],'OPERATOR_RESOLVED')
        self.assertEqual(len(self.remote.calls),1)

    def test_old_failed_read_does_not_update_new_revision(self):
        self.remote.lost = True
        run = self.engine.submit(self.account,self.prepared)
        def reconcile(current, folder):
            self.store.observe(self.aid,run['run_id'],current['revision'],None,error='NEWER_OBSERVATION')
            raise RunnerError('OLD_READ','Delayed failure.',7)
        self.remote.reconcile = reconcile
        issues = self.engine.refresh(self.account,run_id=run['run_id'])
        self.assertNotIn('revision',issues[0])
        self.assertEqual(self.store.get(run['run_id'])['read_error'],'NEWER_OBSERVATION')

    def test_identical_accepted_intents_and_read_failure(self):
        first = self.engine.submit(self.account,self.prepared)
        second = self.engine.submit(self.account,self.prepared)
        self.assertNotEqual(first['run_id'],second['run_id'])
        self.remote.read_error = True
        self.assertTrue(self.engine.refresh(self.account,run_id=first['run_id']))
        self.assertEqual(self.store.slots(self.aid)['cpu']['occupied'],2)
        self.remote.read_error = False
        self.remote.remote_status = 'COMPLETE'
        for _ in range(2):
            self.engine.refresh(self.account,run_id=first['run_id'])
        self.assertEqual(self.store.slots(self.aid)['cpu']['occupied'],1)
        self.assertEqual(self.store.slots(self.aid)['gpu']['local_free'],2)
