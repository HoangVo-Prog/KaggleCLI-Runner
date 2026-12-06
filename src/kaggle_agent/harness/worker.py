"""Local foreground worker with an OS-owned single-worker lock."""
from __future__ import annotations

import time


class Worker:
    def __init__(self, controller):
        self.controller=controller
        self.j=controller.j

    def stop(self):
        with self.j.write() as c:
            c.execute("INSERT INTO meta VALUES('stop','1') ON CONFLICT(key) DO UPDATE SET value='1'")

    def run(self, *, max_ticks=10000, max_seconds=86400, sleep=time.sleep):
        if not 1<=max_ticks<=100000 or not 0<max_seconds<=86400: raise ValueError('Invalid worker bounds')
        with self.j.exclusive('worker'):
            with self.j.write() as c:
                c.execute("INSERT INTO meta VALUES('stop','0') ON CONFLICT(key) DO UPDATE SET value='0'")
            end=time.monotonic()+max_seconds
            ticks=0
            while ticks<max_ticks and time.monotonic()<end:
                now=self.controller.clock()
                with self.j.read() as c:
                    stop=c.execute("SELECT value FROM meta WHERE key='stop'").fetchone()
                    if stop and stop[0]=='1': break
                    rows=c.execute("SELECT id,due FROM runtime WHERE paused=0 AND state!='COMPLETED' ORDER BY due,id").fetchall()
                if not rows: break
                dispatched=self.controller.dispatcher.dispatch_one()
                for r in rows:
                    if ticks>=max_ticks or time.monotonic()>=end: break
                    if r['due']<=now:
                        try: self.controller.tick(r['id'])
                        except BlockingIOError: continue
                        ticks+=1
                # The OS lock is the exclusion authority, not the heartbeat.
                with self.j.write() as c:
                    c.execute("INSERT INTO meta VALUES('heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(self.controller.clock()),))
                if not dispatched and all(r['due']>now for r in rows):
                    sleep(max(0,min(1,min(r['due'] for r in rows)-now,end-time.monotonic())))
            return ticks
