"""Agent-native self-discovery, diagnostics, CLI schema introspection, bounded log tails, and hints."""
from __future__ import annotations

import argparse
from contextlib import closing
from importlib import metadata
import os
from pathlib import Path
import platform
import sqlite3
import sys

from .credentials import discover_env_accounts, load_env_file, resolve_credential
from .errors import RunnerError
from .store import SCHEMA_VERSION, Store, _no_links


EXIT_CODES = {
    '0': 'Success',
    '1': 'INTERNAL_ERROR (unexpected failure; ledger preserved)',
    '2': 'Invalid arguments, input, configuration, filter, or identifier',
    '3': 'Authentication, permission, or account/run identity mismatch (never retry blindly)',
    '4': 'Capacity or GPU quota exhausted (local or provider)',
    '5': 'Lock busy, key conflict, paused pool, un-cancellable state, or watch timeout',
    '6': 'UNCERTAIN or unattributed remote outcome (STOP and run kgr recover)',
    '7': 'Rate limit, remote read/delete failure, or download failure',
    '9': 'Accepted with provider-reported CONTRACT_MISMATCH, or an API-key dataset that is not private (rotate keys)',
    '10': 'Local storage root, lock, snapshot, or SQLite ledger integrity failure',
}

CONTRACTS = {
    'default_visibility': 'public',
    'private_only_via': 'kgr submit --api <files|dataset-url> --key K --timeout-seconds N',
    'internet_enabled': True,
    'default_queue_timeout_seconds': 300,
    'cancel_method': 'delete_kernel',
    'idempotency_flag': '--key',
    'env_file_flag': '--env-file',
    'safe_retry_exits': [4, 5, 7],
    'never_retry_exits': [3, 6, 9, 10],
    'api_datasets_private_only': True,
    'api_dataset_command': 'kgr api add <files|dataset-url>',
}


def _pkg_version(dist_name: str, fallback: str | None = None) -> str | None:
    try:
        return metadata.version(dist_name)
    except metadata.PackageNotFoundError:
        return fallback


def tail_log_text(text: str, *, lines: int = 80, max_bytes: int = 16384, path: str | Path | None = None) -> dict:
    """Return bounded log tail (capped by line count and UTF-8 byte budget) safe for LLM context windows."""
    if type(lines) is not int or lines < 0:
        raise RunnerError('INVALID_INPUT', 'Tail line count must be a non-negative integer.', 2)
    raw_lines = text.splitlines()
    selected = raw_lines[-lines:] if lines > 0 else []
    joined = '\n'.join(selected)
    if selected and text.endswith('\n'):
        joined += '\n'
    encoded = joined.encode('utf-8')
    truncated = len(selected) < len(raw_lines)
    if len(encoded) > max_bytes:
        truncated = True
        encoded = encoded[-max_bytes:]
        joined = encoded.decode('utf-8', errors='ignore')
        if '\n' in joined:
            joined = joined.split('\n', 1)[1]
    return {
        'path': str(path) if path is not None else None,
        'lines_requested': lines,
        'lines_returned': len(joined.splitlines()) if joined else 0,
        'truncated': truncated,
        'bytes': len(joined.encode('utf-8')),
        'text': joined,
    }


def tail_log_file(path: Path, *, lines: int = 80, max_bytes: int = 16384) -> dict:
    p = Path(path)
    try:
        text = p.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        raise RunnerError('LOG_READ_FAILED', 'Unable to read downloaded log file.', 7) from exc
    return tail_log_text(text, lines=lines, max_bytes=max_bytes, path=p)


