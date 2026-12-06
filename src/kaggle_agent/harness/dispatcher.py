"""Durable reasoning dispatch; proposals are stored before separate application."""
import json

from .contracts import Request, canonical, validate


class Dispatcher:
    def __init__(self, journal, adapter, clock, max_attempts=2):
        self.journal, self.adapter, self.clock = journal, adapter, clock
        self.max_attempts = max_attempts

    def enqueue(self, c, req):
        c.execute('INSERT OR IGNORE INTO job(id,objective,fingerprint,packet,status) VALUES(?,?,?,?,?)',
                  (req.request_id,req.objective_id,req.binding_hash,canonical(req.packet()),'queued'))
        return dict(c.execute('SELECT * FROM job WHERE fingerprint=?',(req.binding_hash,)).fetchone())

    def dispatch_one(self):
        # Never hold the controller lock or a DB transaction across a model turn.
        with self.journal.exclusive('dispatcher'):
            with self.journal.write() as c:
                c.execute("UPDATE job SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END WHERE status='running'",(self.max_attempts,))
                row = c.execute("SELECT job.* FROM job JOIN runtime ON runtime.id=job.objective WHERE job.status='queued' AND runtime.paused=0 AND attempts<? ORDER BY job.rowid LIMIT 1",(self.max_attempts,)).fetchone()
                if row is None:
                    return False
                req = Request(**json.loads(row['packet']))
                c.execute("UPDATE job SET status='running',attempts=attempts+1 WHERE id=?",(req.request_id,))
                self.journal.event(c, req.objective_id,self.clock(),'reasoning.started',{'request_id':req.request_id})
            try:
                handle = self.adapter.start(req)
                result = validate(req,self.adapter.collect(handle))
            except Exception as exc:
                # Do not persist raw subprocess/log errors or potential secrets.
                with self.journal.write() as c:
                    c.execute("UPDATE job SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END WHERE id=?",(self.max_attempts,req.request_id))
                    self.journal.event(c,req.objective_id,self.clock(),'reasoning.error',{'request_id':req.request_id,'error_type':type(exc).__name__})
                return True
            with self.journal.write() as c:
                c.execute("UPDATE job SET status='result',result=? WHERE id=?",(canonical(result),req.request_id))
                self.journal.event(c,req.objective_id,self.clock(),'reasoning.result',{'request_id':req.request_id,'status':result['status']})
            return True
