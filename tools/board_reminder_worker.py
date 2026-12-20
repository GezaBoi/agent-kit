"""Transfer reminder delivery between installed kits and stop isolated workers."""
from contextlib import contextmanager, ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from . import board_reminders as reminders, board_store as store

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'tools.board_reminder_worker'
LEGACY_MODULE = 'tools.board_reminders'
WORKER = 'reminder-worker.lock'
ADMISSION = 'reminder-handoff.lock'
DELIVERY = 'reminder-delivery.lock'
TARGET = 'reminder-target'
INTERVAL = 60
STARTUP_TIMEOUT = 5
STARTUP_READY = b'R'
STARTUP_ACCEPTED = b'A'


def paseo_home(env):
    home = Path(env.get('HOME') or pwd.getpwuid(os.getuid()).pw_dir)
    return Path(env.get('PASEO_HOME') or home/'.paseo').expanduser().resolve()


def state_directory(env):
    home = Path(env.get('HOME') or pwd.getpwuid(os.getuid()).pw_dir)
    return (Path(env.get('XDG_STATE_HOME') or home/'.local/state').expanduser()/'agent-kit'/'board').resolve()


def target(directory, home):
    try:
        fd = os.open(directory/TARGET, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        store.ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
        row = json.loads(stream.read(16384))
    if (not isinstance(row, dict) or type(row.get('selected')) is not bool
            or not isinstance(row.get('generation'), str)
            or 'install' not in row or not (row['install'] is None
                or isinstance(row['install'], str) and Path(row['install']).is_absolute())):
        raise ValueError('invalid Board reminder target')
    if row.get('home') != str(home):
        raise ValueError('the Board reminder state belongs to a different Paseo home')
    return row


def write_target(directory, row):
    if row is None:
        (directory/TARGET).unlink(missing_ok=True)
        return
    fd, temp = tempfile.mkstemp(prefix='.reminder-target-', dir=directory)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(row, stream)
        os.replace(temp, directory/TARGET)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def spawn(install, inherited=None, generation=None, *, module=MODULE):
    command = [sys.executable, '-m', module]
    options = dict(cwd=install, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, start_new_session=True)
    if inherited is None:
        subprocess.Popen(command, **options)
        return
    parent, child = socket.socketpair()
    with parent, child:
        command.extend((str(inherited), generation, str(child.fileno())))
        process = subprocess.Popen(command, **options, pass_fds=(inherited, child.fileno()))
        child.close()
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT
            readable, _, _ = select.select([parent], [], [], STARTUP_TIMEOUT)
            if readable and parent.recv(1) != STARTUP_READY:
                raise ValueError('the successor Board reminder worker exited before initializing')
            if not readable or time.monotonic() >= deadline:
                raise ValueError('the successor Board reminder worker did not become ready in time')
            parent.sendall(STARTUP_ACCEPTED)
        except BaseException:
            # Reject the successor before reaping it. Readiness may arrive
            # after the deadline and before the kill reaches the child.
            with suppress(OSError):
                parent.shutdown(socket.SHUT_WR)
            # Reap the successor while the transfer still owns the worker lock.
            with suppress(ProcessLookupError):
                process.kill()
            process.wait(timeout=STARTUP_TIMEOUT)
            raise


def launch():
    if os.environ.get('AGENT_KIT_BOARD_REMINDER_AUTOSTART') != '0':
        spawn(ROOT)


def pending(directory):
    days, _, _ = reminders.settings()
    timestamp = store.now()
    return any(reminders.needs_worker(data, timestamp, days)
               for data in store.discovery(directory, on_error=lambda _key: None))


def active(directory, home, generation):
    chosen = target(directory, home)
    return chosen is not None and chosen['install'] == str(ROOT) and chosen['generation'] == generation


def work(directory, home, generation, worker):
    while active(directory, home, generation):
        if not reminders.run(directory)['pending']:
            # A writer either reaches this final read or its launch starts
            # after we release admission and the worker lock together.
            while active(directory, home, generation):
                with reminders.lock(directory, ADMISSION) as admission:
                    if admission:
                        if not pending(directory):
                            worker.close()
                            return
                        break
                # The transfer can change the target while it holds admission.
                time.sleep(.1)
        until = time.monotonic() + INTERVAL
        while time.monotonic() < until and active(directory, home, generation):
            time.sleep(1)


def main():
    directory = store.board_directory()
    if not directory.exists():
        return
    home = paseo_home(os.environ)
    with ExitStack() as worker:
        if len(sys.argv) > 1:
            _, inherited, generation, channel = sys.argv
            fd = int(inherited)
            os.set_inheritable(fd, False)
            worker.enter_context(os.fdopen(fd, 'r+'))
            if not os.path.samestat(os.fstat(fd), (directory/WORKER).lstat()):
                raise ValueError('inherited reminder lock does not belong to this Board')
            with socket.socket(fileno=int(channel)) as startup:
                startup.set_inheritable(False)
                if not active(directory, home, generation):
                    return
                reminders.settings()
                startup.settimeout(STARTUP_TIMEOUT)
                try:
                    startup.sendall(STARTUP_READY)
                    if startup.recv(1) != STARTUP_ACCEPTED:
                        return
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    return
        else:
            with reminders.lock(directory, ADMISSION, blocking=True):
                chosen = target(directory, home)
                if chosen is not None and chosen['selected'] and chosen['install'] != str(ROOT):
                    if chosen['install'] is not None:
                        spawn(chosen['install'])
                    return
                if not worker.enter_context(reminders.lock(directory, WORKER)):
                    return
                if chosen is None or not chosen['selected']:
                    chosen = {'home': str(home), 'install': str(ROOT), 'selected': False,
                              'generation': uuid4().hex}
                    write_target(directory, chosen)
                generation = chosen['generation']
        work(directory, home, generation, worker)


def lsof(*args):
    result = subprocess.run(['lsof', '-nP', *args], capture_output=True, timeout=5)
    if result.returncode or result.stderr:
        return b''
    return result.stdout


def process_arguments(pid):
    if sys.platform.startswith('linux'):
        process = Path('/proc')/str(pid)
        return ((process/'exe').resolve(strict=True),
                (process/'cmdline').read_bytes().rstrip(b'\0').split(b'\0'),
                (process/'environ').read_bytes().split(b'\0'))
    if sys.platform != 'darwin':
        raise ValueError('unsupported process inspection platform')
    # KERN_PROCARGS2 exposes the executable, argv count, and NUL-delimited
    # arguments and environment without interpreting whitespace in values.
    import ctypes
    import struct

    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(os.sysconf('SC_ARG_MAX'))
    buffer = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, len(mib), buffer, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), 'cannot read reminder process arguments')
    argc, = struct.unpack_from('=i', buffer)
    executable, _, rest = buffer.raw[4:size.value].partition(b'\0')
    fields = rest.lstrip(b'\0').split(b'\0')
    return Path(os.fsdecode(executable)).resolve(strict=True), fields[:argc], fields[argc:]


