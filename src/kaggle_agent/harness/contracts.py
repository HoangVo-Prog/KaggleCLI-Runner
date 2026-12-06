"""Strict JSON contracts; no model result grants execution authority."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, asdict
from enum import StrEnum


class State(StrEnum):
    DRAFT = 'DRAFT'
    PLANNING = 'PLANNING'
    AWAITING_APPROVAL = 'AWAITING_APPROVAL'
    READY = 'READY'
    EXECUTING = 'EXECUTING'
    WAIT_REMOTE = 'WAIT_REMOTE'
    WAIT_RESOURCE = 'WAIT_RESOURCE'
    AWAITING_REASONING = 'AWAITING_REASONING'
    PAUSED = 'PAUSED'
    BLOCKED = 'BLOCKED'
    COMPLETED = 'COMPLETED'


class Kind(StrEnum):
    PLAN = 'PLAN_OBJECTIVE'
    REPAIR = 'DIAGNOSE_AND_REPAIR'
    INSPECT = 'INSPECT_AND_VALIDATE'
    RECONCILE = 'RECONCILE_ATTEMPT'
    REPORT = 'REPORT_OBJECTIVE'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


@dataclass(frozen=True)
class Request:
    request_id: str
    kind: str
    objective_id: str
    revision: int
    experiment_id: str | None
    run_id: str | None
    action_id: str
    binding_hash: str
    evidence_refs: list
    allowed_tools: list
    limits: dict
    context: dict

    def packet(self):
        return asdict(self)


def request(kind, objective_id, revision, action, context, evidence_refs=None):
    # Ignore V5's global polling generation for semantic deduplication. Bind
    # to the immutable contract, exact attempt/version and relevant evidence.
    semantic = {k: action.get(k) for k in ('kind', 'experiment_id', 'run_id', 'remote', 'output_hash', 'binding')}
    binding = digest([objective_id, revision, kind, semantic, context, evidence_refs or []])
    return Request(uuid.uuid4().hex, str(kind), objective_id, revision,
                   action.get('experiment_id'), action.get('run_id'), action['action_id'],
                   binding, evidence_refs or [], [], {'wall_seconds': 180, 'max_turns': 1}, context)


def validate(req, result):
    if not isinstance(result, dict) or set(result) != {'request_id','binding_hash','status','payload','evidence_refs','uncertainty','unresolved_issues'}:
        raise ValueError('Malformed reasoning result')
    if result['request_id'] != req.request_id or result['binding_hash'] != req.binding_hash:
        raise ValueError('Stale reasoning result')
    if result['status'] not in ('proposed','needs_input','failed') or not isinstance(result['payload'], dict):
        raise ValueError('Invalid result status/payload')
    if not isinstance(result['uncertainty'], str) or not isinstance(result['unresolved_issues'], list) or not all(isinstance(x,str) for x in result['unresolved_issues']):
        raise ValueError('Missing uncertainty/issues')
    if not isinstance(result['evidence_refs'], list) or any(x not in req.evidence_refs for x in result['evidence_refs']):
        raise ValueError('Unscoped evidence')
    if len(canonical(result).encode()) > 65536:
        raise ValueError('Result exceeds limit')
    if result['status'] == 'proposed':
        p = result['payload']
        required = {Kind.PLAN: ('proposal',), Kind.REPAIR: ('diagnosis',), Kind.INSPECT: ('criteria',), Kind.RECONCILE: ('recommendation',), Kind.REPORT: ('summary',)}[Kind(req.kind)]
        if not all(k in p for k in required):
            raise ValueError('Missing kind-specific payload')
        if req.kind == Kind.INSPECT and (not isinstance(p['criteria'], dict) or not p['criteria']):
            raise ValueError('Missing criterion verdicts')
    return result
