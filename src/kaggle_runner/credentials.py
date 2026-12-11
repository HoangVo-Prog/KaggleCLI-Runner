"""Credential reference validation and resolution. Never persists or logs secrets."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from .errors import RunnerError


_ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def validate_credential_ref(ref: str) -> str:
    """Validate an opaque credential reference (env:, file:, or keyring:)."""
    if not isinstance(ref, str) or not ref or ref != ref.strip() or any(c in ref for c in '\r\n\0'):
        raise RunnerError('INVALID_CREDENTIAL_REF', 'Invalid credential reference.', 2)
    scheme, sep, rest = ref.partition(':')
    if not sep or not rest:
        raise RunnerError('INVALID_CREDENTIAL_REF', 'Credential reference must use env:, file:, or keyring:.', 2)
    if scheme == 'env':
        if not _ENV_NAME.fullmatch(rest):
            raise RunnerError('INVALID_CREDENTIAL_REF', 'Invalid environment variable name in credential reference.', 2)
        return ref
    if scheme == 'file':
        try:
            path = Path(rest)
        except (TypeError, ValueError):
            raise RunnerError('INVALID_CREDENTIAL_REF', 'Invalid file path in credential reference.', 2) from None
        if not path.is_absolute() or '..' in path.parts:
            raise RunnerError('INVALID_CREDENTIAL_REF', 'File credential reference must be an absolute path without traversal.', 2)
        return ref
    if scheme == 'keyring':
        service, ksep, key = rest.partition('/')
        if not ksep or not service or not key or any(c.isspace() for c in rest):
            raise RunnerError('INVALID_CREDENTIAL_REF', 'Keyring credential reference must be keyring:<service>/<key>.', 2)
        return ref
    raise RunnerError('INVALID_CREDENTIAL_REF', 'Unsupported credential reference scheme.', 2)


def _check_safe_credential_file(path: Path) -> None:
    reparse = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            raise RunnerError('TOKEN_REQUIRED', 'Credential file does not exist.', 3) from None
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & reparse):
            raise RunnerError('UNSAFE_CREDENTIAL_FILE', 'Symlinked credential paths are not permitted.', 3)
    if not path.is_file():
        raise RunnerError('UNSAFE_CREDENTIAL_FILE', 'Credential path must be a regular file.', 3)
    if os.name != 'nt':
        mode = stat.S_IMODE(path.lstat().st_mode)
        if mode & 0o077:
            raise RunnerError('UNSAFE_CREDENTIAL_FILE', 'Credential file permissions must not allow group or world access (use 0600).', 3)


def resolve_credential(ref: str) -> str:
    """Resolve a bearer token from a validated credential_ref without leaking it."""
    validated = validate_credential_ref(ref or 'env:KAGGLE_API_TOKEN')
    scheme, _, rest = validated.partition(':')
    token = ''
    if scheme == 'env':
        token = os.environ.get(rest, '')
    elif scheme == 'file':
        path = Path(rest)
        _check_safe_credential_file(path)
        try:
            token = path.read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError) as exc:
            raise RunnerError('TOKEN_REQUIRED', 'Unable to read credential file.', 3) from exc
    elif scheme == 'keyring':
        service, _, key = rest.partition('/')
        try:
            import keyring
        except ImportError as exc:
            raise RunnerError('CREDENTIAL_BACKEND_UNAVAILABLE', 'Keyring backend is not installed.', 3) from exc
        try:
            token = keyring.get_password(service, key) or ''
        except Exception as exc:
            raise RunnerError('CREDENTIAL_BACKEND_UNAVAILABLE', 'Unable to read credential from keyring.', 3) from exc
    if not token or re.search(r'\s', token):
        raise RunnerError('TOKEN_REQUIRED', 'Credential token is missing or contains whitespace.', 3)
    return token


_SLOT_NUM = re.compile(r'^(?:KAGGLE_OWNER|KAGGLE_API_TOKEN)_([2-9]\d*|[1-9]\d+)$')


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv-style KEY=VALUE file into a dict without mutating os.environ."""
    p = Path(path)
    try:
        info = p.lstat()
        reparse = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & reparse) or not p.is_file():
            raise ValueError('not a regular file')
        text = p.read_text(encoding='utf-8')
    except (OSError, UnicodeError, ValueError):
        raise RunnerError('INVALID_INPUT', 'Env file is missing or unreadable.', 2) from None
    parsed: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].strip()
        if '=' not in line:
            continue
        key, val = line.split('=', 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key and _ENV_NAME.fullmatch(key):
            parsed[key] = val
    return parsed


def _optional_priority(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        raise RunnerError('INVALID_INPUT', 'Priority in env file must be an integer.', 2) from None


def discover_env_accounts(env_map: dict[str, str]):
    """Discover KAGGLE_OWNER[_N] + KAGGLE_API_TOKEN[_N] member slots without exposing token values."""
    slots: list[tuple[str, str, str, str, str]] = [
        ('1', 'KAGGLE_OWNER', 'KAGGLE_API_TOKEN', 'KAGGLE_ALIAS', 'KAGGLE_PRIORITY')
    ]
    nums: set[int] = set()
    for k in env_map:
        m = _SLOT_NUM.match(k)
        if m:
            nums.add(int(m.group(1)))
    for n in sorted(nums):
        slots.append((str(n), f'KAGGLE_OWNER_{n}', f'KAGGLE_API_TOKEN_{n}', f'KAGGLE_ALIAS_{n}', f'KAGGLE_PRIORITY_{n}'))

    discovered = []
    skipped = []
    for slot, owner_k, tok_k, alias_k, prio_k in slots:
        owner = (env_map.get(owner_k) or '').strip()
        tok = (env_map.get(tok_k) or '').strip()
        alias = (env_map.get(alias_k) or '').strip()
        prio = _optional_priority(env_map.get(prio_k))
        if owner and tok:
            discovered.append({
                'slot': slot,
                'owner': owner,
                'alias': alias or owner.lower(),
                'credential_ref': f'env:{tok_k}',
                'priority': prio,
            })
        else:
            reason = 'empty' if (not owner and not tok) else ('missing_token' if owner else 'missing_owner')
            skipped.append({
                'slot': slot,
                'owner': owner or None,
                'credential_ref': f'env:{tok_k}',
                'reason': reason,
            })
    return discovered, skipped
