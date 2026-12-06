"""Bounded reads over explicitly exported, trusted staging manifests.

Not an OS security boundary. Do not expose to a live Codex process yet.
"""
import hashlib
from pathlib import Path


def read_export(root, refs, name, *, limit=65536):
    if not isinstance(name,str) or name not in refs or not 0 < limit <= 65536:
        raise ValueError('Read outside export scope')
    root = Path(root).resolve(strict=True)
    relative = Path(name)
    if relative.is_absolute() or '..' in relative.parts or ':' in name or '\\' in name:
        raise ValueError('Unsafe path')
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError('Path escapes export')
    # Exports must be immutable to the reader; no claim of race-safe access
    # when an untrusted process can replace filesystem entries.
    with path.open('rb') as stream:
        data = stream.read(limit+1)
    if len(data)>limit or hashlib.sha256(data).hexdigest()!=refs[name]:
        raise ValueError('Oversize or changed export')
    return data
