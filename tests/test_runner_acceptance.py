"""Offline acceptance of overlapping outbound saves, not evidence of remote execution."""
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


DRIVER = Path(__file__).resolve().with_name('runner_cli_fake.py')


class SevenProcessAcceptance(unittest.TestCase):
    def test_mixed_saturation_and_restart(self):
        with TemporaryDirectory() as temp:
            work = Path(temp)
            root, control = work / 'ledger', work / 'barrier'
            control.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith('KAGGLE')}
            env.update(PYTHONPATH=str(DRIVER.parents[1] / 'src'), HOME=temp, USERPROFILE=temp,
                       LOCALAPPDATA=temp, PYTHONIOENCODING='utf-8')
            children = []

            def start(*args):
                proc = subprocess.Popen([sys.executable, str(DRIVER), str(root), str(control), *args, '--json'],
                                        env=env, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding='utf-8')
                children.append(proc)
                return proc

            def result(proc, expected=0):
                out, err = proc.communicate(timeout=12)
                self.assertEqual(proc.returncode, expected, (out, err))
                return json.loads(out)

            def submit(i, compute):
                path = work / f'job-{i}.py'
                path.write_bytes(f'intent = {i}\n'.encode())
                return start('submit', str(path), '--compute', compute)

            def check_slots(accepted):
                for command in ('slots', 'report'):
                    view = result(start(command, '--cached'))
                    for pool, n in [('cpu', 5), ('gpu', 2), ('total', 7)]:
                        self.assertEqual(tuple(view[pool][key] for key in ('limit', 'occupied', 'reserved', 'local_free')),
                                         (n, n if accepted else 0, 0 if accepted else n, 0), (command, pool))
                    if command == 'report':
                        self.assertEqual({r['run_id'] for r in view['runs']}, ids)
                        self.assertEqual({r['phase'] for r in view['runs']}, {'TRACKED' if accepted else 'DISPATCHING'})

            try:
                result(start('configure', '--owner', 'example'))
                jobs = [submit(i, pool) for i, pool in enumerate(['cpu'] * 5 + ['gpu'] * 2)]
                deadline = time.monotonic() + 25
                while len(list(control.glob('*.entered'))) < 7:
                    for proc in jobs:
                        if proc.poll() is not None:
                            self.fail(f'A sender exited before all seven entered: {proc.communicate()}')
                    if time.monotonic() >= deadline:
                        self.fail(f'Only {len(list(control.glob("*.entered")))}/7 saves overlapped')
                    time.sleep(.025)
                arrivals = [json.loads(p.read_text()) for p in control.glob('*.entered')]
                ids = {row['id'] for row in arrivals}
                self.assertEqual(len(ids), 7)
                self.assertEqual(len({row['pid'] for row in arrivals}), 7)
                self.assertEqual(Counter(row['compute'] for row in arrivals), {'cpu': 5, 'gpu': 2})
                check_slots(False)
                for i, compute in [(7, 'cpu'), (8, 'gpu')]:
                    self.assertEqual(result(submit(i, compute), 4)['reason_code'], 'LOCAL_CAPACITY')
                self.assertEqual(len(list(control.glob('*.entered'))), 7, 'overflow dispatched')
                self.assertTrue(all(p.poll() is None for p in jobs))
                (control / 'release').touch()
                self.assertEqual({result(p)['run_id'] for p in jobs}, ids)
                check_slots(True)  # new process, no transport construction, same durable ledger
                self.assertEqual(len(list(control.glob('*.entered'))), 7)
            finally:
                (control / 'release').touch()
                for proc in children:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate(timeout=5)
