"""CLI subprocess: substitute only the prepared HTTP send, never the Adapter or SDK."""
import sys


def deny_network(event, args):
    if event.startswith('socket.') or event in ('subprocess.Popen', 'os.system'):
        raise RuntimeError('Offline driver forbids network and subprocesses')


sys.addaudithook(deny_network)
import json
import os
from pathlib import Path
import runpy
import time
from unittest.mock import patch
from uuid import uuid4

import requests


if __name__ == '__main__':
    control = Path(sys.argv.pop(1))
    serial = 0

    def send(adapter, request, **options):
        global serial
        serial += 1
        rpc = request.url.rsplit('/', 1)[-1]
        body = json.loads(request.body)
        expected = os.environ['KAGGLE_API_TOKEN']
        authorized = request.headers.get('Authorization') == 'Bearer ' + expected
        # Record *every* call before responding, including unexpected/duplicate calls.
        # Never persist token introspection bodies or authorization headers.
        record = dict(rpc=rpc, pid=os.getpid(), serial=serial, authorized=authorized,
                      url=request.url, method=request.method, retries=adapter.max_retries.total,
                      proxies=bool(options['proxies']), body=None if rpc == 'IntrospectToken' else body)
        marker = control / (rpc + '-' + uuid4().hex + '.tmp')
        marker.write_text(json.dumps(record), encoding='utf-8')
        marker.rename(marker.with_suffix('.call'))
        if not authorized:
            raise AssertionError('Wrong bearer')
        if rpc == 'IntrospectToken' and body['token'] == expected:
            payload = dict(active=True, username='example')
        elif rpc == 'SaveKernel':
            deadline = time.monotonic() + 90
            while not (control / 'release').exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError('Fake HTTP barrier timed out')
                time.sleep(.025)
            payload = dict(ref=body['slug'], versionNumber=3)
        elif rpc == 'GetKernelSessionStatus':
            payload = dict(status='COMPLETE' if (control / body['kernelSlug']).is_file() else 'QUEUED')
        else:
            raise AssertionError('Unexpected RPC')
        response = requests.Response()
        response.url, response.status_code = request.url, 200
        response._content, response._content_consumed = json.dumps(payload).encode(), True
        return response

    with patch.object(requests.adapters.HTTPAdapter, 'send', send):
        runpy.run_module('kaggle_runner', run_name='__main__')
