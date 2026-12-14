"""Run the release tests after the heavy runner admits the job."""
import subprocess
import sys


GATE = ('-m', 'unittest', 'discover', '-s', 'tests', '-q')
GATE_TIMEOUT_MINUTES = 30
GATE_TIMED_OUT = 124


def main():
    try:
        return subprocess.run((sys.executable, *GATE), timeout=GATE_TIMEOUT_MINUTES * 60).returncode
    except subprocess.TimeoutExpired:
        return GATE_TIMED_OUT


if __name__ == '__main__':
    raise SystemExit(main())
