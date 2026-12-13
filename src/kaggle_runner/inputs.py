"""Offline validation and reproducible packaging. Never import or execute user code."""
import hashlib
import json
import re
from pathlib import Path

from .errors import RunnerError


_SEGMENT = r'[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*'
_DATASET = re.compile(rf'{_SEGMENT}/{_SEGMENT}')
_MODEL = re.compile(rf'(?:{_SEGMENT}/){{4}}[1-9][0-9]*')


def _invalid(message):
    raise RunnerError('INVALID_INPUT', message, 2)


def _refs(values, pattern, label):
    if isinstance(values, str):
        _invalid(f'{label} sources must be a collection of references.')
    try:
        values = iter(() if values is None else values)
    except TypeError:
        _invalid(f'{label} sources must be a collection of references.')
    refs = []
    for value in values:
        if not isinstance(value, str) or not pattern.fullmatch(value):
            _invalid(f'Invalid {label} reference.')
        refs.append(value)
    if len({ref.casefold() for ref in refs}) != len(refs):
        _invalid(f'Duplicate {label} reference.')
    return sorted(refs)


def _python_notebook(text):
    try:
        nb = json.loads(text)
    except (ValueError, RecursionError):
        _invalid('Invalid notebook JSON.')
    if not isinstance(nb, dict) or type(nb.get('nbformat')) is not int or nb['nbformat'] != 4:
        _invalid('Expected a v4 notebook.')
    if type(nb.get('nbformat_minor')) is not int or nb['nbformat_minor'] < 0:
        _invalid('Invalid notebook minor version.')
    metadata = nb.get('metadata')
    if not isinstance(metadata, dict) or not isinstance(nb.get('cells'), list):
        _invalid('Invalid notebook structure.')
    for key, field in [('kernelspec', 'language'), ('language_info', 'name')]:
        entry = metadata.get(key, {})
        if not isinstance(entry, dict):
            _invalid('Invalid notebook language metadata.')
        value = entry.get(field)
        if value is not None and (not isinstance(value, str) or not re.fullmatch(r'python(?:[23])?', value, re.I)):
            _invalid('Notebook language must be Python.')
    for cell in nb['cells']:
        if (not isinstance(cell, dict) or cell.get('cell_type') not in ('code', 'markdown', 'raw')
                or not isinstance(cell.get('metadata'), dict)):
            _invalid('Invalid notebook cell.')
        source = cell.get('source')
        if not isinstance(source, str) and not (isinstance(source, list) and all(isinstance(s, str) for s in source)):
            _invalid('Invalid notebook cell source.')
        if cell['cell_type'] == 'code' and (not isinstance(cell.get('outputs'), list)
                or 'execution_count' not in cell or (cell['execution_count'] is not None and type(cell['execution_count']) is not int)):
            _invalid('Invalid notebook code cell.')


def _settings(kind, compute, datasets, models, private=False):
    # is_private is True only for `submit --api` runs (see prepare); every other run is public.
    gpu = compute == 'gpu'
    return {'code_file': 'work.py' if kind == 'script' else 'work.ipynb', 'language': 'python',
            'kernel_type': kind, 'enable_gpu': gpu, 'enable_tpu': False, 'is_private': private is True,
            'enable_internet': True, 'dataset_sources': list(datasets), 'model_sources': list(models),
            **({'machine_shape': 'NvidiaTeslaT4'} if gpu else {})}


def prepare(path, compute, datasets, models, timeout_seconds=None, *, private=False, api_dataset=None):
    """Validate a workload. A private run must carry exactly one verified API dataset reference."""
    if compute not in ('cpu', 'gpu'):
        _invalid('Compute must be cpu or gpu.')
    if timeout_seconds is not None and (type(timeout_seconds) is not int or timeout_seconds <= 0):
        _invalid('Timeout must be a positive integer.')
    if private is not (api_dataset is not None):
        _invalid('Private runs require an API dataset (kgr submit --api), and only private runs may have one.')
    if api_dataset is not None:
        if not isinstance(api_dataset, str) or not _DATASET.fullmatch(api_dataset):
            _invalid('Invalid API dataset reference.')
        if isinstance(datasets, str):
            _invalid('dataset sources must be a collection of references.')
        datasets = list(datasets or ())
        if any(isinstance(d, str) and d.casefold() == api_dataset.casefold() for d in datasets):
            _invalid('The API dataset is attached automatically; do not also pass it with --dataset.')
        datasets.append(api_dataset.lower())
    datasets = _refs(datasets, _DATASET, 'dataset')
    models = _refs(models, _MODEL, 'model')
    try:
        path = Path(path)
        if path.suffix.lower() not in ('.py', '.ipynb') or not path.is_file():
            _invalid('Expected a regular Python script or notebook file.')
        body = path.read_bytes()
        text = body.decode('utf-8')
    except (ValueError, OSError, TypeError):
        _invalid('Cannot read source as UTF-8.')
    if not text.strip():
        _invalid('Source must not be empty.')
    kind = 'script' if path.suffix.lower() == '.py' else 'notebook'
    if kind == 'script':
        try:
            compile(text.removeprefix('\ufeff'), '<source>', 'exec', dont_inherit=True)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            _invalid('Invalid Python script syntax.')
    else:
        _python_notebook(text)
    sha256 = hashlib.sha256(body).hexdigest()
    settings = _settings(kind, compute, datasets, models, private)
    identity = json.dumps({'sha256': sha256, 'settings': settings, 'timeout_seconds': timeout_seconds},
                          sort_keys=True, separators=(',', ':')).encode('utf-8')
    return dict(body=body, source_name=path.name, kind=kind, compute=compute, datasets=datasets,
                models=models, timeout_seconds=timeout_seconds, sha256=sha256,
                fingerprint=hashlib.sha256(identity).hexdigest(), private=private is True,
                api_dataset=api_dataset.lower() if api_dataset else None)


def manifest(prepared, username, slug):
    return {'id': f'{username}/{slug}', 'title': slug,
            **_settings(prepared['kind'], prepared['compute'], prepared['datasets'], prepared['models'],
                        prepared.get('private') is True)}
