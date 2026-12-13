"""Build and inspect the distribution offline without installing it or editing the checkout."""
from configparser import ConfigParser
from email import message_from_bytes
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
MODULES = {'__init__', '__main__', 'agent', 'apidata', 'cli', 'credentials', 'errors', 'inputs', 'kaggle', 'operations', 'store'}


def main():
    with tempfile.TemporaryDirectory(prefix='kgr-wheel-') as tmp:
        base = Path(tmp)
        project = base / 'source'
        project.mkdir()
        for name in ('pyproject.toml', 'README.md', 'LICENSE'):
            shutil.copy2(ROOT / name, project / name)
        # Include all source packages to actually test the configured package discovery.
        shutil.copytree(ROOT / 'src', project / 'src', ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
        env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR', 'COMSPEC') if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, LOCALAPPDATA=tmp, APPDATA=tmp,
                   XDG_DATA_HOME=tmp, XDG_STATE_HOME=tmp, TEMP=tmp, TMP=tmp,
                   PATH=str(Path(sys.executable).parent), PYTHONNOUSERSITE='1', PIP_NO_INDEX='1')
        bootstrap = ('import sys; sys.addaudithook(lambda event,args: '
                     '(_ for _ in ()).throw(RuntimeError("offline")) if event.startswith("socket.") else None); ')
        subprocess.run([sys.executable, '-c', bootstrap + 'from setuptools.build_meta import build_wheel; build_wheel(".")'],
                       cwd=project, env=env, check=True, stdout=subprocess.PIPE)
        wheel, = project.glob('*.whl')
        with ZipFile(wheel) as archive:
            files = archive.namelist()
            assert {f for f in files if '.dist-info/' not in f} == {f'kaggle_runner/{m}.py' for m in MODULES}
            metadata_path, = [f for f in files if f.endswith('.dist-info/METADATA')]
            metadata = message_from_bytes(archive.read(metadata_path))
            assert metadata['Name'] == 'kaggle-cli-runner'
            entry_path, = [f for f in files if f.endswith('/entry_points.txt')]
            entries = ConfigParser()
            entries.read_string(archive.read(entry_path).decode())
            assert entries.sections() == ['console_scripts']
            assert dict(entries['console_scripts']) == {'kgr': 'kaggle_runner.cli:main'}
            print(wheel.name, 'modules:', len(MODULES), 'requirements:', metadata.get_all('Requires-Dist'))
        # Exercise the wheel rather than an old editable source distribution.
        subprocess.run([sys.executable, '-c', bootstrap + 'import runpy; '
                        'sys.path.insert(0,sys.argv.pop(1)); sys.argv=["kgr","--help"]; '
                        'runpy.run_module("kaggle_runner",run_name="__main__")', str(wheel)],
                       cwd=base, env=env, check=True)


if __name__ == '__main__':
    main()
