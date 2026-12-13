"""Command-line interface for the multi-account Kaggle execution ledger."""
import argparse
import csv
from datetime import datetime, timezone
import io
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
    p = Parser(prog='kgr', description='Manage internet-enabled Kaggle workloads across accounts '
                                       '(public; private only with submit --api).')
    p.add_argument('--env-file', type=Path, help='load KEY=VALUE entries into this invocation only')
    subs = p.add_subparsers(dest='op', required=True)
    def cmd(name, help):
        sub = subs.add_parser(name, help=help)
        sub.add_argument('--json', action='store_true', help='emit a JSON envelope')
        sub.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return sub
    cfg = cmd('configure', 'register the primary account or adjust its limits')
    cfg.add_argument('--owner', required=True)
    for c in ('cpu', 'gpu'):
        cfg.add_argument('--' + c + '-limit', type=int)

    acct = cmd('account', 'manage Kaggle accounts and credential references')
    acct_subs = acct.add_subparsers(dest='account_op', required=True)
    def acmd(name, help):
        sub = acct_subs.add_parser(name, help=help)
        sub.add_argument('--json', action='store_true', help='emit a JSON envelope')
        if name != 'sync':
            sub.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return sub
    a_add = acmd('add', 'register an account in the pool')
    a_add.add_argument('--owner', required=True)
    a_add.add_argument('--alias', required=True)
    a_add.add_argument('--credential-ref', default='env:KAGGLE_API_TOKEN')
    a_add.add_argument('--cpu-limit', type=int)
    a_add.add_argument('--gpu-limit', type=int)
    a_add.add_argument('--priority', type=int, default=100)
    a_add.add_argument('--tag', action='append', default=[])
    a_add.add_argument('--skip-verify', action='store_true')
    a_list = acmd('list', 'list configured accounts')
    a_list.add_argument('--cached', action='store_true')
    a_list.add_argument('--tag')
    a_show = acmd('show', 'show details for one account')
    a_show.add_argument('identifier')
    a_show.add_argument('--cached', action='store_true')
    a_chk = acmd('check', 'verify account token(s) with Kaggle')
    a_chk.add_argument('identifier', nargs='?')
    a_chk.add_argument('--all', action='store_true', dest='all_accounts')
    a_upd = acmd('update', 'update account limits, priority, tags, or status')
    a_upd.add_argument('identifier')
    a_upd.add_argument('--cpu-limit', type=int)
    a_upd.add_argument('--gpu-limit', type=int)
    a_upd.add_argument('--priority', type=int)
    a_en = a_upd.add_mutually_exclusive_group()
    a_en.add_argument('--enable', action='store_true')
    a_en.add_argument('--disable', action='store_true')
    a_upd.add_argument('--add-tag', action='append', default=[])
    a_upd.add_argument('--remove-tag', action='append', default=[])
    a_rot = acmd('rotate', 'rotate credential_ref for an account')
    a_rot.add_argument('identifier')
    a_rot.add_argument('--credential-ref', required=True)
    a_rot.add_argument('--skip-verify', action='store_true')
    a_drn = acmd('drain', 'block new admissions while active runs finish')
    a_drn.add_argument('identifier')
    a_drn.add_argument('--reason', required=True)
    acmd('remove', 'remove an unused account with zero runs').add_argument('identifier')
    a_sync = acmd('sync', 'register missing accounts from a .env file')
    a_sync.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help='path to dotenv file')
    a_sync.add_argument('--tag', action='append', default=[])
    a_sync.add_argument('--priority', type=int, default=100)
    a_sync.add_argument('--cpu-limit', type=int)
    a_sync.add_argument('--gpu-limit', type=int)
    a_sync.add_argument('--skip-verify', action='store_true')
    a_sync.add_argument('--dry-run', action='store_true')

    qcmd = cmd('quota', 'manage member fair-share quotas')
    q_subs = qcmd.add_subparsers(dest='quota_op', required=True)
    def qsub(name, help):
        sub = q_subs.add_parser(name, help=help)
        sub.add_argument('--json', action='store_true', help='emit a JSON envelope')
        sub.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return sub
    q_set = qsub('set', 'set or update member quota limits')
    q_set.add_argument('--member', required=True)
    q_set.add_argument('--max-cpu', type=int)
    q_set.add_argument('--max-gpu', type=int)
    q_set.add_argument('--weekly-gpu-hours', type=float)
    qsub('list', 'list configured member quotas')
    qsub('remove', 'remove member quota limits').add_argument('--member', required=True)

    api = cmd('api', 'manage private datasets that hold API keys for private runs')
    api_subs = api.add_subparsers(dest='api_op', required=True)
    def apicmd(name, help):
        sub = api_subs.add_parser(name, help=help)
        sub.add_argument('--json', action='store_true', help='emit a JSON envelope')
        sub.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return sub
    api_add = apicmd('add', 'create a private dataset from API key files, or verify an existing dataset URL')
    api_add.add_argument('source', help='API key file/folder, or https://www.kaggle.com/datasets/<owner>/<slug>')
    api_add.add_argument('--account', help='pin the account (URL mode: defaults to the URL owner)')
    api_add.add_argument('--compute', choices=['cpu', 'gpu'],
                         help='files mode: create on the account with a free slot in this pool')
    api_add.add_argument('--wait-seconds', type=int, default=180, help='wait for Kaggle to finish processing')
    api_list = apicmd('list', 'list registered API datasets (local ledger only)')
    api_list.add_argument('--account')
    api_chk = apicmd('check', 'verify registered API datasets are readable, private, and ready')
    api_chk.add_argument('ref', nargs='?', help='<owner>/<slug> or dataset URL; default all')
    api_chk.add_argument('--account')
    api_rm = apicmd('remove', 'delete a kgr-created API dataset, or unregister an external one')
    api_rm.add_argument('ref', help='<owner>/<slug> or dataset URL')
    api_rm.add_argument('--account')

    auth = cmd('auth', 'verify configured account credentials')
    auth.add_argument('action', choices=['check'])
    auth.add_argument('--account')

    for name in ('validate', 'submit'):
        s = cmd(name, f'{name} an internet-enabled workload (public unless --api)')
        s.add_argument('path', type=Path)
        s.add_argument('--api', metavar='FILES_OR_DATASET_URL',
                       help='the only way to run PRIVATE: API key file/folder, or an existing private dataset URL')
        s.add_argument('--compute', choices=['cpu', 'gpu'], required=True)
        s.add_argument('--dataset', action='append', default=[])
        s.add_argument('--model', action='append', default=[])
        s.add_argument('--timeout-seconds', type=int)
        if name == 'submit':
            s.add_argument('--key')
            s.add_argument('--account')
            s.add_argument('--tag')
            s.add_argument('--strategy', choices=['balanced', 'pack', 'least-used'], default='balanced')
            s.add_argument('--no-failover', action='store_true')
            s.add_argument('--submitted-by')
            s.add_argument('--watch', action='store_true', help='wait for completion with queue-timeout auto-cancel')
            s.add_argument('--queue-timeout', type=int, default=300)
            s.add_argument('--max-queue-retries', type=int, default=2)
            s.add_argument('--poll-interval', type=float, default=15.0)
            s.add_argument('--no-resubmit', action='store_true')
            s.add_argument('--download-out', type=Path)
            s.add_argument('--download-type', choices=['all', 'logs', 'files'], default='all')
            s.add_argument('--layout', choices=['flat', 'by-account'], default='flat')
            s.add_argument('--manifest', action='store_true')
            s.add_argument('--tail-log', type=int)

    for name in ('slots', 'report', 'list', 'stats'):
        help_text = {'slots': 'inspect current pools', 'stats': 'summarize fleet run analytics'}.get(name, 'inspect run history')
        s = cmd(name, help_text)
        s.add_argument('--cached', action='store_true', help='use the local ledger only')
        s.add_argument('--account')
        s.add_argument('--tag')
        if name == 'slots':
            s.add_argument('--quota', action='store_true')
            s.add_argument('--details', action='store_true', help='explicitly request pool details (already included by default)')
        else:
            s.add_argument('--compute', choices=['cpu', 'gpu'])
            s.add_argument('--submitted-by')
            s.add_argument('--phase')
            s.add_argument('--since')
            s.add_argument('--until')
            s.add_argument('--limit', type=int, default=10000 if name == 'stats' else 10)
            s.add_argument('--group-by', choices=['account', 'user', 'compute', 'tag', 'day'],
                           default='account' if name == 'stats' else None)
            s.add_argument('--format', choices=['text', 'json', 'csv', 'markdown'], default='text')

    s = cmd('status', 'inspect one run')
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument('run_id', nargs='?')
    g.add_argument('--key')
    s.add_argument('--cached', action='store_true')

    rf = cmd('refresh', 'reconcile outstanding runs')
    rf.add_argument('run_id', nargs='?')
    rf.add_argument('--account')
    rf.add_argument('--tag')
    rf.add_argument('--max-queue-seconds', type=int)
    rf.add_argument('--resubmit-on-queue-timeout', action='store_true')
    rf.add_argument('--max-queue-retries', type=int, default=2)

    cn = cmd('cancel', 'cancel an active tracked run on Kaggle and release its slot')
    cng = cn.add_mutually_exclusive_group(required=True)
    cng.add_argument('run_id', nargs='?')
    cng.add_argument('--key')
    cn.add_argument('--reason', default='operator cancel')
    cn.add_argument('--resubmit', action='store_true', help='resubmit immediately on the freed slot')

    wt = cmd('watch', 'watch active runs, auto-cancelling past queue timeout and resubmitting on same slot')
    wt.add_argument('run_id', nargs='?')
    wt.add_argument('--key')
    wt.add_argument('--all', action='store_true', dest='all_runs')
    wt.add_argument('--account')
    wt.add_argument('--tag')
    wt.add_argument('--interval', type=float, default=15.0)
    wt.add_argument('--queue-timeout', type=int, default=300)
    wt.add_argument('--max-queue-retries', type=int, default=2)
    wt.add_argument('--no-resubmit', action='store_true')
    wt.add_argument('--timeout', type=int, default=3600)
    wt.add_argument('--download-out', type=Path)
    wt.add_argument('--download-type', choices=['all', 'logs', 'files'], default='all')
    wt.add_argument('--layout', choices=['flat', 'by-account'], default='flat')
    wt.add_argument('--manifest', action='store_true')
    wt.add_argument('--tail-log', type=int)

    for kind in ('output', 'logs'):
        s = cmd(kind, 'retrieve exact-version ' + kind)
        s.add_argument('run_id')
        s.add_argument('--out', type=Path)

    dl = cmd('download', 'download exact-version log files and output files for one or more runs')
    dl.add_argument('run_ids', nargs='*')
    dl.add_argument('--key', action='append', default=[], dest='keys')
    dl.add_argument('--all', action='store_true', dest='all_runs', help='download matching attributed runs from history')
    dl.add_argument('--account')
    dl.add_argument('--tag')
    dl.add_argument('--submitted-by')
    dl.add_argument('--compute', choices=['cpu', 'gpu'])
    dl.add_argument('--since')
    dl.add_argument('--until')
    dl.add_argument('--limit', type=int)
    dl.add_argument('--type', choices=['all', 'logs', 'files'], default='all', dest='output_type')
    dl.add_argument('--layout', choices=['flat', 'by-account'], default='flat')
    dl.add_argument('--manifest', action='store_true')
    dl.add_argument('--out', type=Path, required=True)

    s = cmd('recover', 'reconcile one run or fence/resume a pool')
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument('run_id', nargs='?')
    target.add_argument('--pause', choices=['cpu', 'gpu', 'all'])
    target.add_argument('--resume', choices=['cpu', 'gpu', 'all'])
    scope = s.add_mutually_exclusive_group()
    scope.add_argument('--account')
    scope.add_argument('--all-accounts', action='store_true')
    s.add_argument('--disposition', choices=['ended-in-ui', 'not-submitted', 'pool-drained'])
    s.add_argument('--evidence')
    s.add_argument('--reason')
    s.add_argument('--fenced-at', help='exact UTC timestamp returned by --pause, required for --resume')
    s.add_argument('--evidence-at', help='time of the operator observation for a run disposition')

    au = cmd('audit', 'inspect fleet routing, quota, throttle, and recovery audit events')
    au.add_argument('--account')
    au.add_argument('--event')
    au.add_argument('--run-id')
    au.add_argument('--since')
    au.add_argument('--until')
    au.add_argument('--limit', type=int, default=50)

    cmd('info', 'offline environment, paths, contracts, and fleet summary for agents')
    dr = cmd('doctor', 'verify runtime, ledger, credentials, and pool health')
    dr.add_argument('--remote', action='store_true', help='also verify credentials remotely against Kaggle')
    sc = cmd('schema', 'emit machine-readable CLI argument and envelope schema')
    sc.add_argument('command', nargs='?', help='optional subcommand name')

    ldg = cmd('ledger', 'maintain the local SQLite and lock store')
    ldg_subs = ldg.add_subparsers(dest='ledger_op', required=True)
    ldg_gc = ldg_subs.add_parser('gc', help='remove stale dispatch lock files for terminal runs')
    ldg_gc.add_argument('--json', action='store_true', help='emit a JSON envelope')
    ldg_gc.add_argument('--env-file', type=Path, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    ldg_gc.add_argument('--dry-run', action='store_true')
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
    info = {'account_id': account['account_id'], 'username': account['username']}
    if account.get('alias'):
        info['alias'] = account['alias']
    return info


def run_view(run, *, failed_over_from=None):
    # Report only operational fields, never local snapshot contents or caller keys.
    fields = ('run_id', 'account_id', 'username', 'account_alias', 'source_name', 'kind', 'compute',
              'sha256', 'phase', 'revision', 'expected_slug', 'ref', 'url', 'version',
              'kernel_id', 'created_at', 'dispatched_at', 'accepted_at', 'queued_since', 'status',
              'raw_status', 'observed_at', 'read_error', 'read_error_at', 'code',
              'mismatch', 'started_at', 'ended_at', 'duration_seconds', 'timing_provenance',
              'timeout_seconds', 'disposition', 'cancel_reason', 'cancel_method')
    row = {k: run.get(k) for k in fields}
    row.update(provider_url=run.get('provider_url'), attributed_at=row['accepted_at'],
               provider_accepted_at=None, timing_provenance='no_exact_execution_endpoints',
               observation_freshness=('stale_after_read_error' if row['read_error_at'] else
                                      'last_known' if row['observed_at'] else 'never_observed'))
    if row['ref'] and row['version'] and row['accepted_at']:
        row['url'] = 'https://www.kaggle.com/code/' + row['ref']
    meta = run.get('metadata') or {}
    row.update(visibility='private' if meta.get('is_private') is True else 'public',
               api_dataset=run.get('api_dataset'), visibility_verified=run.get('visibility_verified'))
    row.update(accelerator=meta.get('machine_shape'), datasets=meta.get('dataset_sources', []),
               models=meta.get('model_sources', []), artifacts=run.get('artifacts', {}),
               routing={'mode': run.get('routing_mode') or 'auto',
                        'attempt_index': run.get('attempt_index') or 1,
                        'intent_group_id': run.get('intent_group_id'),
                        'submitted_by': run.get('submitted_by'),
                        **({'failed_over_from': failed_over_from} if failed_over_from else {})})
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


def _finalize_watch(args, store, eng, w, result):
    if w['timed_out']:
        return
    dl_out = getattr(args, 'download_out', None)
    tail_n = getattr(args, 'tail_log', None)
    if tail_n is not None and (type(tail_n) is not int or tail_n < 0):
        invalid('Tail lines must be a non-negative integer.')
    downloadable = [r for r in w['runs'] if r.get('version') and r.get('status') != 'CANCELLED']
    dl_errors = []
    if dl_out is not None and downloadable:
        dl_res = eng.download_fleet(
            downloadable, dl_out, kind=args.download_type,
            layout=args.layout, write_manifest=args.manifest,
        )
        dl_errors = dl_res.pop('errors', [])
        result['download'] = dl_res
        if dl_errors:
            result.setdefault('errors', []).extend(dl_errors)
            result['partial'] = True
    if tail_n and tail_n > 0 and downloadable:
        from .agent import tail_log_file, tail_log_text
        dl_by_id = {d['run_id']: d for d in (result.get('download') or {}).get('downloads', [])}
        tails = []
        for r in downloadable:
            rid = r['run_id']
            try:
                log_entry = (dl_by_id.get(rid) or {}).get('logs')
                if isinstance(log_entry, dict) and log_entry.get('path') and Path(log_entry['path']).is_file():
                    t = tail_log_file(Path(log_entry['path']), lines=tail_n)
                else:
                    acc = store.account(r['account_id'])
                    ret = eng.retrieve(acc, r, 'logs', destination=None)
                    t = tail_log_text(ret['text'], lines=tail_n)
                t['run_id'] = rid
            except RunnerError as exc:
                t = {'run_id': rid, 'error': exc.code, 'message': exc.message}
            tails.append(t)
        if len(w['runs']) == 1 and tails:
            result['log_tail'] = tails[0]
        elif tails:
            result['log_tails'] = tails
    if dl_errors:
        e = next((err for err in dl_errors if err.get('exit_code') == 3), dl_errors[0])
        raise RunnerError(e.get('code', 'DOWNLOAD_FAILED'), 'Some watch downloads failed; completed files were saved.', 3 if e.get('exit_code') == 3 else 7)


def handle(args, root, adapter_factory, result, *, parser=None, env_map=None):
    op = args.op
    if op == 'schema':
        from .agent import build_schema
        result.update(build_schema(parser or build_parser(), args.command))
        return
    if op in ('validate', 'submit'):
        from .inputs import prepare
        prepared = prepare(args.path, args.compute, args.dataset, args.model, args.timeout_seconds)
        if args.api is not None:
            from .apidata import classify_source, collect_files, known_kaggle_secrets
            kind, value = classify_source(args.api)
            if op == 'submit' and (args.key is None or args.timeout_seconds is None):
                invalid('--api requires --key and --timeout-seconds.')
            if op == 'submit' and args.tag is not None:
                invalid('--tag cannot be combined with --api; use --account to pin the account.')
            if op == 'validate':
                api = {'mode': kind}
                if kind == 'files':  # offline: environment and ~/.kaggle credentials are scanned
                    secrets, credential_files = known_kaggle_secrets([])
                    files, _ = collect_files(value, env_file=getattr(args, 'env_file', None),
                                             secret_values=secrets, credential_files=credential_files)
                    api['files'] = [{'name': f['name'], 'size': f['size']} for f in files]
                else:
                    api['ref'] = '/'.join(value).lower()
                result['input'] = {**{k: v for k, v in prepared.items() if k not in ('body', 'fingerprint')},
                                   'private': True, 'visibility': 'private', 'api': api}
                return
        if op == 'validate':
            result['input'] = {**{k: v for k, v in prepared.items() if k != 'body'}, 'visibility': 'public'}
            return
        if getattr(args, 'tail_log', None) is not None and (type(args.tail_log) is not int or args.tail_log < 0):
            invalid('Tail lines must be a non-negative integer.')
    if root is None:
        root = default_root()
    if op == 'info':
        from .agent import build_info
        result.update(build_info(root, env_file=getattr(args, 'env_file', None), env_map=env_map))
        return
    if op == 'doctor':
        from .agent import run_doctor
        report = run_doctor(root, env_file=getattr(args, 'env_file', None), remote=args.remote, adapter_factory=adapter_factory)
        exit_override = report.pop('exit_code', 0)
        result.update(report)
        if exit_override:
            raise RunnerError('DOCTOR_FAILED', 'Doctor checks found failing runtime, storage, or credential conditions.', exit_override)
        return
    from .store import Store
    store = Store(root)
    if op == 'ledger':
        if args.ledger_op == 'gc':
            result['gc'] = store.gc_locks(dry_run=args.dry_run)
        return
    if op == 'configure':
        account = store.configure(args.owner, args.cpu_limit, args.gpu_limit)
        result['account'] = account_info(account)
        result.update(store.slots(account['account_id']))
        return

    def engine():
        from .operations import Engine
        return Engine(store, adapter_factory)

    if op == 'account':
        aop = args.account_op
        if aop == 'add':
            acc = store.add_account(args.owner, args.alias, args.credential_ref,
                                    cpu_limit=args.cpu_limit, gpu_limit=args.gpu_limit,
                                    priority=args.priority, tags=args.tag)
            if not args.skip_verify:
                try:
                    engine().verify(acc)
                except RunnerError:
                    store.remove_account(acc['account_id'])
                    raise
            result['account'] = account_info(acc)
            result.update(store.fleet_slots(account_ids=[acc['account_id']]))
            return
        if aop == 'list':
            all_accs = store.accounts(tag=args.tag)
            if not all_accs:
                result['accounts'] = []
                return
            if not args.cached:
                engine().refresh_fleet(all_accs)
            result.update(store.fleet_slots(account_ids=[a['account_id'] for a in all_accs]))
            return
        if aop == 'show':
            acc = store.account_by_ref(args.identifier)
            if not args.cached:
                engine().refresh(acc)
            result['account'] = account_info(acc)
            result.update(store.fleet_slots(account_ids=[acc['account_id']]))
            result['events'] = store.audit(account_id=acc['account_id'], limit=10)
            return
        if aop == 'check':
            targets = [store.account_by_ref(args.identifier)] if args.identifier else store.accounts(enabled_only=True)
            if not targets:
                raise RunnerError('NOT_CONFIGURED', 'No enabled accounts configured.', 2)
            checks, check_errors = [], []
            eng = engine()
            for acc in targets:
                try:
                    eng.verify(acc)
                    checks.append({'account_id': acc['account_id'], 'alias': acc['alias'],
                                   'username': acc['username'], 'ok': True, 'code': 'OK'})
                except RunnerError as exc:
                    checks.append({'account_id': acc['account_id'], 'alias': acc['alias'],
                                   'username': acc['username'], 'ok': False, 'code': exc.code, 'error': exc.message})
                    check_errors.append({'account_id': acc['account_id'], 'run_id': None, 'code': exc.code,
                                         'message': exc.message, 'exit_code': exc.exit_code})
            result['account'] = account_info(targets[0]) if len(targets) == 1 else None
            result['checks'] = checks
            result['errors'] = check_errors
            result['partial'] = bool(check_errors)
            if check_errors:
                e = next((x for x in check_errors if x['exit_code'] == 3), check_errors[0])
                raise RunnerError(e['code'], 'One or more account credential checks failed.', e['exit_code'])
            return
        if aop == 'update':
            enabled = True if args.enable else False if args.disable else None
            acc = store.update_account(args.identifier, cpu_limit=args.cpu_limit, gpu_limit=args.gpu_limit,
                                       priority=args.priority, enabled=enabled,
                                       add_tags=args.add_tag, remove_tags=args.remove_tag)
            result['account'] = account_info(acc)
            result.update(store.fleet_slots(account_ids=[acc['account_id']]))
            return
        if aop == 'rotate':
            acc = store.account_by_ref(args.identifier)
            if not args.skip_verify:
                engine().verify({**acc, 'credential_ref': args.credential_ref})
            updated = store.rotate_account(acc['account_id'], args.credential_ref)
            result['account'] = account_info(updated)
            result.update(store.fleet_slots(account_ids=[updated['account_id']]))
            return
        if aop == 'drain':
            acc = store.drain_account(args.identifier, args.reason)
            result['account'] = account_info(acc)
            result.update(store.fleet_slots(account_ids=[acc['account_id']]))
            return
        if aop == 'remove':
            removed = store.remove_account(args.identifier)
            result['account'] = account_info(removed)
            result['removed'] = True
            return
        if aop == 'sync':
            env_path = getattr(args, 'env_file', None)
            if env_path is None:
                invalid('Provide --env-file <path> to sync accounts.')
            from .credentials import discover_env_accounts, load_env_file
            env_map = load_env_file(env_path)
            discovered, skipped = discover_env_accounts(env_map)
            existing_accs = store.accounts()
            by_canonical = {a['username'].lower(): a for a in existing_accs}
            by_alias = {a['alias']: a for a in existing_accs}
            added, existing, failed, sync_errors = [], [], [], []
            eng = None if (args.skip_verify or args.dry_run) else engine()
            env_backup = {k: os.environ.get(k) for k, v in env_map.items() if v}
            try:
                for k, v in env_map.items():
                    if v:
                        os.environ[k] = v
                for item in discovered:
                    canonical = item['owner'].lower()
                    if canonical in by_canonical:
                        cur = by_canonical[canonical]
                        existing.append({'account_id': cur['account_id'], 'owner': cur['username'],
                                         'alias': cur['alias'], 'credential_ref': cur['credential_ref']})
                        continue
                    alias = item['alias']
                    if alias in by_alias:
                        alias = canonical
                    prio = item['priority'] if item['priority'] is not None else args.priority
                    if args.dry_run:
                        added.append({'account_id': None, 'owner': item['owner'], 'alias': alias,
                                      'credential_ref': item['credential_ref'], 'priority': prio,
                                      'tags': list(args.tag), 'verified': False, 'dry_run': True})
                        continue
                    try:
                        acc = store.add_account(
                            item['owner'], alias, item['credential_ref'],
                            cpu_limit=args.cpu_limit, gpu_limit=args.gpu_limit,
                            priority=prio, tags=args.tag,
                        )
                    except RunnerError as exc:
                        failed.append({'slot': item['slot'], 'owner': item['owner'],
                                       'credential_ref': item['credential_ref'], 'code': exc.code, 'error': exc.message})
                        sync_errors.append({'account_id': None, 'run_id': None, 'code': exc.code,
                                            'message': exc.message, 'exit_code': exc.exit_code})
                        continue
                    if not args.skip_verify:
                        try:
                            eng.verify(acc)
                        except RunnerError as exc:
                            store.remove_account(acc['account_id'])
                            failed.append({'slot': item['slot'], 'owner': item['owner'],
                                           'credential_ref': item['credential_ref'], 'code': exc.code, 'error': exc.message})
                            sync_errors.append({'account_id': acc['account_id'], 'run_id': None,
                                                'code': exc.code, 'message': exc.message, 'exit_code': exc.exit_code})
                            continue
                    by_canonical[canonical] = acc
                    by_alias[alias] = acc
                    added.append({'account_id': acc['account_id'], 'owner': acc['username'], 'alias': acc['alias'],
                                  'credential_ref': acc['credential_ref'], 'priority': acc['priority'],
                                  'tags': acc['tags'], 'verified': not args.skip_verify})
            finally:
                for k, prev in env_backup.items():
                    if prev is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = prev
            result['sync'] = {'added': added, 'existing': existing, 'skipped': skipped,
                              'failed': failed, 'dry_run': args.dry_run}
            result['errors'] = sync_errors
            result['partial'] = bool(sync_errors)
            if store.accounts():
                result.update(store.fleet_slots())
            else:
                result['accounts'] = []
            if sync_errors:
                e = next((x for x in sync_errors if x['exit_code'] == 3), sync_errors[0])
                raise RunnerError(e['code'], 'One or more synced accounts failed verification.', e['exit_code'])
            return

    if op == 'api':
        from .apidata import ApiDatasets
        manager = ApiDatasets(store, engine())
        apop = args.api_op
        if apop == 'add':
            result['api_dataset'] = manager.add(args.source, account_ref=args.account, compute=args.compute,
                                                wait_seconds=args.wait_seconds, env_file=getattr(args, 'env_file', None))
        elif apop == 'list':
            result['api_datasets'] = manager.list(account_ref=args.account)
        elif apop == 'check':
            checks, check_errors = manager.check(args.ref, account_ref=args.account)
            result['checks'], result['errors'], result['partial'] = checks, check_errors, bool(check_errors)
            if check_errors:
                order = {10: 0, 9: 1, 3: 2}
                e = min(check_errors, key=lambda x: order.get(x['exit_code'], 2))
                raise RunnerError(e['code'], 'One or more API dataset checks failed.', e['exit_code'])
        elif apop == 'remove':
            result['api_dataset'] = manager.remove(args.ref, account_ref=args.account)
            result['removed'] = True
        return

    if op == 'quota':
        qop = args.quota_op
        if qop == 'set':
            weekly_sec = args.weekly_gpu_hours * 3600.0 if args.weekly_gpu_hours is not None else None
            result['member_quota'] = store.set_member_quota(
                args.member, max_cpu_holds=args.max_cpu, max_gpu_holds=args.max_gpu, weekly_gpu_seconds=weekly_sec)
        elif qop == 'list':
            result['member_quotas'] = store.list_member_quotas()
        elif qop == 'remove':
            result['member_quota'] = store.remove_member_quota(args.member)
        return

    if op == 'audit':
        aid_filter = store.account_by_ref(args.account)['account_id'] if args.account else None
        since, until = utc(args.since), utc(args.until)
        if args.limit < 0 or (since and until and since > until):
            invalid('Invalid audit filter or limit.')
        result['events'] = store.audit(account_id=aid_filter, run_id=args.run_id, event=args.event,
                                       since=since, until=until, limit=args.limit)
        return

    run_id = getattr(args, 'run_id', None)
    run = None
    if op in ('status', 'logs', 'output', 'refresh', 'recover', 'cancel', 'watch') and run_id:
        run = store.get(run_id)
        account = store.account(run['account_id'])
    elif op in ('status', 'cancel', 'watch') and getattr(args, 'key', None) is not None:
        run = store.by_key_any(args.key)
        if not run:
            raise RunnerError('RUN_NOT_FOUND', 'No matching key in the ledger.', 2)
        run_id = run['run_id']
        account = store.account(run['account_id'])
    elif op == 'auth' and getattr(args, 'account', None):
        account = store.account_by_ref(args.account)
    else:
        account = store.account()

    identity = result['account'] = account_info(account)
    aid = identity['account_id']
    if run_id:
        result['run_id'] = run_id

    errors = []
    def read(fn, *params, **kw):
        try:
            return fn(*params, **kw)
        except RunnerError as exc:
            errors.append({'account_id': aid, 'run_id': exc.run_id or run_id, 'code': exc.code,
                           'message': exc.message, 'exit_code': exc.exit_code})
            return None

    if op in ('report', 'list', 'slots', 'status', 'refresh', 'stats'):
        cached = result['cached'] = op == 'list' or getattr(args, 'cached', False)
        if op in ('report', 'list', 'stats'):
            since, until = utc(args.since), utc(args.until)
            if args.limit < 0 or args.limit > 2**63 - 1 or (since and until and since > until):
                invalid('Invalid history range or limit.')
        if op == 'slots' and cached and args.quota:
            invalid('Live quota is incompatible with --cached.')

        if run_id:
            if not cached:
                eng = engine()
                if op == 'refresh' and getattr(args, 'max_queue_seconds', None) is not None:
                    q_actions, q_errs = eng.enforce_queue_timeouts(
                        [account], max_queue_seconds=args.max_queue_seconds,
                        max_retries=args.max_queue_retries, run_id=run_id,
                        resubmit=args.resubmit_on_queue_timeout,
                    )
                    errors.extend(q_errs)
                    result['queue_actions'] = q_actions
                else:
                    errors.extend(read(eng.refresh, account, run_id=run_id) or [])
            if op == 'status':
                result['run'] = run_view(store.get(run_id))
            else:
                result.update(store.slots(aid))
                result['run'] = run_view(store.get(run_id))
        else:
            acct_filter = getattr(args, 'account', None)
            tag_filter = getattr(args, 'tag', None)
            if acct_filter:
                target_accounts = [store.account_by_ref(acct_filter)]
            else:
                target_accounts = store.accounts(tag=tag_filter)
                if not target_accounts:
                    raise RunnerError('NOT_CONFIGURED', 'No matching accounts configured.', 2)
            target_ids = [a['account_id'] for a in target_accounts]
            if len(target_accounts) == 1:
                identity = result['account'] = account_info(target_accounts[0])
            if not cached:
                eng = engine()
                if op == 'refresh' and getattr(args, 'max_queue_seconds', None) is not None:
                    q_actions, q_errs = eng.enforce_queue_timeouts(
                        target_accounts, max_queue_seconds=args.max_queue_seconds,
                        max_retries=args.max_queue_retries,
                        resubmit=args.resubmit_on_queue_timeout,
                    )
                    errors.extend(q_errs)
                    result['queue_actions'] = q_actions
                else:
                    fleet_errs = eng.refresh_fleet(target_accounts)
                    for taid, errs in fleet_errs.items():
                        for err in errs:
                            err.setdefault('account_id', taid)
                            errors.append(err)
            if op == 'slots':
                if args.quota:
                    errored_aids = {e['account_id'] for e in errors}
                    clean_accounts = [a for a in target_accounts if a['account_id'] not in errored_aids]
                    if clean_accounts:
                        qres = eng.quota_fleet(clean_accounts)
                        queried_times = []
                        for qaid, entry in qres.items():
                            if entry['ok']:
                                queried_times.append((entry['data'].get('queried'), entry['data'].get('observed_at')))
                            else:
                                errors.append(entry['error'])
                        if len(target_accounts) == 1 and queried_times:
                            result['quota'] = {'queried': queried_times[0][0], 'observed_at': queried_times[0][1]}
                        elif queried_times:
                            result['quota'] = {'queried_accounts': len(queried_times)}
                result.update(store.fleet_slots(account_ids=target_ids, tag=tag_filter))
            elif op in ('report', 'list', 'stats'):
                rep = store.fleet_report(
                    account_ids=target_ids, tag=tag_filter,
                    submitted_by=getattr(args, 'submitted_by', None),
                    compute=args.compute, phase=getattr(args, 'phase', None),
                    since=since, until=until, limit=args.limit,
                    group_by=getattr(args, 'group_by', None),
                )
                result.update(rep)
                result['runs'] = [run_view(r) for r in result['runs']]
                result['history_filters'] = {
                    'account': acct_filter, 'tag': tag_filter,
                    'submitted_by': getattr(args, 'submitted_by', None),
                    'compute': args.compute, 'phase': getattr(args, 'phase', None),
                    'since': since, 'until': until, 'limit': args.limit,
                    'group_by': getattr(args, 'group_by', None),
                }
            else:
                result.update(store.fleet_slots(account_ids=target_ids, tag=tag_filter))
            by_acct_err = {}
            for issue in errors:
                by_acct_err.setdefault(issue.get('account_id'), []).append(issue)
            for acc_view in result.get('accounts', []):
                acc_view['errors'] = by_acct_err.get(acc_view['account_id'], [])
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
        if args.api is not None:
            # The only private path: verify/create the private API dataset first, then pin the run to its account.
            from .apidata import ApiDatasets, classify_source
            from .inputs import prepare
            kind, _ = classify_source(args.api)
            api_view = ApiDatasets(store, engine()).add(
                args.api, account_ref=args.account, compute=args.compute if kind == 'files' else None,
                env_file=getattr(args, 'env_file', None))
            result['api_dataset'] = api_view
            prepared = prepare(args.path, args.compute, args.dataset, args.model, args.timeout_seconds,
                               private=True, api_dataset=api_view['ref'])
            winner, settled, failed_over = engine().submit_routed(
                prepared, key=args.key, account_ref=api_view['account_id'], strategy=args.strategy,
                failover=False, submitted_by=args.submitted_by,
            )
        else:
            winner, settled, failed_over = engine().submit_routed(
                prepared, key=args.key, account_ref=args.account, tag=args.tag,
                strategy=args.strategy, failover=not args.no_failover, submitted_by=args.submitted_by,
            )
        result['account'] = account_info(winner)
        result.update(run_id=settled['run_id'], run=run_view(settled, failed_over_from=failed_over))
        submission_result(settled)
        if args.watch and settled['phase'] == 'TRACKED':
            eng = engine()
            w = eng.watch(
                [settled['run_id']], poll_interval=args.poll_interval,
                queue_timeout=args.queue_timeout, max_queue_retries=args.max_queue_retries,
                resubmit=not args.no_resubmit,
            )
            final_run = w['runs'][-1]
            result['account'] = account_info(store.account(final_run['account_id']))
            result.update(run_id=final_run['run_id'],
                          run=run_view(final_run, failed_over_from=failed_over),
                          watch={'queue_actions': w['queue_actions'], 'timed_out': w['timed_out']})
            _finalize_watch(args, store, eng, w, result)
            if w['timed_out']:
                raise RunnerError('WATCH_TIMEOUT', 'Watch timeout elapsed before run finished.', 5, run_id=final_run['run_id'])
    elif op == 'cancel':
        if not args.reason or not args.reason.strip():
            invalid('Cancel requires a nonempty --reason.')
        if args.resubmit:
            winner, new_run = engine().resubmit_on_same_slot(
                account, run, reason=args.reason.strip(), routing_mode='manual_resubmit',
            )
            cancelled_row = store.get(run['run_id'])
            result['account'] = account_info(winner)
            result['cancelled_run'] = run_view(cancelled_row)
            result['resubmitted_run'] = run_view(new_run)
            result['run'] = result['resubmitted_run']
            result['run_id'] = new_run['run_id']
            result.update(store.slots(winner['account_id']))
            submission_result(new_run)
        else:
            cancelled_row = engine().cancel(account, run['run_id'], reason=args.reason.strip())
            result['cancelled_run'] = run_view(cancelled_row)
            result['run'] = result['cancelled_run']
            result.update(store.slots(account['account_id']))
    elif op == 'watch':
        has_single = bool(run_id)
        if has_single == bool(args.all_runs):
            invalid('Specify run_id / --key, or pass --all (not both).')
        if has_single and (args.account or args.tag):
            invalid('--account and --tag apply only with --all.')
        if has_single:
            target_ids = [run_id]
        else:
            target_accounts = [store.account_by_ref(args.account)] if args.account else store.accounts(tag=args.tag)
            if not target_accounts:
                raise RunnerError('NOT_CONFIGURED', 'No matching accounts configured.', 2)
            target_ids = []
            for acc in target_accounts:
                target_ids.extend(r['run_id'] for r in store.active(acc['account_id']))
        if not target_ids:
            result['watch'] = {'queue_actions': [], 'timed_out': False, 'runs': []}
            result['runs'] = []
            result.update(store.fleet_slots(account_ids=[a['account_id'] for a in store.accounts(tag=args.tag)] if not args.account else [store.account_by_ref(args.account)['account_id']]))
            return
        eng = engine()
        w = eng.watch(
            target_ids, poll_interval=args.interval, queue_timeout=args.queue_timeout,
            max_queue_retries=args.max_queue_retries, resubmit=not args.no_resubmit, timeout=args.timeout,
        )
        run_views = [run_view(r) for r in w['runs']]
        result['watch'] = {'queue_actions': w['queue_actions'], 'timed_out': w['timed_out'], 'runs': run_views}
        result['runs'] = run_views
        result['errors'] = w['errors']
        result['partial'] = bool(w['errors'])
        if len(w['runs']) == 1:
            result['run'] = run_views[0]
            result['run_id'] = run_views[0]['run_id']
            result['account'] = account_info(store.account(w['runs'][0]['account_id']))
            result.update(store.slots(w['runs'][0]['account_id']))
        else:
            seen_aids = list(dict.fromkeys(r['account_id'] for r in w['runs']))
            result.update(store.fleet_slots(account_ids=seen_aids))
        _finalize_watch(args, store, eng, w, result)
        if w['timed_out']:
            raise RunnerError('WATCH_TIMEOUT', 'Watch timeout elapsed before all runs finished.', 5)
        if w['errors']:
            e = next((x for x in w['errors'] if x.get('exit_code') == 3), w['errors'][0])
            raise RunnerError(e.get('code', 'READ_FAILED'), 'Watch ended with read errors.', 3 if e.get('exit_code') == 3 else 7)
    elif op in ('output', 'logs'):
        result['retrieval'] = engine().retrieve(account, run, op, destination=args.out)
    elif op == 'download':
        explicit = bool(args.run_ids or args.keys)
        filtered = bool(args.all_runs or args.compute or args.account or args.tag or args.submitted_by
                        or args.since or args.until or args.limit is not None)
        if explicit == filtered:
            invalid('Specify run IDs / --key, or use --all / history filters (not both).')
        runs, seen = [], set()
        if explicit:
            for rid in args.run_ids:
                row = store.get(rid)
                if row['run_id'] not in seen:
                    seen.add(row['run_id'])
                    runs.append(row)
            for key in args.keys:
                row = store.by_key_any(key)
                if not row:
                    raise RunnerError('RUN_NOT_FOUND', 'No matching key in the ledger.', 2)
                if row['run_id'] not in seen:
                    seen.add(row['run_id'])
                    runs.append(row)
        else:
            since, until = utc(args.since), utc(args.until)
            limit = (10000 if args.all_runs else 10) if args.limit is None else args.limit
            if limit < 0 or limit > 2**63 - 1 or (since and until and since > until):
                invalid('Invalid history range or limit.')
            acct_ids = [store.account_by_ref(args.account)['account_id']] if args.account else None
            rows = store.fleet_report(account_ids=acct_ids, tag=args.tag, submitted_by=args.submitted_by,
                                      since=since, until=until, compute=args.compute, limit=limit)['runs']
            runs = [r for r in rows if r.get('version')]
        if len(runs) == 1:
            result['run_id'] = runs[0]['run_id']
            result['account'] = account_info(store.account(runs[0]['account_id']))
        dl_result = engine().download_fleet(runs, args.out, kind=args.output_type,
                                            layout=args.layout, write_manifest=args.manifest)
        dl_errors = dl_result.pop('errors')
        result.update(dl_result, partial=bool(dl_errors), errors=dl_errors)
        if dl_errors:
            e = next((err for err in dl_errors if err.get('exit_code') == 3), dl_errors[0])
            raise RunnerError(e.get('code', 'DOWNLOAD_FAILED'), 'Some downloads failed; completed files were saved.', 3 if e.get('exit_code') == 3 else 7)
    elif op == 'recover':
        if args.pause or args.resume:
            if args.disposition:
                invalid('A disposition applies to a run, not a pool.')
            target_accounts = ([store.account_by_ref(args.account)] if args.account
                               else store.accounts() if args.all_accounts else [account])
            if args.pause:
                if not args.reason or args.evidence or args.evidence_at or args.fenced_at:
                    invalid('Pausing requires --reason only.')
                pools = ('cpu', 'gpu') if args.pause == 'all' else (args.pause,)
                batch_at = datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')
                fences = []
                for acc in target_accounts:
                    for pool in pools:
                        stamp = store.fence(acc['account_id'], pool, args.reason, at=batch_at)
                        fences.append({'account_id': acc['account_id'], 'alias': acc['alias'],
                                       'compute': pool, 'paused': True, 'fenced_at': stamp})
                result['recovery'] = fences[0] if len(fences) == 1 else {'fences': fences}
            else:
                if not args.fenced_at or not args.evidence or not args.evidence_at:
                    invalid('Resuming requires --fenced-at, --evidence-at and --evidence.')
                fence_time, observed = utc(args.fenced_at), utc(args.evidence_at)
                if not fence_time < observed <= utc(datetime.now(timezone.utc).isoformat()):
                    invalid('Drainage evidence must be dated after the fence and not in the future.')
                pools = ('cpu', 'gpu') if args.resume == 'all' else (args.resume,)
                resumed = []
                for acc in target_accounts:
                    for pool in pools:
                        store.resume(acc['account_id'], pool, fence_time, f'{observed} {args.evidence} {args.reason or ""}'.strip())
                        resumed.append({'account_id': acc['account_id'], 'alias': acc['alias'],
                                        'compute': pool, 'paused': False})
                result['recovery'] = resumed[0] if len(resumed) == 1 else {'resumed': resumed}
        else:
            if args.account or args.all_accounts:
                invalid('--account and --all-accounts apply only to --pause or --resume.')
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


def _table_rows(data):
    if data.get('groups') is not None:
        cols = ['group', 'total', 'accepted_ever', 'completed', 'failed_execution', 'cancelled', 'rejected',
                'uncertain', 'active', 'failovers', 'rate_limits', 'capacity_rejections']
        return cols, [[g.get(c) for c in cols] for g in data['groups']]
    cols = ['run_id', 'account_alias', 'username', 'compute', 'phase', 'status', 'source_name', 'version', 'created_at']
    return cols, [[r.get(c) for c in cols] for r in data.get('runs', [])]


def _format_csv(data):
    cols, rows = _table_rows(data)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow(cols)
    writer.writerows(rows)
    return buf.getvalue().rstrip('\n')


def _format_markdown(data):
    cols, rows = _table_rows(data)
    lines = ['| ' + ' | '.join(cols) + ' |', '| ' + ' | '.join('---' for _ in cols) + ' |']
    for row in rows:
        lines.append('| ' + ' | '.join('' if v is None else str(v) for v in row) + ' |')
    return '\n'.join(lines)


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
    if len(data.get('accounts', [])) > 1:
        for acc in data['accounts']:
            c, g = acc['pools']['cpu'], acc['pools']['gpu']
            lines.append(f"  account {acc['alias']} ({acc['username']}) enabled={acc['enabled']} draining={acc['draining']} CPU {c['occupied']}/{c['limit']} GPU {g['occupied']}/{g['limit']}")
    for key in ('api_dataset', 'api_datasets', 'package', 'paths', 'fleet_summary', 'env_file_status', 'history_filters', 'history_counts', 'matching_count', 'displayed_count', 'groups', 'sync', 'checks', 'summary', 'gc', 'member_quota', 'member_quotas', 'events', 'queue_actions', 'cancelled_run', 'resubmitted_run', 'run', 'runs', 'watch', 'download', 'log_tail', 'log_tails', 'recovery', 'retrieval', 'verification', 'input', 'quota', 'next_action', 'errors', 'error'):
        if key not in data or data[key] in ([], None):
            continue
        if key == 'runs':
            lines.extend(describe_run(row) for row in data[key])
        elif key in ('run', 'cancelled_run', 'resubmitted_run') or (key == 'recovery' and 'run_id' in data[key]):
            lines.append(describe_run(data[key]))
        else:
            lines.append(key + ': ' + json.dumps(data[key], ensure_ascii=True, default=str))
    if data.get('operation') == 'download' and 'summary' in data:
        lines.append(f"destination: {data.get('destination')} (type={data.get('output_type')}, layout={data.get('layout')})")
        if data.get('logs_dir'):
            lines.append(f"logs_dir: {data['logs_dir']}")
        if data.get('outputs_dir'):
            lines.append(f"outputs_dir: {data['outputs_dir']}")
        lines.append('summary: ' + json.dumps(data['summary'], ensure_ascii=True))
        for item in data.get('downloads', []):
            lines.append(f"  {item['run_id']}  {item.get('account_alias')}  {item.get('source_name')}  v{item.get('version')}  logs={'ok' if item.get('logs') else 'none'}  outputs={'ok' if item.get('outputs') else 'none'}")
    return '\n'.join(lines)


def main(argv=None, *, root=None, adapter_factory=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    result = {'schema_version': 1, 'operation': None, 'account': None, 'run_id': None,
              'success': False, 'reason_code': 'OK'}
    exit_code = 0
    fmt = 'text'
    env_backup = None
    try:
        parser = build_parser()
        choices = parser._subparsers._group_actions[0].choices
        for tok in argv:
            if not tok.startswith('-') and tok in choices:
                result['operation'] = tok
                break
        args = parser.parse_args(argv)
        result['operation'] = args.op
        fmt = getattr(args, 'format', 'text') or 'text'
        env_path = getattr(args, 'env_file', None)
        env_map = None
        if env_path is not None:
            from .credentials import load_env_file
            env_map = load_env_file(env_path)
            env_backup = {k: os.environ.get(k) for k, v in env_map.items() if v}
            for k, v in env_map.items():
                if v:
                    os.environ[k] = v
        handle(args, root, adapter_factory, result, parser=parser, env_map=env_map)
        result['success'] = True
    except SystemExit as exc:  # argparse --help
        return int(exc.code or 0)
    except RunnerError as exc:
        result.update(reason_code=exc.code, error=exc.message, run_id=exc.run_id or result.get('run_id'))
        exit_code = exc.exit_code
    except Exception:  # Keep the envelope; never echo raw provider/storage text.
        result.update(reason_code='INTERNAL_ERROR', error='Unexpected internal failure; ledger state preserved.')
        exit_code = 1
    finally:
        if env_backup is not None:
            for k, prev in env_backup.items():
                if prev is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = prev
    from .agent import suggest_next_action
    hint = suggest_next_action(result, exit_code)
    if hint is not None:
        result['next_action'] = hint
    result['generated_at'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    if '--json' in argv or fmt == 'json':
        print(json.dumps(result, ensure_ascii=True, default=str))
    elif fmt == 'csv' and exit_code == 0 and result.get('operation') in ('report', 'list', 'stats'):
        print(_format_csv(result))
    elif fmt == 'markdown' and exit_code == 0 and result.get('operation') in ('report', 'list', 'stats'):
        print(_format_markdown(result))
    else:
        print(human(result))
    return exit_code
