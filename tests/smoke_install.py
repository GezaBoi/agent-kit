#!/usr/bin/env python3
"""Exercise the documented manual install against an isolated Paseo daemon."""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from durable_fixtures import durable_fixture

MATRIX = (('claude',), ('codex',), ('claude', 'codex'))


READ_BOARD_RPC = """
import { randomUUID } from 'node:crypto';
import { readFileSync, realpathSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const [executable, home, socket, workspaceId] = process.argv.slice(1);
const requireFromPaseo = createRequire(realpathSync(executable));
const sdk = requireFromPaseo.resolve('@getpaseo/client/node');
const { createHostClient } = await import(pathToFileURL(sdk).href);
const client = createHostClient('unix://' + socket, {
  clientId: randomUUID(),
  clientType: 'cli',
  localCredential: () => readFileSync(join(home, 'local-credential'), 'utf8').trim(),
  reconnect: { enabled: false },
});
try {
  await client.connect();
  const result = await client.invokePluginRpc('work-board', 'board.goals', {
    scope: { kind: 'workspace', workspaceId },
  });
  const goals = result.repositories.flatMap(repository => repository.goals);
  const items = goals.find(goal => goal.id === 'test-install')?.deliverables ?? [];
  if (!items.some(item => item.deliverable === 'test-item')) {
    throw new Error('Work Board RPC did not return the saved goal-linked item');
  }
} finally {
  await client.close();
}
"""


class CommandFailure(RuntimeError):
    def __init__(self, args, result):
        super().__init__(f'{args[0]} {args[1:3]} exited {result.returncode}\n{result.stdout}{result.stderr}')
        self.stdout = result.stdout


