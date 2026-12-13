"""Owner-bound Kaggle SDK adapter. Importing this module never discovers credentials.

Use generated SDK services and request serializers, not kaggle.api (which authenticates
on import). The transport pins the production origin and the one verified bearer. Keep
raw response fields: SDK protobuf defaults can otherwise invent evidence (e.g. QUEUED).
"""
from __future__ import annotations

from contextvars import ContextVar
from contextlib import contextmanager
import time
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
from urllib.parse import urlsplit

from .credentials import resolve_credential
from .errors import RunnerError


def _error(code, status=7):
    return RunnerError(code, code.replace('_', ' ').capitalize(), status)


def _positive(n):
    return type(n) is int and n > 0


def _receipt(phase, code, **fields):
    return dict(phase=phase, code=code, **({'ref': None, 'url': None, 'kernel_id': None,
                                            'version': None, 'mismatch': False} | fields))


def _reason(message, compute):
    m = re.fullmatch(r'Maximum batch (CPU|GPU) session count of [0-9]+ reached\.?', message, re.I)
    if m and m[1].upper() == compute.upper():
        return 'CAPACITY_' + m[1].upper()
    if re.search(r'\bgpu\b.*\bquota\b|\bquota\b.*\bgpu\b', message, re.I):
        return 'GPU_QUOTA'
    return 'REMOTE_REJECTED'


def _classify(reply, expected, compute):
    uncertain = _receipt('UNCERTAIN', 'UNCERTAIN_RECEIPT')
    if not isinstance(reply, dict):
        return uncertain
    version, ref, url, kid, error = (reply.get(k) for k in ('versionNumber', 'ref', 'url', 'kernelId', 'error'))
    if (ref is not None and not isinstance(ref, str) or url is not None and not isinstance(url, str)
            or error is not None and not isinstance(error, str) or kid is not None and type(kid) is not int
            or version is not None and type(version) is not int):
        return uncertain
    if ref and ref[:6].lower() == '/code/':
        ref = ref[6:]  # live SaveKernel returns the path form "/code/OWNER/SLUG"
    if error:
        if any(x not in (None, '', 0) for x in (version, ref, url, kid)):
            return uncertain
        return _receipt('REJECTED', _reason(error, compute))
    if not _positive(version) or (kid not in (None, 0) and not _positive(kid)):
        return uncertain
    if ref and (not isinstance(ref, str) or ref.lower() != expected.lower()):
        return uncertain
    public_url = None
    if url:
        try:
            p = urlsplit(url)
            if (p.scheme != 'https' or p.netloc.lower() not in ('www.kaggle.com', 'kaggle.com')
                    or p.path.rstrip('/').lower() not in ('/code/' + expected.lower(), '/' + expected.lower())):
                return uncertain
        except (ValueError, TypeError, AttributeError):
            return uncertain
        public_url = 'https://www.kaggle.com' + p.path.rstrip('/')
    if not ref and not public_url:
        return uncertain
    mismatch = any(reply.get(k) for k in ('invalidTags', 'invalidDatasetSources', 'invalidModelSources',
                                           'invalidCompetitionSources', 'invalidKernelSources'))
    return _receipt('TRACKED', 'CONTRACT_MISMATCH' if mismatch else 'ACCEPTED', ref=expected,
                    version=version, url=public_url, kernel_id=kid or None, mismatch=mismatch)


