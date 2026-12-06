"""V6 offline operator CLI. Real V5 data can only be inspected, not adopted."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
import time
from pathlib import Path

from .codex_adapter import FakeCodexAdapter,CodexExecAdapter,CodexAppServerAdapter
from .controller import Controller
from .fixture import FixtureDomain
from .journal import Journal
from .worker import Worker


def main(argv=None):
    p=argparse.ArgumentParser(prog='kaggle-agent')
    p.add_argument('--state-root',type=Path,help='Absolute dedicated fixture root, or native V5 root for v5-inspect')
    sub=p.add_subparsers(dest='op',required=True)
    init=sub.add_parser('init-offline'); init.add_argument('--slots',type=int,default=1)
    start=sub.add_parser('start'); start.add_argument('request'); start.add_argument('--id',required=True)
    approve=sub.add_parser('approve'); approve.add_argument('id'); approve.add_argument('--preview-hash',required=True); approve.add_argument('--hours',type=float,default=1)
    for op in ('status','inspect','report','pause','resume','revoke','tick','v5-inspect'):
        s=sub.add_parser(op); s.add_argument('id')
        if op=='inspect': s.add_argument('--read-only',action='store_true',required=True)
        if op=='status': s.add_argument('--watch',action='store_true')
    sub.add_parser('capabilities')
    w=sub.add_parser('worker'); w.add_argument('action',choices=('start','stop')); w.add_argument('--max-ticks',type=int,default=10000); w.add_argument('--max-seconds',type=float,default=86400)
    args=p.parse_args(argv)
    def show(value): print(json.dumps(value,indent=2,ensure_ascii=False),flush=True)
    try:
        if args.op=='capabilities':
            show([a.capabilities() for a in (FakeCodexAdapter(),CodexExecAdapter(),CodexAppServerAdapter())]); return 0
        if args.state_root is None or not args.state_root.is_absolute(): raise ValueError('Explicit absolute --state-root required')
        root=args.state_root.resolve()
        if args.op=='v5-inspect':
            from .v5 import V5Reader
            show(V5Reader(root).plan(args.id)); return 0
        if args.op=='init-offline':
            FixtureDomain(root,create=True,slots=args.slots); Journal(root/'v6'/'controller.db',create=True); show({'offline':True,'root':str(root)}); return 0
        domain=FixtureDomain(root); journal=Journal(root/'v6'/'controller.db'); c=Controller(journal,domain,FakeCodexAdapter()); w=Worker(c)
        if args.op=='start': c.start(args.id,args.request); c.dispatcher.dispatch_one(); c.tick(args.id)
        elif args.op=='approve': c.approve(args.id,args.preview_hash,getpass.getuser(),time.time()+args.hours*3600)
        elif args.op=='pause': c.pause(args.id)
        elif args.op=='resume': c.pause(args.id,False)
        elif args.op=='revoke': c.revoke(args.id)
        elif args.op=='tick': c.dispatcher.dispatch_one(); c.tick(args.id)
        elif args.op=='worker':
            if args.action=='stop': w.stop(); return 0
            show({'ticks':w.run(max_ticks=args.max_ticks,max_seconds=args.max_seconds)}); return 0
        show(c.status(args.id))
        if args.op=='status' and args.watch:
            while c.status(args.id)['runtime']['state'] not in ('COMPLETED','BLOCKED','PAUSED'):
                time.sleep(2); show(c.status(args.id))
        return 0
    except KeyboardInterrupt: return 130
    except (ValueError,OSError,KeyError) as exc:
        print(f'error: {type(exc).__name__}: {exc}',file=sys.stderr); return 2


if __name__=='__main__':
    raise SystemExit(main())
