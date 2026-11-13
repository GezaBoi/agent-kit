"""Durable completion notifications, shared by heavy and pr-watch.

Normal Paseo send can restore persistent recipients. Reserve one attempt per
recipient; uncertain recovery routes once to the recorded submit-time fallback.
"""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid


def root():
    return Path(os.environ.get('HEAVY_STATE_DIR') or Path.home()/'.local/state/heavy')/'notifications'


def inspect(agent):
    if not agent: return None
    try:
        result=subprocess.run(['paseo','inspect',agent,'--json'],capture_output=True,text=True,timeout=15)
        if result.returncode: return None
        row=json.loads(result.stdout)
        if not isinstance(row,dict): return None
        return {str(k).lower():v for k,v in row.items()}
    except (OSError,ValueError,subprocess.TimeoutExpired): return None


def available(row):
    if not row or row.get('archived') or row.get('archivedat') or row.get('archived_at'): return False
    state=str(row.get('status','')).lower()
    return state in ('idle','running','waiting','waiting_for_input','error','initializing','starting')


def resumable(row):
    caps=(row or {}).get('capabilities') or {}
    return bool(caps.get('Persistence') or caps.get('persistence'))


def reachable(row):
    return available(row) or resumable(row)


def save(path,row):
    fd,name=tempfile.mkstemp(prefix='.notification-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(row,stream,ensure_ascii=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextlib.contextmanager
def record(identifier):
    if not identifier or any(c not in '0123456789abcdef' for c in identifier): raise ValueError('invalid notification id')
    directory=root(); directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd=os.open(directory/(identifier+'.lock'),os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,'a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        path=directory/(identifier+'.json')
        yield path,json.loads(path.read_text()) if path.exists() else None


def register(kind,target,fallback=None,log=None):
    current=inspect(target)
    target=(current or {}).get('id') or target
    parent=(current or {}).get('parentagentid') or (current or {}).get('parent_agent_id')
    explicit=bool(fallback)
    fallback=fallback or parent
    if fallback==target: fallback=None
    identifier=uuid.uuid4().hex
    row={'id':identifier,'kind':kind,'target':target,'fallback':fallback,
         'fallback_source':'explicit' if fallback and explicit else 'parent-at-submit' if fallback else 'unavailable',
         'state':'pending','created_at':time.time(),'worker_pid':os.getpid(),'log':str(log) if log else None,
         'report':None,'recipient':None,'reason':None}
    with record(identifier) as (path,_): save(path,row)
    return identifier


def attach(identifier,pid):
    with record(identifier) as (path,row):
        row['worker_pid']=pid; save(path,row)


def orphan(identifier,reason):
    with record(identifier) as (path,row):
        row.update(state='orphaned',reason=reason,updated_at=time.time()); save(path,row)


def interim(identifier,report):
    """Route an update without consuming the terminal delivery reservation."""
    return deliver(identifier,report,terminal=False)


def deliver(identifier,report,*,terminal=True):
    with record(identifier) as (path,row):
        if row['state']!='pending': return row['state']=='accepted'
        delivery=row if terminal else {'at':time.time()}
        if not terminal: row.setdefault('interim',[]).append(delivery)
        delivery['report']=report
        delivery['attempts']=[]
        for route,recipient in (('target',row['target']),('fallback',row.get('fallback'))):
            current=inspect(recipient)
            if not reachable(current): continue
            outgoing=report if route=='target' else ('Completion for '+row['target']+'; primary unavailable or recovery uncertain. Routed to submit-time fallback.\n'+report)
            attempt={'recipient':recipient,'route':route,'at':time.time(),'state':'sending'}
            delivery['attempts'].append(attempt)
            delivery.update(state='sending',recipient=recipient,route=route,updated_at=time.time())
            save(path,row)  # Reserve before side effects; interrupted sends are not retried.
            try:
                sent=subprocess.run(['paseo','send',recipient,outgoing[:4000],'--no-wait'],capture_output=True,text=True,timeout=30)
                success=sent.returncode==0
                attempt['exit']=sent.returncode
                reason='accepted by Paseo (not a model-delivery receipt)' if success else 'send failed'
            except (OSError,subprocess.TimeoutExpired) as exc:
                success=False; reason='send outcome unavailable: '+str(exc)
            if success:
                # Admission is asynchronous. Persistent archived agents may take
                # several seconds to load; do not confuse queue ack with recovery.
                deadline=time.monotonic()+max(0,float(os.environ.get('AGENT_KIT_NOTIFY_RESUME_WAIT','10')))
                while True:
                    recovered=inspect(recipient)
                    if available(recovered): break
                    if time.monotonic()>=deadline: break
                    time.sleep(min(.25,max(0,deadline-time.monotonic())))
                if not available(recovered):
                    success=False; reason='recipient inactive after send acknowledgement; delivery uncertain'
            attempt.update(state='accepted' if success else 'uncertain',reason=reason)
            delivery.update(state='accepted' if success else 'sending',reason=reason,updated_at=time.time())
            save(path,row)
            if success:
                print(('notification accepted: ' if terminal else 'interim notification accepted: ')+identifier+' -> '+recipient,flush=True)
                return True
        delivery.update(state='orphaned',reason=delivery.get('reason') or 'target and submit-time fallback archived/closed/unavailable',updated_at=time.time())
        save(path,row)
        print(('notification orphaned: ' if terminal else 'interim notification failed: ')+identifier,flush=True)
        return False


def status(probe=True):
    result={'pending':[],'orphaned':[]}
    for path in sorted(root().glob('*.json')):
        try: row=json.loads(path.read_text())
        except (OSError,ValueError):
            result['orphaned'].append({'id':path.stem,'reason':'unreadable notification record'}); continue
        if row['state']=='accepted': continue
        observed=dict(row)
        orphaned=row['state'] in ('orphaned','sending')
        if row['state']=='sending': observed['reason']='send attempt interrupted/ongoing; outcome uncertain; no automatic retry'
        if row['state']=='pending':
            try: os.kill(row['worker_pid'],0)
            except (OSError,TypeError): orphaned=True; observed['reason']='notification worker no longer exists'
            if probe and not reachable(inspect(row['target'])) and not reachable(inspect(row.get('fallback'))):
                orphaned=True; observed['reason']='target and submit-time fallback inactive/unavailable'
        result['orphaned' if orphaned else 'pending'].append(observed)
    return result
