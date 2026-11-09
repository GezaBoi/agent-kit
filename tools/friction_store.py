"""Append-only friction history; each event carries a complete, versioned item state."""
import contextlib
import copy
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import uuid

STATES = ('open', 'fix-agreed', 'solved', 'archived')
DEFAULTS = {'proposal_occurrences': 3, 'proposal_lost_minutes': 120,
            'proposal_human_interruptions': 1}

def validate_config(data):
    config = data.get('friction', {})
    if not isinstance(config, dict) or set(config) - {*DEFAULTS, 'storage_dir'}:
        raise ValueError('unknown friction configuration field')
    for key in DEFAULTS:
        if key in config:
            value = config[key]
            numeric(value, key, integer=key != 'proposal_lost_minutes')
            if value <= 0: raise ValueError(key+' must be positive')
    if 'storage_dir' in config:
        if not isinstance(config['storage_dir'], str) or not Path(config['storage_dir']).expanduser().is_absolute():
            raise ValueError('friction.storage_dir must be an absolute directory outside repositories')
    return {**DEFAULTS, **config}

def timestamp(value=None):
    if value is None: return datetime.now(timezone.utc)
    if isinstance(value, datetime): result = value
    else:
        if not isinstance(value,str): raise ValueError('timestamp must be ISO date/time text')
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None: result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)

def iso(value): return timestamp(value).isoformat().replace('+00:00', 'Z')

def numeric(value, name, integer=False):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)) or value < 0 or (integer and type(value) is not int):
        raise ValueError(name+' must be a finite nonnegative '+('integer' if integer else 'number'))
    return value

def text(value, name, required=False):
    if not isinstance(value, str) or (required and not value.strip()): raise ValueError(name+' must be text'+(' and nonempty' if required else ''))
    return value.strip()

def strings(value, name):
    if not isinstance(value, list) or not all(isinstance(x,str) and x.strip() for x in value):
        raise ValueError(name+' must be a list of nonempty strings')
    return list(dict.fromkeys(value))

def normalize(value): return ' '.join(re.findall(r'\w+', value.casefold()))

def similar(a, b):
    what_a, what_b = normalize(a['what']), normalize(b['what'])
    cause_a, cause_b = normalize(a['cause']), normalize(b['cause'])
    if not cause_a or not cause_b: return what_a == what_b and cause_a == cause_b
    return (SequenceMatcher(None, what_a, what_b).ratio() >= .86 and
            SequenceMatcher(None, cause_a, cause_b).ratio() >= .8)

