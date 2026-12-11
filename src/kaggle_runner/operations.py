"""Foreground execution. Store methods finish their transactions before returning."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4

from .errors import RunnerError
from . import inputs


def operator_identity():
    """Cross-platform operator attribution; avoid importing pwd on Windows."""
    for name in ('USERNAME', 'USER', 'LOGNAME'):
        if os.environ.get(name, '').strip():
            return os.environ[name].strip()
    if os.name == 'nt':
        try:
            import ctypes
            size = ctypes.c_ulong(257)
            buffer = ctypes.create_unicode_buffer(size.value)
            if ctypes.windll.advapi32.GetUserNameW(buffer, ctypes.byref(size)) and buffer.value:
                return buffer.value
        except (AttributeError, OSError):
            pass
    else:
        try:
            import pwd
            name = pwd.getpwuid(os.getuid()).pw_name
            if name and name.strip():
                return name.strip()
        except (ImportError, KeyError, AttributeError, OSError):
            pass
    raise RunnerError('OPERATOR_UNKNOWN', 'Cannot attribute operator identity for recovery evidence.', 2)


class Engine:
    def __init__(self, store, adapter_factory=None):
        self.store = store
        if adapter_factory is None:
            from .kaggle import Adapter
            adapter_factory = Adapter
        self.adapter_factory = adapter_factory

    def _adapter(self, account):
        aid = account['account_id']
        self.store.check_provider(aid)  # Before adapter setup, including token introspection.
        adapter = self.adapter_factory(account)
        if hasattr(adapter, 'bind_provider_limits'):
            adapter.bind_provider_limits(lambda: self.store.check_provider(aid),
                                         lambda delay: self.store.record_rate_limit(aid, delay))
        adapter.verify()
        return adapter

    def verify(self, account):
        self._adapter(account)
        return {'account_id': account['account_id'], 'username': account['username']}

    def quota(self, account, _adapter=None, _seen=None):
        """Explicit provider GPU quota read, single-flight per account across processes.

        A caller that waited while another process recorded a new outcome reuses it
        instead of issuing a redundant query. Failures are recorded and never change
        availability; an active provider backoff is not a read attempt. The request
        time is stored with the observation so it cannot supersede a SaveKernel quota
        refusal recorded while the read was in flight.
        """
        aid = account['account_id']
        seen = self.store.gpu_quota(aid)['sequence'] if _seen is None else _seen
        with self.store.quota_lock(aid):
            current = self.store.gpu_quota(aid)
            if current['sequence'] != seen:
                failure = current['last_read_error']
                if failure:
                    raise RunnerError(failure['code'], 'Concurrent quota read failed; observation retained.', 7)
                return {**current, 'queried': False}
            self.store.check_provider(aid)
            from . import store as clock
            requested_at = clock.now()
            try:
                observed = (_adapter or self._adapter(account)).quota()
            except RunnerError as exc:
                self.store.record_quota(aid, error=exc.code)
                raise
            return {**self.store.record_quota(aid, observed, requested_at=requested_at), 'queried': True}

    def _gpu_quota_gate(self, account, adapter=None):
        """Local gate before GPU dispatch. No provider call unless the cached exhausted
        observation has reached its provider-reported refresh time (see Store recheck_due).
        Callers that decided to recheck from the same snapshot share one provider read."""
        aid = account['account_id']
        quota = self.store.gpu_quota(aid)
        if quota['recheck_due'] and adapter is not None:
            try:
                self.quota(account, adapter, _seen=quota['sequence'])
            except RunnerError:
                pass  # recorded; the gate below reports the retained exhaustion
        self.store.check_gpu_quota(aid)

    def _folder(self, account, run_id):
        return self.store.run_dir(account['account_id'], run_id)

    @staticmethod
    def _owner(account, run):
        if not run or run['account_id'] != account['account_id']:
            raise RunnerError('OWNER_MISMATCH', 'Run does not belong to the requested account.', 3)

    def _receipt(self, account, run, receipt, *, observed_status=None):
        fields = {k:v for k,v in receipt.items() if k in ('phase','code','mismatch','ref','url','version','kernel_id','retry_after')} if isinstance(receipt,dict) else {'code':'INVALID_RECEIPT'}
        if observed_status is not None:
            fields['observed_status'] = observed_status
        phase = fields.pop('phase', 'UNCERTAIN')
        if phase not in ('TRACKED', 'REJECTED', 'UNCERTAIN'):
            phase, fields = 'UNCERTAIN', {'code': 'INVALID_RECEIPT'}
        if phase == 'TRACKED' and (fields.get('ref') != run['metadata']['id'] or
                                   type(fields.get('version')) is not int or fields['version'] < 1):
            phase, fields = 'UNCERTAIN', {'code': 'UNATTRIBUTED_RECEIPT'}
        return self.store.settle(account['account_id'], run['run_id'], phase, revision=run['revision'], **fields)

    def submit(self, account, prepared, key=None):
        aid = account['account_id']
        if key is not None:
            if not isinstance(key, str) or not key.strip() or len(key) > 200:
                raise RunnerError('INVALID_KEY', 'Use a nonempty caller key of at most 200 characters.', 2)
            existing = self.store.by_key(aid, key)
            if existing:
                return self._replay(existing, prepared)
        gpu = prepared['compute'] == 'gpu'
        if gpu and not self.store.gpu_quota(aid)['recheck_due']:
            self.store.check_gpu_quota(aid)  # confirmed exhaustion: no network at all
        adapter = self._adapter(account)
        if gpu:
            self._gpu_quota_gate(account, adapter)
        failures = self.refresh(account, compute=prepared['compute'], _adapter=adapter)
        for failure in failures:
            if failure['code'] in ('AUTH', 'AUTH_FAILED', 'RATE_LIMIT', 'RATE_LIMITED') or failure.get('exit_code') == 3:
                raise RunnerError(failure['code'], 'Remote preflight unavailable; no workload sent.', failure.get('exit_code', 7))
        rid = str(uuid4())
        slug = 'run-' + rid.replace('-', '')
        metadata = inputs.manifest(prepared, account['username'], slug)
        self.store.create_run_dir(aid, rid)
        reserved = False
        try:
            with self.store.sender_lock(aid, rid):
                path = self.store.put_snapshot(aid, rid, metadata['code_file'], prepared['body'])
                stage = path.parent
                self.store.put_snapshot(aid, rid, 'kernel-metadata.json', json.dumps(metadata).encode('utf-8'))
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
                    body = self.store.read_snapshot(stored)
                    claimed = self.store.claim(aid, rid)
                except RunnerError as exc:
                    if self.store.get(rid)['phase'] == 'RESERVED':
                        self.store.settle(aid, rid, 'NOT_SENT', revision=stored['revision'], code=exc.code)
                    raise
                # Production uses the verified immutable bytes, not a second file read.
                try:
                    receipt = adapter.push({**claimed, '_snapshot_bytes': body}, stage)
                except Exception as e:
                    receipt = {'phase': 'UNCERTAIN', 'code': e.code if isinstance(e, RunnerError) else 'LOST_RECEIPT'}
                return self._receipt(account, claimed, receipt)
        finally:
            if not reserved:
                self.store.discard_unreserved(aid, rid)

    @staticmethod
    def _replay(run, prepared):
        if run['fingerprint'] != prepared['fingerprint']:
            raise RunnerError('KEY_CONFLICT', 'Caller key already belongs to different inputs.')
        return run

    def refresh(self, account, compute=None, run_id=None, _adapter=None):
        from .kaggle import read_deadline
        deadline = time.monotonic() + 30
        with read_deadline(deadline):
            return self._refresh(account, compute, run_id, _adapter, deadline)

    def _refresh(self, account, compute, run_id, _adapter, deadline):
        from datetime import datetime, timezone
        aid = account['account_id']
        rows = [self.store.get(run_id)] if run_id else self.store.active(aid, compute)
        issues = []
        stop = None
        adapter = _adapter
        for row in rows:
            self._owner(account, row)
            rid = row['run_id']
            if row['phase'] not in ('RESERVED','TRACKED','DISPATCHING','UNCERTAIN'):
                if not (run_id and row['phase'] == 'OPERATOR_RESOLVED' and row.get('version')):
                    continue
            if stop or time.monotonic() >= deadline:
                code, exit_code = stop or ('REFRESH_DEADLINE', 7)
                issues.append({'run_id':rid, 'code':code, 'exit_code':exit_code, 'skipped':True,
                               'at':datetime.now(timezone.utc).isoformat()})
                continue
            current = row  # revision that authorized this observation, even on failure
            try:
                if row['phase'] in ('TRACKED','OPERATOR_RESOLVED'):
                    adapter = adapter or self._adapter(account)
                    status = adapter.status(row)
                    self.store.observe(aid, rid, row['revision'], status)
                else:
                    with self.store.sender_lock(aid, rid):
                        current = self.store.get(rid)
                        if row['revision'] != current['revision']:
                            continue
                        if current['phase'] == 'RESERVED':
                            self.store.settle(aid, rid, 'NOT_SENT', revision=current['revision'], code='INTERRUPTED_BEFORE_DISPATCH')
                            continue
                        if current['phase'] == 'DISPATCHING':
                            current = self.store.settle(aid, rid, 'UNCERTAIN', revision=current['revision'], code='INTERRUPTED_DISPATCH')
                        body = self.store.read_snapshot(current)
                        adapter = adapter or self._adapter(account)
                        receipt = adapter.reconcile({**current, '_snapshot_bytes':body}, Path(current['snapshot']).parent)
                        if receipt is None:
                            if run_id:
                                raise RunnerError('EXACT_VERSION_UNRESOLVED', 'No attributable exact version.', 6)
                            continue
                        if not isinstance(receipt,dict):
                            raise RunnerError('INVALID_REMOTE_RESPONSE','Invalid reconciliation result.',7)
                        if (receipt.get('phase') != 'TRACKED' or receipt.get('ref') != current['metadata']['id']
                                or type(receipt.get('version')) is not int or receipt['version'] <= 0):
                            raise RunnerError('INVALID_REMOTE_RESPONSE','Unattributable reconciliation result.',7)
                        candidate = {**current, 'ref':receipt['ref'], 'version':receipt['version']}
                        try:
                            status = adapter.status(candidate)
                        except (RunnerError,OSError):
                            # Identity was established even when the subsequent read failed.
                            current = self._receipt(account,current,receipt)
                            raise
                        self._receipt(account,current,receipt,observed_status=status)
            except (RunnerError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                # Malformed shapes become a typed, recorded read failure; the hold is retained.
                code = getattr(e, 'code', 'READ_FAILED' if isinstance(e, OSError) else 'INVALID_REMOTE_RESPONSE')
                exit_code = getattr(e, 'exit_code', 7)
                issues.append({'run_id': rid, 'code': code, 'exit_code': exit_code, 'skipped': False,
                               'at':datetime.now(timezone.utc).isoformat()})
                if code in ('STALE_REVISION','BUSY'):
                    issues.pop()  # a competing refresher committed newer evidence
                    continue
                try:
                    if current['phase'] in ('TRACKED', 'OPERATOR_RESOLVED'):
                        failed = self.store.observe(aid, rid, current['revision'], None, error=code, strict=True)
                    elif current['phase'] in ('UNCERTAIN', 'DISPATCHING'):
                        failed = self.store.recovery_failed(aid, rid, current['revision'], code)
                    else:
                        failed = None
                    if failed and failed['revision'] == current['revision']+1 and failed.get('read_error') == code:
                        issues[-1]['revision'] = failed['revision']
                except RunnerError as conflict:
                    if conflict.code not in ('STALE_REVISION', 'BUSY'):
                        raise
                if exit_code == 3 or code in ('RATE_LIMIT', 'RATE_LIMITED', 'REFRESH_DEADLINE'):
                    stop = (code, exit_code)
        return issues

    def retrieve(self, account, run, kind, destination=None, _adapter=None):
        self._owner(account, run)
        if not run.get('version'):
            raise RunnerError('NO_VERSION', 'No attributable remote version is available.', 6)
        adapter = _adapter or self._adapter(account)
        if kind == 'logs':
            text = adapter.logs(run)
            if destination is None:
                return {'text': text, 'available': True, 'empty': not text}
            from .kaggle import save_log
            manifest = save_log(destination, text)
            path = manifest['path']
        elif kind == 'output':
            path = Path(destination or (self._folder(account, run['run_id']) / 'output')).absolute()
            manifest = {'path': str(path), 'files': adapter.output(run, path)}
        else:
            raise RunnerError('INVALID_OPERATION', 'Expected logs or output.', 2)
        manifest.update(ref=run['ref'], version=run['version'])
        self.store.record_artifact(account['account_id'], run['run_id'], kind, path, manifest)
        return manifest

    def download(self, account, runs, destination, *, kind='all'):
        """Download exact-version logs and output files into separated logs/ and outputs/ directories."""
        if kind not in ('all', 'logs', 'files'):
            raise RunnerError('INVALID_INPUT', 'Expected all, logs, or files.', 2)
        from .kaggle import prepare_download_root
        base = prepare_download_root(destination)
        aid = account['account_id']
        adapter = self._adapter(account) if runs else None
        downloads, errors = [], []
        logs_ok = outputs_ok = files_ok = 0
        stop = None

        def fail(rid, item_kind, exc):
            nonlocal stop
            errors.append({'account_id': aid, 'run_id': rid, 'kind': item_kind,
                           'code': exc.code, 'message': exc.message, 'exit_code': exc.exit_code})
            if exc.exit_code == 3 or exc.code in ('RATE_LIMIT', 'RATE_LIMITED'):
                stop = (exc.code, exc.exit_code)

        for run in runs:
            self._owner(account, run)
            rid = run['run_id']
            item = {'run_id': rid, 'ref': run.get('ref'), 'version': run.get('version'),
                    'source_name': run.get('source_name'), 'compute': run.get('compute'),
                    'logs': None, 'outputs': None}
            if stop:
                errors.append({'account_id': aid, 'run_id': rid, 'kind': kind, 'code': stop[0],
                               'message': 'Skipped after auth or rate-limit failure.',
                               'exit_code': stop[1], 'skipped': True})
                downloads.append(item)
                continue
            if kind in ('all', 'logs'):
                try:
                    manifest = self.retrieve(account, run, 'logs',
                                             destination=base / 'logs' / f'{rid}.log', _adapter=adapter)
                    item['logs'] = manifest
                    logs_ok += 1
                except RunnerError as exc:
                    fail(rid, 'logs', exc)
            if kind in ('all', 'files') and not stop:
                try:
                    manifest = self.retrieve(account, run, 'output',
                                             destination=base / 'outputs' / rid, _adapter=adapter)
                    item['outputs'] = manifest
                    outputs_ok += 1
                    files_payload = manifest.get('files', [])
                    files_ok += len(files_payload['files']) if isinstance(files_payload, dict) else len(files_payload)
                except RunnerError as exc:
                    fail(rid, 'files', exc)
            downloads.append(item)

        return {
            'destination': str(base),
            'output_type': kind,
            'logs_dir': str(base / 'logs') if kind in ('all', 'logs') else None,
            'outputs_dir': str(base / 'outputs') if kind in ('all', 'files') else None,
            'downloads': downloads,
            'summary': {
                'requested': len(runs),
                'logs_downloaded': logs_ok,
                'outputs_downloaded': outputs_ok,
                'files_downloaded': files_ok,
                'failed': len(errors),
            },
            'errors': errors,
        }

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
        if not any(f.get('revision') == current['revision'] for f in failures):
            raise RunnerError('RECOVERY_CONFLICT', 'Run does not have a failed current reconciliation.')
        if isinstance(evidence, dict):
            evidence_at, evidence = evidence.get('at'), evidence.get('detail')
        return self.store.operator_resolve(aid, rid, current['revision'], disposition=disposition,
                                           evidence_at=evidence_at, evidence=evidence, reason=reason,
                                           operator=operator_identity())
