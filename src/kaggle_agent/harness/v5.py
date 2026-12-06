"""Read-only bridge to the inspected V5 module API.

Live mutations deliberately unavailable until cross-identity isolation and legacy
entry-point cutover are verified. No new authoritative data is created here.
"""
from pathlib import Path


class V5Reader:
    offline = False

    def __init__(self, root):
        from kaggle_agent import cli, objective
        self.runner, self.engine = cli, objective
        root = Path(root)
        if not root.is_absolute() or not (root/'objectives').is_dir() or not (root/'runs').is_dir():
            raise ValueError('Missing authoritative V5 state root')
        # V5 globals are process-scoped; this bridge accepts only the native
        # V5 root rather than silently redirecting some, but not all, globals.
        if root.resolve() != cli.DATA.resolve():
            raise ValueError('V5 reader requires native repository working directory')

    def inventory(self):
        return self.engine.registry(self.runner)

    def record(self, oid):
        return self.engine.current(self.runner, oid)

    def plan(self, oid):
        return self.engine.plan(self.runner, self.record(oid))

    def execute(self, *args):
        raise ValueError('Live V5 mutation disabled')
