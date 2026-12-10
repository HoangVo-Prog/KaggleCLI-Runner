"""Owner-bound Kaggle SDK adapter. Importing this module never discovers credentials.

Use generated SDK services and request serializers, not kaggle.api (which authenticates
on import). The transport pins the production origin and the one verified bearer. Keep
raw response fields: SDK protobuf defaults can otherwise invent evidence (e.g. QUEUED).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
from urllib.parse import urlsplit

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


class _Transport:
    """Implementation of the generated services' call protocol; no ambient auth paths."""
    def __init__(self, token):
        import requests
        self.session = requests.Session()
        self.session.trust_env = False  # no .netrc, proxies or environment TLS overrides
        self.session.headers['Authorization'] = 'Bearer ' + token
        self.session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))

    def call(self, service, rpc, request, response_type):
        try:
            with self.session.post(f'https://api.kaggle.com/v1/{service}/{rpc}', json=request.to_dict(),
                                   allow_redirects=False, timeout=5) as response:
                status = response.status_code
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if status == 200 and isinstance(body, dict) and type(body.get('code')) is int and body['code'] >= 400:
                    status = body['code']
                if status == 200 and isinstance(body, dict):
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
                retry = response.headers.get('Retry-After', '')
                if re.fullmatch(r'[0-9]{1,9}', retry):
                    e.retry_after = int(retry)
                raise e
        except RunnerError:
            raise
        except Exception:
            raise _error('REMOTE_SERVICE') from None


