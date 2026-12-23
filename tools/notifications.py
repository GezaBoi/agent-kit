"""Durable completion notifications, shared by heavy and pr-watch.

Normal Paseo send can restore persistent recipients. Reserve one attempt per
recipient; failed probes retry before fallback and terminal parent escalation.
"""
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid


def root():
    if override := os.environ.get('HEAVY_STATE_DIR'):
        return Path(override)/'notifications'
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    return state/'heavy'/'notifications'


def agent_id(value):
    return value[6:] if value and value.startswith('paseo:') else value


def normalize(row):
    if row:
        for key in ('target','fallback'):
            if key in row: row[key]=agent_id(row[key])
        if row.get('fallback') and row.get('fallback')==row.get('target'): row['fallback']=None
    return row


class ProbeError(Exception): pass


def inspect(agent,*,timeout=15):
    if not agent: return None
    try:
        result=subprocess.run(['paseo','inspect',agent,'--json'],capture_output=True,text=True,timeout=timeout)
        if result.returncode: raise ProbeError(f'exit {result.returncode}: '+(result.stderr.strip() or result.stdout.strip())[:500])
        row=json.loads(result.stdout)
        if not isinstance(row,dict) or not row: raise ValueError('expected nonempty agent row')
        return {str(k).lower():v for k,v in row.items()}
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc: raise ProbeError(str(exc)) from exc


def archived(row):
    return bool(row and (row.get('archived') or row.get('archivedat') or row.get('archived_at')))


def probe(agent,deadline,attempt):
    delay=1
    while True:
        attempt['probes']=attempt.get('probes',0)+1
        try:
            return inspect(agent,timeout=15 if attempt['probes']==1 else min(15,max(.05,deadline-time.monotonic())))
        except ProbeError as exc:
            attempt['last_error']=str(exc)
            if time.monotonic()>=deadline:
                attempt.update(state='skipped',reason=f"probe failed after {attempt['probes']} tries: {exc}")
                return None
            time.sleep(min(delay,max(0,deadline-time.monotonic()))); delay=min(30,delay*2)


def available(row):
    if not row or archived(row): return False
    state=str(row.get('status','')).lower()
    return state in ('idle','running','waiting','waiting_for_input','error','initializing','starting')


def resumable(row):
    caps=(row or {}).get('capabilities') or {}
    return bool(caps.get('Persistence') or caps.get('persistence'))


def reachable(row):
    return not archived(row) and (available(row) or resumable(row))


