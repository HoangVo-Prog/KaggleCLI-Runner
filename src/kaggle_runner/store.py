"""Durable local ledger. No credentials, SDK imports or remote calls.

Hold sender_lock(account_id, run_id) from before staging/reserving to receipt
commit. Never claim a different run returned by reserve on a keyed replay.
settle(..., revision=N) additionally guards reconciliation against stale reads.
Capacity rejection codes are CAPACITY_CPU / CAPACITY_GPU (retry_after in seconds).
report(...) returns runs, history_counts, cpu, gpu and total in one mapping.
"""
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import shutil
import tempfile
import time
from uuid import UUID, uuid4

from .credentials import validate_credential_ref
from .errors import RunnerError


def _no_links(path):
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            raise RunnerError('STORAGE_INTEGRITY', 'Linked storage paths are not supported.', 10)


@contextmanager
def _storage_io():
    try:
        yield
    except (OSError, UnicodeError) as exc:
        raise RunnerError('STORAGE_INTEGRITY', 'Local storage is unavailable or invalid.', 10) from exc


HOLD = "('RESERVED','DISPATCHING','UNCERTAIN','TRACKED')"
MAX = {'cpu': 5, 'gpu': 2}
QUOTA_FRESH_SECONDS = 300  # cached GPU quota observation age reported as fresh
SCHEMA_VERSION = 3
# Private datasets that hold caller API keys. References and fingerprints only, never contents.
API_DATASETS_DDL = """CREATE TABLE IF NOT EXISTS api_datasets(account_id TEXT NOT NULL REFERENCES accounts(account_id),
 ref TEXT NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('created','external')), fingerprint TEXT,
 files TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL CHECK(state IN ('CREATING','READY','EXPOSED')),
 created_at TEXT NOT NULL, verified_at TEXT, PRIMARY KEY(account_id,ref),
 CHECK((origin='created') = (fingerprint IS NOT NULL)));
CREATE UNIQUE INDEX IF NOT EXISTS idx_api_datasets_created ON api_datasets(account_id,fingerprint) WHERE origin='created';
CREATE INDEX IF NOT EXISTS idx_api_datasets_ref ON api_datasets(ref);
"""
SCHEMA = f"""
CREATE TABLE installation(id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, layout INTEGER NOT NULL);
CREATE TABLE accounts(account_id TEXT PRIMARY KEY, username TEXT NOT NULL, canonical TEXT UNIQUE NOT NULL,
 credential_ref TEXT NOT NULL DEFAULT 'env:KAGGLE_API_TOKEN',
 alias TEXT, enabled INTEGER NOT NULL DEFAULT 1, draining INTEGER NOT NULL DEFAULT 0,
 priority INTEGER NOT NULL DEFAULT 100, tags TEXT NOT NULL DEFAULT '[]');
CREATE TABLE runs(run_id TEXT PRIMARY KEY NOT NULL, account_id TEXT NOT NULL, compute TEXT NOT NULL,
 fingerprint TEXT NOT NULL, key TEXT, expected_slug TEXT NOT NULL, created_at TEXT NOT NULL,
 phase TEXT NOT NULL CHECK(phase IN ('RESERVED','DISPATCHING','UNCERTAIN','TRACKED','NOT_SENT','REJECTED','FINISHED','OPERATOR_RESOLVED')),
 revision INTEGER NOT NULL, generation INTEGER NOT NULL, payload TEXT NOT NULL,
 routing_mode TEXT NOT NULL DEFAULT 'auto', attempt_index INTEGER NOT NULL DEFAULT 1,
 submitted_by TEXT, intent_group_id TEXT,
 UNIQUE(account_id,run_id), UNIQUE(account_id,compute,run_id), UNIQUE(account_id,expected_slug), UNIQUE(account_id,key),
 FOREIGN KEY(account_id,compute) REFERENCES pools(account_id,compute));
CREATE TABLE pools(account_id TEXT NOT NULL REFERENCES accounts(account_id), compute TEXT NOT NULL,
 budget INTEGER NOT NULL CHECK(typeof(budget)='integer' AND ((compute='cpu' AND budget BETWEEN 0 AND 5) OR (compute='gpu' AND budget BETWEEN 0 AND 2))),
 generation INTEGER NOT NULL DEFAULT 0, gated INTEGER NOT NULL DEFAULT 0, rejected_run TEXT, rejected_at TEXT,
 reason TEXT, retry_at TEXT, server_until TEXT, trial TEXT, paused TEXT, PRIMARY KEY(account_id,compute),
 FOREIGN KEY(account_id,compute,trial) REFERENCES runs(account_id,compute,run_id),
 FOREIGN KEY(account_id,compute,rejected_run) REFERENCES runs(account_id,compute,run_id));
CREATE TABLE events(sequence INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(account_id),
 compute TEXT, run_id TEXT, at TEXT NOT NULL, change TEXT NOT NULL, evidence TEXT,
 FOREIGN KEY(account_id,run_id) REFERENCES runs(account_id,run_id),
 FOREIGN KEY(account_id,compute) REFERENCES pools(account_id,compute),
 FOREIGN KEY(account_id,compute,run_id) REFERENCES runs(account_id,compute,run_id));
CREATE TABLE member_quotas(member TEXT PRIMARY KEY, max_cpu_holds INTEGER, max_gpu_holds INTEGER, weekly_gpu_seconds REAL);
CREATE TRIGGER stable_run_identity BEFORE UPDATE OF run_id,account_id,compute,fingerprint,key,expected_slug,created_at ON runs
BEGIN SELECT RAISE(ABORT,'immutable run identity'); END;
CREATE TRIGGER stable_account_identity BEFORE UPDATE OF account_id,canonical ON accounts
BEGIN SELECT RAISE(ABORT,'immutable account identity'); END;
CREATE UNIQUE INDEX idx_accounts_alias ON accounts(alias) WHERE alias IS NOT NULL;
CREATE INDEX idx_runs_key ON runs(key) WHERE key IS NOT NULL;
CREATE INDEX active ON runs(account_id,compute,phase,run_id) WHERE phase IN {HOLD};
CREATE INDEX ambiguity ON runs(account_id,fingerprint,phase);
CREATE INDEX history ON runs(account_id,created_at DESC,run_id DESC);
CREATE INDEX pool_history ON runs(account_id,compute,created_at DESC,run_id DESC);
CREATE INDEX run_events ON events(account_id,run_id,sequence);
""" + API_DATASETS_DDL


def now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')


def utc(value):
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if dt.utcoffset() is None:
            raise ValueError
        return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00','Z')
    except (TypeError, ValueError):
        raise RunnerError('INVALID_TIME', 'Expected dated evidence with timezone.', 2) from None


def _after_seconds(observed, seconds):
    try:
        return utc(datetime.fromisoformat(observed) + timedelta(seconds=seconds))
    except OverflowError:
        return '9999-12-31T23:59:59.999999Z'


def uuid_text(value):
    try:
        if str(value) not in (str(UUID(str(value))), UUID(str(value)).hex):
            raise ValueError
    except ValueError:
        raise RunnerError('INVALID_ID', 'Expected a run or account UUID.', 2) from None
    return str(value)


