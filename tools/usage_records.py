"""Shared input validation and transcript access for local usage reporting."""
import errno
import hashlib
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass
class ReadDiagnostics:
    malformed_rows: int = 0
    invalid_counters: int = 0
    incomplete_codex: int = 0
    inferred_codex_mirrors: int = 0
    ambiguous_claude: int = 0

    def summary(self):
        notes = [
            f"{label} skipped: {count}."
            for label, count in (("Malformed rows", self.malformed_rows),
                                 ("Invalid token counters", self.invalid_counters))
            if count
        ]
        if self.incomplete_codex:
            notes.append(f"Codex usage coverage is incomplete for {self.incomplete_codex} counter observations.")
        if self.inferred_codex_mirrors:
            notes.append(f"Counted {self.inferred_codex_mirrors} Codex cumulative advances as mirrors "
                         "of recorded responses based on the counter history, without shared response IDs.")
        if self.ambiguous_claude:
            notes.append(f"Skipped {self.ambiguous_claude} ambiguous Claude cache snapshots with incomplete response IDs.")
        return notes


def as_object(value):
    return value if isinstance(value, dict) else {}


def agent_profiles(config):
    daemon = as_object(as_object(config).get("daemon"))
    profiles = daemon.get("agentProfiles")
    if isinstance(profiles, list):
        yield from (profile for profile in profiles if isinstance(profile, dict))


def text(value, default=None):
    if not isinstance(value, str) or not value or "\0" in value:
        return default
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return default
    return value


def display_id(kind, identity):
    encoded = json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return f"{kind}-{hashlib.sha256(encoded).hexdigest()[:24]}"


def object_row(value, diagnostics):
    if isinstance(value, dict):
        return value
    diagnostics.malformed_rows += 1
    return None


def decode_row(raw, diagnostics):
    try:
        value = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError, RecursionError):
        diagnostics.malformed_rows += 1
        return None
    return object_row(value, diagnostics)


def jsonl_rows(stream, diagnostics):
    for line in stream:
        row = decode_row(line, diagnostics)
        if row is not None:
            yield row


def valid_counts(values, diagnostics):
    """Validate token counters before they reach arithmetic or diagnostics."""
    if any(type(n) is not int or not 0 <= n < 2**63 for n in values):
        diagnostics.invalid_counters += 1
        return None
    return values


def token_fields(raw, keys, diagnostics):
    if not isinstance(raw, dict):
        diagnostics.invalid_counters += 1
        return None
    return valid_counts(tuple(raw.get(key, 0) for key in keys), diagnostics)


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


@contextmanager
def _directory(path, *, dir_fd=None):
    fd = os.open(path, _DIRECTORY_FLAGS, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _regular_stream(name, directory_fd):
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
    try:
        # Discovery is advisory. Verify the opened object before reading it.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            yield None
        else:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                yield stream
    finally:
        os.close(fd)


@contextmanager
def regular_file(path):
    """Open a known local input with the same checks as a transcript."""
    with _directory(path.parent) as directory_fd:
        mode = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False).st_mode
        if stat.S_ISREG(mode):
            with _regular_stream(path.name, directory_fd) as stream:
                yield stream
        else:
            yield None


def open_regular_fd(path, flags=os.O_RDONLY, *, mode=0o600):
    """Open a regular file for a caller that owns the descriptor and locking."""
    flags |= os.O_NONBLOCK | os.O_NOFOLLOW
    with _directory(path.parent) as directory_fd:
        try:
            try:
                fd = os.open(path.name, flags, mode, dir_fd=directory_fd)
            except FileNotFoundError:
                if not flags & os.O_CREAT:
                    raise
                # On macOS, a concurrent first create can report ENOENT even
                # as another caller publishes the file in this directory.
                fd = os.open(path.name, flags, mode, dir_fd=directory_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"{path.name} must be a regular file") from exc
            raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path.name} must be a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _walk_files(path, directory_fd, suffix, recursive, missing):
    for name in sorted(os.listdir(directory_fd)):
        child = path / name
        try:
            mode = os.stat(name, dir_fd=directory_fd, follow_symlinks=False).st_mode
            if recursive and stat.S_ISDIR(mode):
                with _directory(name, dir_fd=directory_fd) as subdirectory_fd:
                    yield from _walk_files(child, subdirectory_fd, suffix, recursive, missing)
            elif name.endswith(suffix) and stat.S_ISREG(mode):
                with _regular_stream(name, directory_fd) as stream:
                    if stream is not None:
                        yield child, stream
        except OSError:
            if missing is not None:
                missing.append(str(child))


def regular_streams(root, folder, suffix, *, recursive=True, missing=None):
    """Walk a directory without following directory or file symlinks."""
    try:
        with _directory(root) as root_fd, _directory(folder, dir_fd=root_fd) as directory_fd:
            yield from _walk_files(root / folder, directory_fd, suffix, recursive, missing)
    except FileNotFoundError:
        pass
    except OSError:
        if missing is not None:
            missing.append(str(root / folder))


def transcript_streams(root, folder, *, recursive=True, missing=None):
    return regular_streams(root, folder, ".jsonl", recursive=recursive, missing=missing)