def build_info(root: Path, *, env_file: Path | None = None, env_map: dict[str, str] | None = None) -> dict:
    """Offline single-call environment and ledger discovery without initializing an absent ledger."""
    root = Path(root).absolute()
    db_path = root / 'ledger.sqlite3'
    marker = root / 'installation.id'
    initialized = db_path.is_file() and marker.is_file()

    registered_owners: set[str] = set()
    fleet_summary = {
        'accounts_total': 0,
        'accounts_enabled': 0,
        'accounts_draining': 0,
        'aliases': [],
        'tags': [],
        'uncertain_runs': 0,
        'active_holds': 0,
        'fleet_cpu': None,
        'fleet_gpu': None,
        'total_gpu_remaining_seconds': None,
        'earliest_gpu_refresh_at': None,
        'api_datasets': 0,
    }
    if initialized:
        store = Store(root)
        accs = store.accounts()
        registered_owners = {a['username'].lower() for a in accs}
        tags = sorted({t for a in accs for t in a.get('tags', [])})
        fleet_summary.update(
            accounts_total=len(accs),
            accounts_enabled=sum(1 for a in accs if a['enabled']),
            accounts_draining=sum(1 for a in accs if a['draining']),
            aliases=[a['alias'] for a in accs],
            tags=tags,
            api_datasets=sum(1 for d in store.api_datasets() if d['state'] == 'READY'),
        )
        if accs:
            slots = store.fleet_slots()
            counts = store.fleet_report(limit=0)['history_counts']
            fleet_summary.update(
                uncertain_runs=counts.get('uncertain', 0),
                active_holds=slots['fleet_total']['held'],
                fleet_cpu=slots['fleet_cpu'],
                fleet_gpu=slots['fleet_gpu'],
                total_gpu_remaining_seconds=slots['total_gpu_remaining_seconds'],
                earliest_gpu_refresh_at=slots['earliest_gpu_refresh_at'],
            )

    if env_file is not None:
        parsed = env_map if env_map is not None else load_env_file(env_file)
        discovered, skipped = discover_env_accounts(parsed)
        env_status = {
            'provided': True,
            'discovered_slots': [
                {
                    'slot': item['slot'],
                    'owner': item['owner'],
                    'alias': item['alias'],
                    'credential_ref': item['credential_ref'],
                    'registered': item['owner'].lower() in registered_owners,
                }
                for item in discovered
            ],
            'skipped_slots': skipped,
        }
    else:
        env_status = {'provided': False}

    return {
        'package': {
            'name': 'kaggle-cli-runner',
            'version': _pkg_version('kaggle-cli-runner', '2.2.0'),
            'python': platform.python_version(),
            'kagglesdk': _pkg_version('kagglesdk'),
            'os': os.name,
            'executable': sys.executable,
        },
        'paths': {
            'ledger_root': str(root),
            'ledger_initialized': initialized,
            'schema_version': SCHEMA_VERSION if initialized else None,
            'db_path': str(db_path),
            'locks_dir': str(root / 'locks'),
            'runs_dir': str(root / 'runs'),
            'env_file': str(Path(env_file).absolute()) if env_file is not None else None,
        },
        'fleet_summary': fleet_summary,
        'env_file_status': env_status,
        'contracts': CONTRACTS,
        'exit_codes': EXIT_CODES,
    }