def _retry_seconds(headers):
    """RFC Retry-After: unsigned delta seconds or an HTTP date. None means invalid/absent."""
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime
    import math
    raw = headers.get('Retry-After', '').strip()
    if re.fullmatch('[0-9]+', raw):
        # A larger delay already exceeds the representable UTC ledger horizon.
        digits = raw.lstrip('0') or '0'
        return int(digits) if len(digits) < 13 else 10**12
    try:
        expiry = parsedate_to_datetime(raw)
        if expiry.tzinfo is None:
            return None
        try:
            base = parsedate_to_datetime(headers.get('Date', ''))
            if base.tzinfo is None:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            base = datetime.now(timezone.utc)
        return max(0, math.ceil((expiry - base).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


_read_deadline = ContextVar('refresh_deadline', default=None)
_SLOW_RPCS = frozenset({'StartBlobUpload', 'CreateDataset', 'DeleteDataset'})
_UPLOAD_HOSTS = ('storage.googleapis.com', 'www.kaggle.com', 'api.kaggle.com', 'kaggle.com')


@contextmanager
def read_deadline(deadline):
    token = _read_deadline.set(deadline)
    try:
        yield
    finally:
        _read_deadline.reset(token)


def _remaining():
    deadline = _read_deadline.get()
    remaining = 5 if deadline is None else min(5, deadline - time.monotonic())
    if remaining <= 0:
        raise _error('REFRESH_DEADLINE')
    return remaining


class _Transport:
    """Implementation of the generated services' call protocol; no ambient auth paths."""
    def __init__(self, token, before_call, rate_limited):
        self.before_call = before_call
        self.rate_limited = rate_limited
        import requests
        self.session = requests.Session()
        self.session.trust_env = False  # no .netrc, proxies or environment TLS overrides
        self.session.headers['Authorization'] = 'Bearer ' + token
        self.session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))

    def call(self, service, rpc, request, response_type):
        if _read_deadline.get() is None:
            return self._call(service, rpc, request)
        # requests timeouts measure inactivity (not total time) and DNS can
        # block. Bound foreground waiting even on a trickling/stalled read.
        # Never dispatch a save in a thread. A late read cannot update a run.
        from contextvars import copy_context
        from concurrent.futures import Future, TimeoutError
        from threading import Thread
        if rpc == 'SaveKernel':
            raise _error('INVALID_READ_OPERATION')
        remaining = _remaining()
        result = Future()
        def read():
            try:
                result.set_result(self._call(service, rpc, request))
            except Exception as error:
                result.set_exception(error)
        Thread(target=copy_context().run, args=(read,), daemon=True).start()
        try:
            return result.result(timeout=remaining)
        except TimeoutError:
            raise _error('REFRESH_DEADLINE') from None

    def _call(self, service, rpc, request):
        self.before_call()
        try:
            # Dataset creation can exceed the 5s read bound; it is never called under a refresh deadline.
            timeout = 60 if rpc in _SLOW_RPCS and _read_deadline.get() is None else _remaining()
            with self.session.post(f'https://api.kaggle.com/v1/{service}/{rpc}', json=request.to_dict(),
                                   allow_redirects=False, timeout=timeout) as response:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if status == 200 and isinstance(body, dict) and type(body.get('code')) is int and body['code'] >= 400:
                    status = body['code']
                if status == 200 and isinstance(body, dict):
                    _remaining()  # late replies are not observations from this pass
                    return body
                codes = {400: 'INVALID_REQUEST', 401: 'AUTH_FAILED', 403: 'PERMISSION_DENIED',
                         404: 'NOT_FOUND', 422: 'INVALID_REQUEST', 429: 'RATE_LIMIT'}
                code = codes.get(status, 'REMOTE_SERVICE')
                # Transport/service errors can arrive after acceptance. Never infer
                # refusal from a 5xx message or from a contradictory positive receipt.
                if rpc == 'SaveKernel' and isinstance(body, dict):
                    if any(body.get(k) for k in ('ref', 'url', 'versionNumber', 'kernelId')):
                        code = 'UNCERTAIN_RECEIPT'
                    elif status in (400, 403, 422, 429):
                        message = body.get('error') or body.get('message')
                        if isinstance(message, str):
                            specific = _reason(message, 'GPU' if request.enable_gpu else 'CPU')
                            if specific != 'REMOTE_REJECTED':
                                code = specific
                e = _error(code, 3 if status in (401, 403) else 7)
                retry = _retry_seconds(response.headers)
                if status == 429 and code not in ('CAPACITY_CPU', 'CAPACITY_GPU', 'GPU_QUOTA'):
                    self.rate_limited(60 if retry is None else retry)
                if retry is not None:
                    e.retry_after = retry
                raise e
        except RunnerError:
            raise
        except Exception:
            raise _error('REMOTE_SERVICE') from None


def _source(folder, meta, body=None):
    filename = meta['code_file']
    if filename not in ('work.py', 'work.ipynb'):
        raise _error('INVALID_SNAPSHOT', 10)
    if body is None:
        path = Path(folder) / filename
        _no_links(path.absolute())
        body = path.read_bytes()
    text = body.decode('utf-8')
    if filename.endswith('.ipynb'):
        book = json.loads(text)
        for cell in book['cells']:
            if cell['cell_type'] == 'code' and 'outputs' in cell:
                cell['outputs'] = []
            if isinstance(cell['source'], list):
                cell['source'] = ''.join(cell['source'])
        text = json.dumps(book)
    return text


