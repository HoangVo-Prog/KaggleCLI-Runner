"""Objective-driven orchestration: local desired-state revisions, existing run evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

LOCK = 'local-objective-registry-v5'
AUTOMATIC = {'PREPARE_EXPERIMENT', 'SUBMIT_ATTEMPT', 'OBSERVE_ATTEMPT', 'COLLECT_OUTPUTS', 'COLLECT_LOGS'}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def hash_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()).hexdigest()


def text(value):
    return isinstance(value, str) and bool(value.strip())


def finite(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def integer(value, minimum=1):
    return type(value) is int and value >= minimum


def utc(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.tzinfo is not None, 'Timestamp requires timezone')
    return result


def slug(name):
    return re.sub(r'[^a-z0-9-]+', '-', name.lower()).strip('-')[:50]


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def local_path(root, value):
    require(text(value) and not Path(value).is_absolute(), 'Expected relative path')
    path = (root / value).resolve()
    require(path.is_relative_to(root.resolve()), 'Path escapes objective directory')
    return path


def records(r):
    result = []
    for path in sorted(r.RUNS.glob('*.json')):
        item = json.loads(path.read_text(encoding='utf-8'))
        require(item.get('run_id') == path.stem, 'Invalid run record identity')
        result.append(item)
    return result


def registry(r):
    result = {}
    for folder in sorted((r.DATA / 'objectives').glob('*')):
        previous = None
        for n, path in enumerate(sorted((folder / 'revisions').glob('*.json')), 1):
            item = json.loads(path.read_text(encoding='utf-8'))
            require(path.name == f'{n:08d}.json' and item['revision'] == n and item['id'] == folder.name
                    and item['previous'] == previous, 'Broken objective revision chain')
            previous = hash_json(item)
            result[folder.name] = item
    return result


def inventory_history(runs, entry):
    return sorted((run for run in runs if run.get('experiment_id') == entry['id'] or
                   str(run.get('experiment_config', '')).casefold() == entry['config'].casefold() or
                   str(run.get('experiment_name', '')).strip().casefold() == entry['name'].casefold()),
                  key=lambda x: (x.get('created_at', ''), x['run_id']))


def read_contract(r, path):
    path = Path(path).resolve()
    doc = tomllib.loads(path.read_text(encoding='utf-8'))
    hash_json(doc)
    m, src, protocol, auth = (doc.get(k, {}) for k in ('objective', 'source', 'protocol', 'authorization'))
    ident = m.get('id', '')
    require(isinstance(ident, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{1,79}', ident), 'Invalid objective ID')
    require(path == (r.DATA / 'objectives' / ident / 'objective.toml').resolve(), 'Use objectives/ID/objective.toml')
    require(type(m.get('schema_version')) is int and m['schema_version'] == 5 and integer(m.get('revision')), 'Invalid schema/revision')
    require(text(m.get('request')) and text(m.get('description')) and text(m.get('created_at')), 'Missing objective identity/intent')
    utc(m['created_at'])
    require(r.sanitize(json.dumps(doc, ensure_ascii=False)) == json.dumps(doc, ensure_ascii=False), 'Redact possible secrets')
    snapshot = local_path(path.parent, src.get('snapshot'))
    require(text(src.get('origin')) and text(src.get('revision')) and snapshot.is_file() and r.digest(snapshot) == src.get('sha256'), 'Invalid source provenance/hash')
    if src.get('repository_url'):
        require(re.fullmatch(r'[0-9a-f]{40}', src['revision']), 'Pin full source Git commit')
    criteria = doc.get('validation', {}).get('criteria')
    for value in (protocol.get('invariants'), protocol.get('allowed_technical_changes'), criteria):
        require(isinstance(value, list) and value and all(text(v) for v in value), 'Missing scientific protocol/criteria')
    require(auth.get('status') in ('pending', 'approved'), 'Invalid authorization status')
    if auth.get('shared_gpu_device_hours') is not None:
        require(finite(auth['shared_gpu_device_hours']), 'Shared GPU cap must be positive and finite')
    if auth['status'] == 'approved':
        require(integer(auth.get('revision')) and text(auth.get('approval_reference')) and text(auth.get('approved_at'))
                and type(auth.get('scientific_changes')) is bool, 'Missing explicit authorization provenance')
        utc(auth['approved_at'])
    items = doc.get('experiments')
    require(isinstance(items, list) and items, 'Empty required inventory')
    entries = []
    for item in items:
        require(isinstance(item, dict) and not item.get('dependencies') and not item.get('depends_on'), 'Only independent experiments supported')
        config_path = local_path(path.parent, item.get('config'))
        _, config = r.read_experiment(config_path)
        e = config['experiment']
        notebook = Path(e['notebook'])
        require(notebook.resolve().is_relative_to(path.parent) and notebook.resolve() != snapshot, 'Variant must be inside objective and separate from original snapshot')
        require(text(item.get('condition')) and isinstance(item.get('requested'), dict) and item['requested'] and
                isinstance(item.get('estimated'), dict) and item['estimated'], 'Missing condition/requested/estimated resources')
        require(integer(item.get('max_attempts')) and integer(item.get('observation_retry_limit'), 0), 'Finite retry limits required')
        outputs = e.get('expected_outputs', [])
        require(isinstance(outputs, list) and outputs and all(text(x) and not Path(x).is_absolute() and '..' not in re.split(r'[/\\]', x) and ':' not in x for x in outputs), 'Require safe output names')
        require(len(outputs) == len(set(outputs)), 'Duplicate expected output names')
        resources = {'compute': e.get('compute', 'cpu'), 'internet': e.get('internet', False),
                     'visibility': e.get('visibility', 'private'), 'runtime_limit_seconds': e.get('runtime_limit_seconds'),
                     'queue_timeout_seconds': e.get('queue_timeout_seconds', e.get('runtime_limit_seconds')),
                     'queue_retry_limit': e.get('queue_retry_limit', 3),
                     'datasets': [x['url'] for x in config.get('datasets', [])], 'models': [x['url'] for x in config.get('models', [])]}
        if resources['compute'] == 'gpu':
            resources.update(gpu_type=e.get('gpu_type'), gpu_device_count=e.get('gpu_device_count'), gpu_budget_device_hours=e.get('gpu_budget_device_hours'))
        if auth['status'] == 'approved':
            require(hash_json(item.get('authorized')) == hash_json(resources) and integer(resources['runtime_limit_seconds']), 'Execution settings exceed or differ from authorization')
            if resources['compute'] == 'gpu':
                require(finite(resources['gpu_budget_device_hours']), 'Explicit individual GPU cap required')
        shared = auth.get('shared_gpu_device_hours')
        if e.get('gpu_budget_task_id') or (shared is not None and resources['compute'] == 'gpu'):
            require(finite(shared) and e.get('gpu_budget_task_id') == ident, 'Shared cap must use stable objective ID')
        entries.append({'id': r.experiment_identity(config_path), 'name': e['name'], 'slug': slug(e['name']), 'config': str(config_path),
                        'settings': r.digest_experiment_settings(config_path), 'notebook': r.digest(notebook), 'resources': resources,
                        'science': hash_json([src, protocol, criteria, item['condition'], outputs]),
                        'environment': hash_json({k:v for k,v in resources.items() if k not in ('gpu_budget_device_hours','runtime_limit_seconds','queue_timeout_seconds','queue_retry_limit')}),
                        'max_attempts': item['max_attempts'], 'observation_retry_limit': item['observation_retry_limit'],
                        'legacy_attempts': item.get('legacy_attempts', []), 'repair': item.get('repair')})
    for k in ('id', 'slug', 'config'):
        require(all(e[k] for e in entries) and len({e[k].casefold() for e in entries}) == len(entries), 'Duplicate/invalid experiment ' + k)
    return {'id': ident, 'revision': m['revision'], 'manifest': str(path), 'document': doc, 'entries': entries}


def repair_ok(entry, run):
    repair = entry.get('repair') or {}
    return bool(repair.get('previous_run_id') == run['run_id'] and repair.get('old_sha256') == run.get('notebook_sha256') and
                repair.get('new_sha256') == entry['notebook'] and all(text(repair.get(k)) for k in
                ('root_cause','description','invariants_affected','verification','uncertainty')) and
                isinstance(repair.get('modified_files'), list) and repair['modified_files'] and all(text(v) for v in repair['modified_files']))


def register(r, path):
    new = read_contract(r, path)
    reg = registry(r)
    old = reg.get(new['id'])
    require(new['revision'] == (old['revision'] + 1 if old else 1), 'Revision must advance exactly once')
    entries = {e['id']:e for e in new['entries']}
    runs = records(r)
    if old:
        prior = {e['id']:e for e in old['entries']}
        require(set(prior) <= set(entries), 'Cannot remove historical required experiment')
        oa, na = old['document']['authorization'], new['document']['authorization']
        require(old['document']['objective']['created_at'] == new['document']['objective']['created_at'], 'Creation timestamp immutable')
        changed = oa != na or set(prior) != set(entries) or any(any(e[k] != entries[i][k] for k in ('resources','max_attempts','observation_retry_limit')) for i,e in prior.items())
        if changed:
            require(integer(na.get('revision')) and na['revision'] > oa.get('revision', 0), 'Authorization revision must advance')
        if oa.get('shared_gpu_device_hours') is not None:
            require(finite(na.get('shared_gpu_device_hours')) and na['shared_gpu_device_hours'] >= oa['shared_gpu_device_hours'], 'Cannot drop historical shared cap')
        for i, before in prior.items():
            after = entries[i]
            require(all(before[k] == after[k] for k in ('name','config','slug')), 'Historical identity/path immutable')
            if before['science'] != after['science']:
                require(na.get('scientific_changes') is True and na.get('revision', 0) > oa.get('revision', 0), 'Scientific change requires new authorization')
            elif before['notebook'] != after['notebook']:
                history = inventory_history(runs, after)
                require(history and repair_ok(after, history[-1]), 'Notebook changes require audited repair of prior attempt')
    for other_id, other in reg.items():
        if other_id != new['id']:
            require(not any(a[k].casefold() == b[k].casefold() for a in entries.values() for b in other['entries'] for k in ('id','slug','config')), 'Inventory identity collision')
    for entry in entries.values():
        history = inventory_history(runs, entry)
        legacy = [x for x in history if not x.get('objective_binding')]
        require(isinstance(entry['legacy_attempts'], list) and set(entry['legacy_attempts']) == {x['run_id'] for x in legacy}, 'Explicitly list every legacy attempt; preserve historical accounting')
        # A first V5 registration has no prior revision against which to check
        # notebook drift.  Still bind the proposed current notebook to the
        # latest historical execution, or require the same audited repair
        # record used for later V5 revisions.  Otherwise migration could
        # silently adopt an unexplained notebook change as the original run.
        if history and history[-1].get('notebook_sha256') != entry['notebook']:
            require(repair_ok(entry, history[-1]), 'Latest historical attempt notebook differs; reconcile it with an audited repair before migration')
        for run in history:
            require(run.get('experiment_id') == entry['id'], 'Conflicting historical identity')
            require(not run.get('objective_binding') or run['objective_binding']['objective_id'] == new['id'], 'Attempt belongs to another objective')
            if run.get('compute') == 'gpu':
                previous_task = (run.get('gpu_budget_authorization') or {}).get('task_id')
                shared = new['document']['authorization'].get('shared_gpu_device_hours')
                require((previous_task == new['id'] and shared) or (not previous_task and shared is None), 'Shared budget history requires audited migration; do not reset')
    new['previous'] = hash_json(old) if old else None
    destination = Path(new['manifest']).parent / 'revisions' / f"{new['revision']:08d}.json"
    require(not destination.exists(), 'Revision already registered')
    atomic_json(destination, new)
    return new


def current(r, ident):
    entry = registry(r).get(ident)
    require(entry is not None, 'Objective not registered')
    actual = read_contract(r, entry['manifest'])
    require(all(entry[k] == v for k,v in actual.items()), 'Manifest/config/source drift; register a revision')
    return entry


def binding(record, entry):
    return {'objective_id':record['id'], 'revision':record['revision'], 'contract_hash':hash_json(record),
            'experiment_id':entry['id'], 'science':entry['science'], 'environment':entry['environment'],
            'settings':entry['settings'], 'notebook':entry['notebook'], 'repair':entry['repair'], 'source':record['document']['source']}


def guard_legacy(r, args):
    entries = [e for o in registry(r).values() for e in o['entries']]
    if not entries:
        return
    if args.command == 'prepare-experiment':
        path, config = r.read_experiment(Path(args.config))
        require(not any(e['config'].casefold() == str(path).casefold() or e['slug'] == slug(config['experiment']['name']) for e in entries), 'Use objective step for managed experiment')
    elif args.command == 'prepare':
        require(not any(e['slug'] == args.kernel.rsplit('/',1)[-1].casefold() for e in entries), 'Managed kernel: use objective step')
    elif args.command in ('submit','validate'):
        run = r.load(args.run_id)
        require(not run.get('objective_binding') and not any(e['id'] == run.get('experiment_id') or e['slug'] == str(run.get('kernel','')).rsplit('/',1)[-1].casefold() for e in entries), 'Managed attempt: use objective step or attest')


def last(run, operation):
    return next((x for x in reversed(run.get('observations', [])) if x.get('operation') == operation), None)


def verified(run, obs):
    return bool(obs and run.get('version') is not None and run.get('kernel') and
                obs.get('remote_identity') == {'kernel':run['kernel'],'version':run['version']} and
                obs.get('result',{}).get('exit_code') == 0 and not obs.get('result',{}).get('timed_out'))


def remote_state(r, run):
    obs = next((x for x in reversed(run.get('observations', [])) if x.get('operation') == 'status' and
                verified(run,x) and x.get('status')), None)
    return r.normalized_remote_state(obs['status']) if obs else 'unknown'


def applicable(record, entry, run):
    b = run.get('objective_binding') or {}
    return b.get('objective_id') == record['id'] and b.get('experiment_id') == entry['id'] and b.get('science') == entry['science']


def output_ok(r, run):
    obs = last(run,'output')
    return bool(verified(run,obs) and obs.get('output_path') == run.get('outputs') and r.output_observation_is_current(run,obs))


def logs_ok(r, run):
    log = last(run,'logs')
    return r.logs_have_content(run,last(run,'output') if output_ok(r,run) else None,log if verified(run,log) else None)


def checked_artifact(r, run, obs, name):
    if not verified(run,obs) or not obs.get('output_path') or not text(name):
        return None
    root = Path(obs['output_path']).resolve()
    path = (root / name).resolve()
    if not root.is_relative_to((r.DATA/'outputs'/run['run_id']).resolve()) or not path.is_relative_to(root):
        return None
    file = next((f for f in obs.get('files',[]) if f.get('path') == name),None)
    if file and path.is_file() and path.stat().st_size > 0 and path.stat().st_size == file.get('size_bytes') and r.digest(path) == file.get('sha256'):
        return path
    return None


def start(r, run):
    for obs in run.get('observations',[]):
        if not verified(run,obs):
            continue
        if obs.get('operation') == 'status' and obs.get('status') == 'KernelWorkerStatus.RUNNING':
            return {'run_id':run['run_id'],'kind':'RUNNING','at':obs.get('at')}
        if obs.get('operation') == 'output':
            for file in obs.get('files',[]):
                name = file.get('path','')
                if not name.lower().endswith('.json'):
                    continue
                path = checked_artifact(r,run,obs,name)
                if path:
                    try:
                        data = json.loads(path.read_text(encoding='utf-8'))
                        if (isinstance(data,dict) and data.get('run_id') == run['run_id'] and data.get('kernel') == run['kernel'] and
                            data.get('version') == run['version'] and text(data.get('execution_start_at')) and utc(data['execution_start_at']) >= utc(run['created_at'])):
                            return {'run_id':run['run_id'],'kind':'execution_artifact','path':str(path)}
                    except (OSError,ValueError,TypeError):
                        pass
            for a in run.get('objective_start_attestations',[]):
                if a.get('observation_hash') == hash_json(obs):
                    path = checked_artifact(r,run,obs,a.get('file'))
                    if path and r.digest(path) == a.get('sha256') and text(a.get('notes')):
                        return {'run_id':run['run_id'],'kind':'inspected_start_artifact','path':str(path)}
    return None


def validated(r, record, entry, run):
    b, v, a = (run.get(k) or {} for k in ('objective_binding','validation','objective_validation'))
    return bool(applicable(record,entry,run) and b.get('environment') == entry['environment'] and b.get('notebook') == entry['notebook'] and
                remote_state(r,run) == 'completed' and not run.get('errors') and not v.get('unresolved_errors') and v.get('outcome') == 'success' and
                all(v.get(k) is True for k in ('logs_inspected','outputs_inspected','environment_verified')) and v.get('resources_accessible') in (True,'not_applicable') and
                output_ok(r,run) and logs_ok(r,run) and a.get('science') == entry['science'] and a.get('validation_hash') == hash_json(v) and
                a.get('output_hash') == hash_json(last(run,'output')) and a.get('logs_hash') == hash_json(last(run,'logs')) and set(a.get('criteria',{})) == set(record['document']['validation']['criteria']) and
                all(text(x) for x in a.get('criteria',{}).values()))


def failure_count(r, run, operation):
    n = 0
    for obs in reversed(run.get('observations',[])):
        if obs.get('operation') != operation:
            continue
        good = verified(run,obs)
        if operation == 'status':
            good = good and bool(obs.get('status')) and r.normalized_remote_state(obs['status']) != 'unknown'
        elif operation == 'output':
            good = good and obs.get('output_path') == run.get('outputs') and r.output_observation_is_current(run,obs)
        else:
            good = good and r.logs_have_content(run,None,obs)
        if good:
            break
        n += 1
    return n


def budget(r, record, entry, run):
    if entry['resources']['compute'] != 'gpu':
        return {'allowed':True}
    from .account_state import gpu_submission_budget_decision, read_state
    path = r.DATA/'account-state.json'
    state = read_state(path) or {}
    shared = record['document']['authorization'].get('shared_gpu_device_hours')
    if shared is not None and (state.get('gpu_task_budgets',{}).get(record['id']) or {}).get('authorized_device_hours') != shared:
        return {'allowed':False,'reasons':['Register exact approved shared cap via account task-budget set']}
    return gpu_submission_budget_decision(run,path,r.RUNS)


def plan(r, record):
    runs = records(r)
    account = r.DATA/'account-state.json'
    generation = hash_json([record,runs,r.digest(account) if account.exists() else None])
    occupancy = {k:sum(x.get('compute','cpu') == k and x.get('state') != 'prepared' and not r.attempt_is_resolved(x) for x in runs) for k in ('cpu','gpu')}
    reports, actions = [], []
    for e in record['entries']:
        history = inventory_history(runs,e)
        latest = history[-1] if history else None
        active = [x for x in history if not r.attempt_is_resolved(x)]
        conflict = [x for x in runs if x['run_id'] not in {h['run_id'] for h in history} and str(x.get('kernel','')).rsplit('/',1)[-1].casefold() == e['slug']]
        starts = [proof for x in history if applicable(record,e,x) and (proof := start(r,x))]
        done = bool(latest and not active and not conflict and validated(r,record,e,latest))
        reports.append({'experiment_id':e['id'],'name':e['name'],'phase1':bool(starts),'phase1_evidence':starts,'phase2':done,
                        'attempt_count':len(history),'run_id':latest['run_id'] if latest else None,'raw_status':latest.get('latest_remote_status') if latest else None})
        def action(kind, reason, **extra):
            a = {'kind':kind,'reason':reason,'objective_id':record['id'],'revision':record['revision'],'experiment_id':e['id'],
                 'run_id':latest['run_id'] if latest else None,'remote':{'kernel':latest.get('kernel'),'version':latest.get('version')} if latest else None,
                 'evidence':str(r.RUNS/(latest['run_id']+'.json')) if latest else None,'authorization':e['resources'],
                 'output_hash':hash_json(last(latest,'output')) if latest else None,'precondition':generation,**extra}
            a['action_id'] = hash_json(a)
            actions.append(a)
        if conflict or len(active)>1 or (active and active[0] != latest):
            action('RECONCILE_ATTEMPT','Conflicting historical attempts/kernel identity',conflicts=[x['run_id'] for x in conflict+active]); continue
        if active and latest.get('state') != 'prepared':
            if latest.get('version') is None or not latest.get('objective_binding'):
                action('RECONCILE_ATTEMPT','Uncertain or legacy active attempt; never repeat submission')
            elif (latest.get('queue') or {}).get('timeout_reached') and remote_state(r,latest) != 'running':
                action('RECONCILE_ATTEMPT','Queue timeout: verify cancellation identity or continue manual observation')
            elif failure_count(r,latest,'status') > e['observation_retry_limit']:
                action('REPORT_BLOCKER','Observation retry limit exhausted; do not rerun compute')
            else:
                action('OBSERVE_ATTEMPT','Poll exact confirmed version',last_observed=(last(latest,'status') or {}).get('at',''))
            continue
        if done:
            if not starts:
                action('INSPECT_AND_VALIDATE','Provide start artifact through attest --start-only')
            continue
        if latest and not active and applicable(record,e,latest) and remote_state(r,latest) == 'completed' and latest.get('notebook_sha256') == e['notebook'] and latest['objective_binding'].get('environment') == e['environment']:
            if not output_ok(r,latest):
                action('COLLECT_OUTPUTS' if failure_count(r,latest,'output') <= e['observation_retry_limit'] else 'REPORT_BLOCKER','Retrieve exact outputs; never retry compute merely for retrieval'); continue
            if not logs_ok(r,latest):
                action('COLLECT_LOGS' if failure_count(r,latest,'logs') <= e['observation_retry_limit'] else 'REPORT_BLOCKER','Retrieve nonempty logs'); continue
            if (latest.get('validation') or {}).get('outcome') != 'failure':
                action('INSPECT_AND_VALIDATE','Inspect technical evidence and each research criterion'); continue
        if latest and not active and remote_state(r,latest) == 'failed' and not logs_ok(r,latest) and failure_count(r,latest,'logs') <= e['observation_retry_limit']:
            action('COLLECT_LOGS','Retrieve diagnostics before technical repair'); continue
        if record['document']['authorization']['status'] != 'approved':
            action('REQUEST_AUTHORIZATION','Missing explicit authorization'); continue
        if active and latest.get('objective_binding') != binding(record,e):
            action('REPORT_BLOCKER','Stale or legacy preparation: reconcile without pushing'); continue
        if not active and latest:
            if len(history) >= e['max_attempts']:
                action('REPORT_BLOCKER','Cumulative attempt limit exhausted'); continue
            queue = latest.get('queue') or {}
            queue_recovery = queue.get('cancellation_status') == 'acknowledged' and not any(
                item.get('operation') == 'status' and item.get('status') == 'KernelWorkerStatus.RUNNING'
                and verified(latest, item) for item in latest.get('observations', []))
            if queue_recovery:
                retries = max((int((item.get('queue') or {}).get('retry_count', 0)) for item in history), default=0)
                retry_limit = int(queue.get('retry_limit', latest.get('queue_retry_limit', 3)))
                if retries >= retry_limit:
                    action('REPORT_BLOCKER','Queue retry limit exhausted; preserve the attempt and inspect evidence'); continue
                # Queue recovery is an infrastructure retry. It does not imply a
                # notebook or scientific repair; Runner still enforces its own
                # persisted queue retry limit during preparation.
                action('PREPARE_EXPERIMENT','Prepare bounded retry after confirmed queue termination')
                continue
            if latest.get('state') == 'rejected_commit_limit':
                try:
                    waited = (datetime.now(timezone.utc)-utc(latest['submission']['rejection_observed_at'])).total_seconds()
                except (KeyError,ValueError,TypeError):
                    waited = 0
                if waited < 60:
                    action('WAIT_FOR_RESOURCE','Capacity rejection: minimum 60-second backoff'); continue
            elif latest.get('state') != 'superseded_duplicate_preparation' and not repair_ok(e,latest):
                action('DIAGNOSE_AND_REPAIR','Register audited repair referring to latest attempt and hashes'); continue
        compute=e['resources']['compute']
        if compute == 'gpu' and (e['resources'].get('gpu_type'),e['resources'].get('gpu_device_count')) != ('NvidiaTeslaT4',2):
            action('REPORT_BLOCKER','Only T4x2 GPU capacity supported by V5 planner'); continue
        if occupancy[compute] >= (2 if compute=='gpu' else 5):
            action('WAIT_FOR_RESOURCE','Local planning capacity reached'); continue
        if active:
            decision=budget(r,record,e,latest)
            action('SUBMIT_ATTEMPT' if decision.get('allowed') else 'WAIT_FOR_RESOURCE','Existing budget policy decision',budget_decision=decision)
        else:
            action('PREPARE_EXPERIMENT','Prepare authorized attempt without pushing')
    phase1=bool(reports and all(x['phase1'] for x in reports))
    phase2=bool(reports and all(x['phase2'] for x in reports))
    complete=phase1 and phase2 and not actions
    priority={'SUBMIT_ATTEMPT':0,'PREPARE_EXPERIMENT':1,'COLLECT_LOGS':2,'COLLECT_OUTPUTS':2,'OBSERVE_ATTEMPT':3}
    actions.sort(key=lambda x:(priority.get(x['kind'],4),x.get('last_observed',''),x['experiment_id']))
    kinds={x['kind'] for x in actions}
    state='COMPLETED' if complete else 'READY' if kinds & {'PREPARE_EXPERIMENT','SUBMIT_ATTEMPT'} else 'EXECUTING' if kinds & AUTOMATIC else 'AWAITING_AUTHORIZATION' if 'REQUEST_AUTHORIZATION' in kinds else 'VALIDATING' if 'INSPECT_AND_VALIDATE' in kinds else 'AWAITING_AGENT_ACTION' if 'DIAGNOSE_AND_REPAIR' in kinds else 'BLOCKED'
    return {'objective_id':record['id'],'revision':record['revision'],'state':state,'phase1_complete':phase1,'phase2_complete':phase2,'objective_complete':complete,
            'experiments':reports,'actions':actions,'local_occupancy':occupancy,'capacity_scope':'local records only; not guaranteed remote slots'}


def step(r, ident, timeout, action_id=None, execute=False):
    with r.kernel_lock(LOCK):
        record=current(r,ident)
        report=plan(r,record)
        eligible=[a for a in report['actions'] if a['kind'] in AUTOMATIC]
        selected=next((a for a in eligible if a['action_id']==action_id),None) if action_id else (eligible[0] if eligible else None)
        require(not action_id or selected is not None,'Stale or non-executable action')
        if not selected or not execute:
            return {'executed':None,'selected':selected,'progress':report}
        e=next(x for x in record['entries'] if x['id']==selected['experiment_id'])
        kind=selected['kind']
        if kind=='PREPARE_EXPERIMENT':
            result=r.prepare_experiment(argparse.Namespace(config=e['config'],objective_binding=binding(record,e),recovery_note=(e.get('repair') or {}).get('description')))
        elif kind=='SUBMIT_ATTEMPT':
            run=r.load(selected['run_id'])
            require(run.get('objective_binding')==binding(record,e),'Stale attempt binding')
            r.verify_prepared_integrity(run)
            require(budget(r,record,e,run).get('allowed'),'Budget/authorization denied')
            result=r.submit(argparse.Namespace(run_id=run['run_id'],local_timeout=timeout,objective_binding=binding(record,e)))
        else:
            result=r.observe(argparse.Namespace(run_id=selected['run_id'],timeout=timeout,follow=False),{'OBSERVE_ATTEMPT':'status','COLLECT_OUTPUTS':'output','COLLECT_LOGS':'logs'}[kind])
        return {'executed':selected,'run_id':result['run_id'],'progress':plan(r,current(r,ident))}


def attest(r,args):
    record=current(r,args.objective_id)
    run=r.load(args.run_id)
    e=next((x for x in record['entries'] if x['id']==run.get('experiment_id')),None)
    require(e and applicable(record,e,run),'Inapplicable attempt')
    data=json.loads(Path(args.evidence).read_text(encoding='utf-8'))
    require(data.get('run_id')==run['run_id'] and data.get('objective_revision')==record['revision'] and data.get('output_hash')==hash_json(last(run,'output')) and text(data.get('notes')),'Stale/missing inspection evidence')
    if not args.start_only:
        require(any(a['kind']=='INSPECT_AND_VALIDATE' and a['run_id']==run['run_id'] and a['action_id']==data.get('action_id') for a in plan(r,record)['actions']),'Stale validation action')
    if data.get('start_file'):
        obs=last(run,'output')
        path=checked_artifact(r,run,obs,data['start_file'])
        require(path and text(data.get('start_notes')),'Start evidence must be inspected versioned artifact')
        run.setdefault('objective_start_attestations',[]).append({'observation_hash':hash_json(obs),'file':data['start_file'],'sha256':r.digest(path),'notes':r.sanitize(data['start_notes'])})
        r.save(run)
    if args.start_only:
        require(start(r,run),'No trustworthy execution-start evidence')
        return plan(r,record)
    outcome=data.get('outcome')
    require(outcome in ('success','failure'),'Explicit outcome required')
    criteria=data.get('criteria',{})
    flags=('logs_inspected','outputs_inspected','environment_verified')
    if outcome=='success':
        require(set(criteria)==set(record['document']['validation']['criteria']) and all(text(x) for x in criteria.values()),'Research criteria require inspection evidence')
        require(all(data.get(k) is True for k in flags) and output_ok(r,run) and logs_ok(r,run),'Missing technical evidence')
    result=r.validate_run(argparse.Namespace(run_id=run['run_id'],timeout=args.timeout,outcome=outcome,notes=data['notes'],
        logs_inspected=data.get('logs_inspected') is True,outputs_inspected=data.get('outputs_inspected') is True,environment_verified=data.get('environment_verified') is True,
        resources_accessible=data.get('resources_accessible') is True,unresolved_error=[] if outcome=='success' else [data['notes']]))
    if outcome=='success':
        result['objective_validation']={'science':e['science'],'revision':record['revision'],'criteria':{k:r.sanitize(v) for k,v in criteria.items()},
                                       'validation_hash':hash_json(result['validation']),'output_hash':hash_json(last(result,'output')),'logs_hash':hash_json(last(result,'logs'))}
        r.save(result)
    return plan(r,record)


def command(r,args):
    op=args.objective_action
    require(0 < args.timeout <= 900,'Invalid timeout')
    if op in ('step','resume','run'):
        require(1 <= args.max_steps <= 200 and 1 <= args.poll_seconds <= 300,'Invalid loop bounds')
        count=args.max_steps if op=='run' and args.execute else 1
        for i in range(count):
            result=step(r,args.objective_id,args.timeout,args.action_id if i==0 else None,args.execute)
            print(json.dumps(result,ensure_ascii=False),flush=True)
            if not result['executed'] or result['progress']['objective_complete']:
                break
            if result['executed']['kind']=='OBSERVE_ATTEMPT' and i+1<count:
                time.sleep(args.poll_seconds)
        return 0 if result['progress']['objective_complete'] else 2
    with r.kernel_lock(LOCK):
        if op=='register':
            result=register(r,args.manifest)
        elif op=='list':
            result=[{'objective_id':k,'revision':v['revision'],'manifest':v['manifest']} for k,v in registry(r).items()]
        elif op=='attest':
            result=attest(r,args)
        elif op=='abandon-prepared':
            record=registry(r).get(args.objective_id)
            run=r.load(args.run_id)
            require(record and (run.get('objective_binding') or {}).get('objective_id')==record['id'] and run.get('state')=='prepared' and run.get('submission') is None and run.get('version') is None and not run.get('observations') and text(args.reason),'Only a never-submitted managed preparation can be abandoned')
            run['state']='superseded_duplicate_preparation'
            run['abandonment']={'at':r.now(),'reason':r.sanitize(args.reason)}
            r.save(run)
            result={'run_id':run['run_id'],'state':run['state']}
        else:
            record=current(r,args.objective_id)
            result=record if op in ('show','validate') else plan(r,record)
        r.show(result)
    return 0 if op in ('register','list','show','validate','abandon-prepared') or result.get('objective_complete') else 2


def add_parser(commands,r):
    p=commands.add_parser('objective',help='Registered objective orchestration (dry-run by default)')
    subs=p.add_subparsers(dest='objective_action',required=True)
    for op in ('register','list','show','validate','status','next','step','resume','run','attest','abandon-prepared'):
        item=subs.add_parser(op)
        item.set_defaults(func=lambda a:command(r,a),timeout=120)
        if op=='register':
            item.add_argument('manifest')
        elif op!='list':
            item.add_argument('objective_id')
        if op in ('step','resume','run'):
            item.add_argument('--execute',action='store_true')
            item.add_argument('--action-id')
            item.add_argument('--timeout',type=float,default=120)
            item.add_argument('--max-steps',type=int,default=20)
            item.add_argument('--poll-seconds',type=int,default=30)
        elif op=='attest':
            item.add_argument('run_id')
            item.add_argument('--evidence',required=True)
            item.add_argument('--start-only',action='store_true')
            item.add_argument('--timeout',type=float,default=120)
        elif op=='abandon-prepared':
            item.add_argument('run_id')
            item.add_argument('--reason',required=True)