def run_doctor(root: Path, *, env_file: Path | None = None, remote: bool = False, adapter_factory=None) -> dict:
    """Run non-destructive environment, ledger, credential, and pool health checks."""
    root = Path(root).absolute()
    checks: list[dict] = []

    def add(cid: str, status: str, detail: str, remediation: str | None = None) -> None:
        checks.append({'id': cid, 'status': status, 'detail': detail, 'remediation_cmd': remediation})

    py_ok = sys.version_info >= (3, 11)
    add('runtime.python', 'pass' if py_ok else 'fail', f'Python {platform.python_version()}',
        None if py_ok else 'Use Python 3.11 or newer.')

    sdk_ver = _pkg_version('kagglesdk')
    if sdk_ver == '0.1.38':
        add('runtime.kagglesdk', 'pass', 'kagglesdk==0.1.38')
    elif sdk_ver:
        add('runtime.kagglesdk', 'warn', f'kagglesdk=={sdk_ver} (tested target is 0.1.38)',
            'pip install "kagglesdk==0.1.38"')
    else:
        add('runtime.kagglesdk', 'fail', 'kagglesdk is not installed', 'pip install "kagglesdk==0.1.38"')

    storage_fail = False
    cred_fail = False
    try:
        _no_links(root)
        root_exists = root.exists()
        if not root_exists:
            add('storage.root', 'warn', f'State root does not exist yet: {root}',
                'kgr account sync --env-file .env --json')
        elif not root.is_dir():
            storage_fail = True
            add('storage.root', 'fail', f'State root is not a directory: {root}')
        else:
            add('storage.root', 'pass', f'Valid directory without symlinks: {root}')
    except RunnerError as exc:
        storage_fail = True
        root_exists = False
        add('storage.root', 'fail', exc.message)

    db_path = root / 'ledger.sqlite3'
    marker = root / 'installation.id'
    store: Store | None = None
    if root_exists and (db_path.exists() or marker.exists()):
        try:
            store = Store(root)
            with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
                qc = db.execute('PRAGMA quick_check').fetchone()[0]
                ver = db.execute('SELECT schema_version FROM installation').fetchone()[0]
            if qc == 'ok' and ver == SCHEMA_VERSION:
                add('storage.sqlite', 'pass', f'SQLite quick_check ok (schema_version={SCHEMA_VERSION})')
            else:
                storage_fail = True
                add('storage.sqlite', 'fail', f'Unexpected ledger state (quick_check={qc}, schema={ver})')
        except (RunnerError, sqlite3.DatabaseError, OSError) as exc:
            storage_fail = True
            add('storage.sqlite', 'fail', str(exc))
    else:
        add('storage.sqlite', 'warn', 'Ledger not initialized yet (read-only check; nothing created)',
            'kgr account sync --env-file .env --json')

    accs = store.accounts() if store is not None else []
    enabled_accs = [a for a in accs if a['enabled']]
    if not store:
        pass
    elif not enabled_accs:
        add('accounts.registry', 'warn', f'{len(accs)} configured account(s), 0 enabled',
            'kgr account sync --env-file .env --json' if not accs else 'kgr account update <alias> --enable')
    else:
        add('accounts.registry', 'pass',
            f'{len(enabled_accs)}/{len(accs)} account(s) enabled ({", ".join(a["alias"] for a in enabled_accs)})')

    if store is not None and enabled_accs:
        missing = []
        for acc in enabled_accs:
            try:
                resolve_credential(acc['credential_ref'])
            except RunnerError as exc:
                missing.append(f"{acc['alias']}:{exc.code}")
        if missing:
            cred_fail = True
            hint_env = f' --env-file {env_file}' if env_file else ' --env-file .env'
            add('accounts.credentials', 'fail', f'Unavailable credential(s): {", ".join(missing)}',
                f'kgr{hint_env} doctor --json')
        elif remote:
            from .operations import Engine
            eng = Engine(store, adapter_factory)
            remote_fail = []
            for acc in enabled_accs:
                try:
                    eng.verify(acc)
                except RunnerError as exc:
                    remote_fail.append(f"{acc['alias']}:{exc.code}")
            if remote_fail:
                cred_fail = True
                add('accounts.credentials', 'fail', f'Remote verify failed: {", ".join(remote_fail)}')
            else:
                add('accounts.credentials', 'pass', f'All {len(enabled_accs)} enabled account tokens verified remotely')
        else:
            add('accounts.credentials', 'pass', f'All {len(enabled_accs)} credential_ref target(s) present locally')

    if store is not None and accs:
        stuck = []
        for acc in accs:
            for row in store.active(acc['account_id']):
                if row['phase'] in ('UNCERTAIN', 'DISPATCHING'):
                    stuck.append(row['run_id'])
        if stuck:
            add('ledger.stuck_runs', 'warn', f'{len(stuck)} run(s) in UNCERTAIN/DISPATCHING',
                f'kgr recover {stuck[0]} --json')
        else:
            add('ledger.stuck_runs', 'pass', 'No runs in UNCERTAIN or DISPATCHING')

        slots = store.fleet_slots()
        issues = []
        for aview in slots['accounts']:
            for cname in ('cpu', 'gpu'):
                if aview['pools'][cname].get('paused'):
                    issues.append(f"{aview['alias']}.{cname}:paused")
            if aview.get('provider_throttle') and aview['provider_throttle'].get('active'):
                issues.append(f"{aview['alias']}:rate_limited")
        if issues:
            add('ledger.pools', 'warn', f'Restricted pool(s): {", ".join(issues)}', 'kgr slots --cached --json')
        else:
            add('ledger.pools', 'pass', f"Fleet open ({slots['fleet_cpu']['local_free']} CPU, {slots['fleet_gpu']['local_free']} GPU free)")

        gc_preview = store.gc_locks(dry_run=True)
        stale_n = len(gc_preview['removed'])
        if stale_n:
            add('ledger.stale_locks', 'warn', f'{stale_n} stale lock file(s) from terminal runs',
                'kgr ledger gc --json')
        else:
            add('ledger.stale_locks', 'pass', 'No stale dispatch lock files')

    counts = {
        'pass': sum(1 for c in checks if c['status'] == 'pass'),
        'warn': sum(1 for c in checks if c['status'] == 'warn'),
        'fail': sum(1 for c in checks if c['status'] == 'fail'),
    }
    counts['healthy'] = counts['fail'] == 0
    exit_code = 10 if storage_fail else (3 if cred_fail else 0)
    return {'checks': checks, 'summary': counts, 'exit_code': exit_code}