def _no_links(path):
    for part in (*reversed(path.parents), path):
        try:
            s = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0):
            raise _error('UNSAFE_PATH')


def _parts(name):
    if not isinstance(name, str):
        raise _error('UNSAFE_PATH')
    parts = name.split('/')
    for p in parts:
        if (not p or p in ('.', '..') or p.endswith((' ', '.')) or re.search(r'[\x00-\x1f<>:"\\|?*]', p)
                or PureWindowsPath(p).is_reserved() or '~' in p):
            raise _error('UNSAFE_PATH')
    return parts


def _validate_path(destination):
    path = Path(destination)
    if path.drive.startswith('\\\\') or (path.drive and not path.is_absolute()) or '..' in path.parts:
        raise _error('UNSAFE_PATH')
    path = path.absolute()
    for part in path.parts[1:]:
        _parts(part)
    _no_links(path)
    return path


def _destination(destination):
    path = _validate_path(destination)
    if path.exists():
        raise _error('FRESH_DESTINATION_REQUIRED')
    path.parent.mkdir(parents=True, exist_ok=True)
    _no_links(path)
    return path


def prepare_download_root(destination):
    """Validate and prepare a base directory for multi-type artifact downloads."""
    try:
        path = _validate_path(destination)
        if path.exists() and not path.is_dir():
            raise _error('UNSAFE_PATH')
        path.mkdir(parents=True, exist_ok=True)
        _no_links(path)
        return path
    except RunnerError:
        raise
    except (OSError, ValueError):
        raise _error('UNSAFE_PATH') from None


def save_log(destination, text):
    try:
        path = _destination(destination)
        data = text.encode('utf-8')
        with tempfile.TemporaryDirectory(dir=path.parent) as temp:
            stage = Path(temp) / 'log'
            with stage.open('xb') as stream:
                stream.write(data)
            _no_links(path)
            if os.name == 'nt':
                stage.rename(path)  # Windows: atomic publication, no replacement
            else:
                os.link(stage, path)  # POSIX: atomic publication, fails if destination exists
        return {'path': str(path), 'available': True, 'empty': not text,
                'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    except FileExistsError:
        raise _error('FRESH_DESTINATION_REQUIRED') from None
    except (OSError, UnicodeError, ValueError):
        raise _error('LOG_WRITE_FAILED') from None


def _safe_url(url, exact, suffixes, code):
    """Allowlist an https URL. The stdlib parser and urllib3 (what requests sends with) must agree.

    Backslashes, whitespace, control or non-ASCII characters, and any percent-escape in the
    authority are refused: parsers disagree on them (e.g. 'https://evil.com\\.storage.googleapis.com').
    """
    from urllib3.util import parse_url
    try:
        if (not isinstance(url, str) or not url.isascii() or re.search(r'[\\\s\x00-\x1f\x7f]', url)):
            raise ValueError
        p = urlsplit(url)
        u = parse_url(url)
        host = (p.hostname or '').lower()
        if (p.scheme != 'https' or (u.scheme or '').lower() != 'https' or p.username is not None
                or p.password is not None or u.auth is not None or '%' in p.netloc or '@' in p.netloc
                or p.port not in (None, 443) or u.port not in (None, 443)
                or (u.host or '').lower() != host or not host or host.endswith('.')):
            raise ValueError
        if not (host in exact or host.endswith(suffixes)):
            raise ValueError
    except ValueError:
        raise _error(code) from None
    return url


def _download(url, path, before_call, rate_limited):
    import requests
    _safe_url(url, ('storage.googleapis.com',), ('.storage.googleapis.com', '.kaggleusercontent.com'),
              'UNSAFE_DOWNLOAD_URL')
    with requests.Session() as session:
        session.trust_env = False  # separate unauthenticated session for signed objects
        before_call()
        with session.get(url, stream=True, timeout=30, allow_redirects=False,
                         headers={'Accept-Encoding': 'identity'}) as r:
            if r.status_code == 429:
                retry = _retry_seconds(r.headers)
                rate_limited(60 if retry is None else retry)
                raise _error('RATE_LIMIT')
            if r.status_code != 200 or r.headers.get('Content-Encoding', 'identity') != 'identity':
                raise _error('DOWNLOAD_FAILED')
            sha = hashlib.sha256()
            size = 0
            with path.open('xb') as out:
                for chunk in r.iter_content(1024 * 1024):
                    size += out.write(chunk)
                    sha.update(chunk)
            if 'Content-Length' in r.headers and size != int(r.headers['Content-Length']):
                raise _error('PARTIAL_DOWNLOAD')
            return {'size': size, 'sha256': sha.hexdigest()}


def _upload(url, data, before_call):
    """PUT one blob to the signed upload URL. Separate session: the Kaggle bearer never leaves api.kaggle.com."""
    import requests
    _safe_url(url, _UPLOAD_HOSTS, ('.storage.googleapis.com',), 'UNSAFE_UPLOAD_URL')
    with requests.Session() as session:
        session.trust_env = False
        session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
        before_call()
        try:
            with session.put(url, data=data, timeout=60, allow_redirects=False) as r:
                if r.status_code not in (200, 201):
                    raise _error('UPLOAD_FAILED')
        except RunnerError:
            raise
        except Exception:
            raise _error('UPLOAD_FAILED') from None


def _dataset_status(value):
    """Exact DatabundleVersionStatus names (optionally enum-prefixed); absent means pending (proto3 default 0)."""
    if value is None:
        return 'pending'
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z_]{1,80}', value):
        raise _error('MALFORMED_DATASET_STATUS')
    v = value.lower().removeprefix('databundle_version_status_')
    return v if v in ('ready', 'failed', 'deleted') else 'pending'


