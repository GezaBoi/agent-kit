"""Run the release tests after the heavy runner admits the job."""
import argparse
from contextlib import contextmanager, suppress
import fcntl
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest


GATE = ('-m', 'unittest', 'discover', '-s', 'tests', '-q')
GATE_TIMEOUT_MINUTES = 75
MAX_GATE_TIMEOUT_MINUTES = 120
GATE_TIMEOUT_ENV = 'AGENT_KIT_RELEASE_GATE_TIMEOUT_MINUTES'
GATE_TIMEOUT_SETTING_ERROR = f'{GATE_TIMEOUT_ENV} must be a whole number from 1 to {MAX_GATE_TIMEOUT_MINUTES}'
GATE_TIMED_OUT = 124
TERMINATION_GRACE_SECONDS = 1
KILL_WAIT_SECONDS = 5
CANCELLATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
LOG_LIMIT = 256 * 1024
TEST_ID = re.compile(r'[\w]+(?:\.[\w]+)*\Z')
CANDIDATE_CHECKS = (
    ('pr-watch', '.', ('sh', 'tests/test-pr-watch.sh')),
    ('Work Board dependencies', 'plugins/work-board', ('npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund')),
    ('Work Board rehearsal', 'plugins/work-board', ('npm', 'run', 'rehearse')),
    ('Work Board typecheck', 'plugins/work-board', ('npm', 'run', 'typecheck')),
    ('Work Board clean load', '.', ('sh', 'tests/test-work-board-clean-load.sh')),
    ('dev-insights dependencies', 'plugins/dev-insights', ('npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund')),
    ('dev-insights tests', 'plugins/dev-insights', ('npm', 'test')),
    ('dev-insights typecheck', 'plugins/dev-insights', ('npm', 'run', 'typecheck')),
    ('Work Board server dependencies', 'server', ('npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund')),
    ('Work Board server tests', 'server', ('npm', 'run', 'test:gate')),
    ('Work Board server typecheck', 'server', ('npm', 'run', 'typecheck')),
    ('Work Board server schema drift', 'server', ('npm', 'run', 'drift')),
)


@contextmanager
def isolated_test_registry():
    home_config = Path.home()/'.config/agent-kit'
    xdg_config = Path(os.environ.get('XDG_CONFIG_HOME') or home_config.parent)/'agent-kit'
    configured = Path(os.environ.get('AGENT_KIT_CONFIG_HOME') or xdg_config).expanduser()
    protected = {str((directory/'repos.toml').resolve()) for directory in (home_config, xdg_config, configured)}
    with tempfile.TemporaryDirectory(prefix='agent-kit-test-config-') as scratch:
        isolated = Path(scratch)
        guard = isolated/'registry-guard'
        if inherited := os.environ.get('AGENT_KIT_TEST_REGISTRY_GUARD'):
            protected.update(Path(inherited).read_text().splitlines())
        guard.write_text('\n'.join(sorted(protected)))
        yield ({'AGENT_KIT_CONFIG_HOME': str(isolated/'config'),
                'AGENT_KIT_TEST_REGISTRY_GUARD': str(guard)}, guard.with_suffix('.violation'))


class GateTranscript:
    def __init__(self, path):
        self.path = path
        self.tail = b''
        self.truncated = False
        self.eof = False
        self.last_save = 0
        self.dirty = False
        self.write_failed = False

    def read(self, stream, delay):
        if self.eof:
            time.sleep(delay)
            self.flush_idle()
            return False
        if not select.select([stream], [], [], delay)[0]:
            self.flush_idle()
            return False
        chunk = os.read(stream.fileno(), 64 * 1024)
        if not chunk:
            self.eof = True
            return False
        self.add(chunk)
        return True

    def add(self, chunk):
        output = self.tail + chunk
        self.truncated |= len(output) > LOG_LIMIT
        self.tail = output[-LOG_LIMIT:]
        self.dirty = True
        self.flush_idle()

    def flush_idle(self):
        if self.dirty and time.monotonic() - self.last_save >= 0.1:
            self.save()

    def save(self):
        self.last_save = time.monotonic()
        if self.write_failed:
            return
        prefix = b'[Earlier output truncated]\n' if self.truncated else b''
        staged = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix='.gate-log-', delete=False) as file:
                staged = Path(file.name)
                file.write(prefix + self.tail[-(LOG_LIMIT - len(prefix)):])
            os.replace(staged, self.path)
            self.dirty = False
        except OSError:
            self.write_failed = True
            if staged is not None:
                with suppress(OSError):
                    staged.unlink()


