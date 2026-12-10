"""Real, temporary SQLite ledgers; all capacity evidence here is synthetic."""
from contextlib import closing
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from kaggle_runner.store import Store, now
from kaggle_runner.errors import RunnerError


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'ledger'
        self.s = Store(self.root)
        self.a = self.s.configure('Example')['account_id']

    def intent(self, compute='cpu', key=None, fp=None):
        rid = str(uuid4())
        return dict(compute=compute, run_id=rid, fingerprint=fp or rid, key=key,
                    source_name='input.py', snapshot='local', sha256='abc', metadata={},
                    expected_slug='run-'+rid.replace('-', ''), timeout_seconds=None)

    def send(self, compute='cpu', phase='TRACKED', account=None, **fields):
        a = account or self.a
        r = self.s.reserve(a, self.intent(compute))
        self.s.claim(a, r['run_id'])
        if phase=='TRACKED':
            fields.update(ref=r['username']+'/'+r['expected_slug'], version=1)
        return self.s.settle(a,r['run_id'],phase,**fields)

    def test_limits_and_installation_identity(self):
        self.send()
        self.assertEqual(self.s.configure('eXample',0)['account_id'],self.a)
        for limit in (-1,6,True,1.0):
            with self.assertRaises(RunnerError):
                self.s.configure('example',limit)
        with self.assertRaises(RunnerError):
            self.s.configure('other')
        self.assertEqual(Store(self.root).slots(self.a)['cpu']['occupied'],1)
        (self.root/'installation.id').write_text(str(uuid4()))
        with self.assertRaises(RunnerError):
            Store(self.root)

    def test_replay_conflict_and_ambiguity(self):
        r=self.s.reserve(self.a,self.intent(key='K',fp='same'))
        self.assertEqual(self.s.reserve(self.a,self.intent(key='K',fp='same')),r)
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent(key='K',fp='different'))
        self.s.claim(self.a,r['run_id'])
        self.s.settle(self.a,r['run_id'],'UNCERTAIN')
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent(key='new',fp='same'))
        self.assertIsNone(self.s.by_key(self.a,'new'))

    def test_new_rejection_beats_stale_success_and_terminal_permits_trial(self):
        good=self.send(); late=self.s.reserve(self.a,self.intent()); self.s.claim(self.a,late['run_id'])
        self.send(phase='REJECTED',code='CAPACITY_CPU')
        self.s.settle(self.a,late['run_id'],'TRACKED',ref='Example/'+late['expected_slug'],version=1)
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent())
        self.send('gpu')
        self.s.observe(self.a,good['run_id'],good['revision'],'COMPLETE')
        trial=self.s.reserve(self.a,self.intent())
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent())
        self.s.claim(self.a,trial['run_id'])
        self.s.settle(self.a,trial['run_id'],'UNCERTAIN')
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent())
        with patch('kaggle_runner.store.now',return_value='2099-01-01T00:00:00.000000Z'):
            self.send()
        self.assertFalse(self.s.slots(self.a)['cpu']['gated'])
        self.assertEqual(self.s.slots(self.a)['cpu']['reserved'],1)

    def test_long_retry_after_and_stale_observation(self):
        good=self.send('gpu'); self.send('gpu','REJECTED',code='CAPACITY_GPU',retry_after=3600)
        self.s.observe(self.a,good['run_id'],good['revision'],'COMPLETE')
        self.s.observe(self.a,good['run_id'],good['revision'],'RUNNING')
        self.assertEqual(self.s.get(good['run_id'])['status'],'COMPLETE')
        with self.assertRaises(RunnerError):
            self.s.reserve(self.a,self.intent('gpu'))
        self.send('cpu')

    def test_cross_scope_keys_foreign_keys_and_history(self):
        b=str(uuid4())
        with closing(sqlite3.connect(self.s.db_path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('INSERT INTO accounts(account_id,username,canonical) VALUES(?,?,?)',(b,'other','other'))
            db.executemany('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)',[(b,'cpu',5),(b,'gpu',2)])
        one=self.s.reserve(self.a,self.intent('cpu','K','x')); two=self.s.reserve(b,self.intent('cpu','K','x'))
        with self.assertRaises(RunnerError):
            self.s.claim(self.a,two['run_id'])
        with closing(sqlite3.connect(self.s.db_path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE pools SET trial=? WHERE account_id=? AND compute='gpu'",(one['run_id'],self.a))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('INSERT INTO events(account_id,run_id,at,change) VALUES(?,?,?,?)',(b,one['run_id'],now(),'WRONG'))
        self.assertEqual(self.s.history(self.a,limit=0)[1]['matching_count'],1)
        self.assertEqual(self.s.history(b)[0][0]['run_id'],two['run_id'])

    def test_guarded_resolution_and_live_evidence_restores_hold(self):
        r=self.send(); rid=r['run_id']
        r=self.s.recovery_failed(self.a,rid,r['revision'],'UNREADABLE')
        args=dict(disposition='ended-in-ui',evidence='exact UI record',evidence_at=now(),reason='unreadable version',operator='tester')
        with self.s.sender_lock(self.a,rid), self.assertRaises(RunnerError):
            self.s.operator_resolve(self.a,rid,r['revision'],**args)
        r=self.s.operator_resolve(self.a,rid,r['revision'],**args)
        self.assertEqual(self.s.slots(self.a)['cpu']['held'],0)
        self.s.observe(self.a,rid,r['revision'],'RUNNING')
        pool=self.s.slots(self.a)['cpu']; self.assertEqual(pool['held'],1); self.assertTrue(pool['paused'])
        with self.assertRaises(RunnerError):
            self.s.resume(self.a,'cpu',pool['paused'],'drained')
        self.send('gpu')