def safe_directory(path):
    path = Path(path).expanduser()
    if not path.is_absolute(): raise ValueError('friction storage must be an absolute directory')
    path = path.resolve()
    ancestor = path
    while not ancestor.exists(): ancestor = ancestor.parent
    probe = subprocess.run(['git','-C',str(ancestor),'rev-parse','--absolute-git-dir'],
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if probe.returncode == 0: raise ValueError('friction storage must be outside every Git repository')
    return path

def project_file(directory, project):
    text(project, 'project', True)
    slug = re.sub(r'[^A-Za-z0-9._-]', '-', project).strip('.-')[:100] or 'project'
    if slug != project: slug += '-'+hashlib.sha256(project.encode()).hexdigest()[:12]
    return Path(directory)/(slug+'.jsonl')

class Store:
    def __init__(self, path, project, config=None, clock=None):
        self.path = Path(path)
        self.project = text(project, 'project', True)
        self.config = validate_config({'friction': config or {}})
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @contextlib.contextmanager
    def transaction(self):
        safe_directory(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink(): raise ValueError('refusing symlink friction store')
        fd = os.open(self.path, os.O_RDWR|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd,'a+',encoding='utf-8') as stream:
            os.fchmod(stream.fileno(),0o600)
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            items = {}
            for number, line in enumerate(stream,1):
                try:
                    if not line.endswith('\n'): raise ValueError('unterminated event')
                    event = json.loads(line)
                    if event['schema_version'] != 1 or event['item']['project'] != self.project:
                        raise ValueError('schema/project mismatch')
                    items[event['item']['id']] = event['item']
                except (ValueError,KeyError,TypeError) as exc:
                    raise ValueError(f'{self.path}:{number}: invalid friction event; restore/repair history explicitly') from exc
            self.expire(stream, items)
            yield stream, items

    def append(self, stream, item, action, evidence=''):
        event = {'schema_version':1,'event_id':uuid.uuid4().hex,'at':iso(self.clock()),
                 'action':action,'evidence':evidence,'item':item}
        stream.write(json.dumps(event,ensure_ascii=False,allow_nan=False)+'\n')
        stream.flush(); os.fsync(stream.fileno())

    def expire(self, stream, items):
        now = timestamp(self.clock())
        for item in items.values():
            watched = item['state']=='solved' and now >= timestamp(item['watch_until'])
            oneoff = (item['state']=='open' and item['kind']=='one-off' and item['count']==1
                      and now >= timestamp(item['last_seen'])+timedelta(days=30))
            if watched or oneoff:
                item['state']='archived'; item['archived_at']=iso(now)
                self.append(stream,item,'auto-archive','14-day watch completed' if watched else 'nonrecurring one-off expired')

    def items(self):
        with self.transaction() as (_,items): return copy.deepcopy(list(items.values()))

    def due(self, item):
        return item['state']=='open' and (item['count'] >= self.config['proposal_occurrences'] or
            (item['lost_minutes'] or 0) >= self.config['proposal_lost_minutes'] or
            item['human_interruptions'] >= self.config['proposal_human_interruptions'])

    def add(self, data, historical=False):
        data = copy.deepcopy(data)
        allowed = {'id','what','cause','confidence','kind','scope','fix_idea','owner','lost_minutes',
            'estimated_tokens','estimated_usd','agent_ids','links','human_interruptions','count',
            'occurrence_id','at','cost_note','source_note','first_seen','last_seen','state','solved_at','watch_until'}
        if set(data)-allowed: raise ValueError('unknown friction fields: '+', '.join(sorted(set(data)-allowed)))
        what = text(data.get('what',''),'what',True)
        cause = text(data.get('cause',''),'cause')
        for field in ('id','fix_idea','owner','occurrence_id','cost_note','source_note'):
            if field in data: text(data[field],field,field in ('id','occurrence_id'))
        kind = data.get('kind','one-off')
        if kind not in ('one-off','systemic'): raise ValueError('kind must be one-off or systemic')
        confidence = data.get('confidence','unknown')
        if confidence not in ('unknown','low','medium','high'): raise ValueError('invalid cause confidence')
        if data.get('scope','project') not in ('project','kit'): raise ValueError('scope must be project or kit')
        for field in ('lost_minutes','estimated_tokens','estimated_usd'):
            if data.get(field) is not None: numeric(data[field],field,integer=field=='estimated_tokens')
        count = numeric(data.get('count',1),'count',integer=True)
        if count < 1: raise ValueError('count must be positive')
        human = numeric(data.get('human_interruptions',0),'human_interruptions',integer=True)
        agents = strings(data.get('agent_ids',[]),'agent_ids')
        links = data.get('links',{})
        if not isinstance(links,dict) or set(links)-{'prs','agent_ids','commits','other'}: raise ValueError('invalid links')
        links = {key:strings(links.get(key,[]),'links.'+key) for key in ('prs','agent_ids','commits','other')}
        links['agent_ids'] = list(dict.fromkeys(links['agent_ids']+agents))
        agents = list(dict.fromkeys(agents+links['agent_ids']))
        at = timestamp(data.get('at') or data.get('last_seen') or self.clock())
        first = timestamp(data.get('first_seen') or at)
        if first > at or at > timestamp(self.clock()): raise ValueError('episode dates must be ordered and not in the future')
        occurrence = {'id':data.get('occurrence_id') or uuid.uuid4().hex, 'at':iso(at),
            'count':count,'lost_minutes':data.get('lost_minutes'),'estimated_tokens':data.get('estimated_tokens'),
            'estimated_usd':data.get('estimated_usd'),'human_interruptions':human,'agent_ids':agents,
            'links':links,'what':what,'cause':cause,'confidence':confidence,'cost_note':data.get('cost_note',''),'source_note':data.get('source_note','')}
        if historical:
            state = data.get('state','open')
            if state not in STATES: raise ValueError('invalid imported state')
            solved = timestamp(data.get('solved_at') or at) if state=='solved' else None
            watch = timestamp(data.get('watch_until') or (solved+timedelta(days=14))) if solved else None
            if solved and (solved > timestamp(self.clock()) or watch < solved): raise ValueError('invalid imported watch dates')
        with self.transaction() as (stream,items):
            item = items.get(data.get('id')) if data.get('id') else next((x for x in items.values() if similar(x,{'what':what,'cause':cause})),None)
            if item and any(x['id']==occurrence['id'] for x in item['occurrences']):
                return copy.deepcopy(item), self.due(item)
            if not item:
                item = {'id':data.get('id') or uuid.uuid4().hex[:12], 'project':self.project,
                    'first_seen':iso(first),'last_seen':iso(at),'what':what,'cause':cause,'confidence':confidence,
                    'kind':kind,'scope':data.get('scope','project'),'fix_idea':data.get('fix_idea',''),
                    'state':'open','owner':data.get('owner',''),'count':0,'lost_minutes':None,
                    'estimated_tokens':None,'estimated_usd':None,'agent_ids':[],'human_interruptions':0,
                    'links':{key:[] for key in links},'occurrences':[], 'solved_at':None,'watch_until':None,'archived_at':None}
                if historical:
                    item['state']=state
                    item['solved_at']=iso(solved) if solved else None
                    item['watch_until']=iso(watch) if watch else None
            elif item['state'] in ('solved','archived') and (not item['solved_at'] or at >= timestamp(item['solved_at'])):
                item['state']='open'; item['solved_at']=None; item['watch_until']=None; item['archived_at']=None
            item['first_seen']=iso(min(timestamp(item['first_seen']),first))
            item['last_seen']=iso(max(timestamp(item['last_seen']),at))
            for field in ('fix_idea','owner','confidence'):
                if data.get(field): item[field]=data[field]
            if kind=='systemic': item['kind']='systemic'
            if data.get('scope')=='kit': item['scope']='kit'
            item['count']+=count; item['human_interruptions']+=human
            for field in ('lost_minutes','estimated_tokens','estimated_usd'):
                if occurrence[field] is not None: item[field]=(item[field] or 0)+occurrence[field]
            item['agent_ids']=list(dict.fromkeys(item['agent_ids']+agents))
            for key in links: item['links'][key]=list(dict.fromkeys(item['links'][key]+links[key]))
            item['occurrences'].append(occurrence)
            self.append(stream,item,'import' if historical else 'add')
            return copy.deepcopy(item),self.due(item)

    def set_state(self, identifier, state, evidence='', owner=None):
        if state not in STATES: raise ValueError('invalid state')
        if state in ('fix-agreed','solved'): text(evidence,'authorization/verification evidence',True)
        if owner is not None: text(owner,'owner',True)
        with self.transaction() as (stream,items):
            if identifier not in items: raise ValueError('unknown friction id: '+identifier)
            item=items[identifier]
            if state == item['state']: return copy.deepcopy(item)
            allowed={'open':('fix-agreed',),'fix-agreed':('open','solved'),'solved':('open',),'archived':('open',)}
            if state not in allowed[item['state']]: raise ValueError('invalid lifecycle transition; archival requires completed watch/expiry')
            item['state']=state
            if owner: item['owner']=owner
            item['solved_at']=iso(self.clock()) if state=='solved' else None
            item['watch_until']=iso(timestamp(self.clock())+timedelta(days=14)) if state=='solved' else None
            item['archived_at']=None
            self.append(stream,item,'set-state',evidence)
            return copy.deepcopy(item)


def digest(items, week=None):
    selected=[]
    for original in items:
        if original['state'] not in ('open','fix-agreed'): continue
        item=copy.deepcopy(original)
        episodes=item['occurrences']
        if week:
            episodes=[x for x in episodes if timestamp(x['at']).strftime('%G-W%V')==week]
            if not episodes: continue
            item['lifetime_count']=item['count']
            item['occurrences']=episodes
            item['agent_ids']=list(dict.fromkeys(agent for episode in episodes for agent in episode['agent_ids']))
            for field in ('count','lost_minutes','estimated_tokens','estimated_usd','human_interruptions'):
                known=[x[field] for x in episodes if x[field] is not None]
                item[field]=sum(known) if known else None
        selected.append(item)
    selected.sort(key=lambda x:(-x['human_interruptions'],-x['count'],-(x['lost_minutes'] or 0),
                                -(x['estimated_usd'] or 0),-(x['estimated_tokens'] or 0),x['project'],x['id']))
    return {'schema_version':1,'week':week,'ranking':['human_interruptions','occurrences','lost_minutes','estimated_usd','estimated_tokens'],
            'actionable_items':len(selected),'top':selected[:3]}


def import_json(store, path):
    raw=json.loads(Path(path).read_text())
    if not isinstance(raw,list): raise ValueError('JSON import must be an array of item objects')
    results=[]
    # Validate and import snapshots through observations, with stable per-source replay keys.
    for row in raw:
        if not isinstance(row,dict): raise ValueError('each JSON import item must be an object')
        row=dict(row)
        if row.pop('project',store.project)!=store.project: raise ValueError('import project mismatch')
        row.setdefault('id','import-'+hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest()[:16])
        row.setdefault('occurrence_id','json-'+hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest())
        results.append(store.add(row,historical=True)[0])
    return results


def import_md(store, path):
    rows=[]; headers=None
    for line in Path(path).read_text().splitlines():
        if not line.lstrip().startswith('|'): continue
        cells=[x.strip().replace('\\|','|') for x in re.split(r'(?<!\\)\|',line.strip().strip('|'))]
        if headers is None:
            if 'What' in cells and 'First seen' in cells: headers=cells
            continue
        if all(re.fullmatch(r'[:\s-]*',x) for x in cells): continue
        if len(cells)!=len(headers): raise ValueError('malformed friction Markdown row')
        row=dict(zip(headers,cells)); cost=row.get('Cost',''); state=row.get('State','open').lower()
        note=cost.replace(',','')
        money=re.search(r'\$\s*([\d.]+)',note)
        duration=re.search(r'~?\s*(\d+(?:\.\d+)?)\s*(?:[–-]\s*(\d+(?:\.\d+)?))?\+?\s*(h(?:ours?)?|min(?:utes?)?)\b',note)
        minutes=None
        if duration:
            minutes=float(duration[1])*(60 if duration[3].startswith('h') else 1)
            multiplier=re.search(r'[×x]\s*(\d+)',note)
            if multiplier: minutes*=int(multiplier[1])
        mapped='solved' if state.startswith('solved') else 'fix-agreed' if state.startswith('fix agreed') else 'archived' if state.startswith('archived') else 'open'
        first=timestamp(row['First seen'])
        seen=first
        identifier='md-'+hashlib.sha256((str(Path(path).resolve())+'#'+row.get('#',row['What'])).encode()).hexdigest()[:16]
        data={'id':identifier,'occurrence_id':identifier,'what':row['What'],'first_seen':iso(first),'last_seen':iso(seen),
            'kind':'one-off' if row.get('Kind','').startswith('one-off') else 'systemic',
            'cause':row.get('Cause',''),'confidence':'unknown','fix_idea':row.get('Fix idea',''),
            'count':int(row.get('Count','1')),'lost_minutes':minutes,'estimated_usd':float(money[1]) if money else None,
            'cost_note':cost,'source_note':json.dumps(row,ensure_ascii=False),'state':mapped,'links':{'other':[str(Path(path).resolve())]}}
        watch=re.search(r'watch until\s+(\d{4}-\d{2}-\d{2})',state)
        solved=re.search(r'solved\s+(\d{4}-\d{2}-\d{2})',state)
        if watch:
            data['watch_until']=iso(timestamp(watch[1])); data['solved_at']=iso(timestamp(watch[1])-timedelta(days=14))
        elif solved: data['solved_at']=iso(timestamp(solved[1]))
        elif mapped=='solved': data['solved_at']=iso(store.clock())
        rows.append(store.add(data,historical=True)[0])
    if headers is None: raise ValueError('no supported friction Markdown table found')
    return rows


def known_directories(default_root, directory):
    """Local directory index lets aggregation include previously used overlay/env roots."""
    root=safe_directory(default_root)
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=root/'.directories'
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'a+',encoding='utf-8') as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        os.fchmod(stream.fileno(),0o600)
        stream.seek(0)
        directories=[safe_directory(json.loads(line)) for line in stream]
        if directory not in directories:
            stream.write(json.dumps(str(directory))+'\n'); stream.flush(); os.fsync(stream.fileno())
            directories.append(directory)
    return list(dict.fromkeys([root,*directories]))


def directory_items(directories, config):
    items=[]
    seen=set()
    for directory in directories:
        safe_directory(directory)
        for path in sorted(Path(directory).glob('*.jsonl')):
            resolved=path.resolve()
            if resolved in seen: continue
            seen.add(resolved)
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(fd,encoding='utf-8') as stream:
                fcntl.flock(stream,fcntl.LOCK_SH)
                line=stream.readline()
                if not line: continue
                first=json.loads(line)
            items.extend(Store(path,first['item']['project'],config).items())
    return items