def save(path,row):
    fd,name=tempfile.mkstemp(prefix='.notification-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(row,stream,ensure_ascii=False); stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)


@contextlib.contextmanager
def record(identifier, directory=None):
    if not identifier or any(c not in '0123456789abcdef' for c in identifier): raise ValueError('invalid notification id')
    directory=directory or root(); directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd=os.open(directory/(identifier+'.lock'),os.O_CREAT|os.O_RDWR,0o600)
    with os.fdopen(fd,'a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        path=directory/(identifier+'.json')
        yield path,normalize(json.loads(path.read_text())) if path.exists() else None


def route_for(target,fallback=None):
    target=agent_id(target); fallback=agent_id(fallback)
    try: current=inspect(target)
    except ProbeError: current=None
    target=agent_id((current or {}).get('id') or target)
    parent=(current or {}).get('parentagentid') or (current or {}).get('parent_agent_id')
    explicit=bool(fallback)
    fallback=agent_id(fallback or parent)
    if fallback==target: fallback=None
    source='explicit' if fallback and explicit else 'parent-at-submit' if fallback else 'unavailable'
    return target, fallback, source


def enqueue(identifier, kind, route, log=None, report=None, *, caller=None):
    target, fallback, source = route
    row={'id':identifier,'kind':kind,'target':target,'fallback':fallback,
         'fallback_source':source,'caller':agent_id(caller),
         'state':'pending','created_at':time.time(),'worker_pid':os.getpid(),'log':str(log) if log else None,
         'report':report,'recipient':None,'reason':None}
    with record(identifier) as (path,existing):
        if existing is None:
            save(path,row)


def register(kind,target,fallback=None,log=None,*,caller=None):
    identifier=uuid.uuid4().hex
    enqueue(identifier, kind, route_for(target,fallback), log, caller=caller)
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


def deliver(identifier,report,*,terminal=True,probe_window=None):
    with record(identifier) as (path,row):
        if row['state']!='pending': return row['state']=='accepted'
        delivery=row if terminal else {'at':time.time()}
        if not terminal: row.setdefault('interim',[]).append(delivery)
        delivery['report']=report
        delivery['attempts']=[]
        configured=max(0,float(os.environ.get('AGENT_KIT_NOTIFY_PROBE_WINDOW','600')))
        deadline=time.monotonic()+(configured if probe_window is None else min(configured,probe_window))
        routes=[('target',row['target']),('fallback',row.get('fallback'))]
        tried=set(); rows={}; hops=0; anchor=row.get('fallback') or row['target']
        while routes:
            route,recipient=routes.pop(0)
            if recipient in tried: continue
            tried.add(recipient)
            attempt={'recipient':recipient,'route':route,'at':time.time(),'state':'probing','probes':0}
            delivery['attempts'].append(attempt)
            if not recipient:
                current=None; attempt.update(state='skipped',reason='no recipient configured')
            else:
                save(path,row)
                current=probe(recipient,deadline,attempt)
                rows[recipient]=current
                if current is not None and not reachable(current):
                    attempt.update(state='skipped',reason='archived' if archived(current) else 'not available and not persistent')
            if not reachable(current):
                save(path,row)
            else:
                outgoing=report if route=='target' else (
                    'ORPHANED completion for '+row['target']+', escalated: '+recipient+'\n'+report if route=='escalation' else
                    'Completion for '+row['target']+'; primary unavailable or recovery uncertain. Routed to submit-time fallback.\n'+report)
                attempt['state']='sending'
                delivery.update(state='sending',recipient=recipient,route=route,updated_at=time.time())
                save(path,row)  # Reserve before side effects; interrupted sends are not retried.
                try:
                    environment = dict(os.environ)
                    if row.get('caller'):
                        environment['PASEO_AGENT_ID'] = row['caller']
                    command = ['paseo', 'send', recipient, outgoing[:4000], '--no-wait']
                    if row['kind'] in ('gate', 'pr-watch-event'):
                        command.extend(['--behavior', 'queue'])
                    sent=subprocess.run(command,capture_output=True,text=True,timeout=30,env=environment)
                    success=sent.returncode==0
                    attempt['exit']=sent.returncode
                    reason='accepted by Paseo (not a model-delivery receipt)' if success else 'send failed'
                except (OSError,subprocess.TimeoutExpired) as exc:
                    success=False; reason='send outcome unavailable: '+str(exc)
                if success:
                    # Admission is asynchronous. Closed persistent agents may take
                    # several seconds to load; do not confuse queue ack with recovery.
                    resume_deadline=time.monotonic()+max(0,float(os.environ.get('AGENT_KIT_NOTIFY_RESUME_WAIT','10')))
                    while True:
                        try: recovered=inspect(recipient)
                        except ProbeError: recovered=None
                        if available(recovered): break
                        if time.monotonic()>=resume_deadline: break
                        time.sleep(min(.25,max(0,resume_deadline-time.monotonic())))
                    if not available(recovered):
                        success=False; reason='recipient inactive after send acknowledgement; delivery uncertain'
                attempt.update(state='accepted' if success else 'uncertain',reason=reason)
                delivery.update(state='accepted' if success else 'sending',reason=reason,updated_at=time.time())
                save(path,row)
                if success:
                    print(('notification accepted: ' if terminal else 'interim notification accepted: ')+identifier+' -> '+recipient,flush=True)
                    return True
            if terminal and not routes and hops<3:
                # The submit-time fallback anchors the chain even when it is archived.
                parent=agent_id((rows.get(anchor) or {}).get('parentagentid') or (rows.get(anchor) or {}).get('parent_agent_id'))
                while parent and parent in tried and hops<3:
                    hops+=1; anchor=parent
                    parent=agent_id((rows.get(anchor) or {}).get('parentagentid') or (rows.get(anchor) or {}).get('parent_agent_id'))
                if parent and hops<3:
                    hops+=1; anchor=parent; routes.append(('escalation',parent))
        delivery.update(state='orphaned',reason='; '.join(str(a['recipient'])+': '+a['reason'] for a in delivery['attempts']),updated_at=time.time())
        save(path,row)
        print(('notification orphaned: ' if terminal else 'interim notification failed: ')+identifier,flush=True)
        return False


def status(probe=True):
    result={'pending':[],'orphaned':[]}
    for path in sorted(root().glob('*.json')):
        try:
            row = json.loads(path.read_text())
            if not isinstance(row, dict) or not isinstance(row.get('state'), str):
                raise ValueError('invalid notification record')
            if any(row.get(key) is not None and not isinstance(row[key], str) for key in ('id', 'target', 'fallback')):
                raise ValueError('invalid notification route')
            created = row.get('created_at', 0)
            if type(created) not in (int, float) or not 0 <= created <= sys.float_info.max:
                raise ValueError('invalid notification timestamp')
            row = normalize(row)
            row['id'] = row.get('id') or path.stem
        except (OSError,ValueError):
            result['orphaned'].append({'id':path.stem,'reason':'unreadable notification record'}); continue
        if row['state'] in ('accepted','dismissed'): continue
        observed=dict(row)
        orphaned=row['state'] in ('orphaned','sending')
        if row['state']=='sending': observed['reason']='send attempt interrupted/ongoing; outcome uncertain; no automatic retry'
        if row['state']=='pending':
            pid = row.get('worker_pid')
            try:
                if type(pid) is not int or pid <= 0:
                    raise ValueError('invalid worker PID')
                os.kill(pid, 0)
            except (OSError, ValueError, OverflowError):
                orphaned = True
                observed['reason'] = 'notification worker no longer exists'
            if probe:
                try:
                    if not reachable(inspect(row.get('target'))) and not reachable(inspect(row.get('fallback'))):
                        orphaned=True; observed['reason']='target and submit-time fallback inactive/unavailable'
                except ProbeError: pass  # A failed status probe is not evidence of an orphan.
        result['orphaned' if orphaned else 'pending'].append(observed)
    if result['orphaned']:
        print(f"WARNING: {len(result['orphaned'])} orphaned notification(s)",file=sys.stderr)
        older=0
        for row in result['orphaned']:
            age=max(0,time.time()-row.get('created_at',time.time()))
            if age>=72*3600:
                older+=1; continue
            print(f"  {row['id']} target={row.get('target','unknown')} age={age:.0f}s: {row.get('reason')}",file=sys.stderr)
        if older: print(f"  {older} orphaned notification(s) aged 72 h or more; dismiss: heavy notify-dismiss --older-than 72",file=sys.stderr)
    return result


def redeliver(identifier):
    with record(identifier) as (path,row):
        if not row: raise ValueError('notification not found: '+identifier)
        if row['state']!='orphaned': raise ValueError('only orphaned notifications can be redelivered')
        if not row.get('report'): raise ValueError('notification has no stored report')
        report=row['report']
        row.setdefault('redeliveries',[]).append({k:row.get(k) for k in ('attempts','reason','updated_at')})
        row.update(state='pending',recipient=None,reason=None,worker_pid=os.getpid()); save(path,row)
    return deliver(identifier,report)


def dismiss(identifier,*,before=None):
    with record(identifier) as (path,row):
        if not row: raise ValueError('notification not found: '+identifier)
        if row['state']=='dismissed': return False
        if before is not None:
            created=row.get('created_at')
            if not isinstance(created,(int,float)) or not math.isfinite(created) or created>before: return False
            if row['state']=='pending':
                try: os.kill(row.get('worker_pid'),0); return False
                except (OSError,TypeError): pass
            elif row['state'] not in ('orphaned','sending'): return False
        row.update(state='dismissed',dismissed_at=time.time()); save(path,row)
        return True


def dismiss_older_than(hours):
    if not math.isfinite(hours) or hours<0: raise ValueError('hours must be finite and nonnegative')
    before=time.time()-hours*3600; count=0
    for path in sorted(root().glob('*.json')):
        try: count+=dismiss(path.stem,before=before)
        except (OSError,ValueError):
            print('could not dismiss '+path.stem+': unreadable notification record',file=sys.stderr)
    return count