def _dataset_ref_matches(value, owner, slug):
    """Provider refs: 'owner/slug', optionally with a leading '/' and/or 'datasets/' prefix."""
    if not isinstance(value, str):
        return False
    v = value.lower().strip('/').removeprefix('datasets/')
    return v == f'{owner}/{slug}'.lower()


class Adapter:
    def __init__(self, account):
        self.account_id = account['account_id']
        self.username = account['username']
        self.credential_ref = account.get('credential_ref') or 'env:KAGGLE_API_TOKEN'
        self._api = None
        self.bind_provider_limits(lambda: None, lambda delay: None)

    def bind_provider_limits(self, before_call, rate_limited):
        self._before_call = before_call
        self._rate_limited = rate_limited

    def verify(self):
        if self._api is not None:
            return self.username
        token = resolve_credential(self.credential_ref)
        from kagglesdk.security.services.oauth_service import OAuthClient, IntrospectTokenRequest
        from kagglesdk.kernels.services.kernels_api_service import KernelsApiClient
        client = _Transport(token, self._before_call, self._rate_limited)
        try:
            request = IntrospectTokenRequest()
            request.token = token
            reply = OAuthClient(client).introspect_token(request)
            if (reply.get('active') is not True or not isinstance(reply.get('username'), str)
                    or reply['username'].lower() != self.username.lower()):
                raise _error('PRINCIPAL_MISMATCH', 3)
            self._client = client
            self._api = KernelsApiClient(client)
        except BaseException:
            client.session.close()
            raise
        return self.username

    def _ref(self, run):
        slug = run['expected_slug']
        ref = f'{self.username}/{slug}'
        if (run.get('account_id', self.account_id) != self.account_id or not re.fullmatch('[a-z0-9-]+', slug)
                or run.get('ref') and run['ref'].lower() != ref.lower()):
            raise _error('RUN_IDENTITY_MISMATCH', 3)
        return ref

    def _request(self, cls, run, version):
        ref = self._ref(run)
        req = cls()
        req.user_name, req.kernel_slug = ref.split('/')
        if version is not None:
            if not _positive(version):
                raise _error('EXACT_VERSION_REQUIRED')
            req.version_label = 'v' + str(version)
        self.verify()
        return req

    def push(self, run, folder):
        from kagglesdk.kernels.types.kernels_api_service import ApiSaveKernelRequest
        expected = self._ref(run)
        meta = run['metadata']
        gpu = run['compute'].upper() == 'GPU'
        # Private iff the run carries its verified API dataset, and that dataset is attached.
        api = run.get('api_dataset')
        private = api is not None
        if private and (not isinstance(api, str)
                        or api.lower() not in [d.lower() for d in meta.get('dataset_sources') or []]):
            raise _error('INVALID_MANIFEST', 10)
        if (run['compute'].upper() not in ('CPU', 'GPU') or meta['id'].lower() != expected.lower() or meta['title'] != run['expected_slug']
                or meta['is_private'] is not private or meta['enable_gpu'] is not gpu or meta['enable_tpu'] is not False
                or meta['enable_internet'] is not True or meta.get('machine_shape') != ('NvidiaTeslaT4' if gpu else None)
                or meta['language'] != 'python' or meta['code_file'] != {'script': 'work.py', 'notebook': 'work.ipynb'}.get(meta['kernel_type'])):
            raise _error('INVALID_MANIFEST', 10)
        req = ApiSaveKernelRequest()
        body = run.get('_snapshot_bytes')
        if not isinstance(body,bytes) or hashlib.sha256(body).hexdigest() != run.get('sha256'):
            raise _error('INVALID_SNAPSHOT', 10)
        req.slug, req.new_title, req.text = expected, meta['title'], _source(folder, meta, body)
        for field in ('language', 'kernel_type', 'is_private', 'enable_gpu', 'enable_tpu', 'enable_internet', 'machine_shape'):
            setattr(req, field, meta.get(field))
        req.dataset_data_sources = meta['dataset_sources']
        req.model_data_sources = meta['model_sources']
        if run.get('timeout_seconds') is not None:
            req.session_timeout_seconds = run['timeout_seconds']
        self.verify()
        try:
            reply = self._api.save_kernel(req)  # only dispatch site, no redirect or retry
            return _classify(reply, expected, run['compute'])
        except RunnerError as e:
            phase = 'REJECTED' if e.code in ('AUTH_FAILED', 'PERMISSION_DENIED', 'INVALID_REQUEST', 'NOT_FOUND',
                                             'RATE_LIMIT', 'GPU_QUOTA', 'CAPACITY_CPU', 'CAPACITY_GPU') else 'UNCERTAIN'
            result = _receipt(phase, e.code)
            if hasattr(e, 'retry_after'):
                result['retry_after'] = e.retry_after
            return result
        except Exception:
            return _receipt('UNCERTAIN', 'UNCERTAIN_RECEIPT')

    def _exact(self, cls, run):
        if not _positive(run.get('version')) or not run.get('ref'):
            raise _error('EXACT_VERSION_REQUIRED')
        return self._request(cls, run, run['version'])

    def status(self, run):
        from kagglesdk.kernels.types.kernels_api_service import ApiGetKernelSessionStatusRequest
        req = self._exact(ApiGetKernelSessionStatusRequest, run)
        reply = self._api.get_kernel_session_status(req)
        if not isinstance(reply, dict):
            raise _error('MALFORMED_STATUS')
        if 'status' not in reply and not reply.get('error'):
            return 'QUEUED'  # Proto3 omits default enum 0 (KernelWorkerStatus.QUEUED).
        status = reply.get('status')
        if not isinstance(status, str) or not re.fullmatch('[A-Za-z_]{1,64}', status):
            raise _error('MALFORMED_STATUS')
        return status.upper()

    def delete(self, run):
        from kagglesdk.kernels.types.kernels_api_service import ApiDeleteKernelRequest
        req = self._request(ApiDeleteKernelRequest, run, None)
        reply = self._api.delete_kernel(req)
        if isinstance(reply, dict) and (reply.get('errorMessage') or reply.get('error')):
            raise _error('CANCEL_FAILED', 7)
        return {'deleted': True, 'ref': self._ref(run)}

    def reconcile(self, run, folder):
        from kagglesdk.kernels.types.kernels_api_service import ApiGetKernelRequest
        ref = self._ref(run)
        meta = run['metadata']
        body = run.get('_snapshot_bytes')
        # Compare against the same hash-verified immutable bytes push() transmits,
        # never a second read of the (mutable) staging folder.
        if not isinstance(body, bytes) or hashlib.sha256(body).hexdigest() != run.get('sha256'):
            raise _error('INVALID_SNAPSHOT', 10)
        def first_version(metadata):
            return (isinstance(metadata, dict) and type(metadata.get('currentVersionNumber')) is int
                    and metadata['currentVersionNumber'] == 1 and isinstance(metadata.get('ref'), str)
                    and metadata['ref'].lower() == ref.lower())

        try:
            # More than one version under the unique slug is ambiguous. Do not pick latest.
            req = self._request(ApiGetKernelRequest, run, None)
            latest = self._api.get_kernel(req).get('metadata', {})
            if not first_version(latest):
                return None
            req = self._request(ApiGetKernelRequest, run, 1)
            exact = self._api.get_kernel(req)
        except RunnerError as e:
            if e.code == 'NOT_FOUND':
                return None
            raise
        actual, blob = exact.get('metadata', {}), exact.get('blob', {})
        # GetKernel 0.1.38 does not expose the requested session timeout. Attribution rests on the
        # unique per-run slug, exact version 1, identical source and the readable settings below;
        # the timeout itself remains an unverified request setting.
        if (not first_version(actual) or not isinstance(blob, dict) or not isinstance(blob.get('source'), str)
                or blob.get('slug') != run['expected_slug']):
            return None
        contract = {'title': meta['title'], 'kernelType': meta['kernel_type'], 'language': meta['language'],
                    'isPrivate': meta['is_private'] is True, 'enableGpu': meta['enable_gpu'], 'enableTpu': False,
                    'enableInternet': True}
        if any(actual.get(k) != v or type(actual.get(k)) != type(v) for k, v in contract.items()):
            return None
        for k, v in [('datasetDataSources', meta['dataset_sources']), ('modelDataSources', meta['model_sources']),
                     ('kernelDataSources', []), ('competitionDataSources', [])]:
            # Raw proto3 JSON omits an empty repeated field (observed live), so absence only
            # matches an empty request. Kaggle refs are case-insensitive and the service
            # normalizes framework case (observed: tensorFlow2 -> TensorFlow2).
            items = actual.get(k, [])
            if (not isinstance(items, list) or not all(isinstance(x, str) for x in items)
                    or sorted(x.casefold() for x in items) != sorted(x.casefold() for x in v)):
                return None
        # machineShape is optional in ApiKernelMetadata. For CPU kernels the live service
        # returns the literal string "None"; absent, empty or "None" represent no shape.
        shape = actual.get('machineShape', '')
        expected_shape = meta.get('machine_shape')
        if not isinstance(shape, str) or (shape != expected_shape if expected_shape else shape not in ('', 'None')):
            return None
        local, remote = _source(folder, meta, body), blob.get('source')
        if meta['kernel_type'] == 'notebook':
            try:
                same = json.loads(local) == json.loads(remote)
            except (ValueError, TypeError):
                same = False
        else:
            same = remote == local
        if not same:
            return None
        receipt = _classify({'ref': ref, 'versionNumber': 1, 'kernelId': actual.get('id')}, ref, run['compute'])
        return receipt if receipt['phase'] == 'TRACKED' else None

    def kernel_visibility(self, run):
        """True only when GetKernel reports this exact kernel with isPrivate explicitly true."""
        from kagglesdk.kernels.types.kernels_api_service import ApiGetKernelRequest
        ref = self._ref(run)
        req = self._request(ApiGetKernelRequest, run, None)  # verifies the bearer first
        reply = self._api.get_kernel(req)
        meta = reply.get('metadata') if isinstance(reply, dict) else None
        if not isinstance(meta, dict) or not isinstance(meta.get('ref'), str) or meta['ref'].lower() != ref.lower():
            raise _error('MALFORMED_KERNEL')
        return meta.get('isPrivate') is True

    def _page(self, run, token=None):
        from kagglesdk.kernels.types.kernels_api_service import ApiListKernelSessionOutputRequest
        req = self._exact(ApiListKernelSessionOutputRequest, run)
        req.page_size = 100
        if token:
            req.page_token = token
        return self._api.list_kernel_session_output(req)

    def logs(self, run):
        page = self._page(run)
        if 'log' not in page:
            raise _error('LOG_ABSENT')
        text = page['log']
        if not isinstance(text, str):
            raise _error('MALFORMED_LOG')
        return text

    def output(self, run, destination):
        manifest, names, tokens = [], {}, set()
        try:
            dest = _destination(destination)
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                stage = Path(temp) / 'files'
                stage.mkdir()
                token = None
                while True:
                    page = self._page(run, token)
                    if 'files' not in page:
                        raise _error('OUTPUT_LIST_ABSENT')
                    if not isinstance(page['files'], list):
                        raise _error('MALFORMED_OUTPUT')
                    for item in page['files']:
                        if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                            raise _error('MALFORMED_OUTPUT')
                        parts = _parts(item.get('fileName'))
                        for i in range(1, len(parts)+1):
                            name = '/'.join(parts[:i])
                            key = name.casefold()
                            entry = (name, i < len(parts))
                            if key in names and (names[key] != entry or not entry[1]):
                                raise _error('OUTPUT_COLLISION')
                            names[key] = entry
                        path = stage.joinpath(*parts)
                        _no_links(path)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        manifest.append({'path': name, **_download(item['url'], path, self._before_call, self._rate_limited)})
                    token = page.get('nextPageToken', '')
                    if token == '':
                        break
                    if not isinstance(token, str) or token in tokens:
                        raise _error('MALFORMED_PAGINATION')
                    tokens.add(token)
                _no_links(dest)
                if os.name != 'nt' and dest.exists():
                    raise _error('FRESH_DESTINATION_REQUIRED')
                stage.rename(dest)
        except FileExistsError:
            raise _error('FRESH_DESTINATION_REQUIRED') from None
        except RunnerError:
            raise
        except Exception:
            raise _error('DOWNLOAD_FAILED') from None
        return {'files': manifest, 'count': len(manifest)}

    def quota(self):
        """Read-only GPU quota observation from the raw wire body.

        The 0.1.38 SDK TimeDeltaSerializer round-trip corrupts durations of a day or
        more (observed live: 108000s -> 21600s, 99017.006s -> 12617.6.0s), so the
        proto3 JSON duration strings are parsed here. An absent field stays unknown.
        """
        self.verify()
        return parse_quota(self._api.get_accelerator_quota_statistics())

    # Private API-key datasets. Raw wire bodies only: proto3 omits false, so an absent
    # isPrivate means public and is never reported as private.
    def _datasets(self):
        from kagglesdk.datasets.services.dataset_api_service import DatasetApiClient
        self.verify()
        return DatasetApiClient(self._client)

    @staticmethod
    def _dataset_request(cls, owner, slug):
        if not re.fullmatch('[A-Za-z0-9_-]{1,64}', owner or '') or not re.fullmatch('[A-Za-z0-9_-]{1,64}', slug or ''):
            raise _error('INVALID_DATASET_REF', 2)
        req = cls()
        req.owner_slug, req.dataset_slug = owner, slug
        return req

    def get_dataset(self, owner, slug):
        """Read-only. None when the provider reports the reference absent for this account."""
        from kagglesdk.datasets.types.dataset_api_service import ApiGetDatasetRequest
        api = self._datasets()
        try:
            reply = api.get_dataset(self._dataset_request(ApiGetDatasetRequest, owner, slug))
        except RunnerError as e:
            if e.code == 'NOT_FOUND':
                return None
            raise
        if not isinstance(reply, dict) or not isinstance(reply.get('ref'), str) or not reply['ref'].strip('/'):
            raise _error('MALFORMED_DATASET')  # never treat an unidentified reply as public (no delete) or private
        if not _dataset_ref_matches(reply['ref'], owner, slug):
            raise _error('DATASET_IDENTITY_MISMATCH', 9)
        return {'ref': f'{owner}/{slug}'.lower(), 'is_private': reply.get('isPrivate') is True,
                'url': f'https://www.kaggle.com/datasets/{owner}/{slug}'.lower()}

    def dataset_status(self, owner, slug):
        from kagglesdk.datasets.types.dataset_api_service import ApiGetDatasetStatusRequest
        reply = self._datasets().get_dataset_status(self._dataset_request(ApiGetDatasetStatusRequest, owner, slug))
        if not isinstance(reply, dict):
            raise _error('MALFORMED_DATASET_STATUS')
        return _dataset_status(reply.get('status'))

    def create_private_dataset(self, owner, slug, title, files):
        """Upload blobs and create a private dataset. Contents are sent only to the signed upload URL."""
        from kagglesdk.blobs.services.blob_api_service import BlobApiClient
        from kagglesdk.blobs.types.blob_api_service import ApiBlobType, ApiStartBlobUploadRequest
        from kagglesdk.datasets.types.dataset_api_service import ApiCreateDatasetRequest, ApiDatasetNewFile
        if owner.lower() != self.username.lower():
            raise _error('RUN_IDENTITY_MISMATCH', 3)
        api = self._datasets()
        blobs = BlobApiClient(self._client)
        new_files = []
        for item in files:
            start = ApiStartBlobUploadRequest()
            start.type = ApiBlobType.DATASET
            start.name = item['name']
            start.content_length = len(item['data'])
            start.last_modified_epoch_seconds = int(time.time())
            reply = blobs.start_blob_upload(start)
            if (not isinstance(reply, dict) or not isinstance(reply.get('token'), str) or not reply['token']
                    or not isinstance(reply.get('createUrl'), str)):
                raise _error('MALFORMED_UPLOAD')
            _upload(reply['createUrl'], item['data'], self._before_call)
            entry = ApiDatasetNewFile()
            entry.token = reply['token']
            new_files.append(entry)
        req = ApiCreateDatasetRequest()
        req.owner_slug, req.slug, req.title = owner, slug, title
        req.license_name = 'unknown'
        req.description = 'Private API configuration managed by kgr. Never make this dataset public.'
        req.is_private = True
        req.files = new_files
        if req.to_dict().get('isPrivate') is not True:
            raise _error('INVALID_MANIFEST', 10)
        reply = api.create_dataset(req)
        if not isinstance(reply, dict):
            raise _error('MALFORMED_DATASET')
        error = reply.get('error')
        if error:
            if isinstance(error, str) and re.search(r'already in use', error, re.I):
                raise _error('DATASET_SLUG_IN_USE', 5)
            raise _error('DATASET_CREATE_REJECTED')
        ref = reply.get('ref')
        if ref is not None and not isinstance(ref, str):
            raise _error('MALFORMED_DATASET')
        if ref and not _dataset_ref_matches(ref, owner, slug):
            raise _error('DATASET_IDENTITY_MISMATCH', 9)
        return {'ref': f'{owner}/{slug}'.lower()}

    def delete_dataset(self, owner, slug):
        """Delete a kgr-created dataset. False when it is already absent."""
        from kagglesdk.datasets.types.dataset_api_service import ApiDeleteDatasetRequest
        if owner.lower() != self.username.lower():
            raise _error('RUN_IDENTITY_MISMATCH', 3)
        try:
            reply = self._datasets().delete_dataset(self._dataset_request(ApiDeleteDatasetRequest, owner, slug))
        except RunnerError as e:
            if e.code == 'NOT_FOUND':
                return False
            raise
        if isinstance(reply, dict) and reply.get('error'):
            raise _error('DATASET_DELETE_FAILED')
        return True


