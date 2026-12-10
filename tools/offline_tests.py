"""Run reviewed offline tests from a disposable snapshot. Default: current standalone sources."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

PYTHON = Path(r'D:\Miniconda\envs\python_311\python.exe')
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ('kaggle_cpu_commit_limit_stdout.txt', 'kaggle_gpu_commit_limit_stdout.txt', 'mixed_capacity_test_a_partial.json')


def take_snapshot(root, archive):
    if archive:
        zip_path = root.parent / 'inputs.zip'
        subprocess.run(['git', 'archive', '--format=zip', '-o', str(zip_path), 'HEAD', 'src', 'tests', 'pyproject.toml'], cwd=ROOT, check=True)
        with zipfile.ZipFile(zip_path) as zipped:
            zipped.extractall(root)
        return
    paths = [ROOT / 'pyproject.toml', *sorted((ROOT / 'src/kaggle_runner').glob('*.py')),
             *sorted((ROOT / 'tests').glob('*.py')), *(ROOT / 'tests/fixtures' / name for name in FIXTURES)]
    for src in paths:
        dst = root / src.relative_to(ROOT)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', action='store_true', help='historical comparison only: git archive HEAD (pre-removal commit)')
    parser.add_argument('--pattern', help='optional unittest discovery filter for current working sources')
    args = parser.parse_args()
    if os.name != 'nt' or Path(sys.executable).resolve() != PYTHON or sys.version_info[:2] != (3, 11):
        parser.error(f'Run with {PYTHON} on native Windows')
    with tempfile.TemporaryDirectory(prefix='kgr-offline-') as directory:
        tmp = Path(directory)
        root, guard, home = tmp/'repo', tmp/'guard', tmp/'home'
        for folder in (root, guard, home, tmp/'tmp'):
            folder.mkdir()
        take_snapshot(root, args.baseline)
        shutil.copyfile(Path(__file__).with_name('offline_guard.py'), guard / 'sitecustomize.py')
        if not args.baseline:
            (guard/'standalone').touch()
        system = os.environ['SystemRoot']
        env = dict(SystemRoot=system, WINDIR=system, PATH=os.pathsep.join(map(str,(PYTHON.parent, PYTHON.parent/'Library/bin', Path(system)/'System32'))),
                   HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(home), APPDATA=str(home),
                   KAGGLE_CONFIG_DIR=str(home/'kaggle'), TEMP=str(tmp/'tmp'), TMP=str(tmp/'tmp'),
                   PYTHONPATH=os.pathsep.join(map(str,(guard, root/'src'))), PYTHONUTF8='1',
                   PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
        check = "import socket;\ntry: socket.socket()\nexcept PermissionError: pass\nelse: raise SystemExit(122)"
        probe = f"import os,sys,subprocess; exec({check!r}); subprocess.run([sys.executable,'-c',{check!r}],env={{'SystemRoot':os.environ['SystemRoot'],'PYTHONPATH':''}},check=True)"
        subprocess.run([str(PYTHON), '-c', probe], cwd=root, env=env, check=True)
        failed = False
        for pattern in (('test_runner_*.py', 'test_adapter.py', None) if args.baseline else (args.pattern,)):
            cmd = [str(PYTHON), '-m', 'unittest', 'discover', '-s', 'tests']
            if pattern:
                cmd += ['-p', pattern]
            cmd += ['-v']
            start = time.monotonic()
            result = subprocess.run(cmd, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
            elapsed = time.monotonic() - start
            text = result.stdout.decode('utf-8', errors='replace')
            print(text, flush=True)
            total = re.search(r'(?m)^Ran (\d+) tests?', text)
            print(f'pattern={pattern or "all"} discovered={total[1] if total else "unknown"} exit={result.returncode} wall={elapsed:.3f}s', flush=True)
            failed |= result.returncode != 0 or not total or int(total[1]) == 0
        return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