def legacy_worker(directory, home, cache):
    """Verify the sole opener while both admission and delivery are held."""
    evidence = 'lock opener'
    try:
        opened = lsof('-F0p', '--', str(directory/WORKER))
        match = re.fullmatch(rb'p([1-9][0-9]*)\0\n(?:f[0-9]+\0\n)+', opened)
        if match is None:
            raise ValueError
        pid = int(match[1])
        evidence = 'install directory'
        selected = lsof('-a', '-p', str(pid), '-d', 'cwd', '-F0pfn')
        cwd = re.fullmatch(rb'p'+match[1]+rb'\0\nfcwd\0n(/[^\0]*)\0\n', selected)
        if cwd is None:
            raise ValueError
        install = Path(os.fsdecode(cwd[1]))
        if install.parent != cache or install.is_symlink() or install.resolve(strict=True) != install:
            raise ValueError
        evidence = 'install manifest'
        manifest_path = install/'MANIFEST.json'
        source = install/'tools'/'board_reminders.py'
        if manifest_path.is_symlink() or source.resolve(strict=True) != source:
            raise ValueError
        receipt = json.loads(manifest_path.read_text())
        files = receipt['files']
        manifest_hash = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        if (manifest_hash != receipt['hash'] or install.name != f'{receipt["version"]}-{manifest_hash[:16]}'
                or hashlib.sha256(source.read_bytes()).hexdigest() != files['tools/board_reminders.py']):
            raise ValueError
        evidence = 'worker command'
        executable, argv, fields = process_arguments(pid)
        if (len(argv) != 3 or argv[1:] != [b'-m', LEGACY_MODULE.encode()]
                or not re.fullmatch(r'python(?:[0-9]+(?:\.[0-9]+)*t?)?', executable.name, re.IGNORECASE)
                or Path(os.fsdecode(argv[0])).resolve(strict=True) != executable):
            raise ValueError
        evidence = 'Paseo home and Board state'
        env = {}
        for field in fields:
            name, _, value = field.partition(b'=')
            key = os.fsdecode(name)
            if key in {'HOME', 'PASEO_HOME', 'XDG_STATE_HOME'}:
                if key in env or (value and not value.startswith(b'/')):
                    raise ValueError
                env[key] = os.fsdecode(value)
        if paseo_home(env) == home and state_directory(env) == directory:
            return pid, install
        raise ValueError
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError(f'could not verify the previous Board reminder worker ({evidence})') from None


