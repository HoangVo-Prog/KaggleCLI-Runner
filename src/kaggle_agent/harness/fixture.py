"""Persistent fake remote/domain for offline evaluation, never a Kaggle backend."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path

from .contracts import digest


def atomic(path, value):
    tmp = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with tmp.open('x', encoding='utf-8') as f:
            json.dump(value,f,sort_keys=True,allow_nan=False); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


class FixtureDomain:
    offline = True

    def __init__(self, root, *, create=False, slots=1, clock=None):
        self.root = Path(root)
        self.path = self.root/'fixture-domain.json'
        self.clock = clock
        if not self.root.is_absolute() or self.root.name == '.kaggle-agent' or (self.root/'objectives').exists() or (self.root/'runs').exists():
            raise ValueError('Use a dedicated absolute offline fixture root')
        if create:
            self.root.mkdir(parents=True,exist_ok=True)
            if any(self.root.iterdir()):
                raise ValueError('Fixture root must be empty')
            if type(slots) is not int or slots<1:
                raise ValueError('Invalid fixture capacity')
            atomic(self.path,{'schema':1,'slots':slots,'records':{},'runs':{}})
        if not self.path.is_file():
            raise ValueError('Fixture state missing; do not recreate')
        self.read()

    def read(self):
        data=json.loads(self.path.read_text(encoding='utf-8'))
        if data.get('schema')!=1 or not isinstance(data.get('records'),dict) or not isinstance(data.get('runs'),dict):
            raise ValueError('Corrupt fixture domain')
        return data

    def inventory(self):
        return self.read()['records']

    def record(self, oid):
        data=self.read()
        if oid not in data['records'] or oid not in data['runs']:
            raise ValueError('Missing authoritative fixture objective')
        return data['records'][oid]

    def proposal(self, oid, text, conditions=('A','B')):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{1,79}',oid) or not text.strip() or len(text)>4096:
            raise ValueError('Invalid fixture identity/request')
        return {'id':oid,'revision':1,'document':{'request':text,'protocol':{'invariants':['fixture protocol']},'validation':{'criteria':['fixture_metric']},'authorization':{'shared_gpu_device_hours':2}},'entries':[
            {'id':str(i),'name':str(n),'science':digest(['fixture',n]),'resources':{'compute':'gpu','gpu_type':'NvidiaTeslaT4','gpu_device_count':2,'runtime_limit_seconds':600,'gpu_budget_device_hours':1,'datasets':[],'models':[],'visibility':'private','internet':False},'max_attempts':1}
            for i,n in enumerate(conditions)]}

    def register(self, proposal):
        # Only the known fixture contract is accepted, not arbitrary model tools.
        oid=proposal['id']; expected=self.proposal(oid,proposal['document']['request'],[e['name'] for e in proposal['entries']])
        if proposal != expected or not proposal['entries'] or len(proposal['entries'])>2:
            raise ValueError('Invalid offline proposal')
        data=self.read()
        if oid in data['records']:
            if data['records'][oid] != proposal: raise ValueError('Conflicting fixture objective')
            return
        data['records'][oid]=proposal; data['runs'][oid]={}
        atomic(self.path,data)

    def _artifact(self, oid, eid):
        return self.root/f'{oid}-{eid}-result.json'

    def evidence(self, oid, eid, run):
        path=self._artifact(oid,eid)
        if not path.is_file() or path.stat().st_size>65536: return []
        h=hashlib.sha256(path.read_bytes()).hexdigest()
        if h != run.get('artifact_hash'): return []
        return [{'path':path.name,'sha256':h,'run_id':run['run_id'],'version':run['version']}]

    def valid(self, oid, eid, run):
        refs=self.evidence(oid,eid,run)
        if not refs: return False
        try:
            v=json.loads(self._artifact(oid,eid).read_text(encoding='utf-8'))
            return (v=={'metric':1,'protocol':'fixture protocol','duration_seconds':600,'gpu_count':2,'version':run['version']}
                    and run.get('validated_hash')==refs[0]['sha256'])
        except (ValueError,OSError): return False

    def plan(self, oid):
        data=self.read(); rec=self.record(oid); runs=data['runs'][oid]
        occupancy=sum(r['state'] in ('queued','running') for rs in data['runs'].values() for r in rs.values())
        reserved=sum(r.get('reserved',0) for r in runs.values()); settled=sum(r.get('settled',0) for r in runs.values())
        actions=[]; reports=[]
        for e in rec['entries']:
            eid=e['id']; r=runs.get(eid,{}); state=r.get('state','new')
            phase1=bool(r.get('started')); phase2=state=='complete' and self.valid(oid,eid,r)
            reports.append({'experiment_id':eid,'name':e['name'],'phase1':phase1,'phase2':phase2,'run_id':r.get('run_id'),'raw_status':state})
            if phase1 and phase2: continue
            if state=='new': kind='PREPARE_EXPERIMENT'
            elif state=='prepared': kind='SUBMIT_ATTEMPT' if occupancy<data['slots'] and reserved+settled+1<=2 else 'WAIT_FOR_RESOURCE'
            elif state in ('queued','running'): kind='OBSERVE_ATTEMPT'
            elif state=='complete' and not r.get('artifact_hash'): kind='COLLECT_OUTPUTS'
            elif state=='complete' and not r.get('logs'): kind='COLLECT_LOGS'
            elif state=='complete' and not self.evidence(oid,eid,r): kind='REPORT_BLOCKER'
            elif state=='complete': kind='INSPECT_AND_VALIDATE'
            elif state=='failed': kind='DIAGNOSE_AND_REPAIR'
            else: kind='RECONCILE_ATTEMPT'
            a={'kind':kind,'experiment_id':eid,'run_id':r.get('run_id'),'remote':{'version':r.get('version')},'output_hash':r.get('artifact_hash'),'binding':digest(rec),'revision':1,'objective_id':oid,'reason':state,'authorization':e['resources'],'evidence_refs':self.evidence(oid,eid,r) if r.get('version') else []}
            a['action_id']=digest([a,r]); actions.append(a)
        p1=bool(reports and all(x['phase1'] for x in reports)); p2=bool(reports and all(x['phase2'] for x in reports))
        return {'objective_id':oid,'revision':1,'phase1_complete':p1,'phase2_complete':p2,'objective_complete':p1 and p2 and not actions,'experiments':reports,'actions':actions,'reserved':reserved,'settled':settled,'local_occupancy':{'gpu':occupancy}}

    def execute(self, oid, action, intent):
        # Re-plan immediately before a side effect. The controller serializes
        # writers. This fake has no subprocess or network capabilities.
        if action not in self.plan(oid)['actions']: raise ValueError('Stale fixture action')
        data=self.read(); runs=data['runs'][oid]; eid=action['experiment_id']; kind=action['kind']
        if kind=='PREPARE_EXPERIMENT':
            runs[eid]={'run_id':uuid.uuid4().hex,'state':'prepared','intents':[]}
        r=runs[eid]
        if kind=='SUBMIT_ATTEMPT':
            r.update(state='queued',version=1,polls=0,reserved=1,submissions=1)
        elif kind=='OBSERVE_ATTEMPT':
            r['polls']+=1
            # Two queue observations, then RUNNING, then COMPLETE. No timeout
            # can create a second attempt or release an accepted reservation.
            if r['polls']==3: r.update(state='running',started=True)
            if r['polls']>=4: r.update(state='complete',reserved=0,settled=1)
        elif kind=='COLLECT_OUTPUTS':
            path=self._artifact(oid,eid)
            atomic(path,{'metric':1,'protocol':'fixture protocol','duration_seconds':600,'gpu_count':2,'version':r['version']})
            r['artifact_hash']=hashlib.sha256(path.read_bytes()).hexdigest()
        elif kind=='COLLECT_LOGS': r['logs']=True
        elif kind!='PREPARE_EXPERIMENT': raise ValueError('Unsupported action')
        r['intents'].append(intent); atomic(self.path,data)
        return {'run_id':r['run_id']}

    def reconcile(self, oid, action, intent):
        # Only a recorded exact operation ID proves an applied fake operation.
        r=self.read()['runs'][oid].get(action['experiment_id'],{})
        return intent in r.get('intents',[])

    def apply_inspection(self, oid, action, req, result):
        if action not in self.plan(oid)['actions']: raise ValueError('Stale inspection')
        data=self.read(); eid=action['experiment_id']; r=data['runs'][oid][eid]
        refs=self.evidence(oid,eid,r)
        if not refs or refs!=req.evidence_refs or result['evidence_refs']!=refs or set(result['payload']['criteria'])!={'fixture_metric'}:
            raise ValueError('Missing exact evidence')
        # The model is not the verifier. Verify expected bytes/protocol in
        # trusted code independent of the output writer and model verdict.
        candidate=dict(r,validated_hash=refs[0]['sha256'])
        if not self.valid(oid,eid,candidate): raise ValueError('Scientific fixture validation failed')
        r['validated_hash']=refs[0]['sha256']; atomic(self.path,data)
