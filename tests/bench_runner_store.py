"""Opt-in native offline microbenchmark, not a service capacity certification.

Run with the pinned interpreter, PYTHONPATH=src. Synthetic history has no files or
historical events; sizes are ledger-only. Seven threads use independent Store
connections, one simulated CPU/GPU slot per writer. Includes connection/commit
latency; OS caches are not flushed. No remote operations or child processes.
"""
import sys


def deny(event, args):
    if event.startswith('socket.') or event in ('subprocess.Popen', 'os.system'):
        raise RuntimeError('Offline benchmark')


if __name__ == '__main__':
    sys.addaudithook(deny)

from concurrent.futures import ThreadPoolExecutor
from math import ceil
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
from time import perf_counter
from uuid import uuid4

from kaggle_runner.store import HOLD, Store
from kaggle_runner.errors import RunnerError


def timed(fn, *args):
    start = perf_counter()
    value = fn(*args)
    return (perf_counter()-start)*1000, value


def pct(values):
    ordered = sorted(values)
    return [round(ordered[ceil(len(ordered)*p)-1], 2) for p in (.5,.95,.99)] if ordered else []


def benchmark(root, n):
    s = Store(root)
    a = s.configure('synthetic')['account_id']
    payload = json.dumps(dict(username='synthetic', kind='script',source_name='work.py', metadata={},
                              status='COMPLETE',accepted_at='2020-01-01T00:00:00Z', version=1))
    with s._tx(True) as db:
        db.executemany('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       ((f'{i:032x}',a,'gpu' if i%3==0 else 'cpu',str(i),None,'run-'+str(i),
                         '2020-01-01T00:00:00Z','FINISHED',4,0,payload) for i in range(n)))
        plans = {key:[r[3] for r in db.execute('EXPLAIN QUERY PLAN '+sql,args)] for key,sql,args in [
            ('active',f"SELECT * FROM runs WHERE account_id=? AND phase IN {HOLD} AND compute=? ORDER BY coalesce(json_extract(payload,'$.observed_at'),''),created_at,run_id",(a,'cpu')),
            ('recent','SELECT * FROM runs WHERE account_id=? ORDER BY created_at DESC,run_id DESC LIMIT 10',(a,)),
            ('filtered','SELECT * FROM runs WHERE account_id=? AND compute=? ORDER BY created_at DESC,run_id DESC LIMIT 10',(a,'cpu'))]}
    def intent(pool):
        rid=str(uuid4())
        return dict(compute=pool,run_id=rid,expected_slug='run-'+rid.replace('-',''),fingerprint=rid,snapshot='synthetic',metadata={})
    pools=['cpu']*5+['gpu']*2
    held=[]
    for pool in pools:
        row=s.reserve(a,intent(pool)); rid=row['run_id']; s.claim(a,rid)
        held.append(s.settle(a,rid,'TRACKED',ref='synthetic/'+row['expected_slug'],version=1))
    assert len(s.active(a))==7 and s.report(a)['matching_count']==n+7
    reads={key:pct([timed(fn,*args)[0] for _ in range(11)]) for key,fn,args in [
        ('active_cpu',s.active,(a,'cpu')),('wide_report',s.report,(a,)),
        ('recent_window_report',s.report,(a,'2025-01-01T00:00:00Z'))]}
    for row in held:
        s.observe(a,row['run_id'],row['revision'],'COMPLETE')
    barrier=Barrier(7)
    def worker(pool):
        samples={key:[] for key in ('reserve','claim','settle')}; busy=0
        barrier.wait(timeout=20)
        for _ in range(16):
            r=intent(pool); rid=r['run_id']
            try:
                for key,fn,args in [('reserve',s.reserve,(a,r)),('claim',s.claim,(a,rid)),('settle',s.settle,(a,rid,'REJECTED'))]:
                    samples[key].append(timed(fn,*args)[0])
            except RunnerError as e:
                if e.code!='BUSY': raise
                busy+=1
                break  # do not free a hold or replay an ambiguous commit
        return samples,busy
    with ThreadPoolExecutor(max_workers=7) as pool:
        results=list(pool.map(worker,pools))
    writes={k:pct([v for data,_ in results for v in data[k]]) for k in results[0][0]}
    print(json.dumps(dict(history=n,ledger_bytes=s.db_path.stat().st_size,plans=plans,reads_ms=reads,
                          writes_ms=writes,busy=sum(b for _,b in results),committed=sum(len(d['settle']) for d,_ in results))),flush=True)


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as temp:
        keep={k:os.environ[k] for k in ('SystemRoot','WINDIR') if k in os.environ}
        os.environ.clear(); os.environ.update(keep,HOME=temp,USERPROFILE=temp,APPDATA=temp,LOCALAPPDATA=temp,TMP=temp,TEMP=temp)
        for n in (1000,10000,100000):
            benchmark(Path(temp)/str(n),n)