def run_case(root, project, source, ref, providers, tools):
    home = root / 'home'
    bin_dir = root / 'bin'
    checkout = home / 'installed kit'
    for folder in (home, bin_dir, project):
        folder.mkdir(mode=0o700, parents=True)
    for name in ('git', 'paseo', 'node', 'npm', 'python3', *providers):
        (bin_dir / name).symlink_to(tools[name])

    state = root / 'p'
    env = {
        'HOME': str(home),
        'PATH': os.pathsep.join(map(str, (home / '.local/bin', bin_dir, *os.defpath.split(os.pathsep)))),
        'SHELL': '/bin/sh',
        'PASEO_HOME': str(state),
        'PASEO_LISTEN': str(root / 'p.sock'),
        'PASEO_RELAY_ENABLED': 'false',
        'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0',
        'LC_ALL': 'C',
    }

    for provider in set(('claude', 'codex')) - set(providers):
        if shutil.which(provider, path=env['PATH']):
            raise RuntimeError(f'The {provider} executable is in the system PATH for this single-provider case.')

    def run(*args, cwd=home, path=None, timeout=90):
        command_env = env if path is None else {**env, 'PATH': path}
        result = subprocess.run(args, cwd=cwd, env=command_env, text=True,
                                capture_output=True, timeout=timeout)
        if result.returncode:
            raise CommandFailure(args, result)
        return result.stdout

    def paseo(*args):
        return run('paseo', '--home', str(state), *args)

    def kit(*args):
        return run('./agent-kit', *args, cwd=checkout)

    def board(*args):
        return json.loads(run('agent-kit', 'board', *args, '--json', cwd=project))

    run('git', 'clone', '--quiet', '--', source, str(checkout))
    if ref:
        run('git', 'checkout', '--quiet', ref, cwd=checkout)
        # Exercise candidate release content through the normal tagged install
        # without modifying the source clone or publishing a tag.
        version = 'v0.0.0-portability-smoke'
        run('git', 'tag', version, cwd=checkout)
    else:
        version = 'v' + (checkout / 'VERSION').read_text().strip()
    kit('link')
    kit('link', '--apply')
    run('agent-kit', 'link', '--check')
    run('git', 'init', '--quiet', cwd=project)
    run('git', '-c', 'user.name=Smoke Fixture', '-c', 'user.email=smoke@example.test',
        'commit', '--quiet', '--allow-empty', '-m', 'Fixture', cwd=project)
    run('agent-kit', 'instructions', 'init', cwd=project)

    with (root / 'daemon.log').open('w+') as log:
        daemon = subprocess.Popen(
            ['paseo', '--home', str(state), 'daemon', 'run'], cwd=home, env=env,
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            for _ in range(90):
                if daemon.poll() is not None:
                    raise RuntimeError('Isolated Paseo daemon exited during startup.')
                if (root / 'p.sock').exists():
                    status = json.loads(paseo('status', '--json'))
                    if status.get('connectedDaemon') == 'reachable':
                        break
                time.sleep(0.5)
            else:
                raise RuntimeError('Isolated Paseo daemon did not become reachable.')

            selection = ('--providers', ','.join(providers), '--json')
            for attempt in range(3):
                preview = json.loads(kit('machine-setup', *selection))
                try:
                    applied = json.loads(kit('machine-setup', *selection, '--apply',
                                             '--expect-plan', preview['plan_id']))
                    break
                except CommandFailure as error:
                    if attempt == 2 or 'approved plan no longer matches' not in error.stdout:
                        raise
                    # Provider catalog discovery can finish between preview and apply.
                    time.sleep(1)
            expected = providers[0] if len(providers) == 1 else 'mixed'
            if not applied['ok'] or applied['preset'] != expected:
                raise RuntimeError(f'Machine setup did not confirm the {expected} preset.')
            if applied['reload_required']:
                paseo('reload')
            paseo('daemon', 'config', 'set', 'pluginsEnabled', 'true')
            paseo('reload')
            paseo('plugin', 'install', str(checkout / 'plugins/work-board'))
            paseo('plugin', 'reload', 'work-board')
            plugin = json.loads(paseo('plugin', 'ls', 'work-board', '--json'))
            plugins = [plugin] if isinstance(plugin, dict) else plugin
            if not any(row.get('id') == 'work-board' and row.get('status') == 'running' for row in plugins):
                raise RuntimeError(f'Work Board plugin did not start: {plugin!r}')

            overlay = home / 'project.toml'
            overlay.write_text((checkout / 'core/templates/agent-kit.toml').read_text() +
                               '\n[orchestrator]\nowner = "Smoke Fixture"\n')
            kit('sync', str(project), '--mode', 'private', '--version', version, '--overlay', str(overlay))
            kit('doctor', str(project))
            linked = home / 'linked worktree'
            dispatcher = project / '.git/agent-kit-hooks/post-checkout'
            original = dispatcher.read_bytes()
            run(str(bin_dir / 'git'), 'worktree', 'add', '--quiet', '-b', 'linked', str(linked),
                cwd=project, path=os.defpath)
            kit('doctor', str(linked))
            if ref and dispatcher.read_bytes() != original:
                raise RuntimeError('Worktree materialization rewrote the portability candidate dispatcher.')
            workspace = json.loads(paseo('workspace', 'create', '--isolation', 'local', '--path', str(project),
                                         '--title', 'Fixture', '--json'))

            board('goal', 'create', 'Verify installation', '--id', 'test-install')
            board('add', 'Round trip', '--deliverable', 'test-item', '--goal-id', 'test-install')
            stored = json.loads(run('agent-kit', 'board', 'goal', 'list', '--json', cwd=linked))
            items = next(goal['deliverables'] for goal in stored['goals'] if goal['id'] == 'test-install')
            if not any(item['deliverable'] == 'test-item' for item in items):
                raise RuntimeError('Linked worktree could not read the recorded board item.')
            run('node', '--input-type=module', '-e', READ_BOARD_RPC, str(bin_dir / 'paseo'),
                str(state), str(root / 'p.sock'), workspace['workspaceId'], timeout=20)
            print(f'{sys.platform} {expected}: install, instructions init, private sync, doctor, Work Board PASS',
                  flush=True)
        except Exception:
            log.seek(0)
            for line in log:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event.get('level'), int) and event['level'] >= 40:
                    print(event.get('msg', 'Paseo warning'), file=sys.stderr)
            raise
        finally:
            # This process group belongs only to the foreground daemon above.
            try:
                os.killpg(daemon.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                daemon.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(daemon.pid, signal.SIGKILL)
                daemon.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='public URL or absolute path to a clone or bundle')
    parser.add_argument('--ref', help='test this candidate from the source instead of its current release tag')
    parser.add_argument('--preset', choices=('claude', 'codex', 'mixed'), help='run one matrix row')
    args = parser.parse_args()
    matrix = MATRIX if args.preset is None else (MATRIX[('claude', 'codex', 'mixed').index(args.preset)],)
    tools = {}
    for name in sorted({'git', 'paseo', 'node', 'npm', 'python3', *(name for row in matrix for name in row)}):
        path = shutil.which(name)
        if not path:
            parser.error(f'{name} must be available on PATH')
        tools[name] = Path(path).absolute()
    for providers in matrix:
        # Keep the Unix socket path below the platform's length limit.
        with (tempfile.TemporaryDirectory(prefix='kit-', dir='/tmp') as scratch,
              durable_fixture('agent-kit-smoke-') as fixture):
            run_case(Path(scratch).resolve(), Path(fixture)/'fixture project', args.source, args.ref, providers, tools)


if __name__ == '__main__':
    main()
