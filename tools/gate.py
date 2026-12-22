"""Run project gates as private, detached sequences of scheduler submissions."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

from . import notifications
from .machine import gate_steps, heavy_mode, project_context, project_overlay, registry_path
from .machine import scheduler_invocation
from .registry_paths import checkout_identity


def run_root():
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state')
    return state/'agent-kit/gates'


def project_checkout(name):
    here = checkout_identity(Path.cwd())
    if name is None:
        if here:
            return here[0]
        raise ValueError('run gate from a Git worktree or select a registered --project')
    if here:
        try:
            if project_context(here[0])['name'] == name:
                return here[0]
        except (OSError, ValueError):
            # A different project's broken overlay cannot prevent name lookup.
            pass
    registry = registry_path()
    entries = tomllib.loads(registry.read_text()).get('repos', {}) if registry.exists() else {}
    matches = set()
    for common, entry in entries.items():
        repo = entry.get('repo')
        identity = checkout_identity(repo) if repo else None
        if identity and identity[1] == Path(common).resolve():
            try:
                data = project_overlay(identity=identity)
            except (OSError, ValueError):
                continue
            if data.get('project', identity[0].name) == name:
                matches.add(identity[0])
    if len(matches) != 1:
        raise ValueError(f'--project {name!r} must match one registered project')
    return matches.pop()


def execution_plan(project, *, share_results=True):
    steps = gate_steps(project['overlay'])
    if not steps:
        raise ValueError('project overlay has no declared [[gate.steps]]')
    mode = heavy_mode()
    scheduler = shutil.which(mode['path']) if mode['path'] else None
    if not scheduler:
        raise ValueError('gate run requires an executable heavy scheduler')
    scheduler = str(Path(scheduler).absolute())
    return [
        {'name': step['name'], 'class': step['class'], 'command': scheduler_invocation(
            scheduler, [*(['--share-result'] if share_results and step.get('share_result') else []),
                        step['class'], '--', *step['argv']], project)}
        for step in steps
    ]


def plan_digest(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def submit(args):
    checkout = project_checkout(args.project)
    receipt = launch(checkout, project_context(checkout), args.notify, args.notify_fallback)
    print(json.dumps(receipt))
    return 0


def launch(checkout, project, notify, notify_fallback, *, binding=None, run_id=None):
    if not notify or not notify.strip():
        raise ValueError('gate run requires PASEO_AGENT_ID or --notify AGENT_ID')
    if os.environ.get('HEAVY_PROJECT') is not None:
        raise ValueError('unset HEAVY_PROJECT and select the gate checkout with --project or cwd')
    plan = execution_plan(project, share_results=binding is None)
    if binding and binding['gate_plan_digest'] != plan_digest(plan):
        raise ValueError('gate plan changed before submission')
    root = run_root().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(checkout)).hexdigest()
    lock = os.open(root/f'{key}.lock', os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'a gate is already active for {checkout}') from None
        if run_id is None:
            directory = Path(tempfile.mkdtemp(prefix='gate-', dir=root))
        else:
            if not re.fullmatch(r'gate-[a-z0-9_]+', run_id):
                raise ValueError('invalid gate ID')
            directory = root/run_id
            directory.mkdir(mode=0o700)
        worker_log = directory/'worker.log'
        notification = uuid.uuid4().hex
        target = notifications.agent_id(notify)
        fallback = notifications.agent_id(notify_fallback)
        initial_route = (target, fallback, 'explicit' if fallback else 'unavailable')
        notifications.enqueue(notification, 'gate', initial_route, worker_log,
                              caller=os.environ.get('PASEO_AGENT_ID'))
        status = {'id': directory.name, 'state': 'starting', 'project': project['name'],
                  'checkout': str(checkout), 'notification': notification, 'submitted_at': time.time(),
                  'submitter_pid': os.getpid(),
                  'steps': [{'name': step['name'], 'class': step['class'], 'state': 'pending',
                             'log': str(directory/f'{index:02}.log')}
                            for index, step in enumerate(plan, start=1)]}
        if binding:
            status['binding'] = binding
        notifications.save(directory/'status.json', status)
        notifications.save(directory/'plan.json', plan)
        try:
            with worker_log.open('ab') as log:
                # The child keeps the checkout lock until every step has returned.
                command = [sys.executable, str(Path(__file__).resolve().parents[1]/'sync.py'),
                           'gate', '_worker', str(directory), str(lock)]
                # Integration removes the checkout before sending its completion notification.
                worker = subprocess.Popen(command, cwd=directory if binding else checkout, stdin=subprocess.DEVNULL,
                                          stdout=log, stderr=subprocess.STDOUT,
                                          start_new_session=True, pass_fds=(lock,))
        except OSError as exc:
            status.update(state='failed', reason=str(exc), finished_at=time.time())
            notifications.save(directory/'status.json', status)
            notifications.orphan(notification, 'gate worker launch failed: '+str(exc))
            raise
        # The worker owns status.json after launch. Record the PID separately
        # so a worker that exits before its first write is still diagnosable.
        try:
            notifications.save(directory/'worker.json', {'pid': worker.pid})
        except OSError as exc:
            print(f'gate worker started but its PID record could not be saved ({exc.strerror})', file=sys.stderr)
    finally:
        os.close(lock)
    return {'id': directory.name, 'pid': worker.pid, 'status': str(directory/'status.json'),
            'log': str(worker_log), 'notification': notification}


def verify_checkout(checkout, commit):
    from .release import git, ref

    def run(*args, allowed=(0,)):
        return git(checkout, '-c', 'core.fileMode=true', *args, allowed=allowed)

    entries = run('ls-files', '-v', '-z').stdout.split(b'\0')
    if (run('symbolic-ref', '-q', 'HEAD', allowed=(0, 1)).returncode != 1
            or ref(checkout, 'HEAD') != commit
            or any(entry[:1] == b'S' or entry[:1].islower() for entry in entries)
            or run('status', '--porcelain=v1', '-uno', '--ignore-submodules=none').stdout):
        raise ValueError(f'gate requires a clean detached checkout of {commit}')


def work(directory, lock):
    # Retain this inherited lease across submissions. Only the scheduler receives it.
    os.set_inheritable(lock, False)
    path = directory/'status.json'
    status = json.loads(path.read_text())
    notification = status['notification']
    status.update(state='running', pid=os.getpid(), started_at=time.time())
    notifications.save(path, status)
    code = 2
    try:
        notifications.attach(notification, os.getpid())
        with notifications.record(notification) as (_, record):
            target, fallback = record['target'], record['fallback']
        target, fallback, source = notifications.route_for(target, fallback)
        with notifications.record(notification) as (record_path, record):
            record.update(target=target, fallback=fallback, fallback_source=source)
            notifications.save(record_path, record)
        plan = directory/'plan.json'
        execution = json.loads(plan.read_text())
        plan.unlink()
        binding = status.get('binding')
        # A detached ordinary gate may have been queued by the previous runner.
        commands = execution['commands'] if isinstance(execution, dict) else [step['command'] for step in execution]
        if binding and plan_digest(execution) != binding['gate_plan_digest']:
            raise ValueError('recorded gate plan changed')
        for step, command in zip(status['steps'], commands, strict=True):
            if binding:
                verify_checkout(status['checkout'], binding['candidate'])
            step.update(state='submitted', started_at=time.time())
            notifications.save(path, status)
            try:
                with Path(step['log']).open('ab') as log:
                    result = subprocess.run(command, cwd=status['checkout'], stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT, pass_fds=(lock,),
                                            env={**os.environ, 'AGENT_KIT_GATE_ACTIVE': '1'})
                code = result.returncode if result.returncode >= 0 else 128-result.returncode
                if binding:
                    try:
                        verify_checkout(status['checkout'], binding['candidate'])
                    except (OSError, ValueError) as exc:
                        step['reason'] = str(exc)
                        code = 2
            except OSError as exc:
                step['reason'] = str(exc)
                code = 127
            step.update(state='passed' if code == 0 else 'failed', exit_code=code, finished_at=time.time())
            notifications.save(path, status)
            if code:
                break
    except (OSError, ValueError) as exc:
        status['reason'] = str(exc)
        code = 2
    finally:
        if status.get('binding'):
            from .release import git
            checkout = Path(status['checkout'])
            try:
                git(checkout.parent/'candidate.git', '-c', f'core.hooksPath={os.devnull}',
                    'worktree', 'remove', '--force', str(checkout))
            except (OSError, ValueError) as exc:
                status['cleanup_error'] = str(exc)
        for step in status['steps']:
            if step['state'] == 'pending':
                step['state'] = 'skipped'
        status.update(state='passed' if code == 0 else 'failed', exit_code=code, finished_at=time.time())
        notifications.save(path, status)
    os.close(lock)
    lines = [f"Project gate {status['state']} for {status['project']} (exit {code}).",
             f'Status: {path}']
    if binding := status.get('binding'):
        lines.append(f"Integration run: {binding['run_id']}")
    lines.extend(f"{step['name']}: {step['state']} — {step['log']}" for step in status['steps'])
    notifications.deliver(notification, '\n'.join(lines))
    return code


def read_status(identifier):
    if not re.fullmatch(r'gate-[a-z0-9_]+', identifier):
        raise ValueError('invalid gate ID')
    path = run_root()/identifier/'status.json'
    status = json.loads(path.read_text())
    if not isinstance(status, dict):
        raise ValueError('invalid gate status record')
    if status['state'] in ('starting', 'running'):
        pid = status.get('pid')
        if not pid:
            try:
                pid = json.loads((path.parent/'worker.json').read_text())['pid']
            except FileNotFoundError:
                pid = status['submitter_pid']
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            # Recheck the file in case the worker finished between read and probe.
            status = json.loads(path.read_text())
            if status['state'] in ('starting', 'running'):
                status.update(state='interrupted', reason='gate worker no longer exists')
    return status


def show(identifier):
    print(json.dumps(read_status(identifier), indent=2))
    return 0


def main(argv):
    if argv[:1] == ['_worker']:
        return work(Path(argv[1]), int(argv[2]))
    parser = argparse.ArgumentParser(prog='agent-kit gate', description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    run = sub.add_parser('run', help='submit the declared gate in a detached worker')
    run.add_argument('--project', help='registered project name (default: current Git worktree)')
    run.add_argument('--notify', default=os.environ.get('PASEO_AGENT_ID'), help='Paseo recipient')
    run.add_argument('--notify-fallback', help='alternate Paseo recipient')
    status = sub.add_parser('status', help='read a gate status file')
    status.add_argument('id')
    args = parser.parse_args(argv)
    return submit(args) if args.action == 'run' else show(args.id)
