"""Startup guard for reviewed Python-only offline tests (not a hostile-code sandbox)."""
import inspect
import os
import subprocess
import sys
from pathlib import Path


def install():
    guard = Path(__file__).resolve().parent
    private = guard.parent
    defaults = {k: str(private / 'home') for k in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                                                  'XDG_DATA_HOME', 'XDG_STATE_HOME', 'KAGGLE_CONFIG_DIR')}
    defaults.update(TMP=str(private / 'tmp'), TEMP=str(private / 'tmp'), PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1')
    if (guard / 'standalone').exists():
        class StandaloneImports:
            def find_spec(self, fullname, path=None, target=None):
                if fullname.split('.')[0] == 'kaggle_agent':
                    raise ModuleNotFoundError('Removed package unavailable in standalone tests')
                return None
        sys.meta_path.insert(0, StandaloneImports())
    python = Path(sys.executable).resolve()
    original = subprocess.Popen.__init__
    signature = inspect.signature(original)

    def init(*args, **kwargs):
        call = signature.bind(*args, **kwargs)
        opts = call.arguments
        argv = opts['args']
        if (opts.get('shell') or opts.get('executable') or not isinstance(argv, (list, tuple)) or
                Path(argv[0]).resolve() != python or len(argv) < 2 or
                (str(argv[1]).startswith('-') and argv[1] not in ('-m', '-c'))):
            raise PermissionError('offline suite permits only guarded Python children')
        env = dict(os.environ if opts.get('env') is None else opts['env'])
        for key, value in defaults.items():
            env.setdefault(key, value)
        env['PYTHONPATH'] = str(guard) + os.pathsep + env.get('PYTHONPATH', '')
        env['PYTHONNOUSERSITE'] = '1'
        opts['env'] = env
        opts['executable'] = str(python)
        return original(*call.args, **call.kwargs)

    def audit(event, args):
        if event.startswith('socket.') or event in ('os.system', 'os.startfile', 'os.spawn', 'os.exec'):
            raise PermissionError('offline test: network or external execution denied')
        if event == 'subprocess.Popen':
            exe, _, _, env = args
            if Path(exe).resolve() != python or not env or env.get('PYTHONPATH', '').split(os.pathsep)[0] != str(guard):
                raise PermissionError('offline test: unguarded process denied')

    sys.addaudithook(audit)
    subprocess.Popen.__init__ = init


try:
    install()
except BaseException:
    os._exit(121)  # site.py would otherwise log startup errors and continue without protection