@contextmanager
def filelock(path, wait=False, seconds=4):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as f:
        end = time.monotonic() + (seconds if wait else 0)
        if os.name == 'nt':
            import msvcrt
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= end:
                        raise RunnerError('BUSY', 'Another local operation holds this lock.', 5) from None
                    time.sleep(.025)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= end:
                        raise RunnerError('BUSY', 'Another local operation holds this lock.', 5) from None
                    time.sleep(.025)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).absolute()
        self.db_path = self.root / 'ledger.sqlite3'
        marker = self.root / 'installation.id'
        with filelock(self.root / 'install.lock', wait=True):
            if not self.db_path.exists() and not marker.exists():
                if any(p.name != 'install.lock' for p in self.root.iterdir()):
                    raise RunnerError('STORAGE_INTEGRITY', 'Missing ledger in nonempty installation.', 10)
                self.identity = str(uuid4())
                with marker.open('x', encoding='ascii') as f:
                    f.write(self.identity)
                    f.flush()
                    os.fsync(f.fileno())
                with self._connection(create=True) as db:
                    db.executescript('BEGIN IMMEDIATE;' + SCHEMA)
                    db.execute('INSERT INTO installation VALUES(?,?,1)', (self.identity, SCHEMA_VERSION))
                    db.commit()
            else:
                if not self.db_path.is_file() or not marker.is_file():
                    raise RunnerError('STORAGE_INTEGRITY', 'Missing installation marker or ledger.', 10)
                self.identity = marker.read_text(encoding='ascii')
                with self._connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    inst = db.execute('SELECT schema_version, layout FROM installation WHERE id=?', (self.identity,)).fetchone()
                    if not inst or inst['layout'] != 1 or inst['schema_version'] not in (1, 2, SCHEMA_VERSION):
                        raise RunnerError('STORAGE_INTEGRITY', 'Installation identity or version mismatch.', 10)
                    if inst['schema_version'] == 1:
                        self._migrate_v1_to_v2(db)
                    if inst['schema_version'] in (1, 2):
                        self._migrate_v2_to_v3(db)
                    db.commit()

    @staticmethod
    def _migrate_v1_to_v2(db):
        acct_cols = {r['name'] for r in db.execute('PRAGMA table_info(accounts)').fetchall()}
        for col, ddl in [
            ('alias', 'ALTER TABLE accounts ADD COLUMN alias TEXT'),
            ('enabled', 'ALTER TABLE accounts ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1'),
            ('draining', 'ALTER TABLE accounts ADD COLUMN draining INTEGER NOT NULL DEFAULT 0'),
            ('priority', 'ALTER TABLE accounts ADD COLUMN priority INTEGER NOT NULL DEFAULT 100'),
            ('tags', "ALTER TABLE accounts ADD COLUMN tags TEXT NOT NULL DEFAULT '[]'"),
        ]:
            if col not in acct_cols:
                db.execute(ddl)
        db.execute('UPDATE accounts SET alias = canonical WHERE alias IS NULL')
        run_cols = {r['name'] for r in db.execute('PRAGMA table_info(runs)').fetchall()}
        for col, ddl in [
            ('routing_mode', "ALTER TABLE runs ADD COLUMN routing_mode TEXT NOT NULL DEFAULT 'auto'"),
            ('attempt_index', 'ALTER TABLE runs ADD COLUMN attempt_index INTEGER NOT NULL DEFAULT 1'),
            ('submitted_by', 'ALTER TABLE runs ADD COLUMN submitted_by TEXT'),
            ('intent_group_id', 'ALTER TABLE runs ADD COLUMN intent_group_id TEXT'),
        ]:
            if col not in run_cols:
                db.execute(ddl)
        db.execute('CREATE TABLE IF NOT EXISTS member_quotas(member TEXT PRIMARY KEY, max_cpu_holds INTEGER, max_gpu_holds INTEGER, weekly_gpu_seconds REAL)')
        db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_alias ON accounts(alias) WHERE alias IS NOT NULL')
        db.execute('CREATE INDEX IF NOT EXISTS idx_runs_key ON runs(key) WHERE key IS NOT NULL')
        db.execute('UPDATE installation SET schema_version=2')

    @staticmethod
    def _migrate_v2_to_v3(db):
        for statement in API_DATASETS_DDL.split(';'):
            if statement.strip():
                db.execute(statement)
        db.execute('UPDATE installation SET schema_version=?', (SCHEMA_VERSION,))

    @contextmanager
    def _connection(self, create=False):
        db = None
        try:
            db = sqlite3.connect(self.db_path.as_uri() + ('?mode=rwc' if create else '?mode=rw'),
                                 uri=True, isolation_level=None, timeout=4)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            yield db
        except sqlite3.DatabaseError as exc:
            if getattr(exc, 'sqlite_errorcode', 0) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise RunnerError('BUSY', 'Ledger is busy.', 5) from None
            raise RunnerError('STORAGE_INTEGRITY', 'Ledger constraint or storage failure.', 10) from exc
        finally:
            if db is not None:
                db.close()

    @contextmanager
    def _tx(self, write=False):
        with self._connection() as db:
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            if not db.execute('SELECT 1 FROM installation WHERE id=? AND schema_version=? AND layout=1', (self.identity, SCHEMA_VERSION)).fetchone():
                raise RunnerError('STORAGE_INTEGRITY', 'Installation identity or version mismatch.', 10)
            yield db
            db.commit()

    @staticmethod
    def _event(db, a, change, c=None, rid=None, evidence=None):
        db.execute('INSERT INTO events(account_id,compute,run_id,at,change,evidence) VALUES(?,?,?,?,?,?)',
                   (a,c,rid,now(),change,evidence))

    @staticmethod
    def _provider_throttle(db, account_id):
        row = db.execute("SELECT at,evidence FROM events WHERE account_id=? AND run_id IS NULL "
                         "AND change='PROVIDER_RATE_LIMIT' ORDER BY sequence DESC LIMIT 1", (account_id,)).fetchone()
        if row:
            return {'scope': 'account', 'account_id': account_id, 'code': 'RATE_LIMIT', 'observed_at': row['at'],
                    'not_before': row['evidence'], 'active': now() < row['evidence']}

    def _check_provider(self, db, account_id):
        record = self._provider_throttle(db, account_id)
        if record and record['active']:
            raise RunnerError('RATE_LIMIT', 'Account provider backoff until ' + record['not_before'], 7)

    def check_provider(self, account_id):
        with self._tx() as db:
            self._check_provider(db, account_id)

    # GPU quota lifecycle. Observations reuse account-scoped events (no schema migration):
    #   GPU_QUOTA_OBSERVED    provider GetAcceleratorQuotaStatistics values (JSON evidence)
    #   GPU_QUOTA_READ_FAILED failed quota read (code); never changes availability
    #   GPU_QUOTA_EXHAUSTED   SaveKernel refused a GPU run for quota (run-attributed)
    # Availability changes only on provider evidence, never on local time alone.
    _QUOTA_EVENTS = ('GPU_QUOTA_OBSERVED', 'GPU_QUOTA_READ_FAILED', 'GPU_QUOTA_EXHAUSTED')
    _QUOTA_FIELDS = ('total_seconds', 'used_seconds', 'reserved_seconds', 'minimum_seconds', 'refresh_at')

    @classmethod
    def _gpu_quota(cls, db, account_id):
        latest = {}
        for change in cls._QUOTA_EVENTS:
            latest[change] = db.execute('SELECT sequence,at,run_id,evidence FROM events WHERE account_id=? AND change=? '
                                        'ORDER BY sequence DESC LIMIT 1', (account_id, change)).fetchone()
        obs, fail, rej = (latest[c] for c in cls._QUOTA_EVENTS)
        try:
            values = json.loads(obs['evidence']) if obs else dict.fromkeys(cls._QUOTA_FIELDS)
            if not isinstance(values, dict):
                raise ValueError
            # A read is only as new as its request: a SaveKernel quota refusal recorded after
            # the read was requested is not superseded by that read (older rows: record time).
            requested_at = values.get('requested_at') or (obs['at'] if obs else None)
            if not isinstance(requested_at, (str, type(None))):
                raise ValueError
            values = {k: values.get(k) for k in cls._QUOTA_FIELDS}
            failure = json.loads(fail['evidence']) if fail else None
        except (TypeError, ValueError, RecursionError):
            raise RunnerError('STORAGE_INTEGRITY', 'Invalid quota observation.', 10) from None
        t = now()
        total, used = values['total_seconds'], values['used_seconds']
        remaining = max(0.0, total - used) if total is not None and used is not None else None
        if rej and (not obs or rej['sequence'] > obs['sequence'] or rej['at'] >= requested_at):
            availability, source = 'exhausted', 'SaveKernel'
        elif obs:
            source = 'GetAcceleratorQuotaStatistics'
            availability = 'unknown' if remaining is None else 'exhausted' if remaining <= 0 else 'available'
        else:
            availability, source = 'unknown', None
        age = (datetime.fromisoformat(t) - datetime.fromisoformat(obs['at'])).total_seconds() if obs else None
        refresh_at = values['refresh_at']
        refresh_due = bool(refresh_at and t >= refresh_at)
        # Automatic recheck while exhausted: only after the provider refresh time, only until a
        # successful read made after that time, and at most once per QUOTA_FRESH_SECONDS after
        # a failed read, so a transient failure delays but never permanently blocks recovery.
        observed_since = bool(obs and refresh_at and obs['at'] >= refresh_at)
        failed_recently = bool(fail and refresh_at and fail['at'] >= refresh_at and
                               (datetime.fromisoformat(t) - datetime.fromisoformat(fail['at'])).total_seconds()
                               < QUOTA_FRESH_SECONDS)
        return {'scope': 'account', 'account_id': account_id, 'category': 'gpu', 'source': source,
                'availability': availability, **{k: values[k] for k in cls._QUOTA_FIELDS if k != 'refresh_at'},
                'remaining_seconds': remaining, 'refresh_at': refresh_at, 'observed_at': obs['at'] if obs else None,
                'age_seconds': age, 'fresh_for_seconds': QUOTA_FRESH_SECONDS,
                'freshness': 'never_observed' if not obs else 'fresh' if age <= QUOTA_FRESH_SECONDS else 'stale',
                'refresh_due': refresh_due,
                'recheck_due': availability == 'exhausted' and refresh_due and not observed_since and not failed_recently,
                'last_read_error': ({'code': failure.get('code'), 'at': fail['at']}
                                    if fail and (not obs or fail['sequence'] > obs['sequence']) else None),
                'exhausted_by': {'run_id': rej['run_id'], 'at': rej['at']} if source == 'SaveKernel' else None,
                'sequence': max((r['sequence'] for r in (obs, fail) if r), default=0)}

    def gpu_quota(self, account_id):
        with self._tx() as db:
            return self._gpu_quota(db, account_id)

    def _check_gpu_quota(self, db, account_id):
        quota = self._gpu_quota(db, account_id)
        if quota['availability'] == 'exhausted':
            raise RunnerError('GPU_QUOTA_EXHAUSTED', 'Provider reported GPU quota exhausted (' + quota['source'] +
                              '); refresh at ' + str(quota['refresh_at'] or 'unknown') +
                              '. Run kgr slots --quota for a fresh provider observation.', 4)

    def check_gpu_quota(self, account_id):
        with self._tx() as db:
            self._check_gpu_quota(db, account_id)

    def record_quota(self, account_id, observed=None, error=None, requested_at=None):
        outdated = False
        with self._tx(True) as db:
            self._pool(db, account_id, 'gpu')
            if error is None:
                if not isinstance(observed, dict) or set(observed) != set(self._QUOTA_FIELDS):
                    raise RunnerError('MALFORMED_QUOTA', 'Malformed quota observation.', 7)
                # A reply for an earlier quota window than already recorded is outdated provider
                # data: recorded as a failed read, it never changes availability.
                previous = self._gpu_quota(db, account_id)['refresh_at']
                outdated = bool(previous and observed['refresh_at'] and observed['refresh_at'] < previous)
                error = 'OUTDATED_QUOTA' if outdated else None
            if error is not None:
                self._event(db, account_id, 'GPU_QUOTA_READ_FAILED', evidence=json.dumps({'code': str(error)}))
            else:
                evidence = {**observed, 'requested_at': requested_at} if requested_at else observed
                self._event(db, account_id, 'GPU_QUOTA_OBSERVED', evidence=json.dumps(evidence))
            snapshot = self._gpu_quota(db, account_id)
        if outdated:
            raise RunnerError('OUTDATED_QUOTA', 'Provider quota window precedes recorded evidence; not applied.', 7)
        return snapshot

    @contextmanager
    def quota_lock(self, account_id):
        """Single-flight quota reads per account across processes."""
        path = self.root / 'locks' / ('quota-' + uuid_text(account_id) + '.lock')
        with _storage_io():
            _no_links(path)
        with filelock(path, wait=True, seconds=45):
            yield

    def record_rate_limit(self, account_id, seconds):
        # Reuse account-only events; no schema migration, no CPU/GPU feedback. Serialize
        # updates so concurrent shorter responses cannot shorten a longer restriction.
        with self._tx(True) as db:
            observed = now()
            try:
                until = utc(datetime.fromisoformat(observed) + timedelta(seconds=seconds))
            except OverflowError:
                until = '9999-12-31T23:59:59.999999Z'
            previous = self._provider_throttle(db, account_id)
            until = max(until, previous['not_before']) if previous else until
            db.execute("INSERT INTO events(account_id,at,change,evidence) VALUES(?,?,'PROVIDER_RATE_LIMIT',?)",
                       (account_id, observed, until))

    @staticmethod
    def _decode_account(row):
        if row is None:
            return None
        d = dict(row)
        try:
            tags = json.loads(d.get('tags') or '[]')
            if not isinstance(tags, list):
                tags = []
        except (TypeError, ValueError):
            tags = []
        d['tags'] = [str(t) for t in tags]
        d['enabled'] = bool(d.get('enabled', 1))
        d['draining'] = bool(d.get('draining', 0))
        d['alias'] = d.get('alias') or d.get('canonical')
        d['priority'] = int(d.get('priority') if d.get('priority') is not None else 100)
        d.pop('canonical', None)
        return d

    @staticmethod
    def _norm_tags(tags):
        if not tags:
            return []
        seen, out = set(), []
        for t in tags:
            if not isinstance(t, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', t):
                raise RunnerError('INVALID_INPUT', 'Invalid account tag.', 2)
            low = t.lower()
            if low not in seen:
                seen.add(low)
                out.append(low)
        return sorted(out)

    @staticmethod
    def _validate_alias(alias):
        if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', alias):
            raise RunnerError('INVALID_INPUT', 'Invalid account alias.', 2)
        return alias.lower()

    def configure(self, owner, cpu_limit=None, gpu_limit=None):
        if not isinstance(owner,str) or not re.fullmatch(r'[A-Za-z0-9_-]+', owner):
            raise RunnerError('INVALID_OWNER','Invalid Kaggle username.',2)
        with self._tx(True) as db:
            row = db.execute('SELECT * FROM accounts ORDER BY rowid LIMIT 1').fetchone()
            if row and row['canonical'] != owner.lower():
                raise RunnerError('ACCOUNT_CONFLICT','A different account is registered.',5)
            a = row['account_id'] if row else str(uuid4())
            if not row:
                db.execute('INSERT INTO accounts(account_id,username,canonical,alias) VALUES(?,?,?,?)',(a,owner,owner.lower(),owner.lower()))
            elif not row['alias']:
                db.execute('UPDATE accounts SET alias=? WHERE account_id=?', (owner.lower(), a))
            for c, n in [('cpu',cpu_limit),('gpu',gpu_limit)]:
                if n is not None and (type(n) is not int or not 0 <= n <= MAX[c]):
                    raise RunnerError('INVALID_LIMIT',f'Invalid {c} limit.',2)
                if not row:
                    db.execute('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)',(a,c,MAX[c] if n is None else n))
                elif n is not None:
                    db.execute('UPDATE pools SET budget=? WHERE account_id=? AND compute=?',(n,a,c))
            self._event(db,a,'CONFIGURE')
            return self._decode_account(db.execute('SELECT * FROM accounts WHERE account_id=?', (a,)).fetchone())

    def add_account(self, owner, alias, credential_ref='env:KAGGLE_API_TOKEN', *, cpu_limit=None, gpu_limit=None, priority=100, tags=None):
        if not isinstance(owner, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', owner):
            raise RunnerError('INVALID_OWNER', 'Invalid Kaggle username.', 2)
        alias_norm = self._validate_alias(alias)
        cred_ref = validate_credential_ref(credential_ref)
        if type(priority) is not int:
            raise RunnerError('INVALID_INPUT', 'Priority must be an integer.', 2)
        norm_tags = self._norm_tags(tags)
        for c, n in [('cpu', cpu_limit), ('gpu', gpu_limit)]:
            if n is not None and (type(n) is not int or not 0 <= n <= MAX[c]):
                raise RunnerError('INVALID_LIMIT', f'Invalid {c} limit.', 2)
        with self._tx(True) as db:
            if db.execute('SELECT 1 FROM accounts WHERE canonical=?', (owner.lower(),)).fetchone():
                raise RunnerError('ACCOUNT_CONFLICT', 'Account username is already registered.', 5)
            if db.execute('SELECT 1 FROM accounts WHERE alias=?', (alias_norm,)).fetchone():
                raise RunnerError('ACCOUNT_CONFLICT', 'Account alias is already registered.', 5)
            aid = str(uuid4())
            db.execute('INSERT INTO accounts(account_id,username,canonical,credential_ref,alias,enabled,draining,priority,tags) VALUES(?,?,?,?,?,1,0,?,?)',
                       (aid, owner, owner.lower(), cred_ref, alias_norm, priority, json.dumps(norm_tags)))
            for c, n in [('cpu', cpu_limit), ('gpu', gpu_limit)]:
                db.execute('INSERT INTO pools(account_id,compute,budget) VALUES(?,?,?)', (aid, c, MAX[c] if n is None else n))
            self._event(db, aid, 'ACCOUNT_ADDED', evidence=json.dumps({'alias': alias_norm, 'credential_ref': cred_ref}))
            return self._decode_account(db.execute('SELECT * FROM accounts WHERE account_id=?', (aid,)).fetchone())

    def accounts(self, *, enabled_only=False, tag=None):
        tag_norm = tag.lower() if isinstance(tag, str) else None
        with self._tx() as db:
            sql = 'SELECT * FROM accounts'
            if enabled_only:
                sql += ' WHERE enabled=1 AND draining=0'
            sql += ' ORDER BY priority DESC, rowid ASC'
            rows = [self._decode_account(r) for r in db.execute(sql).fetchall()]
            if tag_norm:
                rows = [r for r in rows if tag_norm in r['tags']]
            return rows

    def _find_account(self, db, identifier):
        if not isinstance(identifier, str) or not identifier.strip():
            raise RunnerError('ACCOUNT_NOT_FOUND', 'Unknown account identifier.', 2)
        ident = identifier.strip()
        row = db.execute('SELECT * FROM accounts WHERE account_id=? OR alias=? OR canonical=?',
                         (ident, ident.lower(), ident.lower())).fetchone()
        if not row:
            raise RunnerError('ACCOUNT_NOT_FOUND', f'Unknown account: {ident}.', 2)
        return self._decode_account(row)

    def account_by_ref(self, identifier):
        with self._tx() as db:
            return self._find_account(db, identifier)

    def account(self, account_id=None):
        with self._tx() as db:
            if account_id is not None:
                return self._find_account(db, account_id)
            row = db.execute('SELECT * FROM accounts ORDER BY rowid LIMIT 1').fetchone()
            if not row:
                raise RunnerError('NOT_CONFIGURED','Configure an account first.',2)
            return self._decode_account(row)

    def update_account(self, identifier, *, cpu_limit=None, gpu_limit=None, priority=None, enabled=None, draining=None, add_tags=None, remove_tags=None):
        with self._tx(True) as db:
            acc = self._find_account(db, identifier)
            aid = acc['account_id']
            for c, n in [('cpu', cpu_limit), ('gpu', gpu_limit)]:
                if n is not None:
                    if type(n) is not int or not 0 <= n <= MAX[c]:
                        raise RunnerError('INVALID_LIMIT', f'Invalid {c} limit.', 2)
                    db.execute('UPDATE pools SET budget=? WHERE account_id=? AND compute=?', (n, aid, c))
            fields, params = [], []
            if priority is not None:
                if type(priority) is not int:
                    raise RunnerError('INVALID_INPUT', 'Priority must be an integer.', 2)
                fields.append('priority=?'); params.append(priority)
            if enabled is not None:
                fields.append('enabled=?'); params.append(1 if enabled else 0)
            if draining is not None:
                fields.append('draining=?'); params.append(1 if draining else 0)
            tags = set(acc['tags'])
            if add_tags:
                tags.update(self._norm_tags(add_tags))
            if remove_tags:
                tags.difference_update(t.lower() for t in remove_tags)
            if add_tags or remove_tags:
                fields.append('tags=?'); params.append(json.dumps(sorted(tags)))
            if fields:
                db.execute(f"UPDATE accounts SET {','.join(fields)} WHERE account_id=?", (*params, aid))
            self._event(db, aid, 'ACCOUNT_UPDATED')
            return self._find_account(db, aid)

    def rotate_account(self, identifier, credential_ref):
        cred_ref = validate_credential_ref(credential_ref)
        with self._tx(True) as db:
            acc = self._find_account(db, identifier)
            aid = acc['account_id']
            db.execute('UPDATE accounts SET credential_ref=? WHERE account_id=?', (cred_ref, aid))
            self._event(db, aid, 'ACCOUNT_ROTATED', evidence=json.dumps({'credential_ref': cred_ref}))
            return self._find_account(db, aid)

    def drain_account(self, identifier, reason='manual drain'):
        if not isinstance(reason, str) or not reason.strip():
            raise RunnerError('EVIDENCE_REQUIRED', 'Drain requires a reason.', 2)
        with self._tx(True) as db:
            acc = self._find_account(db, identifier)
            aid = acc['account_id']
            t = now()
            db.execute('UPDATE accounts SET draining=1 WHERE account_id=?', (aid,))
            db.execute('UPDATE pools SET paused=coalesce(paused, ?), generation=generation+1, trial=NULL WHERE account_id=?', (t, aid))
            self._event(db, aid, 'ACCOUNT_DRAINED', evidence=reason.strip())
            return self._find_account(db, aid)

    def remove_account(self, identifier):
        with self._tx(True) as db:
            acc = self._find_account(db, identifier)
            aid = acc['account_id']
            if db.execute('SELECT 1 FROM runs WHERE account_id=? LIMIT 1', (aid,)).fetchone():
                raise RunnerError('ACCOUNT_IN_USE', 'Account has historical or active runs; disable or drain it instead.', 5)
            if db.execute('SELECT 1 FROM api_datasets WHERE account_id=? LIMIT 1', (aid,)).fetchone():
                raise RunnerError('ACCOUNT_IN_USE', 'Account has registered API datasets; run kgr api remove first.', 5)
            db.execute('DELETE FROM events WHERE account_id=?', (aid,))
            db.execute('DELETE FROM pools WHERE account_id=?', (aid,))
            db.execute('DELETE FROM accounts WHERE account_id=?', (aid,))
            return acc

    def set_member_quota(self, member, *, max_cpu_holds=None, max_gpu_holds=None, weekly_gpu_seconds=None):
        if not isinstance(member, str) or not member.strip():
            raise RunnerError('INVALID_INPUT', 'Member name is required.', 2)
        for v in (max_cpu_holds, max_gpu_holds):
            if v is not None and (type(v) is not int or v < 0):
                raise RunnerError('INVALID_INPUT', 'Hold cap must be a non-negative integer.', 2)
        if weekly_gpu_seconds is not None and (isinstance(weekly_gpu_seconds, bool) or not isinstance(weekly_gpu_seconds, (int, float)) or weekly_gpu_seconds < 0):
            raise RunnerError('INVALID_INPUT', 'Weekly GPU seconds must be non-negative.', 2)
        m = member.strip()
        with self._tx(True) as db:
            db.execute('INSERT INTO member_quotas(member,max_cpu_holds,max_gpu_holds,weekly_gpu_seconds) VALUES(?,?,?,?) '
                       'ON CONFLICT(member) DO UPDATE SET max_cpu_holds=excluded.max_cpu_holds, max_gpu_holds=excluded.max_gpu_holds, weekly_gpu_seconds=excluded.weekly_gpu_seconds',
                       (m, max_cpu_holds, max_gpu_holds, float(weekly_gpu_seconds) if weekly_gpu_seconds is not None else None))
            return dict(db.execute('SELECT * FROM member_quotas WHERE member=?', (m,)).fetchone())

    def list_member_quotas(self):
        with self._tx() as db:
            return [dict(r) for r in db.execute('SELECT * FROM member_quotas ORDER BY member').fetchall()]

    def remove_member_quota(self, member):
        with self._tx(True) as db:
            cur = db.execute('DELETE FROM member_quotas WHERE member=?', (member.strip(),))
            if not cur.rowcount:
                raise RunnerError('NOT_FOUND', f'No quota policy for member {member}.', 2)
            return {'member': member.strip(), 'removed': True}

    def _check_member_quota(self, db, member, compute):
        if not member:
            return
        q = db.execute('SELECT * FROM member_quotas WHERE member=?', (member,)).fetchone()
        if not q:
            return
        held = db.execute(f"SELECT count(*) FROM runs WHERE submitted_by=? AND compute=? AND phase IN {HOLD}", (member, compute)).fetchone()[0]
        cap = q['max_cpu_holds'] if compute == 'cpu' else q['max_gpu_holds']
        if cap is not None and held >= cap:
            raise RunnerError('MEMBER_QUOTA_EXCEEDED', f'Member {member} reached {compute.upper()} hold limit ({cap}).', 4)
        if compute == 'gpu' and q['weekly_gpu_seconds'] is not None:
            week_ago = utc(datetime.fromisoformat(now()) - timedelta(days=7))
            used = db.execute(
                "SELECT coalesce(sum(coalesce(json_extract(payload,'$.timeout_seconds'), 3600)), 0) "
                "FROM runs WHERE submitted_by=? AND compute='gpu' AND phase IN ('RESERVED','DISPATCHING','UNCERTAIN','TRACKED','FINISHED') AND created_at >= ?",
                (member, week_ago)).fetchone()[0]
            if used >= q['weekly_gpu_seconds']:
                raise RunnerError('MEMBER_QUOTA_EXHAUSTED', f'Member {member} exhausted weekly GPU budget.', 4)

    def run_dir(self, account_id, run_id):
        return self.root / 'runs' / uuid_text(account_id) / uuid_text(run_id)

    @contextmanager
    def sender_lock(self, account_id, run_id):
        if account_id is not None:
            uuid_text(account_id)
        path = self.root / 'locks' / ('dispatch-' + uuid_text(run_id) + '.lock')
        with _storage_io():
            _no_links(path)
            with filelock(path):
                yield

    def create_run_dir(self, a, rid):
        folder = self.run_dir(a, rid)
        with _storage_io():
            _no_links(folder)
            folder.mkdir(parents=True, exist_ok=False)
        return folder

    def discard_unreserved(self, a, rid):
        # Never discard evidence of a reservation with an unknown commit outcome.
        with self._tx() as db:
            if db.execute('SELECT 1 FROM runs WHERE run_id=?',(rid,)).fetchone():
                return
        folder = self.run_dir(a, rid)
        with _storage_io():
            _no_links(folder)
            shutil.rmtree(folder)

    def put_snapshot(self, a, rid, name, data):
        if name not in ('work.py','work.ipynb','kernel-metadata.json'):
            raise RunnerError('INVALID_SOURCE','Invalid staged filename.',2)
        path = self.run_dir(a,rid) / 'package' / name
        with _storage_io():
            _no_links(path)
            path.parent.mkdir(exist_ok=True)
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
                    tmp = Path(f.name)
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                if os.name == 'nt':
                    os.rename(tmp, path)  # Native Windows: atomic, fails if destination exists.
                else:
                    os.link(tmp, path)  # POSIX: atomic, fails with FileExistsError if destination exists.
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
        return path

    def read_snapshot(self, run):
        try:
            meta = run['metadata']
            name = {'script':'work.py', 'notebook':'work.ipynb'}[run['kind']]
            path = self.run_dir(run['account_id'],run['run_id']) / 'package' / name
            manifest = path.with_name('kernel-metadata.json')
            for item in (path, manifest):
                _no_links(item)
                if not item.is_file():
                    raise ValueError
            if str(path) != run['snapshot'] or not isinstance(meta,dict):
                raise ValueError
            body = path.read_bytes()
            disk = json.loads(manifest.read_bytes())
            # Canonical JSON comparison distinguishes booleans from numbers.
            encode = lambda obj: json.dumps(obj,sort_keys=True,separators=(',',':'))
            settings = {k:v for k,v in meta.items() if k not in ('id','title')}
            identity = encode(dict(sha256=run['sha256'],settings=settings,timeout_seconds=run['timeout_seconds']))
            if (hashlib.sha256(body).hexdigest() != run['sha256'] or encode(disk) != encode(meta)
                    or meta['code_file'] != name or meta['title'] != run['expected_slug']
                    or meta['id'] != run['username']+'/'+run['expected_slug']
                    or hashlib.sha256(identity.encode()).hexdigest() != run['fingerprint']):
                raise ValueError
            return body
        except (OSError,ValueError,TypeError,KeyError,RecursionError):
            raise RunnerError('SNAPSHOT_CHANGED','Original source or manifest failed integrity checks.',10) from None

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        row = dict(row)
        try:
            payload = json.loads(row.pop('payload'))
            if not isinstance(payload, dict) or not isinstance(payload.get('metadata'),dict):
                raise ValueError
            return {**payload, **row}
        except (ValueError, TypeError, RecursionError):
            raise RunnerError('STORAGE_INTEGRITY','Invalid run payload.',10) from None

    def _run(self, db, a, rid):
        row = self._decode(db.execute('SELECT * FROM runs WHERE account_id=? AND run_id=?',(a,rid)).fetchone())
        if row is None:
            raise RunnerError('RUN_NOT_FOUND','No such run in this account.',2)
        return row

    def get(self, run_id):
        with self._tx() as db:
            row = self._decode(db.execute('SELECT * FROM runs WHERE run_id=?',(run_id,)).fetchone())
            if row is None:
                raise RunnerError('RUN_NOT_FOUND','Unknown run ID.',2)
            return row

    def by_key(self, account_id, key):
        with self._tx() as db:
            return self._decode(db.execute('SELECT * FROM runs WHERE account_id=? AND key=?',(account_id,key)).fetchone())

    def by_key_any(self, key):
        with self._tx() as db:
            return self._decode(db.execute(
                "SELECT * FROM runs WHERE key=? ORDER BY CASE WHEN phase='REJECTED' THEN 1 ELSE 0 END, created_at DESC, rowid DESC LIMIT 1",
                (key,)).fetchone())

    @staticmethod
    def _pool(db,a,c):
        p = db.execute('SELECT * FROM pools WHERE account_id=? AND compute=?',(a,c)).fetchone()
        if p is None:
            raise RunnerError('UNKNOWN_POOL','Unknown account or compute pool.',2)
        return p

    @staticmethod
    def _ambiguous(db,a,fp,rid):
        row = db.execute("SELECT phase,run_id FROM runs WHERE account_id=? AND fingerprint=? AND run_id<>? AND phase IN ('UNCERTAIN','DISPATCHING') LIMIT 1",(a,fp,rid)).fetchone()
        if row:
            raise RunnerError('DISPATCH_IN_PROGRESS' if row['phase']=='DISPATCHING' else 'UNRESOLVED_INTENT',f"Reconcile run {row['run_id']} before a new send.",5)

    def _pool_slots(self,db,a,c):
        p = self._pool(db,a,c)
        groups = dict(db.execute(f'SELECT phase,count(*) FROM runs WHERE account_id=? AND compute=? AND phase IN {HOLD} GROUP BY phase',(a,c)))
        held = sum(groups.values()); occ = groups.get('TRACKED',0)
        return {'limit':p['budget'],'occupied':occ,'held':held,'reserved':held-occ,'local_free':max(0,p['budget']-held),
                'paused':p['paused'],'gated':bool(p['gated']),'retry_at':p['retry_at'],'trial':p['trial'],
                'last_rejection':p['rejected_at'],'rejected_run':p['rejected_run'],'reason':p['reason']}

    def _slots(self,db,a):
        pools = {c:self._pool_slots(db,a,c) for c in MAX}
        pools['total'] = {k:sum(p[k] for p in pools.values()) for k in ('limit','occupied','reserved','held','local_free')}
        pools['provider_throttle'] = self._provider_throttle(db, a)
        quota = self._gpu_quota(db, a)
        quota.pop('sequence')
        pools['gpu_quota'] = quota  # cached provider evidence; independent of slot counts
        return pools

    def slots(self,account_id):
        with self._tx() as db:
            return self._slots(db,account_id)

    def reserve(self, account_id, run):
        with self._tx(True) as db:
            return self._reserve_tx(db, account_id, run)

    def _reserve_tx(self, db, account_id, run):
        a = account_id; c = run['compute']; rid = uuid_text(run['run_id']); fp = run['fingerprint']
        p = self._pool(db,a,c)
        if run.get('key') is not None:
            existing = self._decode(db.execute('SELECT * FROM runs WHERE account_id=? AND key=?',(a,run.get('key'))).fetchone())
            if existing:
                if existing['fingerprint'] != fp:
                    raise RunnerError('KEY_CONFLICT','Key belongs to a different intent.',5)
                return existing
        self._check_provider(db, a)
        if c == 'gpu':
            self._check_gpu_quota(db, a)  # same transaction as the slot decision
        self._ambiguous(db,a,fp,rid)
        if p['paused']:
            raise RunnerError('POOL_PAUSED','Pool is fenced.',5)
        if not self._pool_slots(db,a,c)['local_free']:
            raise RunnerError('LOCAL_CAPACITY','No local headroom.',4)
        self._check_member_quota(db, run.get('submitted_by'), c)
        t = now(); gen = p['generation']
        if p['gated']:
            if p['trial'] or p['retry_at'] > t:
                raise RunnerError('CAPACITY_GATE','Pool capacity gate is closed.',4)
            gen += 1
        payload = {k:run[k] for k in ('source_name','sha256','metadata','timeout_seconds','kind','adapter_version','shape','api_dataset') if k in run}
        acc_row = db.execute('SELECT username, alias, canonical FROM accounts WHERE account_id=?', (a,)).fetchone()
        payload.update(snapshot=str(run['snapshot']), username=acc_row['username'],
                       account_alias=acc_row['alias'] or acc_row['canonical'],
                       ref=None,url=None,version=None,kernel_id=None,status=None,observed_at=None,read_error=None,accepted_at=None,mismatch=None,code=None)
        db.execute('INSERT INTO runs(run_id,account_id,compute,fingerprint,key,expected_slug,created_at,phase,revision,generation,payload,routing_mode,attempt_index,submitted_by,intent_group_id) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (rid,a,c,fp,run.get('key'),run['expected_slug'],t,'RESERVED',0,gen,json.dumps(payload),
                    run.get('routing_mode','auto'), run.get('attempt_index',1), run.get('submitted_by'), run.get('intent_group_id')))
        if p['gated']:
            db.execute('UPDATE pools SET trial=?,generation=? WHERE account_id=? AND compute=?',(rid,gen,a,c))
        self._event(db,a,'RESERVED',c,rid)
        return self._run(db,a,rid)

    def _change(self,db,r,phase,**fields):
        args = (r['account_id'],r['run_id'],r['revision'])
        payload = json.loads(db.execute('SELECT payload FROM runs WHERE account_id=? AND run_id=?',args[:2]).fetchone()[0]); payload.update(fields)
        if not db.execute('UPDATE runs SET phase=?,revision=revision+1,payload=? WHERE account_id=? AND run_id=? AND revision=?',(phase,json.dumps(payload),*args)).rowcount:
            raise RunnerError('STALE_REVISION','Run changed.',5)
        self._event(db,r['account_id'],phase,r['compute'],r['run_id'])
        return self._run(db,*args[:2])

    def claim(self,account_id,run_id):
        with self._tx(True) as db:
            r = self._run(db,account_id,run_id); c = r['compute']; p = self._pool(db,account_id,c)
            if r['phase'] != 'RESERVED':
                raise RunnerError('CLAIM_CONFLICT','Run cannot be dispatched again.',5)
            self._check_provider(db, account_id)
            self._ambiguous(db,account_id,r['fingerprint'],run_id)
            if p['paused'] or r['generation'] != p['generation'] or (p['gated'] and p['trial'] != run_id):
                raise RunnerError('POOL_BLOCKED','Pool changed before dispatch.',5)
            if self._pool_slots(db,account_id,c)['held'] > p['budget']:
                raise RunnerError('LOCAL_CAPACITY','Limit lowered before dispatch.',4)
            return self._change(db,r,'DISPATCHING',dispatched_at=now())

    def settle(self,account_id,run_id,phase,**fields):
        a = account_id
        allowed = {'TRACKED':('DISPATCHING','UNCERTAIN'),'UNCERTAIN':('DISPATCHING',),'REJECTED':('DISPATCHING',),'NOT_SENT':('RESERVED',)}
        with self._tx(True) as db:
            r = self._run(db,a,run_id); c = r['compute']; p = self._pool(db,a,c)
            if r['revision'] != fields.pop('revision',r['revision']) or r['phase'] not in allowed.get(phase,()):
                raise RunnerError('STALE_REVISION','Run state changed or transition invalid.',5)
            t = now(); delay = fields.pop('retry_after',0) or 0
            data = {k:v for k,v in fields.items() if k in ('code','mismatch','ref','url','version','kernel_id')}
            if phase=='TRACKED':
                ref = r['expected_slug']; expected = ref if '/' in ref else r['username']+'/'+ref
                if (str(data.get('ref')).lower()!=expected.lower() or type(data.get('version')) is not int or data['version']<=0):
                    raise RunnerError('INVALID_RECEIPT','Acceptance requires exact ref and positive version.',6)
                data['accepted_at']=t
                data['queued_since']=t
                canonical = 'https://www.kaggle.com/code/' + expected
                # The adapter validates the receipt URL and strips query strings. Never
                # persist an arbitrary URL supplied by a transport or signed download.
                supplied = data.get('url')
                data['provider_url'] = supplied if supplied in (canonical, 'https://www.kaggle.com/' + expected) else None
                data['url'] = canonical
            else:
                for k in ('ref','url','version','kernel_id'):
                    data.pop(k,None)
            code = data.get('code'); poolargs=(a,c)
            if phase=='REJECTED' and code in (f'CAPACITY_{c.upper()}',f'{c.upper()}_CAPACITY'):
                server=utc(datetime.fromisoformat(t)+timedelta(seconds=max(0,delay)))
                retry=utc(datetime.fromisoformat(t)+timedelta(seconds=max(60,delay)))
                db.execute('UPDATE pools SET generation=generation+1,gated=1,rejected_run=?,rejected_at=?,reason=?,retry_at=?,server_until=?,trial=NULL WHERE account_id=? AND compute=?',(run_id,t,code,retry,server,*poolargs))
            elif p['trial']==run_id and p['generation']==r['generation']:
                if phase=='TRACKED':
                    db.execute('UPDATE pools SET gated=0,trial=NULL,retry_at=NULL WHERE account_id=? AND compute=?',poolargs)
                else:
                    retry = utc(datetime.fromisoformat(t)+timedelta(seconds=60)) if phase=='UNCERTAIN' else t
                    db.execute('UPDATE pools SET trial=NULL,retry_at=max(?,server_until) WHERE account_id=? AND compute=?',(retry,*poolargs))
            if phase=='REJECTED' and c=='gpu' and code=='GPU_QUOTA':
                # Provider-confirmed exhaustion from the send itself; gates GPU only.
                self._event(db,a,'GPU_QUOTA_EXHAUSTED',rid=run_id)
            settled = self._change(db,r,phase,**data)
            if phase == 'TRACKED' and fields.get('observed_status') is not None:
                return self._observe(db,settled,settled['revision'],fields['observed_status'])
            return settled

    def observe(self,account_id,run_id,revision,status,error=None,*,strict=False):
        with self._tx(True) as db:
            r = self._run(db,account_id,run_id)
            if strict and revision != r['revision']:
                raise RunnerError('STALE_REVISION','Observation no longer applies.',5)
            return self._observe(db,r,revision,status,error)

    def _observe(self,db,r,revision,status,error=None):
            account_id,run_id,c,t = r['account_id'],r['run_id'],r['compute'],now()
            if revision!=r['revision']:
                return r  # A delayed read must not mask a newer result or read error.
            if error is not None and r['phase'] in ('TRACKED','OPERATOR_RESOLVED','UNCERTAIN','DISPATCHING','RESERVED'):
                return self._change(db,r,r['phase'],read_error=error,read_error_at=t)
            if r['phase'] not in ('TRACKED','OPERATOR_RESOLVED') or not r['version']:
                raise RunnerError('STALE_REVISION','Observation no longer applies.',5)
            raw=str(status); state=raw.upper(); phase = r['phase']
            extra = {}
            if state == 'QUEUED':
                extra['queued_since'] = r.get('queued_since') or r.get('accepted_at') or t
            elif state in ('ERROR','COMPLETE'):
                phase='FINISHED'
                if r['phase']=='TRACKED':
                    db.execute('UPDATE pools SET retry_at=max(?,server_until) WHERE account_id=? AND compute=? AND gated=1 AND rejected_at<=?',(t,account_id,c,t))
            elif phase=='OPERATOR_RESOLVED' and state in ('QUEUED','RUNNING','NEW_SCRIPT'):
                phase='TRACKED'
                if state == 'QUEUED':
                    extra['queued_since'] = r.get('queued_since') or r.get('accepted_at') or t
                db.execute('UPDATE pools SET paused=? WHERE account_id=? AND compute=?',(t,account_id,c))
            return self._change(db,r,phase,status=state,raw_status=raw,observed_at=t,read_error=None,read_error_at=None,**extra)

    def mark_cancelled(self, account_id, run_id, revision, *, reason='operator cancel', method='delete_kernel'):
        """Settle a tracked run as terminal FINISHED/CANCELLED after remote deletion."""
        with self.sender_lock(account_id, run_id), self._tx(True) as db:
            r = self._run(db, account_id, run_id)
            if r['phase'] == 'FINISHED' and r.get('status') == 'CANCELLED':
                return r
            if r['phase'] != 'TRACKED':
                raise RunnerError('CANNOT_CANCEL', 'Only active tracked runs can be cancelled.', 5)
            if r['revision'] != revision:
                raise RunnerError('STALE_REVISION', 'Run state changed before cancellation.', 5)
            t = now()
            c = r['compute']
            db.execute('UPDATE pools SET retry_at=max(?,server_until) WHERE account_id=? AND compute=? AND gated=1 AND rejected_at<=?',
                       (t, account_id, c, t))
            settled = self._change(db, r, 'FINISHED', status='CANCELLED', raw_status='CANCELLED', code='CANCELLED',
                                   observed_at=t, cancel_reason=reason,
                                   cancel_method=method, read_error=None, read_error_at=None)
            self._event(db, account_id, 'CANCELLED', c, run_id, json.dumps({'reason': reason, 'method': method}))
            return settled

    def active(self,account_id,compute=None):
        sql=f'SELECT * FROM runs WHERE account_id=? AND phase IN {HOLD}'
        with self._tx() as db:
            return [self._decode(x) for x in db.execute(sql+(' AND compute=?' if compute else '')+" ORDER BY coalesce(json_extract(payload,'$.observed_at'),''),created_at,run_id",(account_id,compute) if compute else (account_id,))]

    def report(self,account_id,since=None,until=None,compute=None,limit=10):
        if type(limit) is not int or limit<0 or compute not in (None,*MAX):
            raise RunnerError('INVALID_FILTER','Invalid report filter.',2)
        where=' WHERE account_id=?'; args=[account_id]
        for expr,val in [('created_at>=?',since),('created_at<?',until),('compute=?',compute)]:
            if val is not None:
                where+=' AND '+expr; args.append(val if expr=='compute=?' else utc(val))
        with self._tx() as db:
            slots=self._slots(db,account_id)
            rows=[self._decode(x) for x in db.execute('SELECT * FROM runs'+where+' ORDER BY created_at DESC,run_id DESC LIMIT ?',(*args,limit))]
            counts={'matching_count':0,'displayed_count':len(rows),'accepted_ever':0,'mismatches':0,'buckets':{}}
            for phase,status,accepted,mismatch,n in db.execute("SELECT phase,json_extract(payload,'$.status'),json_extract(payload,'$.accepted_at') IS NOT NULL,coalesce(json_extract(payload,'$.mismatch'),0),count(*) FROM runs"+where+' GROUP BY 1,2,3,4',args):
                bucket = status if phase in ('TRACKED','FINISHED') and status in ('QUEUED','RUNNING','COMPLETE','ERROR','CANCELLED') else phase
                counts['buckets'][bucket]=counts['buckets'].get(bucket,0)+n
                counts['matching_count']+=n; counts['accepted_ever']+=n*accepted; counts['mismatches']+=n*bool(mismatch)
            buckets = counts.pop('buckets')
            names = {'TRACKED':'accepted_active','COMPLETE':'completed','ERROR':'failed_execution'}
            counts.update(dict.fromkeys(('accepted_active', 'queued', 'running', 'completed',
                                         'failed_execution', 'cancelled', 'rejected', 'uncertain', 'reserved',
                                         'dispatching', 'not_sent', 'operator_resolved'), 0))
            for bucket, n in buckets.items():
                counts[names.get(bucket,bucket.lower())]=n
            return {**slots,'runs':rows,'history_counts':counts,'matching_count':counts['matching_count'],
                    'displayed_count':counts['displayed_count']}

    def history(self,account_id,since=None,until=None,compute=None,limit=10):
        result=self.report(account_id,since,until,compute,limit)
        return result['runs'],result['history_counts']

    def fence(self,account_id,compute,reason,*,at=None):
        """Deny new reservations/claims; return UTC fence timestamp for audited resume."""
        if not reason.strip():
            raise RunnerError('EVIDENCE_REQUIRED','Fence requires a reason.',2)
        with self._tx(True) as db:
            self._pool(db,account_id,compute); t=utc(at) if at is not None else now()
            db.execute('UPDATE pools SET paused=?,generation=generation+1,trial=NULL WHERE account_id=? AND compute=?',(t,account_id,compute))
            self._event(db,account_id,'FENCED',compute,evidence=reason)
            return t

    def resume(self,account_id,compute,fenced_at,evidence):
        """Remove the matching fence only after all holds drained."""
        with self._tx(True) as db:
            p=self._pool(db,account_id,compute)
            if not evidence.strip() or not p['paused'] or p['paused']!=fenced_at or self._pool_slots(db,account_id,compute)['held']:
                raise RunnerError('POOL_NOT_DRAINED','Current drained fence and evidence required.',5)
            db.execute('UPDATE pools SET paused=NULL WHERE account_id=? AND compute=?',(account_id,compute))
            self._event(db,account_id,'RESUMED',compute,evidence=evidence)

    def operator_resolve(self,account_id,run_id,revision,*,disposition,evidence_at,evidence,reason,operator):
        """After failed targeted read, disposition one stranded run under exclusive sender lock."""
        with self.sender_lock(account_id,run_id):
            return self._resolve(account_id,run_id,revision,disposition,evidence_at,evidence,reason,operator)

    def _resolve(self,account_id,run_id,revision,disposition,evidence_at,evidence,reason,operator):
        with self._tx(True) as db:
            r=self._run(db,account_id,run_id); p=self._pool(db,account_id,r['compute']); dated=utc(evidence_at)
            if (r['revision']!=revision or r['phase'] not in ('TRACKED','UNCERTAIN','DISPATCHING') or
                not r.get('read_error') or (r.get('status') in ('RUNNING','QUEUED','NEW_SCRIPT') and not p['paused']) or
                (disposition == 'pool-drained' and (not p['paused'] or db.execute(
                    "SELECT 1 FROM runs WHERE account_id=? AND compute=? AND (phase IN ('RESERVED','DISPATCHING') OR "
                    "(phase='TRACKED' AND (json_extract(payload,'$.read_error') IS NULL OR "
                    "coalesce(json_extract(payload,'$.read_error_at'),'') <= ? OR "
                    "coalesce(json_extract(payload,'$.observed_at'),'') >= ?))) LIMIT 1",
                    (account_id,r['compute'],p['paused'],dated)).fetchone())) or
                disposition not in ('ended-in-ui','not-submitted','pool-drained') or
                (disposition=='not-submitted' and r.get('accepted_at')) or
                dated <= max(p['paused'] or '',r.get('observed_at') or '',r['created_at']) or dated>now() or
                not all(isinstance(v,str) and v.strip() for v in (reason,evidence,operator))):
                raise RunnerError('RECOVERY_CONFLICT','Current failed reconciliation and attributable dated evidence required.',5)
            self._event(db,account_id,'OPERATOR_FINDING',r['compute'],run_id,json.dumps([operator,disposition,dated,evidence,reason]))
            return self._change(db,r,'OPERATOR_RESOLVED',disposition=disposition)

    def recovery_failed(self,account_id,run_id,revision,code):
        """Record safe failure code after targeted reconciliation, not a provider state."""
        with self.sender_lock(account_id,run_id), self._tx(True) as db:
            r=self._run(db,account_id,run_id)
            if r['revision']!=revision or r['phase'] not in ('TRACKED','DISPATCHING','UNCERTAIN'):
                raise RunnerError('STALE_REVISION','Recovery no longer applies.',5)
            return self._change(db,r,r['phase'],read_error=code,read_error_at=now(),recovery_failed_at=now())

    def pause(self,account_id,compute,paused,*,reason=None,evidence=None):
        """CLI wrapper; resume evidence is 'ISO-UTC detail', dated after the fence."""
        if not reason or not reason.strip():
            raise RunnerError('EVIDENCE_REQUIRED','Specify a reason.',2)
        if paused:
            return {'fenced_at':self.fence(account_id,compute,reason)}
        stamp=self.slots(account_id)[compute]['paused']
        dated,_,detail=(evidence or '').partition(' ')
        if not stamp or not detail.strip() or not stamp<utc(dated)<=now():
            raise RunnerError('EVIDENCE_REQUIRED','Supply dated drainage evidence after the fence.',2)
        self.resume(account_id,compute,stamp,evidence+' '+reason)
        return {'resumed':True}

    def record_artifact(self,account_id,run_id,kind,path,manifest):
        """Record completed exact-version local retrieval; never store transport URLs."""
        if not path or kind not in ('logs','output') or not Path(path).exists():
            raise RunnerError('INVALID_ARTIFACT','Expected a completed local artifact.',2)
        with self._tx(True) as db:
            r=self._run(db,account_id,run_id)
            if (not r.get('ref') or type(manifest.get('version')) is not int or not r.get('version')
                    or (r['ref'],r['version']) != (manifest.get('ref'),manifest['version'])):
                raise RunnerError('ARTIFACT_IDENTITY_MISMATCH','Artifact no longer applies.',5)
            # Refreshing status cannot invalidate an exact-version download. Merge
            # against the current revision inside this write transaction, not the
            # stale pre-download row. Re-registering an identical manifest is safe.
            artifacts=dict(r.get('artifacts',{})); entry={'path':str(Path(path).absolute()),'manifest':manifest}
            if artifacts.get(kind)==entry:
                return r
            if kind in artifacts:
                self._event(db,account_id,'PREVIOUS_ARTIFACT',r['compute'],run_id,json.dumps(artifacts[kind]))
            artifacts[kind]=entry
            return self._change(db,r,r['phase'],artifacts=artifacts)

    def record_routing_event(self, account_id, change, compute=None, run_id=None, evidence=None):
        with self._tx(True) as db:
            self._event(db, account_id, change, compute, run_id, json.dumps(evidence) if isinstance(evidence, (dict, list)) else evidence)

    def select_and_reserve(self, compute, run_template, *, account_ref=None, tag=None, strategy='balanced',
                           exclude_accounts=(), submitted_by=None, attempt_index=1, intent_group_id=None, routing_mode='auto'):
        """Atomically select an eligible account with a free slot and reserve a hold."""
        if strategy not in ('balanced', 'pack', 'least-used'):
            raise RunnerError('INVALID_INPUT', 'Strategy must be balanced, pack, or least-used.', 2)
        tag_norm = tag.lower() if isinstance(tag, str) else None
        excluded = set(exclude_accounts)
        with self._tx(True) as db:
            self._check_member_quota(db, submitted_by, compute)
            if account_ref is not None:
                candidates = [self._find_account(db, account_ref)]
                if not candidates[0]['enabled'] or candidates[0]['draining']:
                    return None, None, {'reasons': ['POOL_PAUSED'], 'recheck_accounts': [], 'candidates': []}
            else:
                candidates = [self._decode_account(r) for r in db.execute(
                    'SELECT * FROM accounts WHERE enabled=1 AND draining=0 ORDER BY priority DESC, rowid ASC').fetchall()]
                if tag_norm:
                    candidates = [c for c in candidates if tag_norm in c['tags']]
            candidates = [c for c in candidates if c['account_id'] not in excluded]
            if not candidates:
                return None, None, {'reasons': ['NO_ELIGIBLE_ACCOUNT'], 'recheck_accounts': [], 'candidates': []}

            eligible, reasons, recheck_accounts, diag_candidates = self._rank_candidates(
                db, compute, candidates, strategy, run_template['fingerprint'])
            if not eligible:
                return None, None, {'reasons': reasons or ['LOCAL_CAPACITY'], 'recheck_accounts': recheck_accounts,
                                    'candidates': diag_candidates}

            winner = eligible[0]
            selected_template = (run_template.get('by_account') or {}).get(winner['account_id'], run_template)
            run_payload = dict(selected_template, compute=compute, routing_mode=routing_mode,
                               attempt_index=attempt_index, submitted_by=submitted_by, intent_group_id=intent_group_id)
            stored = self._reserve_tx(db, winner['account_id'], run_payload)
            self._event(db, winner['account_id'], 'ROUTING_SELECTED', compute, stored['run_id'],
                        json.dumps({'strategy': strategy, 'mode': routing_mode, 'attempt': attempt_index,
                                    'winner': winner['alias'], 'candidates': diag_candidates}))
            return winner, stored, {'reasons': reasons, 'recheck_accounts': [], 'candidates': diag_candidates}

    def _rank_candidates(self, db, compute, candidates, strategy, fingerprint=None):
        """Eligible accounts best-first for one pool, with skip reasons. Read-only; shared by routing."""
        t = now()
        eligible, reasons, recheck_accounts, diag_candidates = [], [], [], []
        for acc in candidates:
            aid = acc['account_id']
            p = self._pool(db, aid, compute)
            ps = self._pool_slots(db, aid, compute)
            throttle = self._provider_throttle(db, aid)
            quota = self._gpu_quota(db, aid) if compute == 'gpu' else None
            ambig = fingerprint is not None and db.execute(
                "SELECT phase FROM runs WHERE account_id=? AND fingerprint=? AND phase IN ('UNCERTAIN','DISPATCHING') LIMIT 1",
                (aid, fingerprint)).fetchone()
            skip = None
            if ambig:
                skip = 'DISPATCH_IN_PROGRESS' if ambig['phase'] == 'DISPATCHING' else 'UNRESOLVED_INTENT'
            elif throttle and throttle['active']:
                skip = 'RATE_LIMIT'
            elif compute == 'gpu' and quota['availability'] == 'exhausted':
                skip = 'GPU_QUOTA_EXHAUSTED'
                if quota['recheck_due']:
                    recheck_accounts.append(acc)
            elif p['paused']:
                skip = 'POOL_PAUSED'
            elif not ps['local_free']:
                skip = 'LOCAL_CAPACITY'
            elif p['gated'] and (p['trial'] or p['retry_at'] > t):
                skip = 'CAPACITY_GATE'

            last_disp = db.execute('SELECT max(created_at) FROM runs WHERE account_id=?', (aid,)).fetchone()[0] or ''
            diag_candidates.append({
                'alias': acc['alias'], 'local_free': ps['local_free'], 'gated': bool(p['gated']),
                'gpu_remaining': quota['remaining_seconds'] if quota else None, 'skip': skip,
            })
            if skip:
                reasons.append(skip)
                continue

            quota_rank = 0
            if compute == 'gpu':
                rem = quota['remaining_seconds']
                quota_rank = (0, -(rem or 0.0)) if quota['availability'] == 'available' else (1, 0.0)
            if strategy == 'pack':
                free_key = ps['local_free']
            elif strategy == 'least-used':
                free_key = ps['held']
            else:
                free_key = -ps['local_free']
            rank = (1 if p['gated'] else 0, -acc['priority'], quota_rank, free_key, last_disp, acc['alias'])
            eligible.append((rank, acc))
        eligible.sort(key=lambda item: item[0])
        return [acc for _, acc in eligible], reasons, recheck_accounts, diag_candidates

    def rank_accounts(self, compute, *, strategy='balanced'):
        """Read-only: enabled accounts with a usable slot in this pool, best first. Reserves nothing."""
        if compute not in MAX:
            raise RunnerError('INVALID_INPUT', 'Compute must be cpu or gpu.', 2)
        with self._tx() as db:
            candidates = [self._decode_account(r) for r in db.execute(
                'SELECT * FROM accounts WHERE enabled=1 AND draining=0 ORDER BY priority DESC, rowid ASC').fetchall()]
            if not candidates:
                raise RunnerError('NOT_CONFIGURED', 'No enabled accounts configured.', 2)
            eligible, reasons, _, diag = self._rank_candidates(db, compute, candidates, strategy)
            return eligible, reasons, diag

    # API datasets: private Kaggle datasets holding caller API keys (references only).
    @staticmethod
    def _api_row(row):
        if row is None:
            return None
        d = dict(row)
        try:
            files = json.loads(d['files'])
            if not isinstance(files, list):
                raise ValueError
        except (TypeError, ValueError):
            raise RunnerError('STORAGE_INTEGRITY', 'Invalid API dataset record.', 10) from None
        d['files'] = files
        return d

    def api_datasets(self, account_id=None, ref=None):
        sql, params = 'SELECT * FROM api_datasets WHERE 1=1', []
        if account_id is not None:
            sql += ' AND account_id=?'; params.append(account_id)
        if ref is not None:
            sql += ' AND ref=?'; params.append(ref.lower())
        with self._tx() as db:
            return [self._api_row(r) for r in db.execute(sql + ' ORDER BY created_at, ref', params).fetchall()]

    def api_dataset(self, account_id, ref):
        with self._tx() as db:
            return self._api_row(db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?',
                                            (account_id, ref.lower())).fetchone())

    def api_dataset_by_fingerprint(self, account_id, fingerprint):
        with self._tx() as db:
            return self._api_row(db.execute("SELECT * FROM api_datasets WHERE account_id=? AND fingerprint=? "
                                            "AND origin='created'", (account_id, fingerprint)).fetchone())

    def begin_api_dataset(self, account_id, ref, fingerprint, files):
        """Record creation intent before any remote call, so a crash leaves a resumable CREATING row."""
        with self._tx(True) as db:
            self._find_account(db, account_id)
            row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref.lower())).fetchone()
            if row is None:
                db.execute("INSERT INTO api_datasets(account_id,ref,origin,fingerprint,files,state,created_at) "
                           "VALUES(?,?,'created',?,?,'CREATING',?)",
                           (account_id, ref.lower(), fingerprint, json.dumps(files), now()))
                self._event(db, account_id, 'API_DATASET_CREATING', evidence=json.dumps({'ref': ref.lower()}))
                row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref.lower())).fetchone()
            elif row['origin'] != 'created' or row['fingerprint'] != fingerprint:
                raise RunnerError('API_DATASET_CONFLICT', 'Dataset reference already registered with different content.', 5)
            return self._api_row(row)

    def mark_api_dataset_ready(self, account_id, ref, *, origin='created', fingerprint=None, files=None,
                               existing_only=False):
        """Record a remotely verified private, ready dataset (insert external rows, promote created rows).

        existing_only=True never inserts: a row removed concurrently stays removed.
        An EXPOSED row is never promoted back to READY.
        """
        with self._tx(True) as db:
            self._find_account(db, account_id)
            ref = ref.lower()
            row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref)).fetchone()
            t = now()
            if row is None and existing_only:
                raise RunnerError('API_DATASET_NOT_FOUND', 'API dataset was removed concurrently.', 2)
            if row is not None and row['state'] == 'EXPOSED':
                raise RunnerError('API_DATASET_EXPOSED', 'Dataset was exposed publicly; remove it and rotate its keys.', 9)
            if row is None:
                db.execute('INSERT INTO api_datasets(account_id,ref,origin,fingerprint,files,state,created_at,verified_at) '
                           "VALUES(?,?,?,?,?,'READY',?,?)",
                           (account_id, ref, origin, fingerprint if origin == 'created' else None,
                            json.dumps(files or []), t, t))
                change = 'API_DATASET_READY' if origin == 'created' else 'API_DATASET_REGISTERED'
            else:
                db.execute("UPDATE api_datasets SET state='READY', verified_at=? WHERE account_id=? AND ref=?",
                           (t, account_id, ref))
                change = 'API_DATASET_READY' if row['state'] != 'READY' else 'API_DATASET_VERIFIED'
            self._event(db, account_id, change, evidence=json.dumps({'ref': ref}))
            return self._api_row(db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?',
                                            (account_id, ref)).fetchone())

    def set_api_dataset_creating(self, account_id, ref):
        """Update-only: a READY row whose remote dataset vanished goes back to CREATING before re-creation."""
        with self._tx(True) as db:
            ref = ref.lower()
            row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref)).fetchone()
            if row is None:
                raise RunnerError('API_DATASET_NOT_FOUND', 'API dataset was removed concurrently.', 2)
            if row['state'] == 'EXPOSED':
                raise RunnerError('API_DATASET_EXPOSED', 'Dataset was exposed publicly; remove it and rotate its keys.', 9)
            db.execute("UPDATE api_datasets SET state='CREATING' WHERE account_id=? AND ref=?", (account_id, ref))
            self._event(db, account_id, 'API_DATASET_CREATING', evidence=json.dumps({'ref': ref, 'recreate': True}))
            return self._api_row(db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?',
                                            (account_id, ref)).fetchone())

    def record_api_dataset_exposed(self, account_id, ref, *, deleted, delete_error=None, origin='created',
                                   fingerprint=None, files=None, track=True):
        """A dataset meant to hold keys was public. Keep (or create) an EXPOSED row even after a confirmed delete:
        the keys leaked, so the same files must never be re-uploaded until the user runs kgr api remove."""
        with self._tx(True) as db:
            self._find_account(db, account_id)
            ref = ref.lower()
            row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref)).fetchone()
            if row is None and track:
                db.execute("INSERT INTO api_datasets(account_id,ref,origin,fingerprint,files,state,created_at) "
                           "VALUES(?,?,?,?,?,'EXPOSED',?)",
                           (account_id, ref, origin, fingerprint if origin == 'created' else None,
                            json.dumps(files or []), now()))
            elif row is not None:
                db.execute("UPDATE api_datasets SET state='EXPOSED' WHERE account_id=? AND ref=?", (account_id, ref))
            self._event(db, account_id, 'API_DATASET_NOT_PRIVATE',
                        evidence=json.dumps({'ref': ref, 'deleted': bool(deleted), 'delete_error': delete_error}))

    def api_dataset_in_use(self, account_id, ref):
        """Active (held) private runs on this account that attach the API dataset."""
        with self._tx() as db:
            return self._api_dataset_users(db, account_id, ref)

    @staticmethod
    def _api_dataset_users(db, account_id, ref):
        users = []
        for row in db.execute(f'SELECT run_id,payload FROM runs WHERE account_id=? AND phase IN {HOLD}', (account_id,)):
            try:
                attached = json.loads(row['payload']).get('api_dataset')
            except (TypeError, ValueError, AttributeError):
                raise RunnerError('STORAGE_INTEGRITY', 'Invalid run payload.', 10) from None
            if isinstance(attached, str) and attached.lower() == ref.lower():
                users.append(row['run_id'])
        return users

    def remove_api_dataset(self, account_id, ref):
        with self._tx(True) as db:
            ref = ref.lower()
            row = db.execute('SELECT * FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref)).fetchone()
            if row is None:
                raise RunnerError('API_DATASET_NOT_FOUND', 'No registered API dataset matches.', 2)
            if row['state'] != 'EXPOSED' and self._api_dataset_users(db, account_id, ref):
                raise RunnerError('API_DATASET_IN_USE', 'Active private runs use this API dataset; cancel or wait '
                                                        'for them first.', 5)
            db.execute('DELETE FROM api_datasets WHERE account_id=? AND ref=?', (account_id, ref))
            self._event(db, account_id, 'API_DATASET_REMOVED', evidence=json.dumps({'ref': ref, 'origin': row['origin']}))
            return self._api_row(row)

    @contextmanager
    def api_dataset_lock(self, account_id, ref):
        """Single-flight add/check/remove per account and dataset reference across processes."""
        if not isinstance(ref, str) or not re.fullmatch(r'[a-z0-9_-]+/[a-z0-9_-]+', ref.lower()):
            raise RunnerError('INVALID_INPUT', 'Invalid API dataset reference.', 2)
        key = hashlib.sha256(ref.lower().encode('ascii')).hexdigest()[:16]
        path = self.root / 'locks' / ('api-' + uuid_text(account_id) + '-' + key + '.lock')
        with _storage_io():
            _no_links(path)
        with filelock(path):
            yield

    def fleet_slots(self, account_ids=None, *, tag=None):
        with self._tx() as db:
            all_accounts = [self._decode_account(r) for r in db.execute('SELECT * FROM accounts ORDER BY priority DESC, rowid ASC').fetchall()]
            if account_ids is not None:
                wanted = set(account_ids)
                all_accounts = [a for a in all_accounts if a['account_id'] in wanted]
            if tag:
                tag_low = tag.lower()
                all_accounts = [a for a in all_accounts if tag_low in a['tags']]
            if not all_accounts:
                raise RunnerError('NOT_CONFIGURED', 'No matching accounts configured.', 2)
            views = []
            t = now()
            eligible_cpu = eligible_gpu = 0
            total_gpu_rem = 0.0
            has_gpu_rem = False
            refresh_times = []
            for acc in all_accounts:
                aid = acc['account_id']
                s = self.slots(aid) if len(all_accounts) == 1 else self._slots(db, aid)
                active = acc['enabled'] and not acc['draining']
                throttled = bool(s['provider_throttle'] and s['provider_throttle']['active'])
                if active and not throttled:
                    for c in ('cpu', 'gpu'):
                        pool = s[c]
                        if (not pool['paused'] and pool['local_free'] > 0
                                and (not pool['gated'] or (not pool['trial'] and (pool['retry_at'] or '') <= t))):
                            if c == 'cpu':
                                eligible_cpu += 1
                            elif s['gpu_quota']['availability'] != 'exhausted':
                                eligible_gpu += 1
                gq = s['gpu_quota']
                if gq.get('remaining_seconds') is not None:
                    total_gpu_rem += gq['remaining_seconds']
                    has_gpu_rem = True
                if gq.get('refresh_at'):
                    refresh_times.append(gq['refresh_at'])
                views.append({
                    'account_id': aid, 'username': acc['username'], 'alias': acc['alias'],
                    'enabled': acc['enabled'], 'draining': acc['draining'], 'priority': acc['priority'],
                    'tags': acc['tags'], 'credential_ref': acc['credential_ref'],
                    'pools': {'cpu': s['cpu'], 'gpu': s['gpu']}, 'total': s['total'],
                    'provider_throttle': s['provider_throttle'], 'gpu_quota': gq, 'errors': [],
                })

            def agg_pool(name):
                keys = ('limit', 'occupied', 'reserved', 'held', 'local_free')
                res = {k: sum(v['pools'][name][k] if name in ('cpu', 'gpu') else v['total'][k] for v in views) for k in keys}
                return res

            primary = views[0]
            return {
                'fleet_cpu': agg_pool('cpu'),
                'fleet_gpu': agg_pool('gpu'),
                'fleet_total': agg_pool('total'),
                'eligible_accounts': {'cpu': eligible_cpu, 'gpu': eligible_gpu, 'total': sum(1 for a in all_accounts if a['enabled'] and not a['draining'])},
                'total_gpu_remaining_seconds': round(total_gpu_rem, 3) if has_gpu_rem else None,
                'earliest_gpu_refresh_at': min(refresh_times) if refresh_times else None,
                'cpu': primary['pools']['cpu'] if len(views) == 1 else {**agg_pool('cpu'), 'paused': None, 'gated': False, 'retry_at': None, 'trial': None, 'last_rejection': None, 'rejected_run': None, 'reason': None},
                'gpu': primary['pools']['gpu'] if len(views) == 1 else {**agg_pool('gpu'), 'paused': None, 'gated': False, 'retry_at': None, 'trial': None, 'last_rejection': None, 'rejected_run': None, 'reason': None},
                'total': primary['total'] if len(views) == 1 else agg_pool('total'),
                'provider_throttle': primary['provider_throttle'],
                'gpu_quota': primary['gpu_quota'],
                'accounts': views,
            }

    def fleet_report(self, *, account_ids=None, tag=None, submitted_by=None, compute=None, phase=None,
                     since=None, until=None, limit=10, group_by=None):
        if type(limit) is not int or limit < 0 or compute not in (None, *MAX):
            raise RunnerError('INVALID_FILTER', 'Invalid report filter.', 2)
        if group_by is not None and group_by not in ('account', 'user', 'compute', 'tag', 'day'):
            raise RunnerError('INVALID_FILTER', 'Group-by must be account, user, compute, tag, or day.', 2)
        slots = self.fleet_slots(account_ids=account_ids, tag=tag)
        selected_ids = [a['account_id'] for a in slots['accounts']]
        acc_by_id = {a['account_id']: a for a in slots['accounts']}
        placeholders = ','.join('?' for _ in selected_ids)
        where = f' WHERE account_id IN ({placeholders})'
        args = list(selected_ids)
        for expr, val in [('created_at>=?', since), ('created_at<?', until), ('compute=?', compute),
                          ('submitted_by=?', submitted_by), ('phase=?', phase.upper() if phase else None)]:
            if val is not None:
                where += ' AND ' + expr
                args.append(utc(val) if 'created_at' in expr else val)

        with self._tx() as db:
            rows = [self._decode(x) for x in db.execute(
                'SELECT * FROM runs' + where + ' ORDER BY created_at DESC, run_id DESC LIMIT ?', (*args, limit)).fetchall()]
            for r in rows:
                acc = acc_by_id.get(r['account_id'])
                if acc:
                    r.setdefault('account_alias', acc['alias'])
            all_rows = [self._decode(x) for x in db.execute(
                'SELECT * FROM runs' + where + ' ORDER BY created_at DESC, run_id DESC', args).fetchall()]
            counts = {'matching_count': 0, 'displayed_count': len(rows), 'accepted_ever': 0, 'mismatches': 0}
            counts.update(dict.fromkeys(('accepted_active', 'queued', 'running', 'completed',
                                         'failed_execution', 'cancelled', 'rejected', 'uncertain', 'reserved',
                                         'dispatching', 'not_sent', 'operator_resolved'), 0))
            names = {'TRACKED': 'accepted_active', 'COMPLETE': 'completed', 'ERROR': 'failed_execution'}
            for r in all_rows:
                p, st = r['phase'], r.get('status')
                bucket = st if p in ('TRACKED', 'FINISHED') and st in ('QUEUED', 'RUNNING', 'COMPLETE', 'ERROR', 'CANCELLED') else p
                key = names.get(bucket, bucket.lower())
                counts[key] = counts.get(key, 0) + 1
                counts['matching_count'] += 1
                if r.get('accepted_at') is not None:
                    counts['accepted_ever'] += 1
                if r.get('mismatch'):
                    counts['mismatches'] += 1

            groups = None
            if group_by:
                grouped = {}
                for r in all_rows:
                    acc = acc_by_id.get(r['account_id'], {})
                    if group_by == 'account':
                        gkeys = [acc.get('alias') or r.get('username') or r['account_id']]
                    elif group_by == 'user':
                        gkeys = [r.get('submitted_by') or 'unknown']
                    elif group_by == 'compute':
                        gkeys = [r['compute']]
                    elif group_by == 'day':
                        gkeys = [r['created_at'][:10]]
                    else:
                        gkeys = acc.get('tags') or ['untagged']
                    for gk in gkeys:
                        g = grouped.setdefault(gk, {
                            'group': gk, 'total': 0, 'accepted_ever': 0, 'completed': 0,
                            'failed_execution': 0, 'cancelled': 0, 'rejected': 0, 'uncertain': 0, 'active': 0,
                            'failovers': 0, 'rate_limits': 0, 'capacity_rejections': 0,
                        })
                        g['total'] += 1
                        if r.get('accepted_at') is not None:
                            g['accepted_ever'] += 1
                        if r['phase'] == 'FINISHED' and r.get('status') == 'COMPLETE':
                            g['completed'] += 1
                        elif r['phase'] == 'FINISHED' and r.get('status') == 'ERROR':
                            g['failed_execution'] += 1
                        elif r['phase'] == 'FINISHED' and r.get('status') == 'CANCELLED':
                            g['cancelled'] += 1
                        elif r['phase'] == 'REJECTED':
                            g['rejected'] += 1
                        elif r['phase'] == 'UNCERTAIN':
                            g['uncertain'] += 1
                        elif r['phase'] in ('RESERVED', 'DISPATCHING', 'TRACKED'):
                            g['active'] += 1
                        if (r.get('attempt_index') or 1) > 1:
                            g['failovers'] += 1
                        if r.get('code') == 'RATE_LIMIT':
                            g['rate_limits'] += 1
                        if r.get('code') in ('CAPACITY_CPU', 'CAPACITY_GPU'):
                            g['capacity_rejections'] += 1
                groups = [grouped[k] for k in sorted(grouped)]

            return {**slots, 'runs': rows, 'history_counts': counts,
                    'matching_count': counts['matching_count'], 'displayed_count': counts['displayed_count'],
                    'groups': groups}

    def audit(self, *, account_id=None, run_id=None, event=None, since=None, until=None, limit=50):
        if type(limit) is not int or limit < 0:
            raise RunnerError('INVALID_FILTER', 'Invalid audit limit.', 2)
        where, args = [], []
        for expr, val in [('e.account_id=?', account_id), ('e.run_id=?', run_id),
                          ('e.change=?', event.upper() if event else None),
                          ('e.at>=?', utc(since) if since else None), ('e.at<?', utc(until) if until else None)]:
            if val is not None:
                where.append(expr)
                args.append(val)
        sql = ('SELECT e.sequence, e.account_id, a.alias, a.username, e.compute, e.run_id, e.at, e.change, e.evidence '
               'FROM events e LEFT JOIN accounts a ON a.account_id = e.account_id')
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY e.sequence DESC LIMIT ?'
        args.append(limit)
        with self._tx() as db:
            rows = []
            for r in db.execute(sql, args).fetchall():
                ev = r['evidence']
                if isinstance(ev, str) and ev.startswith(('{', '[')):
                    try:
                        ev = json.loads(ev)
                    except ValueError:
                        pass
                rows.append({
                    'sequence': r['sequence'], 'account_id': r['account_id'],
                    'account_alias': r['alias'] or r['username'], 'username': r['username'],
                    'compute': r['compute'], 'run_id': r['run_id'], 'at': r['at'],
                    'event': r['change'], 'evidence': ev,
                })
            return rows

    def gc_locks(self, *, dry_run=False):
        """Remove stale dispatch-<run_id>.lock files belonging to non-active terminal runs."""
        locks_dir = self.root / 'locks'
        if not locks_dir.is_dir():
            return {'scanned': 0, 'removed': [], 'skipped_active': [], 'skipped_busy': [], 'dry_run': bool(dry_run)}
        with self._tx() as db:
            active_ids = {r[0] for r in db.execute(f'SELECT run_id FROM runs WHERE phase IN {HOLD}').fetchall()}
        scanned = 0
        removed, skipped_active, skipped_busy = [], [], []
        for entry in sorted(locks_dir.glob('dispatch-*.lock')):
            scanned += 1
            rid = entry.name[len('dispatch-'):-len('.lock')]
            if rid in active_ids:
                skipped_active.append(entry.name)
                continue
            if dry_run:
                removed.append(entry.name)
                continue
            try:
                with filelock(entry, wait=False):
                    pass
                entry.unlink(missing_ok=True)
                removed.append(entry.name)
            except (RunnerError, OSError):
                skipped_busy.append(entry.name)
        return {
            'scanned': scanned,
            'removed': removed,
            'skipped_active': skipped_active,
            'skipped_busy': skipped_busy,
            'dry_run': bool(dry_run),
        }
