"""Foreground execution. Store methods finish their transactions before returning."""
from __future__ import annotations

from contextlib import contextmanager
import getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4

from .errors import RunnerError
from . import inputs


@contextmanager
def dispatch_guard(directory):
    """Nonblocking OS lock for a single run. Never shared between independent pushes."""
    import msvcrt
    with (directory / 'dispatch.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def _snapshot(directory, name, data):
    target = directory / name
    temp = target.with_suffix('.tmp')
    with temp.open('xb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(target)
    return target


def _can_read_source(run):
    path = Path(run['snapshot'])
    return (path.is_file() and sha256(path.read_bytes()).hexdigest() == run['sha256'] and
            json.loads((path.parent / 'kernel-metadata.json').read_text(encoding='utf-8')) == run['metadata'])


class Engine:
    def __init__(self, store, adapter_factory=None):
        self.store = store
        if adapter_factory is None:
            from .kaggle import Adapter
            adapter_factory = Adapter
        self.adapter_factory = adapter_factory

    def _adapter(self, account):
        adapter = self.adapter_factory(account)
        adapter.verify()
        return adapter

    def verify(self, account):
        self._adapter(account)
        return {'account_id': account['account_id'], 'username': account['username']}

    def quota(self, account):
        return self._adapter(account).quota()

    def _folder(self, account, run_id):
        return Path(self.store.root) / 'runs' / account['account_id'] / run_id

    @staticmethod
    def _owner(account, run):
        if not run or run['account_id'] != account['account_id']:
            raise RunnerError('OWNER_MISMATCH', 'Run does not belong to the requested account.', 3)

    def _receipt(self, account, run, receipt):
        fields = dict(receipt or {})
        phase = fields.pop('phase', 'UNCERTAIN')
        if phase not in ('TRACKED', 'REJECTED', 'UNCERTAIN'):
            phase, fields = 'UNCERTAIN', {'code': 'INVALID_RECEIPT'}
        if phase == 'TRACKED' and (fields.get('ref') != run['metadata']['id'] or
                                   type(fields.get('version')) is not int or fields['version'] < 1):
            phase, fields = 'UNCERTAIN', {'code': 'UNATTRIBUTED_RECEIPT'}
        self.store.settle(account['account_id'], run['run_id'], phase, **fields)
        return self.store.get(run['run_id'])

    def submit(self, account, prepared, key=None):
        aid = account['account_id']
        if key is not None:
            if not isinstance(key, str) or not key.strip() or len(key) > 200:
                raise RunnerError('INVALID_KEY', 'Use a nonempty caller key of at most 200 characters.', 2)
            existing = self.store.by_key(aid, key)
            if existing:
                return self._replay(existing, prepared)
        adapter = self._adapter(account)
        failures = self.refresh(account, compute=prepared['compute'], _adapter=adapter)
        for failure in failures:
            if failure['code'] in ('AUTH', 'AUTH_FAILED', 'RATE_LIMIT', 'RATE_LIMITED') or failure.get('exit_code') == 3:
                raise RunnerError(failure['code'], 'Remote preflight unavailable; no workload sent.', failure.get('exit_code', 7))
        rid = str(uuid4())
        slug = 'run-' + rid.replace('-', '')
        metadata = inputs.manifest(prepared, account['username'], slug)
        folder = self._folder(account, rid)
        folder.mkdir(parents=True, exist_ok=False)
        reserved = False
        try:
            with dispatch_guard(folder) as acquired:
                if not acquired:
                    raise RunnerError('RUN_BUSY', 'This dispatch is already claimed.')
                # The lock lives outside the two-file Kaggle package.
                stage = folder / 'package'
                stage.mkdir()
                path = _snapshot(stage, metadata['code_file'], prepared['body'])
                _snapshot(stage, 'kernel-metadata.json', json.dumps(metadata).encode('utf-8'))
                run = {k: prepared[k] for k in ('source_name', 'kind', 'sha256', 'fingerprint', 'compute', 'timeout_seconds')}
                run.update(run_id=rid, metadata=metadata, expected_slug=slug, key=key, snapshot=str(path))
                try:
                    stored = self.store.reserve(aid, run)
                except RunnerError:
                    existing = self.store.by_key(aid, key) if key else None
                    if existing:
                        return self._replay(existing, prepared)
                    raise
                if stored['run_id'] != rid:
                    return self._replay(stored, prepared)
                reserved = True
                try:
                    if not _can_read_source(stored):
                        raise RunnerError('SNAPSHOT_CHANGED', 'Snapshot integrity check failed before dispatch.', 10)
                    self.store.claim(aid, rid)
                except (OSError, ValueError, RunnerError):
                    if self.store.get(rid)['phase'] == 'RESERVED':
                        self.store.settle(aid, rid, 'NOT_SENT', code='CLAIM_FAILED')
                    raise
                # Only this claimant sends; never call push again after an exception.
                try:
                    receipt = adapter.push(self.store.get(rid), stage)
                except Exception as e:
                    receipt = {'phase': 'UNCERTAIN', 'code': e.code if isinstance(e, RunnerError) else 'LOST_RECEIPT'}
                return self._receipt(account, stored, receipt)
        finally:
            if not reserved:
                shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def _replay(run, prepared):
        if run['fingerprint'] != prepared['fingerprint']:
            raise RunnerError('KEY_CONFLICT', 'Caller key already belongs to different inputs.')
        return run

    def refresh(self, account, compute=None, run_id=None, _adapter=None):
        aid = account['account_id']
        rows = [self.store.get(run_id)] if run_id else self.store.active(aid, compute)
        issues = []
        deadline = time.monotonic() + 30
        adapter = _adapter
        for row in rows:
            self._owner(account, row)
            rid = row['run_id']
            if row['phase'] not in ('RESERVED','TRACKED','DISPATCHING','UNCERTAIN'):
                if not (run_id and row['phase'] == 'OPERATOR_RESOLVED' and row.get('version')):
                    continue
            if time.monotonic() >= deadline:
                issues.append({'run_id':rid, 'code':'REFRESH_DEADLINE', 'exit_code':7})
                continue
            try:
                if row['phase'] in ('TRACKED','OPERATOR_RESOLVED'):
                    adapter = adapter or self._adapter(account)
                    status = adapter.status(row)
                    self.store.observe(aid, rid, row['revision'], status)
                else:
                    folder = self._folder(account, rid)
                    with dispatch_guard(folder) as acquired:
                        if not acquired:
                            continue
                        current = self.store.get(rid)
                        if row['revision'] != current['revision']:
                            continue
                        if current['phase'] == 'RESERVED':
                            self.store.settle(aid, rid, 'NOT_SENT', code='INTERRUPTED_BEFORE_DISPATCH')
                            continue
                        if current['phase'] == 'DISPATCHING':
                            self.store.settle(aid, rid, 'UNCERTAIN', code='INTERRUPTED_DISPATCH')
                        adapter = adapter or self._adapter(account)
                        if not _can_read_source(current):
                            raise RunnerError('SNAPSHOT_CHANGED', 'Cannot attribute version without original snapshot.', 10)
                        receipt = adapter.reconcile(current, Path(current['snapshot']).parent)
                        if receipt and receipt.get('phase') == 'TRACKED':
                            current = self._receipt(account, current, receipt)
                            if current['phase'] == 'TRACKED':
                                self.store.observe(aid, rid, current['revision'], adapter.status(current))
            except (RunnerError, OSError) as e:
                code = getattr(e, 'code', 'READ_FAILED')
                exit_code = getattr(e, 'exit_code', 7)
                issues.append({'run_id': rid, 'code': code, 'exit_code': exit_code})
                if code == 'STALE_REVISION':
                    issues.pop()  # a competing refresher committed newer evidence
                    continue
                try:
                    current = self.store.get(rid)
                    if current['phase'] in ('TRACKED', 'OPERATOR_RESOLVED'):
                        self.store.observe(aid, rid, row['revision'], None, error=code)
                    elif current['phase'] in ('UNCERTAIN', 'DISPATCHING'):
                        self.store.recovery_failed(aid, rid, current['revision'], code)
                except RunnerError as conflict:
                    if conflict.code not in ('STALE_REVISION', 'BUSY'):
                        raise
                if exit_code == 3 or code in ('RATE_LIMIT', 'RATE_LIMITED'):
                    break
        return issues

    def retrieve(self, account, run, kind, destination=None):
        self._owner(account, run)
        if not run.get('version'):
            raise RunnerError('NO_VERSION', 'No attributable remote version is available.', 6)
        adapter = self._adapter(account)
        if kind == 'logs':
            text = adapter.logs(run)
            if destination is None:
                return {'text': text, 'available': bool(text)}
            path = Path(destination).absolute()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('x', encoding='utf-8') as f:
                f.write(text)
            manifest = {'path': str(path), 'available': bool(text)}
        elif kind == 'output':
            path = Path(destination or (self._folder(account, run['run_id']) / 'output')).absolute()
            manifest = {'path': str(path), 'files': adapter.output(run, path)}
        else:
            raise RunnerError('INVALID_OPERATION', 'Expected logs or output.', 2)
        self.store.record_artifact(account['account_id'], run['run_id'], run['revision'], kind, path, manifest)
        return manifest

    def recover(self, account, run, disposition=None, evidence=None, reason=None, evidence_at=None):
        self._owner(account, run)
        aid, rid = account['account_id'], run['run_id']
        if disposition == 'pool-drained':
            if not self.store.slots(aid)[run['compute']]['paused']:
                raise RunnerError('FENCE_REQUIRED', 'Fence the affected pool before reviewing drainage evidence.')
            self.refresh(account, compute=run['compute'])
            if any(r['phase'] in ('RESERVED', 'DISPATCHING') or
                   (r['phase'] == 'TRACKED' and not r.get('read_error'))
                   for r in self.store.active(aid, run['compute'])):
                raise RunnerError('POOL_NOT_DRAINED', 'Pool still has an active sender or nonterminal version.')
        failures = self.refresh(account, run_id=rid)
        current = self.store.get(rid)
        if not disposition:
            return current
        if current['phase'] == 'UNCERTAIN' and not failures:
            current = self.store.recovery_failed(aid, rid, current['revision'], 'EXACT_VERSION_UNRESOLVED')
        elif not failures:
            raise RunnerError('RECOVERY_CONFLICT', 'Run does not have a failed current reconciliation.')
        if isinstance(evidence, dict):
            evidence_at, evidence = evidence.get('at'), evidence.get('detail')
        return self.store.operator_resolve(aid, rid, current['revision'], disposition=disposition,
                                           evidence_at=evidence_at, evidence=evidence, reason=reason,
                                           operator=getpass.getuser())
