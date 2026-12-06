"""SQLite orchestration metadata. V5 domain state is never copied here."""
from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path

from .contracts import canonical

SCHEMA = '''
CREATE TABLE runtime(id TEXT PRIMARY KEY, revision INTEGER NOT NULL, scope TEXT NOT NULL,
 state TEXT NOT NULL, due REAL NOT NULL, reason TEXT NOT NULL DEFAULT '', paused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE approval(id TEXT PRIMARY KEY REFERENCES runtime(id), revision INTEGER NOT NULL,
 scope TEXT NOT NULL, approver TEXT NOT NULL, expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE intent(id TEXT PRIMARY KEY, objective TEXT NOT NULL REFERENCES runtime(id), action TEXT NOT NULL,
 status TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE job(id TEXT PRIMARY KEY, objective TEXT NOT NULL REFERENCES runtime(id), fingerprint TEXT UNIQUE NOT NULL,
 packet TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, result TEXT);
CREATE TABLE event(seq INTEGER PRIMARY KEY AUTOINCREMENT, objective TEXT NOT NULL, at REAL NOT NULL,
 kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE schedule(key TEXT PRIMARY KEY, objective TEXT NOT NULL REFERENCES runtime(id), due REAL NOT NULL, attempts INTEGER NOT NULL);
CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
'''


class Journal:
    def __init__(self, path, *, create=False):
        self.path = Path(path)
        if not self.path.is_absolute():
            raise ValueError('Absolute journal path required')
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists():
                raise ValueError('Journal already exists; do not recreate')
            with contextlib.closing(sqlite3.connect(self.path)) as c:
                c.executescript('BEGIN IMMEDIATE;'+SCHEMA+'PRAGMA user_version=1;COMMIT;')
        if not self.path.is_file():
            raise ValueError('Missing journal; explicit restoration required')
        with self.read() as c:
            if c.execute('PRAGMA user_version').fetchone()[0] != 1:
                raise ValueError('Unsupported journal schema')
            if c.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Corrupt journal')

    @contextlib.contextmanager
    def connection(self, readonly):
        uri = self.path.as_uri() + ('?mode=ro' if readonly else '?mode=rw')
        c = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('PRAGMA foreign_keys=ON')
            if not readonly:
                c.execute('PRAGMA synchronous=FULL')
                c.execute('BEGIN IMMEDIATE')
            yield c
            if not readonly:
                c.commit()
        except BaseException:
            if not readonly:
                c.rollback()
            raise
        finally:
            c.close()

    def read(self):
        return self.connection(True)

    def write(self):
        return self.connection(False)

    @staticmethod
    def event(c, oid, at, kind, detail):
        c.execute('INSERT INTO event(objective,at,kind,detail) VALUES(?,?,?,?)', (oid,at,kind,canonical(detail)))

    @contextlib.contextmanager
    def exclusive(self, name="controller"):
        # OS-owned lock survives neither a crashed nor an exited process. Never
        # delete the lock file, which would permit two inode owners on POSIX.
        path = self.path.with_suffix('.'+name+'.lock')
        with path.open('a+b') as f:
            if f.seek(0,os.SEEK_END) == 0:
                f.write(b'0'); f.flush()
            f.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                f.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
