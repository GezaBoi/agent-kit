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
CANCELLATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def cancellation_path(result):
    return result.with_suffix('.cancel')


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


def run_suite(cancel_file):
    interrupted = None

    def interrupt(signum, frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = signum

    def cancellation():
        # A scheduler can receive the signal between admission and assigning
        # its worker PID. The parent records cancellation before forwarding it.
        return interrupted or (signal.SIGTERM if cancel_file.exists() else None)

    previous = {sig: signal.signal(sig, interrupt) for sig in CANCELLATION_SIGNALS}
    try:
        signum = cancellation()
        if signum is not None:
            return 'interrupted', 128 + signum
        process = subprocess.Popen((sys.executable, *GATE), start_new_session=True)
        deadline = time.monotonic() + GATE_TIMEOUT_MINUTES * 60
        while True:
            signum = cancellation()
            if signum is not None:
                terminate_suite(process)
                return 'interrupted', 128 + signum
            code = process.poll()
            if code is not None:
                return str(code), code if code >= 0 else 128 - code
            if interrupted is not None:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # The last poll left the leader unreaped. Its PID protects the
                # group identity until cleanup finishes, even if it exits now.
                terminate_suite(process)
                return 'timeout', GATE_TIMED_OUT
            time.sleep(min(remaining, 0.05))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('result', type=Path)
    result = parser.parse_args(argv).result
    result.write_text('started', encoding='ascii')
    outcome, code = run_suite(cancellation_path(result))
    result.write_text(outcome, encoding='ascii')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