def _describe_parser(subparser: argparse.ArgumentParser) -> dict:
    args_spec = []
    subcommands = None
    for act in subparser._actions:
        if isinstance(act, argparse._HelpAction):
            continue
        if isinstance(act, argparse._SubParsersAction):
            subcommands = {name: _describe_parser(sp) for name, sp in act.choices.items()}
            continue
        if act.help == argparse.SUPPRESS:
            continue
        type_name = 'bool' if isinstance(act, argparse._StoreTrueAction) else (
            'path' if act.type is Path else (act.type.__name__ if callable(act.type) else 'str')
        )
        default = None if act.default is argparse.SUPPRESS else (
            str(act.default) if isinstance(act.default, Path) else act.default
        )
        args_spec.append({
            'name': act.dest,
            'flags': list(act.option_strings),
            'positional': not act.option_strings,
            'required': bool(getattr(act, 'required', False)) if act.option_strings else (act.nargs not in ('?', '*')),
            'nargs': act.nargs,
            'repeatable': isinstance(act, argparse._AppendAction),
            'type': type_name,
            'choices': list(act.choices) if act.choices else None,
            'default': default,
            'help': act.help,
        })
    out = {'description': subparser.description or None, 'arguments': args_spec}
    if subcommands is not None:
        out['subcommands'] = subcommands
    return out


def build_schema(parser: argparse.ArgumentParser, command_name: str | None = None) -> dict:
    """Introspect CLI parser into an always-accurate machine-readable schema."""
    sub_action = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    if command_name is not None:
        if command_name not in sub_action.choices:
            raise RunnerError('INVALID_INPUT', f'Unknown command in schema lookup: {command_name}.', 2)
        commands = {command_name: _describe_parser(sub_action.choices[command_name])}
    else:
        commands = {name: _describe_parser(sp) for name, sp in sub_action.choices.items()}
    return {
        'schema': {
            'envelope': {
                'always': ['schema_version', 'operation', 'account', 'run_id', 'success', 'reason_code', 'generated_at'],
                'optional': ['error', 'next_action', 'partial', 'errors'],
            },
            'commands': commands,
            'contracts': CONTRACTS,
            'exit_codes': EXIT_CODES,
        }
    }