@contextmanager
def wait_lock(directory, name, seconds):
    deadline = time.monotonic() + seconds
    while True:
        with reminders.lock(directory, name) as held:
            if held:
                yield held
                return
        if time.monotonic() >= deadline:
            yield False
            return
        time.sleep(.05)


@contextmanager
def worker_slot(directory, home, cache):
    with wait_lock(directory, WORKER, 2) as worker:
        if worker:
            yield worker, None
            return
    with ExitStack() as held:
        legacy_install = None
        with wait_lock(directory, DELIVERY, 30) as delivery:
            if not delivery:
                raise ValueError('the Board reminder delivery did not finish in time')
            worker = held.enter_context(wait_lock(directory, WORKER, 2))
            if not worker:
                unverified = None
                try:
                    pid, install = legacy_worker(directory, home, cache)
                except ValueError as error:
                    unverified = error
                # The worker may have exited during inspection. Admission
                # still reserves its slot for this transfer.
                worker = held.enter_context(wait_lock(directory, WORKER, 0))
                if not worker:
                    if unverified is not None:
                        raise unverified
                    # Admission excludes contenders and delivery excludes sends.
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
                    worker = held.enter_context(wait_lock(directory, WORKER, 5))
                    if not worker:
                        raise ValueError('the previous Board reminder worker did not stop')
                    legacy_install = install
        # Keep worker admission reserved and let the successor deliver immediately.
        yield worker, legacy_install


def refresh(directory, install, cache, *, stop_for=None):
    home = paseo_home(os.environ)
    if stop_for is not None:
        if not os.environ.get('PASEO_HOME') or not stop_for.is_absolute() or stop_for.resolve() != home:
            raise ValueError('--stop-for must match the explicit PASEO_HOME')
    elif os.environ.get('AGENT_KIT_BOARD_REMINDER_AUTOSTART') == '0':
        return
    if not directory.exists():
        return
    install = install.resolve(strict=True) if install is not None else None
    with wait_lock(directory, ADMISSION, 10) as admission:
        if not admission:
            raise ValueError('the Board reminder worker admission is busy')
        previous = target(directory, home)
        chosen = {'home': str(home), 'install': str(install) if install is not None else None,
                  'selected': True, 'generation': uuid4().hex}
        write_target(directory, chosen)
        previous_install = Path(previous['install']) if previous and previous['install'] else None
        legacy_install = None
        try:
            with worker_slot(directory, home, cache.resolve()) as (worker, legacy_install):
                if install is not None:
                    spawn(install, worker.fileno(), chosen['generation'])
        except BaseException as error:
            write_target(directory, previous)
            try:
                # The previous worker may have released its lock while obeying
                # the new target. Queue its replacement through normal admission.
                if previous_install and (previous_install/'tools'/'board_reminder_worker.py').is_file():
                    spawn(previous_install)
                elif legacy_install:
                    spawn(legacy_install, module=LEGACY_MODULE)
            except OSError:
                raise ValueError('Board reminder handover failed and the previous worker could not restart') from error
            raise


if __name__ == '__main__':
    main()
