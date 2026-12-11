"""Command-line interface for the single-account execution ledger."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

from .errors import RunnerError


def invalid(message):
    raise RunnerError('INVALID_INPUT', message, 2)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can quote arbitrary user input, including accidental secrets.
        invalid('Invalid arguments. See kgr ' + self.prog.removeprefix('kgr').strip() + ' --help.')


def build_parser():
    p = Parser(prog='kgr', description='Manage public, internet-enabled Kaggle workloads.')
    subs = p.add_subparsers(dest='op', required=True)
    def cmd(name, help):
        sub = subs.add_parser(name, help=help)
        sub.add_argument('--json', action='store_true', help='emit a JSON envelope')
        return sub
    cfg = cmd('configure', 'register the sole account or adjust its limits')
    cfg.add_argument('--owner', required=True)
    for c in ('cpu', 'gpu'):
        cfg.add_argument('--' + c + '-limit', type=int)
    auth = cmd('auth', 'verify the configured account')
    auth.add_argument('action', choices=['check'])
    for name in ('validate', 'submit'):
        s = cmd(name, f'{name} a public, internet-enabled workload')
        s.add_argument('path', type=Path)
        s.add_argument('--compute', choices=['cpu', 'gpu'], required=True)
        s.add_argument('--dataset', action='append', default=[])
        s.add_argument('--model', action='append', default=[])
        s.add_argument('--timeout-seconds', type=int)
        if name == 'submit':
            s.add_argument('--key')
    for name in ('slots', 'report', 'list'):
        s = cmd(name, 'inspect current pools' if name == 'slots' else 'inspect run history')
        s.add_argument('--cached', action='store_true', help='use the local ledger only')
        if name == 'slots':
            s.add_argument('--quota', action='store_true')
            s.add_argument('--details', action='store_true', help='explicitly request pool details (already included by default)')
        else:
            s.add_argument('--compute', choices=['cpu', 'gpu'])
            s.add_argument('--since')
            s.add_argument('--until')
            s.add_argument('--limit', type=int, default=10)
    s = cmd('status', 'inspect one run')
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument('run_id', nargs='?')
    g.add_argument('--key')
    s.add_argument('--cached', action='store_true')
    cmd('refresh', 'reconcile outstanding runs').add_argument('run_id', nargs='?')
    for kind in ('output', 'logs'):
        s = cmd(kind, 'retrieve exact-version ' + kind)
        s.add_argument('run_id')
        s.add_argument('--out', type=Path)
    dl = cmd('download', 'download exact-version log files and output files for one or more runs')
    dl.add_argument('run_ids', nargs='*')
    dl.add_argument('--key', action='append', default=[], dest='keys')
    dl.add_argument('--all', action='store_true', dest='all_runs', help='download matching attributed runs from history')
    dl.add_argument('--compute', choices=['cpu', 'gpu'])
    dl.add_argument('--since')
    dl.add_argument('--until')
    dl.add_argument('--limit', type=int)
    dl.add_argument('--type', choices=['all', 'logs', 'files'], default='all', dest='output_type')
    dl.add_argument('--out', type=Path, required=True)
    s = cmd('recover', 'reconcile one run or fence/resume a pool')
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument('run_id', nargs='?')
    target.add_argument('--pause', choices=['cpu', 'gpu'])
    target.add_argument('--resume', choices=['cpu', 'gpu'])
    s.add_argument('--disposition', choices=['ended-in-ui', 'not-submitted', 'pool-drained'])
    s.add_argument('--evidence')
    s.add_argument('--reason')
    s.add_argument('--fenced-at', help='exact UTC timestamp returned by --pause, required for --resume')
    s.add_argument('--evidence-at', help='time of the operator observation for a run disposition')
    return p


def utc(value):
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
        return dt.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    except (ValueError, OverflowError):
        invalid('Use an ISO 8601 timestamp with an explicit time zone.')


def account_info(account):
    return {'account_id': account['account_id'], 'username': account['username']}


def run_view(run):
    # Report only operational fields, never local snapshot contents or caller keys.
    fields = ('run_id', 'account_id', 'username', 'source_name', 'kind', 'compute',
              'sha256', 'phase', 'revision', 'expected_slug', 'ref', 'url', 'version',
              'kernel_id', 'created_at', 'dispatched_at', 'accepted_at', 'status',
              'raw_status', 'observed_at', 'read_error', 'read_error_at', 'code',
              'mismatch', 'started_at', 'ended_at', 'duration_seconds', 'timing_provenance',
              'timeout_seconds', 'disposition')
    row = {k: run.get(k) for k in fields}
    # accepted_at in schema 1 is when this installation learned of acceptance,
    # including delayed reconciliation. It is not a provider execution timestamp.
    row.update(provider_url=run.get('provider_url'), attributed_at=row['accepted_at'],
               provider_accepted_at=None, timing_provenance='no_exact_execution_endpoints',
               observation_freshness=('stale_after_read_error' if row['read_error_at'] else
                                      'last_known' if row['observed_at'] else 'never_observed'))
    if row['ref'] and row['version'] and row['accepted_at']:
        row['url'] = 'https://www.kaggle.com/code/' + row['ref']
    meta = run.get('metadata') or {}
    row.update(accelerator=meta.get('machine_shape'), datasets=meta.get('dataset_sources', []),
               models=meta.get('model_sources', []), artifacts=run.get('artifacts', {}))
    return row


def submission_result(run):
    phase, code = run['phase'], run.get('code') or run['phase']
    if phase == 'REJECTED':
        exit_code = {'AUTH_FAILED': 3, 'PERMISSION_DENIED': 3, 'INVALID_REQUEST': 2,
                     'CAPACITY_CPU': 4, 'CAPACITY_GPU': 4, 'GPU_QUOTA': 4}.get(code, 7)
    elif phase in ('DISPATCHING', 'RESERVED'):
        exit_code = 5
    elif phase == 'UNCERTAIN' or (phase == 'OPERATOR_RESOLVED' and not run.get('accepted_at')):
        exit_code = 6
    elif phase == 'NOT_SENT':
        exit_code = 5
    elif run.get('mismatch'):
        code, exit_code = 'CONTRACT_MISMATCH', 9
    else:
        return
    raise RunnerError(code, 'See the recorded submission outcome.', exit_code, run_id=run['run_id'])


def default_root(platform_name=None):
    is_windows = (os.name if platform_name is None else platform_name) == 'nt'
    if is_windows:
        local = os.environ.get('LOCALAPPDATA')
        if not local or not Path(local).is_absolute():
            raise RunnerError('STORAGE_ROOT', 'LOCALAPPDATA must identify an absolute installation directory.', 10)
        return Path(local) / 'KaggleCLI-Runner'
    xdg = os.environ.get('XDG_DATA_HOME')
    if xdg:
        if not Path(xdg).is_absolute():
            raise RunnerError('STORAGE_ROOT', 'XDG_DATA_HOME must identify an absolute installation directory.', 10)
        return Path(xdg) / 'kaggle-cli-runner'
    home = os.environ.get('HOME')
    if not home or not Path(home).is_absolute():
        raise RunnerError('STORAGE_ROOT', 'XDG_DATA_HOME or HOME must identify an absolute installation directory.', 10)
    return Path(home) / '.local' / 'share' / 'kaggle-cli-runner'


def handle(args, root, adapter_factory, result):
    op = args.op
    if op in ('validate', 'submit'):
        from .inputs import prepare
        prepared = prepare(args.path, args.compute, args.dataset, args.model, args.timeout_seconds)
        if op == 'validate':
            result['input'] = {k: v for k, v in prepared.items() if k != 'body'}
            return
    from .store import Store
    if root is None:
        root = default_root()
    store = Store(root)
    if op == 'configure':
        account = store.configure(args.owner, args.cpu_limit, args.gpu_limit)
        result['account'] = account_info(account)
        result.update(store.slots(account['account_id']))
        return
    run_id = getattr(args, 'run_id', None)
    run = store.get(run_id) if run_id else None
    account = store.account()
    identity = result['account'] = account_info(account)
    aid = identity['account_id']
    if run_id and (not run or run['account_id'] != aid):
        raise RunnerError('RUN_NOT_FOUND', 'No matching run in this account.', 2)
    if op == 'status' and args.key is not None:
        run = store.by_key(aid, args.key)
        if not run:
            raise RunnerError('RUN_NOT_FOUND', 'No matching key in this account.', 2)
        run_id = run['run_id']
    if run_id:
        result['run_id'] = run_id
    def engine():
        from .operations import Engine
        return Engine(store, adapter_factory)

    errors = []
    def read(fn, *params, **kw):
        try:
            return fn(*params, **kw)
        except RunnerError as exc:
            errors.append({'account_id': aid, 'run_id': exc.run_id or run_id, 'code': exc.code,
                           'message': exc.message, 'exit_code': exc.exit_code})
            return None
    if op in ('report', 'list', 'slots', 'status', 'refresh'):
        cached = result['cached'] = op == 'list' or getattr(args, 'cached', False)
        if op in ('report', 'list'):
            since, until = utc(args.since), utc(args.until)
            if args.limit < 0 or args.limit > 2**63 - 1 or (since and until and since > until):
                invalid('Invalid history range or limit.')
        if op == 'slots' and cached and args.quota:
            invalid('Live quota is incompatible with --cached.')
        if not cached:
            eng = engine()
            errors.extend(read(eng.refresh, account, run_id=run_id) or [])
        if op in ('report', 'list'):
            result.update(store.report(aid, since=since, until=until, compute=args.compute, limit=args.limit))
            result['runs'] = [run_view(r) for r in result['runs']]
            result['history_filters'] = {'since': since, 'until': until, 'compute': args.compute, 'limit': args.limit}
        elif op == 'slots':
            quota = read(eng.quota, account) if args.quota and not errors else None
            result.update(store.slots(aid))  # gpu_quota then reflects this read
            if quota:
                result['quota'] = {'queried': quota['queried'], 'observed_at': quota['observed_at']}
        elif run_id:
            result['run'] = run_view(store.get(run_id))
        else:
            result.update(store.slots(aid))
        if 'cpu' in result:
            result['accounts'] = [{**identity, 'pools': {c: result[c] for c in ('cpu', 'gpu')}, 'total': result['total'],
                                   'gpu_quota': result.get('gpu_quota'), 'errors': errors}]
        for issue in errors:
            issue.setdefault('account_id', aid)
        result['partial'] = bool(errors)
        result['errors'] = errors
        if errors:
            e = next((e for e in errors if e.get('exit_code') == 3), errors[0])
            raise RunnerError(e.get('code', 'READ_FAILED'), 'Some scoped observations failed; last good data retained.', 3 if e.get('exit_code') == 3 else 7)
        return
    if op == 'auth':
        result['verification'] = engine().verify(account)
    elif op == 'submit':
        run = engine().submit(account, prepared, key=args.key)
        result.update(run_id=run['run_id'], run=run_view(run))
        submission_result(run)
    elif op in ('output', 'logs'):
        result['retrieval'] = engine().retrieve(account, run, op, destination=args.out)
    elif op == 'download':
        explicit = bool(args.run_ids or args.keys)
        filtered = bool(args.all_runs or args.compute or args.since or args.until or args.limit is not None)
        if explicit == filtered:
            invalid('Specify run IDs / --key, or use --all / history filters (not both).')
        runs, seen = [], set()
        if explicit:
            for rid in args.run_ids:
                row = store.get(rid)
                if row['account_id'] != aid:
                    raise RunnerError('RUN_NOT_FOUND', 'No matching run in this account.', 2)
                if row['run_id'] not in seen:
                    seen.add(row['run_id'])
                    runs.append(row)
            for key in args.keys:
                row = store.by_key(aid, key)
                if not row:
                    raise RunnerError('RUN_NOT_FOUND', 'No matching key in this account.', 2)
                if row['run_id'] not in seen:
                    seen.add(row['run_id'])
                    runs.append(row)
        else:
            since, until = utc(args.since), utc(args.until)
            limit = (10000 if args.all_runs else 10) if args.limit is None else args.limit
            if limit < 0 or limit > 2**63 - 1 or (since and until and since > until):
                invalid('Invalid history range or limit.')
            rows = store.report(aid, since=since, until=until, compute=args.compute, limit=limit)['runs']
            runs = [r for r in rows if r.get('version')]
        if len(runs) == 1:
            result['run_id'] = runs[0]['run_id']
        dl_result = engine().download(account, runs, args.out, kind=args.output_type)
        dl_errors = dl_result.pop('errors')
        result.update(dl_result, partial=bool(dl_errors), errors=dl_errors)
        if dl_errors:
            e = next((err for err in dl_errors if err.get('exit_code') == 3), dl_errors[0])
            raise RunnerError(e.get('code', 'DOWNLOAD_FAILED'), 'Some downloads failed; completed files were saved.', 3 if e.get('exit_code') == 3 else 7)
    elif op == 'recover':
        if args.pause or args.resume:
            if args.disposition:
                invalid('A disposition applies to a run, not a pool.')
            if args.pause:
                if not args.reason or args.evidence or args.evidence_at or args.fenced_at:
                    invalid('Pausing requires --reason only.')
                stamp = store.fence(aid, args.pause, args.reason)
                result['recovery'] = {'compute': args.pause, 'paused': True, 'fenced_at': stamp}
            else:
                if not args.fenced_at or not args.evidence or not args.evidence_at:
                    invalid('Resuming requires --fenced-at, --evidence-at and --evidence.')
                fence_time, observed = utc(args.fenced_at), utc(args.evidence_at)
                if not fence_time < observed <= utc(datetime.now(timezone.utc).isoformat()):
                    invalid('Drainage evidence must be dated after the fence and not in the future.')
                store.resume(aid, args.resume, fence_time, f'{observed} {args.evidence} {args.reason or ""}'.strip())
                result['recovery'] = {'compute': args.resume, 'paused': False}
        else:
            if args.fenced_at or (args.disposition and not (args.evidence_at and args.reason and args.evidence)) or (not args.disposition and any((args.reason, args.evidence_at, args.evidence))):
                invalid('Run disposition requires --disposition, --evidence-at, --evidence and --reason together.')
            evidence = {'at': utc(args.evidence_at), 'detail': args.evidence} if args.disposition else None
            current = engine().recover(account, run, disposition=args.disposition, evidence=evidence, reason=args.reason)
            result['recovery'] = run_view(current)


def describe_run(row):
    identity = row.get('ref') or 'no confirmed remote ref'
    location = f"{identity} v{row['version']}" if row.get('version') else identity
    lines = [f"  {row['run_id']}  {row['source_name']}  {row['compute']}  {row['phase']}  {row.get('raw_status') or 'no remote observation'}",
             f"    {location}; created {row['created_at']}; dispatched {row.get('dispatched_at') or 'unknown'}; acceptance recorded locally {row.get('attributed_at') or 'unknown'}",
             f"    observed {row.get('observed_at') or 'unknown'}; execution start {row.get('started_at') or 'unknown'}; end {row.get('ended_at') or 'unknown'}"]
    for name in ('url', 'accelerator', 'datasets', 'models', 'read_error', 'read_error_at', 'mismatch', 'code', 'artifacts', 'disposition'):
        if row.get(name):
            lines.append('    ' + name + ': ' + json.dumps(row[name], ensure_ascii=True))
    # Escape user-controlled filenames and provider status before terminal rendering.
    return '\n'.join(''.join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in line) for line in lines)


def quota_line(q):
    hours = lambda s: 'unknown' if s is None else f'{s / 3600:.2f}h'
    text = (f"GPU quota {q['availability']} ({q['freshness']}, source {q['source'] or 'none'}, observed {q['observed_at'] or 'never'}): "
            f"used {hours(q['used_seconds'])} of {hours(q['total_seconds'])}; remaining {hours(q['remaining_seconds'])}; "
            f"reserved {hours(q['reserved_seconds'])}; provider refresh {q['refresh_at'] or 'unknown'}")
    if q.get('refresh_due'):
        text += '; refresh time passed, run kgr slots --quota to observe'
    if q.get('last_read_error'):
        text += f"; last read failed {q['last_read_error']['code']} at {q['last_read_error']['at']}"
    if q.get('exhausted_by'):
        text += f"; SaveKernel quota rejection {q['exhausted_by']['run_id']} at {q['exhausted_by']['at']}"
    return text


def human(data):
    ident = data.get('account') or {}
    lines = [f"{data['generated_at']}  {data['operation']}  {ident.get('username', '')}  {data['reason_code']}".strip()]
    if data.get('cached'):
        lines.append('Cached ledger; no remote reads.')
    if data.get('provider_throttle'):
        throttle = data['provider_throttle']
        lines.append(f"Account provider rate limit ({'active' if throttle['active'] else 'expired'}); observed {throttle['observed_at']}; not before {throttle['not_before']}")
    if data.get('gpu_quota'):
        lines.append(quota_line(data['gpu_quota']))
    for name in ('cpu', 'gpu', 'total'):
        if name in data:
            pool = data[name]
            lines.append(f"{name.upper()} {pool['occupied']}/{pool['limit']} occupied; reserved {pool['reserved']}; held {pool['held']}; local free {pool['local_free']}")
            details = {k: v for k, v in pool.items() if k not in ('occupied', 'limit', 'reserved', 'held', 'local_free') and v is not None}
            if details:
                lines.append('  ' + json.dumps(details, ensure_ascii=True, default=str))
    for key in ('history_filters', 'history_counts', 'matching_count', 'displayed_count', 'run', 'runs', 'recovery', 'retrieval', 'verification', 'input', 'quota', 'errors', 'error'):
        if key not in data or data[key] == []:
            continue
        if key == 'runs':
            lines.extend(describe_run(row) for row in data[key])
        elif key == 'run' or (key == 'recovery' and 'run_id' in data[key]):
            lines.append(describe_run(data[key]))
        else:
            lines.append(key + ': ' + json.dumps(data[key], ensure_ascii=True, default=str))
    if data.get('operation') == 'download' and 'summary' in data:
        lines.append(f"destination: {data.get('destination')} (type={data.get('output_type')})")
        if data.get('logs_dir'):
            lines.append(f"logs_dir: {data['logs_dir']}")
        if data.get('outputs_dir'):
            lines.append(f"outputs_dir: {data['outputs_dir']}")
        lines.append('summary: ' + json.dumps(data['summary'], ensure_ascii=True))
        for item in data.get('downloads', []):
            lines.append(f"  {item['run_id']}  {item.get('source_name')}  v{item.get('version')}  logs={'ok' if item.get('logs') else 'none'}  outputs={'ok' if item.get('outputs') else 'none'}")
    return '\n'.join(lines)


def main(argv=None, *, root=None, adapter_factory=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    result = {'schema_version': 1, 'operation': None, 'account': None, 'run_id': None,
              'success': False, 'reason_code': 'OK'}
    exit_code = 0
    try:
        parser = build_parser()
        if argv and argv[0] in parser._subparsers._group_actions[0].choices:
            result['operation'] = argv[0]
        args = parser.parse_args(argv)
        handle(args, root, adapter_factory, result)
        result['success'] = True
    except SystemExit as exc:  # argparse --help
        return int(exc.code or 0)
    except RunnerError as exc:
        result.update(reason_code=exc.code, error=exc.message, run_id=exc.run_id or result.get('run_id'))
        exit_code = exc.exit_code
    except Exception:  # Keep the envelope; never echo raw provider/storage text.
        result.update(reason_code='INTERNAL_ERROR', error='Unexpected internal failure; ledger state preserved.')
        exit_code = 1
    result['generated_at'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    print(json.dumps(result, ensure_ascii=True, default=str) if '--json' in argv else human(result))
    return exit_code
