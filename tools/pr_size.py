"""Warn-only budget for committed, hand-written PR changes; never fetch refs."""
import argparse
import fnmatch
import json
import os
import subprocess
import sys
from .machine import project_context, pr_size

LOCKFILES = {'pnpm-lock.yaml','package-lock.json','yarn.lock','bun.lockb','uv.lock','poetry.lock','Cargo.lock','Gemfile.lock','go.sum','composer.lock'}


def git(*args):
    p = subprocess.run(['git', *args], capture_output=True)
    if p.returncode:
        raise ValueError(p.stderr.decode(errors='replace').strip() or 'git command failed')
    return p.stdout


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) or (p.startswith('**/') and fnmatch.fnmatchcase(path,p[3:])) for p in patterns)


def report(base=None, pr=None):
    os.chdir(git('rev-parse','--show-toplevel').decode().strip())
    data = project_context()['overlay']
    config = pr_size(data)
    head = 'HEAD'
    branch = git('symbolic-ref','--quiet','--short','HEAD').decode().strip() if git('rev-parse','--abbrev-ref','HEAD').strip() != b'HEAD' else 'HEAD'
    if pr:
        p = subprocess.run(['gh','pr','view',str(pr),'--json','baseRefName,headRefName'],capture_output=True,text=True)
        if p.returncode: raise ValueError(p.stderr.strip() or 'gh pr view failed')
        info = json.loads(p.stdout)
        branch = info['headRefName']
        # Prefer the local head branch, then its origin tracking ref.
        for candidate in ('refs/heads/'+branch, 'refs/remotes/origin/'+branch):
            if subprocess.run(['git','rev-parse','--verify',candidate+'^{commit}'],capture_output=True).returncode == 0:
                head = candidate; break
        else: raise ValueError(f'PR head ref {branch!r} is not local; fetch it explicitly')
        base = base or 'origin/'+info['baseRefName']
    base = base or config.get('base') or git('symbolic-ref','refs/remotes/origin/HEAD').decode().strip()
    if base.startswith('-'): raise ValueError('base must be a ref')
    for ref in (base,head):
        try: git('rev-parse','--verify',ref+'^{commit}')
        except ValueError: raise ValueError(f'ref {ref!r} is not resolvable locally; fetch it explicitly')
    merge_base = git('merge-base',base,head).decode().strip()
    raw = git('diff','--numstat','-z','--no-renames',merge_base+'...'+head,'--')
    files=[]; excluded={'default':0,'overlay':0,'generated':0}; excluded_files=0; binary=0
    for record in raw.split(b'\0'):
        if not record: continue
        additions,deletions,name = record.split(b'\t',2)
        path=name.decode(errors='surrogateescape')
        if additions == b'-': binary+=1; continue
        lines=int(additions)+int(deletions)
        attr=git('check-attr','-z','linguist-generated','--',path).split(b'\0')[2]
        reason = ('default' if path.rsplit('/',1)[-1] in LOCKFILES or matches(path,['**/__snapshots__/**','*.snap','*.min.js','*.min.css']) else
                  'overlay' if matches(path,config['exclude']) else
                  'generated' if attr not in (b'unspecified',b'unset',b'false') else None)
        if reason: excluded[reason]+=lines; excluded_files+=1
        else: files.append({'path':path,'lines':lines})
    total=sum(f['lines'] for f in files)
    status='ok' if total<=config['target'] else 'large' if total<=config['split_above'] else 'split'
    if matches(branch,config['exempt_branches']): status='exempt'
    return {'status':status,'counted_lines':total,'excluded_lines':excluded,'counted_files':len(files),'excluded_files':excluded_files,'binary_files':binary,'top_files':sorted(files,key=lambda f:(-f['lines'],f['path']))[:5],'base':base,'head':branch,'opted_in':'pr_size' in data,'target':config['target'],'split_above':config['split_above']}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base'); p.add_argument('--pr',type=int); p.add_argument('--json',action='store_true'); p.add_argument('--strict',action='store_true')
    a=p.parse_args(argv)
    try:
        if a.pr is not None and a.pr<=0: raise ValueError('--pr must be positive')
        r=report(a.base,a.pr)
        if a.json: print(json.dumps(r))
        else:
            if not r['opted_in']: print('Note: project has not opted in to [pr_size]; using defaults.')
            print(f"{r['status']}: {r['counted_lines']} counted lines in {r['counted_files']} files; excluded {r['excluded_lines']} in {r['excluded_files']} files; {r['binary_files']} binary files")
            for f in r['top_files']: print(f"  {f['lines']:>6}  {f['path']}")
        return int(a.strict and r['status']=='split')
    except (ValueError,OSError,KeyError) as e:
        print('agent-kit pr-size: '+str(e),file=sys.stderr); return 2
