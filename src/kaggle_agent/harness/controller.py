"""Bounded controller ticks with persisted intent, due times and approval gates."""
from __future__ import annotations

import json
import time
import uuid
from .contracts import State, Kind, Request, canonical, digest, request, validate
from .context import action_context
from .policy import Mode, authorize
from .dispatcher import Dispatcher

AUTOMATIC={'PREPARE_EXPERIMENT','SUBMIT_ATTEMPT','OBSERVE_ATTEMPT','COLLECT_OUTPUTS','COLLECT_LOGS'}
REASONING={'INSPECT_AND_VALIDATE':Kind.INSPECT,'DIAGNOSE_AND_REPAIR':Kind.REPAIR,'RECONCILE_ATTEMPT':Kind.RECONCILE}


class Controller:
    def __init__(self, journal, domain, adapter, *, clock=time.time, poll_seconds=30):
        if not 1<=poll_seconds<=300: raise ValueError('Invalid poll interval')
        self.j,self.domain,self.clock,self.poll=journal,domain,clock,poll_seconds
        self.dispatcher=Dispatcher(journal,adapter,clock)
        if not domain.offline: raise ValueError('Controller live mode is disabled')

    def _state(self,c,oid,state,reason='',due=None):
        c.execute('UPDATE runtime SET state=?,reason=?,due=? WHERE id=?',(state,reason,self.clock() if due is None else due,oid))
        self.j.event(c,oid,self.clock(),'lifecycle',{'state':str(state),'reason':reason})

    def _row(self,c,oid):
        r=c.execute('SELECT * FROM runtime WHERE id=?',(oid,)).fetchone()
        if r is None: raise ValueError('Unknown objective; no automatic hydration')
        return dict(r)

    def start(self,oid,text):
        proposal=self.domain.proposal(oid,text)
        with self.j.exclusive(), self.j.write() as c:
            c.execute('INSERT INTO runtime(id,revision,scope,state,due) VALUES(?,?,?,?,?)',(oid,1,digest(proposal),State.PLANNING,self.clock()))
            req=request(Kind.PLAN,oid,1,{'kind':'PLAN_OBJECTIVE','action_id':digest(proposal)}, {'fixture_proposal':proposal})
            self.dispatcher.enqueue(c,req)
            self.j.event(c,oid,self.clock(),'planning.requested',{'request_id':req.request_id})

    def approve(self,oid,preview_hash,approver,expires):
        if not approver.strip() or not self.clock()<expires<=self.clock()+86400*30: raise ValueError('Invalid approval expiration or identity')
        with self.j.exclusive(), self.j.write() as c:
            row=self._row(c,oid); rec=self.domain.record(oid)
            if row['paused'] or row['state']==State.COMPLETED or row['scope']!=preview_hash or digest(rec)!=preview_hash or row['revision']!=rec['revision']:
                raise ValueError('Preview mismatch, paused or completed')
            c.execute('INSERT INTO approval(id,revision,scope,approver,expires) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,scope=excluded.scope,approver=excluded.approver,expires=excluded.expires,revoked=0',(oid,row['revision'],preview_hash,approver,expires))
            self.j.event(c,oid,self.clock(),'approval.granted',{'scope':preview_hash,'expires':expires,'approver':approver})
            self._state(c,oid,State.READY)

    def pause(self,oid,paused=True):
        with self.j.exclusive(), self.j.write() as c:
            row=self._row(c,oid)
            if row['state']==State.COMPLETED: return
            c.execute('UPDATE runtime SET paused=? WHERE id=?',(int(paused),oid))
            self._state(c,oid,State.PAUSED if paused else State.READY,'operator pause' if paused else '')

    def revoke(self,oid):
        with self.j.exclusive(), self.j.write() as c:
            self._row(c,oid); c.execute('UPDATE approval SET revoked=1 WHERE id=?',(oid,)); self._state(c,oid,State.AWAITING_APPROVAL,'revoked')

    def status(self,oid):
        with self.j.read() as c:
            row=self._row(c,oid); result={'runtime':row,'jobs':[dict(r) for r in c.execute('SELECT id,status,attempts FROM job WHERE objective=?',(oid,))], 'intents':[dict(r) for r in c.execute('SELECT id,status FROM intent WHERE objective=?',(oid,))]}
            approval=c.execute('SELECT * FROM approval WHERE id=?',(oid,)).fetchone(); result['approval']=dict(approval) if approval else None
        if oid in self.domain.inventory():
            result['preview']=self.domain.record(oid); result['progress']=self.domain.plan(oid)
            if row['state']==State.COMPLETED and not result['progress']['objective_complete']:
                result['effective_state']=State.BLOCKED
                result['blocker']='Previously verified evidence no longer valid'
        elif row['state'] not in (State.PLANNING,State.DRAFT,State.PAUSED):
            result['blocker']='Missing authoritative objective'
        return result

    def _planning(self,c,row):
        oid=row['id']; job=c.execute('SELECT * FROM job WHERE objective=? ORDER BY rowid LIMIT 1',(oid,)).fetchone()
        if job is None or job['status']=='failed': self._state(c,oid,State.BLOCKED,'planning failed',self.clock()+300); return
        if job['status']!='result': self._state(c,oid,State.PLANNING,'waiting for proposal',self.clock()+1); return
        req=Request(**json.loads(job['packet'])); result=validate(req,json.loads(job['result']))
        if result['status']!='proposed' or digest(result['payload'].get('proposal'))!=row['scope']:
            self._state(c,oid,State.BLOCKED,'invalid fixture proposal',self.clock()+300); return
        self.domain.register(result['payload']['proposal']) # idempotent after crash
        c.execute("UPDATE job SET status='applied' WHERE id=?",(job['id'],)); self._state(c,oid,State.AWAITING_APPROVAL,'explicit preview approval required',self.clock()+300)

    def tick(self,oid):
        """At most one side effect or one reasoning-result application per tick."""
        with self.j.exclusive():
            return self._tick(oid)

    def _tick(self,oid):
        chosen=None; now=self.clock()
        with self.j.write() as c:
            row=self._row(c,oid)
            if row['paused']: return State.PAUSED
            # Recover a planning registration committed just before journal commit.
            planning=c.execute("SELECT status FROM job WHERE objective=? ORDER BY rowid LIMIT 1",(oid,)).fetchone()
            if planning and planning['status']!='applied':
                self._planning(c,row); return
            try:
                rec=self.domain.record(oid); plan=self.domain.plan(oid)
            except (ValueError,OSError,KeyError):
                self._state(c,oid,State.BLOCKED,'missing or invalid authoritative state',now+300); return
            if rec['revision']!=row['revision'] or digest(rec)!=row['scope']:
                self._state(c,oid,State.BLOCKED,'revision or scope drift',now+300); return
            uncertain=set(); uncertain_submissions=0
            for i in c.execute("SELECT * FROM intent WHERE objective=? AND status IN ('pending','uncertain')",(oid,)).fetchall():
                a=json.loads(i['action'])
                if self.domain.reconcile(oid,a,i['id']):
                    c.execute("UPDATE intent SET status='applied' WHERE id=?",(i['id'],)); self.j.event(c,oid,now,'intent.recovered',{'id':i['id']})
                else:
                    uncertain.add(a['experiment_id']); uncertain_submissions += int(a['kind']=='SUBMIT_ATTEMPT'); c.execute("UPDATE intent SET status='uncertain' WHERE id=?",(i['id'],))
            if plan['objective_complete'] and plan['phase1_complete'] and plan['phase2_complete'] and not plan['actions'] and not uncertain:
                self._state(c,oid,State.COMPLETED,'engine verified both DoDs',now); return
            receipt=c.execute('SELECT * FROM approval WHERE id=?',(oid,)).fetchone()
            receipt=dict(receipt) if receipt else None
            waits=[]; waiting_states=[]; blocker=[]
            for a in plan['actions']:
                if a['experiment_id'] in uncertain: blocker.append('uncertain external intent'); continue
                key=digest([oid,row['revision'],a['experiment_id'],a.get('run_id'),a['kind']]); sched=c.execute('SELECT * FROM schedule WHERE key=?',(key,)).fetchone()
                if sched and sched['due']>now:
                    waits.append(sched['due']); waiting_states.append(State.WAIT_REMOTE if a['kind']=='OBSERVE_ATTEMPT' else State.WAIT_RESOURCE); continue
                if a['kind']=='WAIT_FOR_RESOURCE':
                    waits.append(now+self.poll); waiting_states.append(State.WAIT_RESOURCE); continue
                if a['kind'] in REASONING:
                    req=request(REASONING[a['kind']],oid,row['revision'],a,action_context(rec,a),a.get('evidence_refs',[]))
                    job=self.dispatcher.enqueue(c,req)
                    if job['status'] in ('queued','running'):
                        waits.append(now+1); waiting_states.append(State.AWAITING_REASONING); continue
                    if job['status']=='result' and a['kind']=='INSPECT_AND_VALIDATE':
                        # Applying semantic results is a mutation; enforce the
                        # same receipt and exact scope, then independent checks.
                        if authorize(Mode.EXECUTE,row,receipt,now,dict(a,kind='COLLECT_OUTPUTS'),offline=True):
                            blocker.append('inspection requires approval'); continue
                        saved=Request(**json.loads(job['packet'])); result=validate(saved,json.loads(job['result']))
                        if saved.binding_hash!=req.binding_hash or result['status']!='proposed':
                            blocker.append('invalid/stale proposal'); continue
                        try: self.domain.apply_inspection(oid,a,saved,result)
                        except (ValueError,OSError):
                            c.execute("UPDATE job SET status='rejected' WHERE id=?",(job['id'],)); blocker.append('independent evidence validation failed'); continue
                        c.execute("UPDATE job SET status='applied' WHERE id=?",(job['id'],)); self._state(c,oid,State.EXECUTING,'verified inspection'); return
                    blocker.append('reasoning proposal requires operator review or failed'); continue
                if a['kind'] not in AUTOMATIC: blocker.append(a['kind']); continue
                if a['kind']=='SUBMIT_ATTEMPT' and uncertain_submissions:
                    blocker.append('unknown submission reserves capacity until reconciliation'); continue
                denial=authorize(Mode.EXECUTE,row,receipt,now,a,offline=True)
                if denial: blocker.append(denial); continue
                ident=uuid.uuid4().hex
                c.execute('INSERT INTO intent VALUES(?,?,?,?,?)',(ident,oid,canonical(a),'pending',''))
                self.j.event(c,oid,now,'intent.persisted',{'id':ident,'kind':a['kind']})
                self._state(c,oid,State.EXECUTING)
                chosen=(a,ident,key,sched['attempts'] if sched else 0); break
            if chosen is None:
                if waits:
                    state=State.AWAITING_REASONING if State.AWAITING_REASONING in waiting_states else State.WAIT_REMOTE if State.WAIT_REMOTE in waiting_states else State.WAIT_RESOURCE
                    self._state(c,oid,state,'; '.join(sorted(set(blocker))),min(waits))
                else:
                    state=State.AWAITING_APPROVAL if not receipt or receipt['revoked'] or receipt['expires']<=now else State.BLOCKED
                    self._state(c,oid,state,'; '.join(sorted(set(blocker))) or 'no eligible action',now+300)
                return
        # The intent transaction is committed before any external operation.
        # Only the short, offline fixture operation holds the controller lock.
        a,ident,key,attempts=chosen
        try: self.domain.execute(oid,a,ident)
        except Exception as exc:
            with self.j.write() as c:
                c.execute("UPDATE intent SET status='uncertain',detail=? WHERE id=?",(type(exc).__name__,ident)); self._state(c,oid,State.BLOCKED,'uncertain external outcome',now+1)
            return
        with self.j.write() as c:
            c.execute("UPDATE intent SET status='applied' WHERE id=?",(ident,)); self.j.event(c,oid,self.clock(),'intent.applied',{'id':ident})
            if a['kind']=='OBSERVE_ATTEMPT':
                delay=min(300,self.poll*2**min(attempts,4)); jitter=int(key[:2],16)%max(1,delay//10)
                c.execute('INSERT INTO schedule VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET due=excluded.due,attempts=excluded.attempts',(key,oid,self.clock()+delay+jitter,attempts+1))
            self._state(c,oid,State.EXECUTING)
