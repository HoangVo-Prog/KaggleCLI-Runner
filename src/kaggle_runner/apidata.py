"""Private API-key datasets for private runs.

Two modes, chosen by the value given to `kgr api add`:
  * a local file or folder -> kgr creates (or reuses) a private dataset on an account
    that has a usable notebook slot, named from a per-installation content fingerprint;
  * a https://www.kaggle.com/datasets/<owner>/<slug> URL -> kgr verifies an existing
    dataset is private and readable by the owning (or given) account. Nothing is created.

File contents are read only to fingerprint and upload them. They are never logged, echoed,
stored in the ledger or copied into run folders. Only official SDK calls are used.

Ledger states: CREATING (intent recorded before any remote write), READY (verified private
and ready), EXPOSED (found public; kgr-created ones are deleted at once; the record is kept until
`kgr api remove` so the leaked files are never uploaded again).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import time

from .errors import RunnerError


MAX_FILES = 20
MAX_FILE_BYTES = 1024 * 1024
DEFAULT_WAIT_SECONDS = 180
MAX_WAIT_SECONDS = 1800
POLL_SECONDS = 3.0
SLUG_PREFIX = 'kgr-api-'
MIN_SECRET_LENGTH = 12

_SEGMENT = r'[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*'
_REF = re.compile(rf'({_SEGMENT})/({_SEGMENT})')
_URL = re.compile(rf'(?i:https)://(?i:(?:www\.)?kaggle\.com)/datasets/({_SEGMENT})/({_SEGMENT})/?')
# Starts and ends with a letter or digit: Windows silently drops trailing dots/spaces.
_FILE_NAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?')
_KAGGLE_MARKERS = (b'kaggle_api_token', b'kaggle_key', b'kaggle_username')
_KAGGLE_TOKEN = re.compile(rb'kgat_[a-z0-9]{16,}')               # matched on lowercased text
_LEGACY_KEY = re.compile(rb'\bkey\b\W{0,6}[0-9a-f]{32}(?![0-9a-f])')  # kaggle.json "key": <32 hex>
_USERNAME = re.compile(rb'\busername\b')


def _invalid(code, message):
    raise RunnerError(code, message, 2)


def parse_dataset_url(value):
    """Return (owner, slug) for an exact Kaggle dataset URL, else raise. No query, fragment, port or spaces."""
    m = _URL.fullmatch(value) if isinstance(value, str) else None
    if not m:
        _invalid('API_SOURCE_INVALID', 'Expected exactly https://www.kaggle.com/datasets/<owner>/<slug>.')
    return m[1], m[2]


def classify_source(value):
    """('url', (owner, slug)) or ('files', Path). A bare owner/slug that is not a local path is ambiguous."""
    if not isinstance(value, str) or not value.strip():
        _invalid('API_SOURCE_INVALID', 'Provide API key files or a Kaggle dataset URL.')
    if re.match(r'(?i)[a-z][a-z0-9+.-]*://', value):
        return 'url', parse_dataset_url(value)
    path = Path(value)
    try:
        exists = path.exists() or path.is_symlink()
    except (OSError, ValueError):
        exists = False
    if not exists:
        if _REF.fullmatch(value):
            _invalid('API_SOURCE_AMBIGUOUS', 'Not a local path. For an existing dataset pass the full '
                                             'https://www.kaggle.com/datasets/<owner>/<slug> URL.')
        _invalid('API_SOURCE_INVALID', 'API files path does not exist.')
    return 'files', path


def _linked(path):
    for part in (*reversed(path.parents), path):
        try:
            s = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            return True
    return False


def _same_file(a, b):
    try:
        return b is not None and os.path.samefile(a, b)
    except (OSError, ValueError, TypeError):
        return False


def _views(data):
    """Byte views to scan: raw, NUL-stripped (ASCII text in UTF-16/32), and BOM-decoded UTF-8."""
    views = [data]
    if b'\x00' in data:
        views.append(data.replace(b'\x00', b''))
    for bom, encoding in ((b'\xff\xfe\x00\x00', 'utf-32'), (b'\x00\x00\xfe\xff', 'utf-32'),
                          (b'\xff\xfe', 'utf-16'), (b'\xfe\xff', 'utf-16'), (b'\xef\xbb\xbf', 'utf-8-sig')):
        if data.startswith(bom):
            try:
                views.append(data.decode(encoding).encode('utf-8'))
            except UnicodeError:
                pass
            break
    return views


def _has_kaggle_login(doc, depth=0):
    if depth > 50:
        return True  # absurdly nested: refuse rather than guess
    if isinstance(doc, dict):
        if {'username', 'key'} <= set(doc):
            return True
        return any(_has_kaggle_login(v, depth + 1) for v in doc.values())
    if isinstance(doc, list):
        return any(_has_kaggle_login(v, depth + 1) for v in doc)
    return False


def _contains_kaggle_credential(data, secrets):
    for view in _views(data):
        lowered = view.lower()
        if any(marker in lowered for marker in _KAGGLE_MARKERS) or _KAGGLE_TOKEN.search(lowered):
            return True
        if any(value in view for value in secrets):
            return True
        if _USERNAME.search(lowered) and _LEGACY_KEY.search(lowered):
            return True
        try:
            if _has_kaggle_login(json.loads(view.decode('utf-8-sig'))):
                return True
        except (ValueError, RecursionError):
            pass
    return False


def _credential_values(environ, env_names):
    names = {k for k in environ if k.upper().startswith('KAGGLE')} | set(env_names or ())
    return {environ[k].encode('utf-8') for k in names if len(environ.get(k) or '') >= MIN_SECRET_LENGTH}


def known_kaggle_secrets(accounts, environ=None):
    """Every Kaggle credential kgr can see, for in-memory matching only: registered account tokens
    (env:, file:, keyring:), KAGGLE* environment values, and the local ~/.kaggle files."""
    from .credentials import resolve_credential
    environ = os.environ if environ is None else environ
    values = set(_credential_values(environ, ()))
    files = []
    for account in accounts:
        ref = account.get('credential_ref') or ''
        try:
            token = resolve_credential(ref)
            if len(token) >= MIN_SECRET_LENGTH:
                values.add(token.encode('utf-8'))
        except Exception:
            pass
        if ref.startswith('file:'):
            files.append(Path(ref[5:]))
    try:
        config = Path(environ.get('KAGGLE_CONFIG_DIR') or (Path.home() / '.kaggle'))
    except (RuntimeError, OSError, KeyError):
        config = None  # no resolvable home (sanitized environment): nothing local to scan
    for name in (('kaggle.json', 'access_token') if config is not None else ()):
        path = config / name
        files.append(path)
        try:
            text = path.read_text(encoding='utf-8-sig')
            candidates = [str(json.loads(text).get('key') or '')] if name == 'kaggle.json' else [text.strip()]
            values.update(c.encode('utf-8') for c in candidates if len(c) >= MIN_SECRET_LENGTH)
        except (OSError, ValueError, AttributeError, UnicodeError):
            pass
    return values, files


def collect_files(path, *, env_file=None, environ=None, credential_env_names=(), secret_values=(),
                  credential_files=(), salt=None):
    """Strictly validate API key files offline. Returns (files, fingerprint).

    The fingerprint is HMAC-SHA256 keyed by `salt` (the installation identity) when given, so a
    dataset name cannot be used to brute-force a short secret offline.
    """
    environ = os.environ if environ is None else environ
    try:
        path = Path(path)
        if _linked(path.absolute()):
            _invalid('API_FILES_INVALID', 'API files must not be symlinks or reparse points.')
        if path.is_file():
            entries = [path]
        elif path.is_dir():
            entries = sorted(path.iterdir(), key=lambda p: p.name)
            if any(_linked(e) or not e.is_file() for e in entries):
                _invalid('API_FILES_INVALID', 'API folder must contain only regular files (no subfolders or links).')
        else:
            _invalid('API_FILES_INVALID', 'API files path must be a regular file or folder.')
    except OSError:
        _invalid('API_FILES_INVALID', 'Cannot read API files.')
    if not entries:
        _invalid('API_FILES_INVALID', 'API folder is empty.')
    if len(entries) > MAX_FILES:
        _invalid('API_FILES_INVALID', f'At most {MAX_FILES} API files are allowed.')
    secrets = set(_credential_values(environ, credential_env_names)) | {
        v if isinstance(v, bytes) else str(v).encode('utf-8') for v in secret_values}
    secrets = {v for v in secrets if len(v) >= MIN_SECRET_LENGTH}
    guarded = [f for f in (env_file, *credential_files) if f is not None]
    files, seen = [], set()
    for entry in entries:
        name = entry.name
        if not _FILE_NAME.fullmatch(name) or PureWindowsPath(name).is_reserved():
            _invalid('API_FILES_INVALID', 'API file names must start and end with a letter or digit and use only '
                                          'letters, digits, ".", "_" or "-". Rename hidden files such as .env '
                                          '(Kaggle skips them).')
        if name.casefold() in seen:
            _invalid('API_FILES_INVALID', 'Duplicate API file name.')
        seen.add(name.casefold())
        lowered_name = name.lower()
        if (lowered_name.startswith('kaggle.json') or lowered_name == 'access_token'
                or any(_same_file(entry, g) for g in guarded)
                or _KAGGLE_TOKEN.search(lowered_name.encode()) or any(v in name.encode() for v in secrets)):
            _invalid('KAGGLE_CREDENTIAL_IN_API_FILES', 'Refusing to upload a Kaggle credential file '
                                                       '(kaggle.json, access_token, a credential file or the --env-file).')
        try:
            size = entry.stat().st_size
            if size > MAX_FILE_BYTES:
                _invalid('API_FILES_INVALID', f'API file {name} exceeds {MAX_FILE_BYTES} bytes.')
            with entry.open('rb') as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
        except OSError:
            _invalid('API_FILES_INVALID', 'Cannot read API files.')
        if not data:
            _invalid('API_FILES_INVALID', f'API file {name} is empty.')
        if len(data) > MAX_FILE_BYTES:
            _invalid('API_FILES_INVALID', f'API file {name} exceeds {MAX_FILE_BYTES} bytes.')
        if _contains_kaggle_credential(data, secrets):
            _invalid('KAGGLE_CREDENTIAL_IN_API_FILES', f'API file {name} contains Kaggle credentials; '
                                                       'Kaggle tokens must never be uploaded to Kaggle.')
        files.append({'name': name, 'data': data, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
    identity = json.dumps([[f['name'], f['sha256']] for f in files], separators=(',', ':')).encode('utf-8')
    if salt:
        return files, hmac.new(str(salt).encode('utf-8'), identity, hashlib.sha256).hexdigest()
    return files, hashlib.sha256(identity).hexdigest()


def dataset_names(fingerprint):
    """Deterministic slug/title so the same files map to the same dataset (6-50 chars each)."""
    short = fingerprint[:16]
    return SLUG_PREFIX + short, 'kgr api ' + short


def _public_files(files):
    return [{'name': f['name'], 'size': f['size']} for f in files]


def _exposed():
    return RunnerError('API_DATASET_EXPOSED', 'These API keys were exposed in a public dataset. Revoke and rotate '
                                              'them, then add the new key files (run kgr api remove to clear this).', 9)


class ApiDatasets:
    """Create, verify, list and remove private API datasets. Remote calls use Engine adapters."""

    def __init__(self, store, engine, *, sleep=time.sleep, clock=time.monotonic):
        self.store = store
        self.engine = engine
        self.sleep = sleep
        self.clock = clock

    def _view(self, row, account, **extra):
        owner, slug = row['ref'].split('/')
        return {'ref': row['ref'], 'url': f'https://www.kaggle.com/datasets/{owner}/{slug}',
                'account_id': account['account_id'], 'account_alias': account['alias'],
                'username': account['username'], 'origin': row['origin'], 'state': row['state'],
                'files': row['files'], 'fingerprint': row['fingerprint'], 'created_at': row['created_at'],
                'verified_at': row['verified_at'], **extra}

    @staticmethod
    def _wait_seconds(value):
        if type(value) is not int or not 0 <= value <= MAX_WAIT_SECONDS:
            _invalid('INVALID_INPUT', f'Wait seconds must be an integer from 0 to {MAX_WAIT_SECONDS}.')
        return value

    @staticmethod
    def _usable(account):
        if not account['enabled'] or account['draining']:
            raise RunnerError('ACCOUNT_UNAVAILABLE', 'Account is disabled or draining.', 5)
        return account

    # -- add -------------------------------------------------------------------------------
    def add(self, source, *, account_ref=None, compute=None, wait_seconds=DEFAULT_WAIT_SECONDS, env_file=None):
        wait_seconds = self._wait_seconds(wait_seconds)
        kind, value = classify_source(source)
        if kind == 'url':
            if compute is not None:
                _invalid('INVALID_INPUT', '--compute applies only when kgr creates the dataset from files.')
            return self._register(*value, account_ref=account_ref)
        accounts = self.store.accounts()
        secrets, credential_files = known_kaggle_secrets(accounts)
        env_names = [a['credential_ref'][4:] for a in accounts if (a.get('credential_ref') or '').startswith('env:')]
        files, fingerprint = collect_files(value, env_file=env_file, credential_env_names=env_names,
                                           secret_values=secrets, credential_files=credential_files,
                                           salt=self.store.identity)
        if any(r['fingerprint'] == fingerprint and r['state'] == 'EXPOSED' for r in self.store.api_datasets()):
            raise _exposed()  # never re-upload keys that already leaked, on any account
        account = self._choose_account(fingerprint, account_ref, compute)
        return self._ensure(account, files, fingerprint, wait_seconds)

    def _choose_account(self, fingerprint, account_ref, compute):
        if account_ref is not None:
            return self._usable(self.store.account_by_ref(account_ref))
        if compute is None:
            _invalid('INVALID_INPUT', 'Pass --compute cpu|gpu so kgr can pick an account with a free notebook slot, '
                                      'or pin one with --account.')
        eligible, reasons, _ = self.store.rank_accounts(compute)
        if not eligible:
            for code, exit_code, msg in [
                ('GPU_QUOTA_EXHAUSTED', 4, 'GPU quota exhausted across eligible accounts.'),
                ('RATE_LIMIT', 7, 'Provider rate limit active across eligible accounts.'),
                ('POOL_PAUSED', 5, 'Eligible pool(s) are fenced.'),
                ('CAPACITY_GATE', 4, 'Eligible pool capacity gate(s) are closed.'),
            ]:
                if code in reasons:
                    raise RunnerError(code, msg, exit_code)
            raise RunnerError('LOCAL_CAPACITY', f'No account has a free {compute} notebook slot.', 4)
        # Among accounts with a free slot, prefer one already holding these files (READY), then one with
        # an unfinished creation (CREATING) so a retry resumes there instead of uploading a second copy.
        for wanted in ('READY', 'CREATING'):
            for account in eligible:
                row = self.store.api_dataset_by_fingerprint(account['account_id'], fingerprint)
                if row and row['state'] == wanted:
                    return account
        return eligible[0]

    def _ensure(self, account, files, fingerprint, wait_seconds):
        aid = account['account_id']
        slug, title = dataset_names(fingerprint)
        owner = account['username']
        ref = f'{owner}/{slug}'.lower()
        public = _public_files(files)
        with self.store.api_dataset_lock(aid, ref):
            adapter = self.engine._adapter(account)
            row = self.store.api_dataset(aid, ref)
            if row is not None and row['state'] == 'EXPOSED':
                raise _exposed()
            remote = adapter.get_dataset(owner, slug)
            if remote is not None and not remote['is_private']:
                # The fingerprint-derived name on the account's own namespace means kgr made it from these files.
                self._fail_public(adapter, account, owner, slug, ref, delete=True,
                                  fingerprint=fingerprint, files=public)
            ready_before = row is not None and row['state'] == 'READY'
            if row is None:
                # Record intent before any remote write, so a crash or timeout leaves a tracked, resumable row.
                row = self.store.begin_api_dataset(aid, ref, fingerprint, public)
            if remote is None:
                if row['state'] == 'READY':
                    self.store.set_api_dataset_creating(aid, ref)  # remote vanished: not READY while re-creating
                adapter.create_private_dataset(owner, slug, title, files)
                action = 'created'
            else:
                action = 'reused' if ready_before else 'recovered'
            self._wait_ready(adapter, owner, slug, wait_seconds)
            remote = adapter.get_dataset(owner, slug)
            if remote is None:
                raise RunnerError('DATASET_NOT_READY', 'Dataset is not visible yet; run kgr api check later.', 5)
            if not remote['is_private']:
                self._fail_public(adapter, account, owner, slug, ref, delete=True,
                                  fingerprint=fingerprint, files=public)
            row = self.store.mark_api_dataset_ready(aid, ref, origin='created', fingerprint=fingerprint,
                                                    files=public, existing_only=True)
            return self._view(row, account, action=action)

    def _wait_ready(self, adapter, owner, slug, wait_seconds):
        deadline = self.clock() + wait_seconds
        while True:
            status = adapter.dataset_status(owner, slug)
            if status == 'ready':
                return
            if status in ('failed', 'deleted'):
                raise RunnerError('DATASET_FAILED', f'Kaggle reported the dataset as {status}; '
                                                    'remove it with kgr api remove and add it again.', 7)
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise RunnerError('DATASET_NOT_READY', 'Dataset is still processing; run kgr api check later.', 5)
            self.sleep(min(POLL_SECONDS, remaining))

    def _fail_public(self, adapter, account, owner, slug, ref, *, delete, origin='created', fingerprint=None,
                     files=None, track=True):
        """A dataset meant to hold API keys is public. Always exit 9; keep an EXPOSED row unless confirmed gone."""
        deleted, delete_error = False, None
        if delete:
            try:
                adapter.delete_dataset(owner, slug)  # True, or False when already absent: gone either way
                deleted = True
            except RunnerError as exc:
                delete_error = exc.code
            except Exception:
                delete_error = 'DATASET_DELETE_FAILED'
        self.store.record_api_dataset_exposed(account['account_id'], ref, deleted=deleted, delete_error=delete_error,
                                              origin=origin, fingerprint=fingerprint, files=files, track=track)
        if deleted:
            detail = ' and was deleted'
        elif delete:
            detail = ' and could NOT be deleted; delete it on Kaggle now'
        else:
            detail = ''
        raise RunnerError('SECRET_DATASET_NOT_PRIVATE',
                          f'Dataset {ref} is public{detail}. Revoke and rotate every key it contained.', 9)

    # -- register an existing dataset (URL mode) ----------------------------------------------
    def _register(self, owner, slug, *, account_ref=None):
        if account_ref is not None:
            account = self.store.account_by_ref(account_ref)
        else:
            matches = [a for a in self.store.accounts() if a['username'].lower() == owner.lower()]
            if not matches:
                _invalid('API_ACCOUNT_REQUIRED', 'Dataset owner is not a registered account; pass --account <alias> '
                                                 'for an account that can read it.')
            account = matches[0]
        self._usable(account)
        ref = f'{owner}/{slug}'.lower()
        with self.store.api_dataset_lock(account['account_id'], ref):
            existing = self.store.api_dataset(account['account_id'], ref)
            if existing is not None and existing['state'] == 'EXPOSED':
                raise _exposed()
            adapter = self.engine._adapter(account)
            remote = self._remote_or_unavailable(adapter, owner, slug)
            if not remote['is_private']:
                # Never delete a dataset kgr did not create; record it only if it was already registered.
                self._fail_public(adapter, account, owner, slug, ref, delete=False,
                                  origin=existing['origin'] if existing else 'external',
                                  fingerprint=existing['fingerprint'] if existing else None,
                                  files=existing['files'] if existing else None, track=existing is not None)
            status = adapter.dataset_status(owner, slug)
            if status != 'ready':
                raise RunnerError('DATASET_NOT_READY', f'Dataset is {status}; try again when Kaggle reports it ready.', 5)
            row = self.store.mark_api_dataset_ready(account['account_id'], ref,
                                                    origin=existing['origin'] if existing else 'external')
            return self._view(row, account, action='verified' if existing else 'registered')

    @staticmethod
    def _remote_or_unavailable(adapter, owner, slug):
        try:
            remote = adapter.get_dataset(owner, slug)
        except RunnerError as e:
            if e.code in ('PERMISSION_DENIED',):
                remote = None
            else:
                raise
        if remote is None:
            raise RunnerError('SECRET_DATASET_UNAVAILABLE', 'Dataset not found or not readable by this account.', 3)
        return remote

    # -- private runs -----------------------------------------------------------------------------
    def verify_for_run(self, account, ref):
        """Re-verify a run's API dataset right before a (re)submit: registered READY, readable, private, ready."""
        aid = account['account_id']
        with self.store.api_dataset_lock(aid, ref):
            row = self.store.api_dataset(aid, ref)
            if row is None:
                raise RunnerError('API_DATASET_NOT_FOUND', 'The API dataset for this private run is no longer '
                                                           'registered; private resubmit refused.', 5)
            if row['state'] == 'EXPOSED':
                raise _exposed()
            if row['state'] != 'READY':
                raise RunnerError('DATASET_NOT_READY', 'The API dataset is not ready; run kgr api check.', 5)
            owner, slug = row['ref'].split('/')
            adapter = self.engine._adapter(account)
            remote = self._remote_or_unavailable(adapter, owner, slug)
            if not remote['is_private']:
                self._fail_public(adapter, account, owner, slug, row['ref'], delete=row['origin'] == 'created',
                                  origin=row['origin'], fingerprint=row['fingerprint'], files=row['files'])
            status = adapter.dataset_status(owner, slug)
            if status != 'ready':
                raise RunnerError('DATASET_NOT_READY', f'The API dataset is {status}.', 5)
            return self.store.mark_api_dataset_ready(aid, row['ref'], origin=row['origin'], existing_only=True)

    # -- list / check / remove ------------------------------------------------------------------
    def _rows(self, ref=None, account_ref=None):
        account_id = self.store.account_by_ref(account_ref)['account_id'] if account_ref else None
        if ref is not None:
            ref = self._normalize_ref(ref)
        return self.store.api_datasets(account_id=account_id, ref=ref)

    @staticmethod
    def _normalize_ref(value):
        if isinstance(value, str) and re.match(r'(?i)https?://', value):
            return '/'.join(parse_dataset_url(value)).lower()
        if not isinstance(value, str) or not _REF.fullmatch(value):
            _invalid('INVALID_INPUT', 'Expected <owner>/<slug> or a Kaggle dataset URL.')
        return value.lower()

    def list(self, account_ref=None):
        accounts = {a['account_id']: a for a in self.store.accounts()}
        return [self._view(r, accounts[r['account_id']]) for r in self._rows(account_ref=account_ref)]

    def check(self, ref=None, account_ref=None):
        rows = self._rows(ref, account_ref)
        if ref is not None and not rows:
            raise RunnerError('API_DATASET_NOT_FOUND', 'No registered API dataset matches.', 2)
        accounts = {a['account_id']: a for a in self.store.accounts()}
        adapters, checks, errors = {}, [], []
        for row in rows:
            account = accounts[row['account_id']]
            try:
                with self.store.api_dataset_lock(account['account_id'], row['ref']):
                    current = self.store.api_dataset(account['account_id'], row['ref'])
                    if current is None:
                        continue  # removed concurrently; nothing to verify or re-insert
                    row = current
                    if row['state'] == 'EXPOSED':
                        raise _exposed()
                    owner, slug = row['ref'].split('/')
                    if account['account_id'] not in adapters:
                        adapters[account['account_id']] = self.engine._adapter(account)
                    adapter = adapters[account['account_id']]
                    try:
                        remote = self._remote_or_unavailable(adapter, owner, slug)
                    except RunnerError as exc:
                        if exc.code == 'SECRET_DATASET_UNAVAILABLE' and row['state'] == 'CREATING':
                            raise RunnerError('DATASET_NOT_CREATED', 'Creation did not complete; run kgr api add '
                                                                     'again with the same files, or kgr api remove.', 5) from None
                        raise
                    if not remote['is_private']:
                        # Quarantine as EXPOSED; delete immediately only what kgr itself created.
                        self._fail_public(adapter, account, owner, slug, row['ref'], delete=row['origin'] == 'created',
                                          origin=row['origin'], fingerprint=row['fingerprint'], files=row['files'])
                    status = adapter.dataset_status(owner, slug)
                    if status != 'ready':
                        raise RunnerError('DATASET_NOT_READY' if status == 'pending' else 'DATASET_FAILED',
                                          f'Dataset is {status}.', 5 if status == 'pending' else 7)
                    row = self.store.mark_api_dataset_ready(account['account_id'], row['ref'], origin=row['origin'],
                                                            existing_only=True)
                    checks.append(self._view(row, account, ok=True, code='OK'))
            except RunnerError as exc:
                latest = self.store.api_dataset(account['account_id'], row['ref']) or row
                checks.append(self._view(latest, account, ok=False, code=exc.code, error=exc.message))
                errors.append({'account_id': account['account_id'], 'account_alias': account['alias'],
                               'ref': row['ref'], 'code': exc.code, 'message': exc.message, 'exit_code': exc.exit_code})
        return checks, errors

    def remove(self, ref, account_ref=None):
        rows = self._rows(ref, account_ref)
        if not rows:
            raise RunnerError('API_DATASET_NOT_FOUND', 'No registered API dataset matches.', 2)
        if len(rows) > 1:
            _invalid('API_DATASET_AMBIGUOUS', 'Reference is registered for several accounts; pass --account.')
        account = self.store.account_by_ref(rows[0]['account_id'])
        with self.store.api_dataset_lock(account['account_id'], rows[0]['ref']):
            row = self.store.api_dataset(account['account_id'], rows[0]['ref'])
            if row is None:
                raise RunnerError('API_DATASET_NOT_FOUND', 'No registered API dataset matches.', 2)
            if row['state'] != 'EXPOSED' and self.store.api_dataset_in_use(account['account_id'], row['ref']):
                raise RunnerError('API_DATASET_IN_USE', 'Active private runs use this API dataset; cancel or wait '
                                                        'for them first.', 5)
            remote_deleted = None
            if row['origin'] == 'created':
                owner, slug = row['ref'].split('/')
                remote_deleted = self.engine._adapter(account).delete_dataset(owner, slug)
            removed = self.store.remove_api_dataset(account['account_id'], row['ref'])
            return self._view(removed, account, remote_deleted=remote_deleted)
