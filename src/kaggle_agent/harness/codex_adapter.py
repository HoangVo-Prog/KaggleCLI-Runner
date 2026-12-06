"""Bounded adapter contract and offline fake. Real process isolation is a gate."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol
from .contracts import Kind


@dataclass
class Handle:
    request: object
    events: list = field(default_factory=list)
    interrupted: bool = False


class CodexAdapter(Protocol):
    def capabilities(self): ...
    def start(self, request): ...
    def events(self, handle): ...
    def interrupt(self, handle): ...
    def collect(self, handle): ...


class FakeCodexAdapter:
    def __init__(self, responder=None):
        self.responder = responder or self.respond
        self.calls = 0

    def capabilities(self):
        return {'adapter':'fake','offline':True,'resume':False}

    def start(self, request):
        self.calls += 1
        return Handle(request, [{'type':'turn.started'}])

    def events(self, handle):
        return iter(handle.events)

    def interrupt(self, handle):
        handle.interrupted = True

    def collect(self, handle):
        if handle.interrupted:
            raise TimeoutError('Interrupted')
        result = self.responder(handle.request)
        handle.events.append({'type':'turn.completed'})
        return result

    @staticmethod
    def respond(req):
        payload = {
            Kind.PLAN: {'proposal':req.context.get('fixture_proposal',{})},
            Kind.INSPECT: {'criteria':{'fixture_metric':'inspect independently'}},
            Kind.REPAIR: {'diagnosis':'fixture failure; operator review required'},
            Kind.RECONCILE: {'recommendation':'preserve attempt and reservation'},
            Kind.REPORT: {'summary':'See engine-derived DoDs'},
        }[Kind(req.kind)]
        return {'request_id':req.request_id,'binding_hash':req.binding_hash,'status':'proposed',
                'payload':payload,'evidence_refs':req.evidence_refs,'uncertainty':'Fixture only', 'unresolved_issues':[]}


class CodexExecAdapter:
    """Explicit disabled integration until a verified isolated launcher exists.

    No flag or environment-variable opt-in can bypass the release gate. The
    adapter interface remains stable for a subsequent verified Windows spike.
    """
    def capabilities(self):
        return {'adapter':'exec','available':False,'reason':'Verified isolated process launcher and installed CLI unavailable'}

    def start(self, request):
        raise RuntimeError(self.capabilities()['reason'])

    def events(self, handle):
        return iter(())

    def interrupt(self, handle):
        raise RuntimeError('No live handle')

    def collect(self, handle):
        raise RuntimeError('No live handle')


class CodexAppServerAdapter(CodexExecAdapter):
    def capabilities(self):
        return {'adapter':'app-server','available':False,'reason':'Pinned stdio protocol and isolation not verified'}
