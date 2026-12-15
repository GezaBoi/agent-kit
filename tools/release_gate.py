"""Run the release tests after the heavy runner admits the job."""
import argparse
from contextlib import suppress
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


GATE = ('-m', 'unittest', 'discover', '-s', 'tests', '-q')
GATE_TIMEOUT_MINUTES = 30
GATE_TIMED_OUT = 124
TERMINATION_GRACE_SECONDS = 1
KILL_WAIT_SECONDS = 5


def suite_group_running(group, timeout):
    status = subprocess.run(('ps', '-A', '-o', 'pgid=', '-o', 'stat='), check=True,
                            capture_output=True, text=True, timeout=timeout)
    # Orphaned zombies may stay in the group until their new parent reaps them.
    return any(pgid == str(group) and not state.startswith('Z')
               for pgid, state in map(str.split, status.stdout.splitlines()))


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


def run_suite():
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = signum

    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous = {sig: signal.signal(sig, interrupt) for sig in signals}
    try:
        process = subprocess.Popen((sys.executable, *GATE), start_new_session=True)
        deadline = time.monotonic() + GATE_TIMEOUT_MINUTES * 60
        wait_options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        while interrupted is None:
            # Keep the leader unreaped until we know whether the group needs
            # cleanup, so signals cannot hit a recycled process group ID.
            completed = os.waitid(os.P_PID, process.pid, wait_options)
            if interrupted is not None:
                break
            if completed is not None:
                code = process.wait()
                return str(code), code if code >= 0 else 128 - code
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                terminate_suite(process)
                return 'timeout', GATE_TIMED_OUT
            time.sleep(min(remaining, 0.05))
        terminate_suite(process)
        return 'interrupted', 128 + interrupted
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('result', type=Path)
    result = parser.parse_args(argv).result
    result.write_text('started', encoding='ascii')
    outcome, code = run_suite()
    result.write_text(outcome, encoding='ascii')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