def report_unittest_failures(path):
    # Match `python -m unittest` from the candidate while keeping the
    # trusted controller itself outside its import path.
    sys.path.insert(0, str(Path.cwd().resolve()))
    failures = {}

    class Result(unittest.TextTestResult):
        def remember(self, test):
            identifier = test.id()
            # unittest's class/module setup and teardown errors wrap the ID.
            if match := re.fullmatch(r'(?:setUp|tearDown)(?:Class|Module) \((.*)\)', identifier):
                identifier = match[1]
            if len(failures) < 30 and len(identifier) <= 512 and TEST_ID.fullmatch(identifier):
                failures[identifier] = None

        def addError(self, test, err):
            self.remember(test)
            super().addError(test, err)

        def addFailure(self, test, err):
            self.remember(test)
            super().addFailure(test, err)

        def addSubTest(self, test, subtest, err):
            if err is not None:
                self.remember(test)
            super().addSubTest(test, subtest, err)

        def addUnexpectedSuccess(self, test):
            self.remember(test)
            super().addUnexpectedSuccess(test)

    class Runner(unittest.TextTestRunner):
        resultclass = Result

    outcome = unittest.main(module=None, argv=['unittest', *GATE[2:]], testRunner=Runner, exit=False)
    try:
        path.write_text('\n'.join(failures), encoding='utf-8')
    except OSError:
        with suppress(OSError):
            path.with_suffix('.report-error').touch()
    if not outcome.result.testsRun and not outcome.result.skipped and outcome.result.wasSuccessful():
        return 5
    return int(not outcome.result.wasSuccessful())


def gate_state_path(result):
    return result.with_suffix('.state')


def close_admission(state):
    # Keep cancellation on the open inode so a late worker that already
    # opened the file still sees it after the parent removes the directory.
    os.pwrite(state.fileno(), b'1', 0)


def admission_closed(state):
    return bool(os.pread(state.fileno(), 1, 0))


def suite_group_running(group, timeout, *, skip_leader=False):
    status = subprocess.run(('ps', '-A', '-o', 'pid=', '-o', 'pgid=', '-o', 'stat='), check=True,
                            capture_output=True, text=True, timeout=timeout)
    # Orphaned zombies may stay in the group until their new parent reaps them.
    return any(pgid == str(group) and not state.startswith('Z') and (not skip_leader or pid != pgid)
               for pid, pgid, state in map(str.split, status.stdout.splitlines()))


def terminate_suite(process):
    # macOS can return EPERM when the only group member is a zombie.
    # The process-table check below confirms whether any live member remains.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)
    time.sleep(TERMINATION_GRACE_SECONDS)
    deadline = time.monotonic() + KILL_WAIT_SECONDS
    try:
        while True:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, KILL_WAIT_SECONDS)
            if not suite_group_running(process.pid, remaining):
                break
            time.sleep(min(0.05, remaining))
    finally:
        process.wait(timeout=max(0, deadline - time.monotonic()))


def supervise(status, argv):
    # Keep the group leader alive until its parent confirms the whole group
    # has stopped. A caught TERM resets to its default in the exec'd command.
    for sig in CANCELLATION_SIGNALS:
        signal.signal(sig, lambda *_: None)
    try:
        code = subprocess.run(argv, stdin=subprocess.DEVNULL).returncode
    except OSError as error:
        print(error, file=sys.stderr)
        code = 127
    os.write(status, str(code).encode('ascii'))
    os.close(status)
    sys.stdin.buffer.read(1)
    return 0


def gate_timeout_minutes():
    value = os.environ.get(GATE_TIMEOUT_ENV)
    if value is None:
        return GATE_TIMEOUT_MINUTES
    if not re.fullmatch(r'[0-9]{1,3}', value) or not 1 <= int(value) <= MAX_GATE_TIMEOUT_MINUTES:
        raise ValueError(GATE_TIMEOUT_SETTING_ERROR)
    return int(value)


def run_command(argv, cwd, transcript, cancellation, *, env=None, timeout_minutes=GATE_TIMEOUT_MINUTES):
    signum = cancellation()
    if signum is not None:
        return 'interrupted', 128 + signum
    reader, writer = os.pipe()
    try:
        try:
            supervisor = (sys.executable, '-I', str(Path(__file__).resolve()), '--supervise', str(writer), *argv)
            started = time.monotonic()
            process = subprocess.Popen(supervisor, cwd=cwd, env=env, start_new_session=True, pass_fds=(writer,),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE if transcript is not None else None,
                                       stderr=subprocess.STDOUT if transcript is not None else None)
        finally:
            os.close(writer)
        try:
            return await_command(process, reader, transcript, cancellation, started, timeout_minutes * 60)
        finally:
            process.stdin.close()
            if process.stdout is not None:
                with process.stdout:
                    for _ in range(16):
                        if not transcript.read(process.stdout, 0):
                            break
    finally:
        os.close(reader)


