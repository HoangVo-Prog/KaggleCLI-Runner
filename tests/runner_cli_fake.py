"""Subprocess entry point for the CLI acceptance test (not an alternate submit implementation)."""
import json
import os
from pathlib import Path
import sys
import time
import uuid


def offline_only(event, args):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.sendto'}:
        raise AssertionError('The offline acceptance test attempted a network call')


sys.addaudithook(offline_only)
from kaggle_runner import cli


class BarrierAdapter:
    def __init__(self, account, control):
        self.control = control

    def verify(self):
        return 'example'

    def status(self, run):
        return 'QUEUED'

    def push(self, run, folder):
        # One unique, atomically published arrival per actual call (including duplicate calls).
        marker = self.control / f'{os.getpid()}-{uuid.uuid4().hex}.tmp'
        marker.write_text(json.dumps({'id': run['run_id'], 'compute': run['compute'], 'pid': os.getpid()}))
        marker.rename(marker.with_suffix('.entered'))
        metadata = run['metadata']
        folder = Path(folder)
        assert {p.name for p in folder.iterdir()} == {metadata['code_file'], 'kernel-metadata.json'}
        assert json.loads((folder / 'kernel-metadata.json').read_text(encoding='utf-8')) == metadata
        assert (folder / metadata['code_file']).read_bytes().startswith(b'intent = ')
        ref = f"example/{run['expected_slug']}"
        assert metadata['id'] == ref
        deadline = time.monotonic() + 60
        while not (self.control / 'release').exists():
            if time.monotonic() >= deadline:
                raise AssertionError('Timed out waiting for parent to release fake saves')
            time.sleep(.025)
        return {'phase': 'TRACKED', 'ref': ref, 'url': f'https://www.kaggle.com/code/{ref}',
                'version': 1, 'code': 'ACCEPTED'}


if __name__ == '__main__':
    root, control, *argv = sys.argv[1:]
    def adapter(account):
        if '--cached' in argv:
            raise AssertionError('Cached CLI command unexpectedly constructed an adapter')
        return BarrierAdapter(account, Path(control))
    sys.exit(cli.main(argv, root=Path(root), adapter_factory=adapter))
