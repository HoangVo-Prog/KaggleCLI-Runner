"""Foreground execution. Store methods finish their transactions before returning."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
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

    def submit_routed(self, prepared, *, key=None, account_ref=None, tag=None, strategy='balanced',
                      failover=True, submitted_by=None, _intent_group_id=None, _start_attempt=1,
                      _routing_mode=None, _preloaded_adapters=None):
        """Route and dispatch. Private runs (submit --api) are pinned, never fail over, and are verified private."""
        self._guard_api_datasets(prepared)
        private = prepared.get('private') is True
        if private and (account_ref is None or failover):
            raise RunnerError('INVALID_INPUT', 'Private API runs must be pinned to the API dataset account '
                                               'without failover.', 2)
        winner, settled, failed_over = self._submit_routed(
            prepared, key=key, account_ref=account_ref, tag=tag, strategy=strategy, failover=failover,
            submitted_by=submitted_by, _intent_group_id=_intent_group_id, _start_attempt=_start_attempt,
            _routing_mode=_routing_mode, _preloaded_adapters=_preloaded_adapters)
        if private and settled.get('phase') == 'TRACKED':
            settled = self._verify_private_kernel(winner, settled)
        return winner, settled, failed_over

    def _guard_api_datasets(self, prepared):
        """A registered API dataset may only ever be attached to the private run it was verified for."""
        registered = {r['ref'] for r in self.store.api_datasets()}
        attached = {d.lower() for d in prepared.get('datasets') or ()}
        own = (prepared.get('api_dataset') or '').lower()
        stray = (attached & registered) - {own}
        if stray and not own:
            raise RunnerError('SECRET_DATASET_REQUIRES_API', 'An API-key dataset can only be attached to a private '
                                                             'run: use kgr submit --api.', 2)
        if stray:
            raise RunnerError('SECRET_DATASET_CONFLICT', 'Attach exactly one API-key dataset per private run.', 2)

    def _verify_private_kernel(self, account, run):
        """After acceptance, confirm Kaggle reports the kernel private. A public one is deleted at once (exit 9)."""
        aid = account['account_id']
        adapter = self._adapter(account)
        try:
            private = adapter.kernel_visibility(run)
        except RunnerError as exc:
            self.store.record_routing_event(aid, 'VISIBILITY_UNVERIFIED', run['compute'], run['run_id'], {'code': exc.code})
            return {**run, 'visibility_verified': False}
        if private:
            return {**run, 'visibility_verified': True}
        self.store.record_routing_event(aid, 'VISIBILITY_MISMATCH', run['compute'], run['run_id'], {'ref': run.get('ref')})
        deleted = False
        try:
            self.cancel(account, run['run_id'], reason='private run reported public', _adapter=adapter)
            deleted = True
        except RunnerError:
            pass
        raise RunnerError('VISIBILITY_MISMATCH', 'Kaggle reported the private run as public' +
                          (' and it was deleted' if deleted else ' and it could NOT be deleted; delete it on Kaggle now') +
                          '. Revoke and rotate the keys in its API dataset.', 9, run_id=run['run_id'])

    def _submit_routed(self, prepared, *, key=None, account_ref=None, tag=None, strategy='balanced',
                       failover=True, submitted_by=None, _intent_group_id=None, _start_attempt=1,
                       _routing_mode=None, _preloaded_adapters=None):
        """Select an eligible account with a free slot, reserve, dispatch, and safely fail over on definite rejections."""
        if key is not None:
            if not isinstance(key, str) or not key.strip() or len(key) > 200:
                raise RunnerError('INVALID_KEY', 'Use a nonempty caller key of at most 200 characters.', 2)
            if account_ref is not None:
                pinned = self.store.account_by_ref(account_ref)
                existing = self.store.by_key(pinned['account_id'], key)
            else:
                existing = self.store.by_key_any(key)
            if existing:
                owner = self.store.account(existing['account_id'])
                return owner, self._replay(existing, prepared), []

        if submitted_by is None:
            try:
                submitted_by = operator_identity()
            except RunnerError:
                submitted_by = None

        compute = prepared['compute']
        if account_ref is not None:
            candidates = [self.store.account_by_ref(account_ref)]
        else:
            candidates = self.store.accounts(enabled_only=True, tag=tag)
        if not candidates:
            raise RunnerError('NO_ELIGIBLE_ACCOUNT', 'No enabled accounts match the routing criteria.', 4)

        # Confirmed GPU quota exhaustion across all candidates with no recheck due: zero network calls.
        if compute == 'gpu':
            quotas = [self.store.gpu_quota(acc['account_id']) for acc in candidates]
            if all(q['availability'] == 'exhausted' and not q['recheck_due'] for q in quotas):
                self.store.check_gpu_quota(candidates[0]['account_id'])

        adapters = dict(_preloaded_adapters or {})
        excluded = []
        failed_over_from = []

        def get_adapter(acc):
            aid = acc['account_id']
            if aid not in adapters:
                adapters[aid] = self._adapter(acc)
            return adapters[aid]

        # Preflight reconciliation across candidate accounts with active holds in this pool,
        # reusing each account's verified adapter so IntrospectToken runs at most once per account.
        for acc in candidates:
            aid = acc['account_id']
            if not self.store.active(aid, compute):
                continue
            try:
                adapter = get_adapter(acc)
                failures = self.refresh(acc, compute=compute, _adapter=adapter)
                for failure in failures:
                    if failure['code'] in ('AUTH', 'AUTH_FAILED', 'RATE_LIMIT', 'RATE_LIMITED') or failure.get('exit_code') == 3:
                        raise RunnerError(failure['code'], 'Remote preflight unavailable; no workload sent.',
                                          failure.get('exit_code', 7))
            except RunnerError as exc:
                if len(candidates) == 1 or not failover or account_ref is not None:
                    raise
                if exc.exit_code == 3:
                    self.store.record_routing_event(aid, 'CREDENTIAL_UNHEALTHY', compute, None, {'code': exc.code})
                failed_over_from.append({'account_id': aid, 'account_alias': acc['alias'], 'reason_code': exc.code})
                excluded.append(aid)

        intent_group_id = _intent_group_id or str(uuid4())
        rechecked = False
        attempt = max(0, int(_start_attempt) - 1)
        last_account = None
        last_run = None
        routing_mode = _routing_mode or ('pinned' if account_ref is not None else 'auto')

        while True:
            rid = str(uuid4())
            slug = 'run-' + rid.replace('-', '')
            recheck_candidates = []

            with self.store.sender_lock(None, rid):
                winner, stored, diag = self._select_with_manifest(
                    compute, prepared, rid, slug, key=key, account_ref=account_ref, tag=tag,
                    strategy=strategy, exclude_accounts=excluded, submitted_by=submitted_by,
                    attempt_index=attempt + 1, intent_group_id=intent_group_id,
                    routing_mode='failover' if failed_over_from else routing_mode,
                )
                if winner is None:
                    if compute == 'gpu' and diag['recheck_accounts'] and not rechecked:
                        rechecked = True
                        recheck_candidates = diag['recheck_accounts']
                    elif last_run is not None:
                        return last_account, last_run, failed_over_from
                    else:
                        reasons = diag['reasons']
                        for code, exit_code, msg in [
                            ('DISPATCH_IN_PROGRESS', 5, 'Another dispatch for this workload is in progress.'),
                            ('UNRESOLVED_INTENT', 5, 'Reconcile uncertain run before submitting this workload again.'),
                            ('GPU_QUOTA_EXHAUSTED', 4, 'GPU quota exhausted across eligible accounts.'),
                            ('RATE_LIMIT', 7, 'Provider rate limit active across eligible accounts.'),
                            ('POOL_PAUSED', 5, 'Eligible pool(s) are fenced.'),
                            ('CAPACITY_GATE', 4, 'Eligible pool capacity gate(s) are closed.'),
                            ('LOCAL_CAPACITY', 4, 'No local headroom across eligible accounts.'),
                        ]:
                            if code in reasons:
                                raise RunnerError(code, msg, exit_code)
                        raise RunnerError('NO_ELIGIBLE_ACCOUNT', 'No eligible account available.', 4)
                else:
                    if stored['run_id'] != rid:
                        return winner, self._replay(stored, prepared), failed_over_from
                    attempt += 1
                    aid = winner['account_id']
                    settled = None
                    try:
                        adapter = get_adapter(winner)
                        self.store.create_run_dir(aid, rid)
                        path = self.store.put_snapshot(aid, rid, stored['metadata']['code_file'], prepared['body'])
                        stage = path.parent
                        self.store.put_snapshot(aid, rid, 'kernel-metadata.json',
                                                json.dumps(stored['metadata']).encode('utf-8'))
                        body = self.store.read_snapshot(stored)
                        claimed = self.store.claim(aid, rid)
                        try:
                            receipt = adapter.push({**claimed, '_snapshot_bytes': body}, stage)
                        except Exception as e:
                            receipt = {'phase': 'UNCERTAIN',
                                       'code': e.code if isinstance(e, RunnerError) else 'LOST_RECEIPT'}
                        settled = self._receipt(winner, claimed, receipt)
                    except RunnerError as exc:
                        current = self.store.get(rid)
                        if current['phase'] == 'RESERVED':
                            self.store.settle(aid, rid, 'NOT_SENT', revision=current['revision'], code=exc.code)
                        if exc.exit_code == 3:
                            self.store.record_routing_event(aid, 'CREDENTIAL_UNHEALTHY', compute, rid, {'code': exc.code})
                        if failover and account_ref is None and exc.code in (
                                'AUTH_FAILED', 'PERMISSION_DENIED', 'TOKEN_REQUIRED', 'PRINCIPAL_MISMATCH',
                                'RATE_LIMIT', 'UNSAFE_CREDENTIAL_FILE', 'CREDENTIAL_BACKEND_UNAVAILABLE'):
                            self.store.record_routing_event(aid, 'ROUTING_FAILOVER', compute, rid,
                                                            {'reason': exc.code, 'intent_group_id': intent_group_id})
                            failed_over_from.append({'account_id': aid, 'account_alias': winner['alias'], 'reason_code': exc.code})
                            excluded.append(aid)
                            continue
                        if exc.run_id is None:
                            exc.run_id = rid
                        raise
            if recheck_candidates:
                for acc in recheck_candidates:
                    try:
                        self.quota(acc, _adapter=get_adapter(acc))
                    except RunnerError:
                        pass
                continue

            last_account, last_run = winner, settled
            phase, code = settled['phase'], settled.get('code')
            if phase == 'UNCERTAIN':
                # Never fail over on UNCERTAIN: remote kernel may have been created.
                return winner, settled, failed_over_from
            if phase == 'REJECTED' and failover and account_ref is None and code in (
                    'CAPACITY_CPU', 'CAPACITY_GPU', 'GPU_QUOTA', 'RATE_LIMIT', 'AUTH_FAILED', 'PERMISSION_DENIED'):
                self.store.record_routing_event(aid, 'ROUTING_FAILOVER', compute, rid,
                                                {'reason': code, 'intent_group_id': intent_group_id})
                failed_over_from.append({'account_id': aid, 'account_alias': winner['alias'], 'reason_code': code})
                excluded.append(aid)
                continue
            return winner, settled, failed_over_from

    def _select_with_manifest(self, compute, prepared, rid, slug, *, key, account_ref, tag, strategy,
                              exclude_accounts, submitted_by, attempt_index, intent_group_id, routing_mode):
        code_file = 'work.py' if prepared['kind'] == 'script' else 'work.ipynb'
        candidates = ([self.store.account_by_ref(account_ref)] if account_ref is not None
                      else self.store.accounts(enabled_only=True, tag=tag))
        templates = {}
        for acc in candidates:
            aid = acc['account_id']
            meta = inputs.manifest(prepared, acc['username'], slug)
            snap = str(self.store.run_dir(aid, rid) / 'package' / code_file)
            templates[aid] = {
                'source_name': prepared['source_name'], 'kind': prepared['kind'],
                'sha256': prepared['sha256'], 'fingerprint': prepared['fingerprint'],
                'timeout_seconds': prepared['timeout_seconds'], 'run_id': rid,
                'expected_slug': slug, 'key': key, 'metadata': meta, 'snapshot': snap,
                **({'api_dataset': prepared['api_dataset']} if prepared.get('api_dataset') else {}),
            }
        base = {'fingerprint': prepared['fingerprint'], 'run_id': rid, 'expected_slug': slug,
                'key': key, 'by_account': templates}
        return self.store.select_and_reserve(
            compute, base, account_ref=account_ref, tag=tag, strategy=strategy,
            exclude_accounts=exclude_accounts, submitted_by=submitted_by,
            attempt_index=attempt_index, intent_group_id=intent_group_id, routing_mode=routing_mode,
        )

    def submit(self, account, prepared, key=None):
        """Single-account public dispatch (tests and legacy callers). Private runs use submit_routed."""
        if prepared.get('private') is True:
            raise RunnerError('INVALID_INPUT', 'Private API runs must use routed submission.', 2)
        self._guard_api_datasets(prepared)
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

    def refresh_fleet(self, accounts, *, compute=None):
        """Reconcile active holds across multiple accounts concurrently with isolated per-account deadlines."""
        if len(accounts) <= 1:
            return {acc['account_id']: self.refresh(acc, compute=compute) for acc in accounts}
        results = {}
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            futs = {pool.submit(self.refresh, acc, compute): acc['account_id'] for acc in accounts}
            for fut, aid in futs.items():
                try:
                    results[aid] = fut.result()
                except RunnerError as exc:
                    results[aid] = [{'account_id': aid, 'run_id': None, 'code': exc.code,
                                     'message': exc.message, 'exit_code': exc.exit_code}]
        return results

    def quota_fleet(self, accounts):
        """Query GPU quota concurrently across multiple accounts with isolated error tolerance."""
        def query_one(acc):
            try:
                return {'ok': True, 'data': self.quota(acc)}
            except RunnerError as exc:
                return {'ok': False, 'error': {'account_id': acc['account_id'], 'code': exc.code,
                                               'message': exc.message, 'exit_code': exc.exit_code}}
        if len(accounts) <= 1:
            return {acc['account_id']: query_one(acc) for acc in accounts}
        results = {}
        with ThreadPoolExecutor(max_workers=min(8, len(accounts))) as pool:
            futs = {pool.submit(query_one, acc): acc['account_id'] for acc in accounts}
            for fut, aid in futs.items():
                results[aid] = fut.result()
        return results

    def download_fleet(self, runs, destination, *, kind='all', layout='flat', write_manifest=False):
        """Download exact-version logs and output files across one or many accounts."""
        if kind not in ('all', 'logs', 'files'):
            raise RunnerError('INVALID_INPUT', 'Expected all, logs, or files.', 2)
        if layout not in ('flat', 'by-account'):
            raise RunnerError('INVALID_INPUT', 'Layout must be flat or by-account.', 2)
        from .kaggle import prepare_download_root
        base = prepare_download_root(destination)
        adapters, accounts_by_id = {}, {}
        downloads, errors = [], []
        logs_ok = outputs_ok = files_ok = 0
        stopped_accounts = {}

        def get_account(aid):
            if aid not in accounts_by_id:
                accounts_by_id[aid] = self.store.account(aid)
            return accounts_by_id[aid]

        def get_adapter(aid):
            if aid not in adapters:
                adapters[aid] = self._adapter(get_account(aid))
            return adapters[aid]

        def fail(aid, rid, item_kind, exc):
            errors.append({'account_id': aid, 'run_id': rid, 'kind': item_kind,
                           'code': exc.code, 'message': exc.message, 'exit_code': exc.exit_code})
            if exc.exit_code == 3 or exc.code in ('RATE_LIMIT', 'RATE_LIMITED'):
                stopped_accounts[aid] = (exc.code, exc.exit_code)

        for run in runs:
            aid = run['account_id']
            acc = get_account(aid)
            rid = run['run_id']
            alias = acc['alias']
            sub_root = (base / alias) if layout == 'by-account' else base
            item = {'run_id': rid, 'account_id': aid, 'account_alias': alias, 'username': acc['username'],
                    'ref': run.get('ref'), 'version': run.get('version'), 'source_name': run.get('source_name'),
                    'compute': run.get('compute'), 'submitted_by': run.get('submitted_by'),
                    'logs': None, 'outputs': None}
            if aid in stopped_accounts:
                code, exit_code = stopped_accounts[aid]
                errors.append({'account_id': aid, 'run_id': rid, 'kind': kind, 'code': code,
                               'message': 'Skipped after auth or rate-limit failure.',
                               'exit_code': exit_code, 'skipped': True})
                downloads.append(item)
                continue
            try:
                adapter = get_adapter(aid)
            except RunnerError as exc:
                fail(aid, rid, kind, exc)
                downloads.append(item)
                continue
            if kind in ('all', 'logs'):
                try:
                    manifest = self.retrieve(acc, run, 'logs',
                                             destination=sub_root / 'logs' / f'{rid}.log', _adapter=adapter)
                    item['logs'] = manifest
                    logs_ok += 1
                except RunnerError as exc:
                    fail(aid, rid, 'logs', exc)
            if kind in ('all', 'files') and aid not in stopped_accounts:
                try:
                    manifest = self.retrieve(acc, run, 'output',
                                             destination=sub_root / 'outputs' / rid, _adapter=adapter)
                    item['outputs'] = manifest
                    outputs_ok += 1
                    files_payload = manifest.get('files', [])
                    files_ok += len(files_payload['files']) if isinstance(files_payload, dict) else len(files_payload)
                except RunnerError as exc:
                    fail(aid, rid, 'files', exc)
            downloads.append(item)

        payload = {
            'destination': str(base),
            'output_type': kind,
            'layout': layout,
            'logs_dir': (str(base / 'logs') if layout == 'flat' else str(base)) if kind in ('all', 'logs') else None,
            'outputs_dir': (str(base / 'outputs') if layout == 'flat' else str(base)) if kind in ('all', 'files') else None,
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
        if write_manifest:
            manifest_path = base / 'manifest.json'
            manifest_data = {k: v for k, v in payload.items() if k != 'errors'}
            manifest_data['errors'] = errors
            manifest_path.write_text(json.dumps(manifest_data, indent=2), encoding='utf-8')
            payload['manifest_path'] = str(manifest_path)
        return payload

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

    def cancel(self, account, run_id, *, reason='operator cancel', _adapter=None):
        """Cancel an active tracked run on Kaggle (via DeleteKernel) and release its local slot."""
        run = self.store.get(run_id)
        self._owner(account, run)
        if run['phase'] == 'FINISHED' and run.get('status') == 'CANCELLED':
            return run
        if run['phase'] != 'TRACKED':
            raise RunnerError('CANNOT_CANCEL', 'Only active tracked runs can be cancelled.', 5, run_id=run_id)
        adapter = _adapter or self._adapter(account)
        adapter.delete(run)
        return self.store.mark_cancelled(account['account_id'], run_id, run['revision'], reason=reason, method='delete_kernel')

    @staticmethod
    def _derived_retry_key(orig_key, next_attempt):
        if orig_key is None:
            return None
        base = re.sub(r'#retry-\d+$', '', orig_key)
        suffix = f'#retry-{next_attempt}'
        return base[:max(0, 200 - len(suffix))] + suffix

    def resubmit_on_same_slot(self, account, run, *, reason='queue timeout resubmit', key=None,
                              routing_mode='queue_retry', _adapter=None):
        """Cancel (if still tracked) and resubmit an identical workload pinned to the exact same account slot."""
        aid = account['account_id']
        self._owner(account, run)
        adapter = _adapter or self._adapter(account)
        if run['phase'] == 'TRACKED':
            run = self.cancel(account, run['run_id'], reason=reason, _adapter=adapter)
        body = self.store.read_snapshot(run)
        meta = run.get('metadata') or {}
        prepared = {
            'body': body,
            'source_name': run['source_name'],
            'kind': run['kind'],
            'compute': run['compute'],
            'datasets': list(meta.get('dataset_sources', [])),
            'models': list(meta.get('model_sources', [])),
            'timeout_seconds': run.get('timeout_seconds'),
            'sha256': run['sha256'],
            'fingerprint': run['fingerprint'],
            'private': meta.get('is_private') is True,
            'api_dataset': run.get('api_dataset'),
        }
        if prepared['private'] is not (prepared['api_dataset'] is not None):
            raise RunnerError('INVALID_MANIFEST', 'Run visibility and API dataset disagree.', 10)
        if prepared['api_dataset']:
            from .apidata import ApiDatasets
            ApiDatasets(self.store, self).verify_for_run(account, prepared['api_dataset'])  # never resubmit blind
        next_attempt = (run.get('attempt_index') or 1) + 1
        intent_group = run.get('intent_group_id') or run['run_id']
        new_key = key if key is not None else self._derived_retry_key(run.get('key'), next_attempt)
        winner, new_run, _ = self.submit_routed(
            prepared,
            key=new_key,
            account_ref=aid,
            failover=False,
            submitted_by=run.get('submitted_by'),
            _intent_group_id=intent_group,
            _start_attempt=next_attempt,
            _routing_mode=routing_mode,
            _preloaded_adapters={aid: adapter},
        )
        event_name = 'QUEUE_TIMEOUT_RESUBMIT' if routing_mode == 'queue_retry' else 'RESUBMITTED'
        self.store.record_routing_event(
            aid,
            event_name,
            run['compute'],
            new_run['run_id'],
            {'cancelled_run_id': run['run_id'], 'new_run_id': new_run['run_id'],
             'attempt_index': next_attempt, 'reason': reason},
        )
        return winner, new_run

    @staticmethod
    def _parse_utc(value):
        if isinstance(value, datetime):
            dt = value
        else:
            dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def enforce_queue_timeouts(self, accounts, *, max_queue_seconds=300, max_retries=2,
                               run_id=None, resubmit=True, now_fn=None):
        """Refresh runs, cancel QUEUED runs exceeding max_queue_seconds, and optionally resubmit on the same slot."""
        if type(max_queue_seconds) is not int or max_queue_seconds <= 0:
            raise RunnerError('INVALID_INPUT', 'Queue timeout must be a positive integer.', 2)
        if type(max_retries) is not int or max_retries < 0:
            raise RunnerError('INVALID_INPUT', 'Max queue retries must be non-negative.', 2)

        refresh_errors = []
        if run_id:
            target = self.store.get(run_id)
            acc = next((a for a in accounts if a['account_id'] == target['account_id']), self.store.account(target['account_id']))
            refresh_errors.extend(self.refresh(acc, run_id=run_id))
            candidates = [self.store.get(run_id)]
        else:
            fleet_errs = self.refresh_fleet(accounts)
            for aid, errs in fleet_errs.items():
                for err in errs:
                    err.setdefault('account_id', aid)
                    refresh_errors.append(err)
            candidates = []
            for acc in accounts:
                candidates.extend(self.store.active(acc['account_id']))

        current_dt = self._parse_utc(now_fn()) if now_fn else datetime.now(timezone.utc)
        actions = []
        for row in candidates:
            if row['phase'] != 'TRACKED' or row.get('status') not in (None, 'QUEUED'):
                continue
            since_raw = row.get('queued_since') or row.get('accepted_at') or row['created_at']
            queued_seconds = (current_dt - self._parse_utc(since_raw)).total_seconds()
            if queued_seconds < max_queue_seconds:
                continue
            rid = row['run_id']
            acc = self.store.account(row['account_id'])
            retries_used = (row.get('attempt_index') or 1) - 1
            reason = f'queue timeout ({int(queued_seconds)}s >= {max_queue_seconds}s)'
            entry = {
                'cancelled_run_id': rid,
                'new_run_id': None,
                'account_id': acc['account_id'],
                'account_alias': acc['alias'],
                'queued_seconds': round(queued_seconds, 2),
                'action': None,
                'attempt_index': row.get('attempt_index') or 1,
                'error': None,
            }
            try:
                if resubmit and retries_used < max_retries:
                    _, new_run = self.resubmit_on_same_slot(acc, row, reason=reason, routing_mode='queue_retry')
                    entry.update(new_run_id=new_run['run_id'], action='cancelled_and_resubmitted',
                                 attempt_index=new_run.get('attempt_index'))
                else:
                    self.cancel(acc, rid, reason=reason)
                    entry['action'] = 'cancelled_retry_exhausted' if resubmit else 'cancelled'
            except RunnerError as exc:
                entry['action'] = 'failed'
                entry['error'] = {'code': exc.code, 'message': exc.message, 'exit_code': exc.exit_code}
            actions.append(entry)
        return actions, refresh_errors

    def watch(self, target_run_ids, *, poll_interval=15, queue_timeout=300, max_queue_retries=2,
              resubmit=True, timeout=3600, sleep_fn=time.sleep, now_fn=None):
        """Poll runs until terminal, auto-cancelling and resubmitting queued runs on the same slot past queue_timeout."""
        if not isinstance(poll_interval, (int, float)) or isinstance(poll_interval, bool) or poll_interval <= 0:
            raise RunnerError('INVALID_INPUT', 'Poll interval must be positive.', 2)
        if type(queue_timeout) is not int or queue_timeout < 0:
            raise RunnerError('INVALID_INPUT', 'Queue timeout must be non-negative.', 2)
        if type(max_queue_retries) is not int or max_queue_retries < 0:
            raise RunnerError('INVALID_INPUT', 'Max queue retries must be non-negative.', 2)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise RunnerError('INVALID_INPUT', 'Watch timeout must be positive.', 2)

        tracked_ids = list(dict.fromkeys(target_run_ids))
        hold_phases = ('RESERVED', 'DISPATCHING', 'UNCERTAIN', 'TRACKED')
        start_dt = self._parse_utc(now_fn()) if now_fn else datetime.now(timezone.utc)
        all_actions = []
        last_errors = []
        timed_out = False

        while True:
            current_rows = [self.store.get(rid) for rid in tracked_ids]
            active_rows = [r for r in current_rows if r['phase'] in hold_phases]
            if not active_rows:
                break

            active_accounts = []
            seen_aids = set()
            for r in active_rows:
                aid = r['account_id']
                if aid not in seen_aids:
                    seen_aids.add(aid)
                    active_accounts.append(self.store.account(aid))

            last_errors = []
            if queue_timeout > 0:
                if len(active_rows) == 1:
                    actions, errs = self.enforce_queue_timeouts(
                        active_accounts, max_queue_seconds=queue_timeout, max_retries=max_queue_retries,
                        run_id=active_rows[0]['run_id'], resubmit=resubmit, now_fn=now_fn,
                    )
                else:
                    actions, errs = self.enforce_queue_timeouts(
                        active_accounts, max_queue_seconds=queue_timeout, max_retries=max_queue_retries,
                        resubmit=resubmit, now_fn=now_fn,
                    )
                    active_set = {r['run_id'] for r in active_rows}
                    actions = [a for a in actions if a['cancelled_run_id'] in active_set]
                last_errors.extend(errs)
                for act in actions:
                    all_actions.append(act)
                    if act.get('new_run_id'):
                        tracked_ids = [act['new_run_id'] if x == act['cancelled_run_id'] else x for x in tracked_ids]
            else:
                if len(active_rows) == 1:
                    last_errors.extend(self.refresh(active_accounts[0], run_id=active_rows[0]['run_id']))
                else:
                    fleet_errs = self.refresh_fleet(active_accounts)
                    for aid, errs in fleet_errs.items():
                        for err in errs:
                            err.setdefault('account_id', aid)
                            last_errors.append(err)

            current_rows = [self.store.get(rid) for rid in tracked_ids]
            active_rows = [r for r in current_rows if r['phase'] in hold_phases]
            if not active_rows:
                break

            now_dt = self._parse_utc(now_fn()) if now_fn else datetime.now(timezone.utc)
            remaining = timeout - (now_dt - start_dt).total_seconds()
            if remaining <= 0:
                timed_out = True
                break

            delay = min(float(poll_interval), remaining)
            for acc in active_accounts:
                throttle = self.store.fleet_slots(account_ids=[acc['account_id']])['accounts'][0].get('provider_throttle')
                if throttle and throttle.get('active') and throttle.get('not_before'):
                    wait_s = (self._parse_utc(throttle['not_before']) - now_dt).total_seconds()
                    if wait_s > delay:
                        delay = min(wait_s, remaining)
            if delay > 0:
                sleep_fn(delay)

        final_runs = [self.store.get(rid) for rid in tracked_ids]
        return {'runs': final_runs, 'queue_actions': all_actions, 'timed_out': timed_out, 'errors': last_errors}