_DURATION = re.compile(r'(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,9})?s')


def _duration(value):
    if value is None:
        return None
    if not isinstance(value, str) or not _DURATION.fullmatch(value):
        raise _error('MALFORMED_QUOTA')
    return float(value[:-1])


def _timestamp(value):
    from datetime import datetime, timezone
    if value is None:
        return None
    m = isinstance(value, str) and re.fullmatch(
        r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})', value)
    try:
        if not m:
            raise ValueError
        dt = datetime.fromisoformat(m[1] + '.' + (m[2] or '0').ljust(6, '0')[:6] + ('+00:00' if m[3] == 'Z' else m[3]))
        return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        raise _error('MALFORMED_QUOTA') from None


def parse_quota(reply):
    """Map GetAcceleratorQuotaStatistics to provider-reported GPU values; never invent one."""
    if not isinstance(reply, dict):
        raise _error('MALFORMED_QUOTA')
    gpu = reply.get('gpuQuota')
    if gpu is not None and not isinstance(gpu, dict):
        raise _error('MALFORMED_QUOTA')
    gpu = gpu or {}
    fields = {'total_seconds': 'totalTimeAllowed', 'used_seconds': 'timeUsed',
              'reserved_seconds': 'timeReserved', 'minimum_seconds': 'minimumTimeAllowed'}
    result = {name: _duration(gpu.get(key)) for name, key in fields.items()}
    result['refresh_at'] = _timestamp(reply.get('quotaRefreshTime'))
    return result