def suggest_next_action(result: dict, exit_code: int) -> dict | None:
    """Return a concise machine-actionable next_action hint without guessing or exposing secrets."""
    rid = result.get('run_id')
    code = result.get('reason_code')
    op = result.get('operation')

    if exit_code == 6 or code in ('UNRESOLVED_INTENT', 'NO_VERSION', 'EXACT_VERSION_UNRESOLVED'):
        return {
            'action': 'reconcile',
            'do_not_resubmit': True,
            'retry_allowed': False,
            'command': f'kgr recover {rid} --json' if rid else 'kgr refresh --json',
            'reason': 'Remote outcome is uncertain; reconcile before submitting again.',
        }
    if code in ('SECRET_DATASET_NOT_PRIVATE', 'API_DATASET_EXPOSED', 'VISIBILITY_MISMATCH'):
        return {
            'action': 'rotate_keys',
            'retry_allowed': False,
            'command': 'kgr api list --json',
            'reason': 'A dataset meant to hold API keys was public. Revoke and rotate every key it contained.',
        }
    if code == 'SECRET_DATASET_REQUIRES_API':
        return {'action': 'use_submit_api', 'retry_allowed': True,
                'command': 'kgr submit PATH --api <files|dataset-url> --key K --timeout-seconds N --json',
                'reason': 'API-key datasets may only be attached to private runs.'}
    if code == 'DATASET_NOT_READY':
        return {'action': 'wait_then_check', 'retry_allowed': True, 'command': 'kgr api check --json'}
    if code == 'DATASET_NOT_CREATED':
        return {'action': 'resume_or_remove', 'retry_allowed': False, 'command': 'kgr api list --json',
                'reason': 'Run kgr api add with the same files and --account <alias> to resume, or kgr api remove <ref>.'}
    if code == 'DATASET_FAILED':
        return {'action': 'remove_and_re_add', 'retry_allowed': False, 'command': 'kgr api list --json',
                'reason': 'Kaggle failed to process the dataset; kgr api remove <ref>, then kgr api add again.'}
    if code == 'DATASET_IDENTITY_MISMATCH':
        return {'action': 'stop_and_report', 'retry_allowed': False, 'command': 'kgr api list --json',
                'reason': 'Kaggle returned a different dataset than requested; do not retry, report it.'}
    if code == 'SECRET_DATASET_UNAVAILABLE':
        return {'action': 'check_dataset_access', 'retry_allowed': False, 'command': 'kgr api list --json',
                'reason': 'Use the dataset URL with --account for an account that can read it.'}
    if code in ('LOCAL_CAPACITY', 'CAPACITY_CPU', 'CAPACITY_GPU', 'CAPACITY_GATE'):
        return {'action': 'wait_or_inspect_slots', 'retry_allowed': False, 'command': 'kgr slots --json'}
    if code in ('GPU_QUOTA', 'GPU_QUOTA_EXHAUSTED'):
        return {
            'action': 'wait_for_quota_refresh_or_use_cpu',
            'retry_allowed': False,
            'command': 'kgr slots --quota --json',
            'earliest_refresh_at': result.get('earliest_gpu_refresh_at'),
        }
    if code == 'RATE_LIMIT':
        return {
            'action': 'wait_for_backoff',
            'retry_allowed': True,
            'command': 'kgr slots --cached --json',
            'not_before': (result.get('provider_throttle') or {}).get('not_before'),
        }
    if code in ('TOKEN_REQUIRED', 'AUTH_FAILED', 'PRINCIPAL_MISMATCH', 'NOT_CONFIGURED') or (code == 'DOCTOR_FAILED' and exit_code == 3):
        return {'action': 'diagnose_credentials', 'retry_allowed': False, 'command': 'kgr doctor --env-file .env --json'}
    if exit_code == 10:
        return {'action': 'check_storage_integrity', 'retry_allowed': False, 'command': 'kgr doctor --json'}
    if code == 'WATCH_TIMEOUT':
        return {
            'action': 'resume_watch_or_cancel',
            'retry_allowed': True,
            'command': f'kgr watch {rid} --json' if rid else 'kgr watch --all --json',
        }
    run = result.get('run')
    if exit_code == 0 and isinstance(run, dict):
        r_id = run.get('run_id')
        phase = run.get('phase')
        status = run.get('status')
        if phase == 'TRACKED':
            return {
                'action': 'watch_or_refresh',
                'command': f'kgr watch {r_id} --download-out ./kgr-out --manifest --tail-log 80 --json',
            }
        if phase == 'FINISHED' and status == 'ERROR':
            return {
                'action': 'inspect_log_and_fix',
                'retry_allowed': True,
                'command': f'kgr logs {r_id} --json',
                'reason': 'Remote execution failed cleanly; inspect logs before resubmitting with a new --key.',
            }
        if phase == 'FINISHED' and status == 'COMPLETE' and op in ('status', 'refresh', 'watch') and not result.get('download'):
            return {
                'action': 'download_artifacts',
                'command': f'kgr download {r_id} --layout by-account --manifest --out ./kgr-out --json',
            }
    return None