def await_command(process, status, transcript, cancellation, started, timeout_seconds):
    deadline = started + timeout_seconds
    while True:
        signum = cancellation()
        if signum is not None:
            terminate_suite(process)
            return 'interrupted', 128 + signum
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            terminate_suite(process)
            return f'timeout {round(now - started)}', GATE_TIMED_OUT
        delay = min(remaining, 0.05)
        if select.select([status], [], [], delay if transcript is None else 0)[0]:
            response = os.read(status, 32)
            if not response:
                terminate_suite(process)
                return '127', 127
            code = int(response)
            try:
                residual = suite_group_running(process.pid, KILL_WAIT_SECONDS, skip_leader=True)
            except (OSError, subprocess.SubprocessError):
                terminate_suite(process)
                raise
            if residual:
                terminate_suite(process)
            else:
                process.stdin.close()
                process.wait(timeout=KILL_WAIT_SECONDS)
            return str(code), code if code >= 0 else 128 - code
        if transcript is not None:
            transcript.read(process.stdout, delay)


def run_suite(state, checkout, transcript, complete, failures, admitted, timeout_minutes):
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum

    def cancellation():
        # A scheduler can receive the signal between admission and assigning
        # its worker PID. The parent records cancellation before forwarding it.
        return interrupted or (signal.SIGTERM if admission_closed(state) else None)

    previous = {sig: signal.signal(sig, interrupt) for sig in CANCELLATION_SIGNALS}
    try:
        unit = (sys.executable, *GATE)
        if failures is not None:
            unit = (sys.executable, '-I', str(Path(__file__).resolve()), '--unittest-failures', str(failures))
        checks = [('full unittest gate', '.', unit)]
        if complete:
            checks.extend(CANDIDATE_CHECKS)
        for label, directory, argv in checks:
            cwd = checkout/directory if checkout is not None else None
            if transcript is not None:
                transcript.eof = False
                transcript.add(f'\n=== {label} ===\n'.encode())
            try:
                if label == 'full unittest gate':
                    with isolated_test_registry() as (isolated_env, violation):
                        outcome, code = run_command(argv, cwd, transcript, cancellation,
                                                    env={**os.environ, **isolated_env},
                                                    timeout_minutes=timeout_minutes)
                        if violation.exists() and outcome != 'interrupted':
                            message = 'Tests attempted to access the machine registry'
                            if transcript is not None:
                                transcript.add((message+'\n').encode())
                            else:
                                print(message, file=sys.stderr)
                            outcome, code = '1', 1
                else:
                    outcome, code = run_command(argv, cwd, transcript, cancellation, timeout_minutes=timeout_minutes)
            except OSError as error:
                if transcript is not None:
                    transcript.add(f'{error}\n'.encode())
                outcome, code = '127', 127
            if code:
                if outcome.startswith('timeout '):
                    outcome += f' {admitted:.6f}'
                if label != 'full unittest gate' and outcome != 'interrupted':
                    outcome = f'{label}={outcome}'
                return outcome, code
        return '0', 0
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--supervise']:
        return supervise(int(argv[1]), argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('result', type=Path, nargs='?')
    parser.add_argument('--checkout', type=Path)
    parser.add_argument('--log', type=Path)
    parser.add_argument('--complete', action='store_true')
    parser.add_argument('--unittest-failures', type=Path)
    args = parser.parse_args(argv)
    if args.unittest_failures is not None:
        return report_unittest_failures(args.unittest_failures)
    result = args.result
    if result is None:
        parser.error('result is required')
    try:
        state = gate_state_path(result).open('r+b')
    except FileNotFoundError:
        return 128 + signal.SIGTERM
    with state:
        # A wrapper can exit before the suite drains. Hold this lock through
        # process-group cleanup and publication of the final result.
        fcntl.flock(state, fcntl.LOCK_EX)
        if admission_closed(state):
            return 128 + signal.SIGTERM
        admitted = time.monotonic()
        try:
            timeout_minutes = gate_timeout_minutes()
        except ValueError:
            result.write_text('invalid-timeout', encoding='ascii')
            return 2
        result.write_text('started', encoding='ascii')
        transcript = GateTranscript(args.log) if args.log else None
        failures = result.with_suffix('.failures') if args.log else None
        try:
            outcome, code = run_suite(state, args.checkout, transcript, args.complete, failures,
                                      admitted, timeout_minutes)
        finally:
            if transcript is not None:
                transcript.save()
        if transcript is not None and (transcript.write_failed or failures.with_suffix('.report-error').exists()):
            outcome += '\ndiagnostics incomplete'
        result.write_text(outcome, encoding='ascii')
        return code


if __name__ == '__main__':
    raise SystemExit(main())