def _source(folder, meta):
    filename = meta['code_file']
    if filename not in ('work.py', 'work.ipynb'):
        raise _error('INVALID_SNAPSHOT', 10)
    path = Path(folder) / filename
    _no_links(path.absolute())
    text = path.read_text(encoding='utf-8')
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
        if stat.S_ISLNK(s.st_mode) or getattr(s, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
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


def _download(url, path):
    import requests
    p = urlsplit(url)
    if (p.scheme != 'https' or p.username is not None or p.password is not None or p.port not in (None, 443)
            or not (p.hostname == 'storage.googleapis.com' or (p.hostname or '').endswith(('.storage.googleapis.com', '.kaggleusercontent.com')))):
        raise _error('UNSAFE_DOWNLOAD_URL')
    with requests.Session() as session:
        session.trust_env = False  # separate unauthenticated session for signed objects
        with session.get(url, stream=True, timeout=30, allow_redirects=False,
                         headers={'Accept-Encoding': 'identity'}) as r:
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


class Adapter:
    def __init__(self, account):
        self.account_id = account['account_id']
        self.username = account['username']
        self._api = None

    def verify(self):
        if self._api is not None:
            return self.username
        token = os.environ.get('KAGGLE_API_TOKEN', '')
        if not token or re.search(r'\s', token):
            raise _error('TOKEN_REQUIRED', 3)
        from kagglesdk.security.services.oauth_service import OAuthClient, IntrospectTokenRequest
        from kagglesdk.kernels.services.kernels_api_service import KernelsApiClient
        client = _Transport(token)
        try:
            request = IntrospectTokenRequest()
            request.token = token
            reply = OAuthClient(client).introspect_token(request)
            if (reply.get('active') is not True or not isinstance(reply.get('username'), str)
                    or reply['username'].lower() != self.username.lower()):
                raise _error('PRINCIPAL_MISMATCH', 3)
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
        if (run['compute'].upper() not in ('CPU', 'GPU') or meta['id'].lower() != expected.lower() or meta['title'] != run['expected_slug']
                or meta['is_private'] is not False or meta['enable_gpu'] is not gpu or meta['enable_tpu'] is not False
                or meta['enable_internet'] is not True or meta.get('machine_shape') != ('NvidiaTeslaT4' if gpu else None)
                or meta['language'] != 'python' or meta['code_file'] != {'script': 'work.py', 'notebook': 'work.ipynb'}.get(meta['kernel_type'])):
            raise _error('INVALID_MANIFEST', 10)
        req = ApiSaveKernelRequest()
        req.slug, req.new_title, req.text = expected, meta['title'], _source(folder, meta)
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
        status = self._api.get_kernel_session_status(req).get('status')
        if not isinstance(status, str) or not re.fullmatch('[A-Za-z_]{1,64}', status):
            raise _error('MALFORMED_STATUS')
        return status.upper()

    def reconcile(self, run, folder):
        from kagglesdk.kernels.types.kernels_api_service import ApiGetKernelRequest
        ref = self._ref(run)
        meta = run['metadata']
        try:
            # More than one version under the unique slug is ambiguous. Do not pick latest.
            req = self._request(ApiGetKernelRequest, run, None)
            latest = self._api.get_kernel(req).get('metadata', {})
            if latest.get('currentVersionNumber') != 1 or latest.get('ref', '').lower() != ref.lower():
                return None
            req = self._request(ApiGetKernelRequest, run, 1)
            exact = self._api.get_kernel(req)
        except RunnerError as e:
            if e.code == 'NOT_FOUND':
                return None
            raise
        actual, blob = exact.get('metadata', {}), exact.get('blob', {})
        if (actual.get('currentVersionNumber') != 1 or actual.get('ref', '').lower() != ref.lower()
                or blob.get('slug') != run['expected_slug'] or run.get('timeout_seconds') is not None):
            return None  # timeout is not exposed by this version of GetKernel
        contract = {'title': meta['title'], 'kernelType': meta['kernel_type'], 'language': meta['language'],
                    'isPrivate': False, 'enableGpu': meta['enable_gpu'], 'enableTpu': False, 'enableInternet': True}
        if any(actual.get(k) != v or type(actual.get(k)) != type(v) for k, v in contract.items()):
            return None
        for k, v in [('datasetDataSources', meta['dataset_sources']), ('modelDataSources', meta['model_sources']),
                     ('kernelDataSources', []), ('competitionDataSources', [])]:
            if sorted(actual.get(k, [])) != sorted(v):
                return None
        if (actual.get('machineShape') or None) != meta.get('machine_shape'):
            return None
        local, remote = _source(folder, meta), blob.get('source')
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

    def _page(self, run, token=None):
        from kagglesdk.kernels.types.kernels_api_service import ApiListKernelSessionOutputRequest
        req = self._exact(ApiListKernelSessionOutputRequest, run)
        req.page_size = 100
        if token:
            req.page_token = token
        return self._api.list_kernel_session_output(req)

    def logs(self, run):
        text = self._page(run).get('log', '')
        if not isinstance(text, str):
            raise _error('MALFORMED_LOG')
        return text

    def output(self, run, destination):
        dest = Path(destination).absolute()
        _no_links(dest)
        if '..' in dest.parts or dest.exists():
            raise _error('FRESH_DESTINATION_REQUIRED')
        dest.parent.mkdir(parents=True, exist_ok=True)
        manifest, names, tokens = [], {}, set()
        try:
            with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
                stage = Path(temp) / 'files'
                stage.mkdir()
                token = None
                while True:
                    page = self._page(run, token)
                    for item in page.get('files', []):
                        parts = _parts(item['fileName'])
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
                        manifest.append({'path': name, **_download(item['url'], path)})
                    token = page.get('nextPageToken')
                    if not token:
                        break
                    if not isinstance(token, str) or token in tokens:
                        raise _error('MALFORMED_PAGINATION')
                    tokens.add(token)
                _no_links(dest)
                stage.rename(dest)  # Windows rename fails if destination already exists
        except RunnerError:
            raise
        except Exception:
            raise _error('DOWNLOAD_FAILED') from None
        return {'files': manifest, 'count': len(manifest)}

    def quota(self):
        self.verify()
        reply = self._api.get_accelerator_quota_statistics()
        from kagglesdk.kernels.types.kernels_api_service import ApiGetAcceleratorQuotaStatisticsResponse
        try:
            return ApiGetAcceleratorQuotaStatisticsResponse.from_dict(reply).to_dict()
        except Exception:
            raise _error('MALFORMED_QUOTA') from None
