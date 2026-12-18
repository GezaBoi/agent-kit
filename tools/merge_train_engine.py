"""Ordered merge-train decisions and a Git backend for trusted, private bare repositories."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
from typing import Literal, Protocol
from urllib.parse import urlsplit


_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REMOTE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def leased_push_args(remote, base_ref, base_sha, tip_sha):
    """Construct the update after the caller has verified ancestry and the destination."""
    return ("push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={base_ref}:{base_sha}", "--", remote, f"{tip_sha}:{base_ref}")


def _validate_sha(sha: str) -> None:
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ValueError("A full lowercase commit SHA is required")


def _utc(timestamp: datetime) -> datetime:
    if timestamp.utcoffset() is None:
        raise ValueError("Merge-train timestamps require a timezone")
    return timestamp.astimezone(timezone.utc)


@dataclass(frozen=True)
class Candidate:
    number: int
    head_sha: str
    waiting_since: datetime
    urgent: bool = False
    single_lane: bool = False

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number < 1:
            raise ValueError("Candidate numbers must be positive integers")
        _validate_sha(self.head_sha)
        _utc(self.waiting_since)
        if type(self.urgent) is not bool or type(self.single_lane) is not bool:
            raise ValueError("Candidate flags must be booleans")


@dataclass(frozen=True)
class Limits:
    min_batch: int = 6
    max_wait_hours: int = 24
    batch_cap: int = 16
    bisect_runs: int = 4

    def __post_init__(self) -> None:
        values = (self.min_batch, self.max_wait_hours, self.batch_cap, self.bisect_runs)
        if (any(type(value) is not int for value in values)
                or not 1 <= self.min_batch <= self.batch_cap <= 16
                or self.max_wait_hours < 0
                or not 0 <= self.bisect_runs <= 4):
            raise ValueError("Invalid merge-train limits")


def _require_unique_numbers(batch: Sequence[Candidate]) -> None:
    if len({candidate.number for candidate in batch}) != len(batch):
        raise ValueError("Candidate numbers must be unique")


def select_batch(
    candidates: Iterable[Candidate], *, now: datetime, limits: Limits = Limits(),
) -> tuple[Candidate, ...]:
    """Apply the queue-wide gate, then select the oldest contiguous lane."""
    now = _utc(now)
    ordered = sorted(candidates, key=lambda item: (_utc(item.waiting_since), item.number))
    _require_unique_numbers(ordered)
    if not ordered:
        return ()
    if (
        len(ordered) < limits.min_batch
        and now - _utc(ordered[0].waiting_since) < timedelta(hours=limits.max_wait_hours)
        and not any(candidate.urgent for candidate in ordered)
    ):
        return ()

    selected: list[Candidate] = []
    for candidate in ordered[:limits.batch_cap]:
        if candidate.single_lane:
            if not selected:
                selected.append(candidate)
            break
        selected.append(candidate)
    return tuple(selected)


class InfrastructureError(RuntimeError):
    """Git or the check infrastructure could not establish an outcome."""


class MergeConflict(Exception):
    """A pinned head conflicts with the preceding prefix."""


ProbeOutcome = Literal["pass", "fail", "merge-conflict"]
CulpritReason = Literal["check-failed", "merge-conflict"]


@dataclass(frozen=True)
class Probe:
    prefix_length: int
    tip_sha: str | None
    outcome: ProbeOutcome


@dataclass(frozen=True)
class ScanResult:
    """Evidence from a pinned scan, with any culprit scoped to the observed boundary."""

    base_sha: str
    selected: tuple[Candidate, ...]
    green_tip: str | None
    green_count: int
    culprit: Candidate | None
    culprit_reason: CulpritReason | None
    probes: tuple[Probe, ...]


Check = Callable[[str], bool]
Revalidate = Callable[[str, tuple[Candidate, ...]], bool]


class GitPort(Protocol):
    def require_commit(self, sha: str) -> None: ...
    def merge(self, tip_sha: str, head_sha: str) -> str: ...
    def is_ancestor(self, base_sha: str, tip_sha: str) -> bool: ...
    def push_lease(self, remote: str, base_ref: str, base_sha: str, tip_sha: str) -> bool: ...


def _validate_batch(base_sha: str, batch: Sequence[Candidate], cap: int) -> None:
    _validate_sha(base_sha)
    _require_unique_numbers(batch)
    if len(batch) > cap or (len(batch) > 1 and any(entry.single_lane for entry in batch)):
        raise ValueError("Invalid pinned batch size or lane")
    if any(len(entry.head_sha) != len(base_sha) for entry in batch):
        raise ValueError("Pinned hashes must use one Git object format")


def _prefix_tips(base_sha: str, batch: Sequence[Candidate], git: GitPort) -> Iterator[str]:
    git.require_commit(base_sha)
    tip = base_sha
    yield tip
    for candidate in batch:
        tip = git.merge(tip, candidate.head_sha)
        yield tip


def merge_prefix(base_sha: str, batch: Sequence[Candidate], *, git: GitPort) -> str:
    """Reconstruct an exact ordered prefix from locally pinned objects."""
    _validate_batch(base_sha, batch, Limits().batch_cap)
    return tuple(_prefix_tips(base_sha, batch, git))[-1]


def scan_batch(
    base_sha: str, batch: Sequence[Candidate], *, git: GitPort, check: Check,
    limits: Limits = Limits(),
) -> ScanResult:
    """Find a tested green prefix and, if possible, a confirmed adjacent red."""
    selected = tuple(batch)
    _validate_batch(base_sha, selected, limits.batch_cap)
    if not selected:
        return ScanResult(base_sha, selected, None, 0, None, None, ())

    tips: list[str] = []
    probes: list[Probe] = []

    def probe(length: int) -> bool:
        tip = tips[length]
        passed = check(tip)
        if type(passed) is not bool:
            raise InfrastructureError("The repository check must return a boolean outcome")
        probes.append(Probe(length, tip, "pass" if passed else "fail"))
        return passed

    red_reason: CulpritReason = "check-failed"
    try:
        for tip in _prefix_tips(base_sha, selected, git):
            tips.append(tip)
    except MergeConflict:
        high = len(tips)
        probes.append(Probe(high, None, "merge-conflict"))
        red_reason = "merge-conflict"
    else:
        high = len(selected)
        if probe(high):
            return ScanResult(base_sha, selected, tips[high], high, None, None, tuple(probes))

    low: int | None = None
    remaining = limits.bisect_runs
    if high > 1 and remaining:
        remaining -= 1
        if probe(1):
            low = 1
        else:
            high = 1
            red_reason = "check-failed"

    # Zero serves as a search bound until a base probe verifies it.
    while remaining and (low is None or high > low + 1):
        middle = ((low or 0) + high) // 2
        remaining -= 1
        if probe(middle):
            low = middle
        elif middle == 0:
            break
        else:
            high = middle
            red_reason = "check-failed"

    # Prefix outcomes can be nonmonotone. Only claim this adjacent transition.
    # If confirmation passes, keep the earlier green prefix and record both outcomes.
    adjacent = low is not None and high == low + 1
    isolated = adjacent and (red_reason == "merge-conflict" or (remaining > 0 and not probe(high)))
    green_count = low or 0
    return ScanResult(
        base_sha, selected, tips[green_count] if green_count else None, green_count,
        selected[high - 1] if isolated else None, red_reason if isolated else None,
        tuple(probes),
    )


def publish_prefix(
    result: ScanResult, *, git: GitPort, remote: str, base_ref: str, revalidate: Revalidate,
) -> bool:
    """Rebuild the tested prefix, refresh all pinned metadata, and publish by exact lease."""
    _validate_batch(result.base_sha, result.selected, Limits().batch_cap)
    if not 0 < result.green_count <= len(result.selected) or result.green_tip is None:
        return False
    if Probe(result.green_count, result.green_tip, "pass") not in result.probes:
        return False
    if any(probe.prefix_length == result.green_count and probe.outcome != "pass"
           for probe in result.probes):
        return False
    try:
        tip = merge_prefix(result.base_sha, result.selected[:result.green_count], git=git)
    except MergeConflict:
        return False
    if tip != result.green_tip or tip == result.base_sha:
        return False
    if not git.is_ancestor(result.base_sha, tip):
        return False
    fresh = revalidate(result.base_sha, result.selected)
    if type(fresh) is not bool:
        raise InfrastructureError("Publication validation must return a boolean outcome")
    if not fresh:
        return False
    return git.push_lease(remote, base_ref, result.base_sha, tip)


class GitBackend:
    """Use a private bare repo initialized by the workflow with trusted configuration.

    Keep one backend per job and call it serially, since pin verification uses
    that job's FETCH_HEAD. Remote aliases must resolve to HTTPS or a trusted
    absolute local path. Authentication can use trusted local HTTP configuration
    or a job-provided GIT_ASKPASS.
    """

    def __init__(self, repo: Path | str):
        self.repo = Path(repo).resolve()
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") or key == "GIT_ASKPASS"
        }
        self.env.update(
            LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
            GIT_AUTHOR_NAME="Merge Train", GIT_COMMITTER_NAME="Merge Train",
            GIT_AUTHOR_EMAIL="merge-train@example.invalid",
            GIT_COMMITTER_EMAIL="merge-train@example.invalid",
            GIT_AUTHOR_DATE="@0 +0000", GIT_COMMITTER_DATE="@0 +0000",
        )
        if self._output("rev-parse", "--is-bare-repository") != b"true":
            raise InfrastructureError("The Git backend requires a private bare repository")
        executable_config = self._run(
            "config", "--includes", "--name-only", "--get-regexp",
            r"^(merge\..*\.driver|filter\..*\.(clean|smudge|process)"
            r"|diff\.(external|.*\.(command|textconv))|core\.alternaterefscommand"
            r"|remote\..*\.(uploadpack|receivepack|vcs)|url\..*\.(insteadof|pushinsteadof))$",
        )
        if executable_config.returncode != 1:
            raise InfrastructureError("The bare repository Git configuration is unsafe or unreadable")

    def _run(self, *args: str, protocol: str = "") -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(
                ["git", "--no-replace-objects", f"--git-dir={self.repo}",
                 "-c", f"core.hooksPath={os.devnull}", "-c", f"core.attributesFile={os.devnull}",
                 "-c", "core.fsmonitor=false", "-c", "credential.helper=",
                 "-c", "commit.gpgSign=false", "-c", "push.gpgSign=false", *args],
                cwd=self.repo, env={**self.env, "GIT_ALLOW_PROTOCOL": protocol},
                stdin=subprocess.DEVNULL, capture_output=True, check=False,
            )
        except OSError:
            raise InfrastructureError("Could not run Git") from None

    def _output(self, *args: str) -> bytes:
        result = self._run(*args)
        if result.returncode:
            raise InfrastructureError(f"Git {args[0]} failed with status {result.returncode}")
        return result.stdout.rstrip(b"\n")

    def _ref(self, ref: str, *, push: bool = False) -> str:
        prefixes = ("refs/heads/",) if push else ("refs/heads/", "refs/pull/")
        if (not ref.startswith(prefixes) or "\0" in ref
                or self._run("check-ref-format", ref).returncode):
            raise ValueError("A valid full branch or pull ref is required")
        return ref

    def _remote(self, remote: str, *, push: bool = False) -> tuple[str, str]:
        if _REMOTE_NAME.fullmatch(remote):
            flags = ("--push",) if push else ()
            remote = os.fsdecode(self._output("remote", "get-url", *flags, remote))
        if not remote or any(ord(char) < 32 or ord(char) == 127 for char in remote):
            raise ValueError("Invalid Git remote")
        if Path(remote).is_absolute():
            return remote, "file"
        if remote.startswith("https://"):
            try:
                url = urlsplit(remote)
            except ValueError:
                raise ValueError("Invalid Git remote URL") from None
            if (url.hostname and url.username is None and url.password is None
                    and not url.query and not url.fragment):
                return remote, "https"
        raise ValueError("A trusted HTTPS or absolute local Git remote is required")

    def require_commit(self, sha: str) -> None:
        _validate_sha(sha)
        if self._output("cat-file", "-t", sha) != b"commit":
            raise InfrastructureError("A pinned Git object is not a commit")

    def fetch_pin(self, remote: str, ref: str, expected_sha: str) -> bool:
        """Fetch the current full ref and verify the fetched commit against its pin."""
        _validate_sha(expected_sha)
        ref = self._ref(ref)
        url, protocol = self._remote(remote)
        result = self._run(
            "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
            "--no-auto-maintenance", "--refmap=", "--", url, ref, protocol=protocol,
        )
        if result.returncode:
            missing = b"fatal: couldn't find remote ref " + os.fsencode(ref)
            if missing in result.stderr.splitlines():
                return False
            raise InfrastructureError(f"Git fetch failed with status {result.returncode}")
        if self._output("rev-parse", "--verify", "FETCH_HEAD") != expected_sha.encode("ascii"):
            return False
        self.require_commit(expected_sha)
        return True

    def merge(self, tip_sha: str, head_sha: str, *, message: str = "Merge train") -> str:
        self.require_commit(tip_sha)
        self.require_commit(head_sha)
        result = self._run("merge-tree", "--write-tree", "--no-messages", tip_sha, head_sha)
        first_line, _, remaining = result.stdout.partition(b"\n")
        tree = first_line.decode("ascii", errors="replace")
        if (result.returncode not in (0, 1) or not _SHA.fullmatch(tree)
                or len(tree) != len(tip_sha) or (result.returncode == 0 and remaining)):
            raise InfrastructureError(f"Git merge-tree failed with status {result.returncode}")
        if self._output("cat-file", "-t", tree) != b"tree":
            raise InfrastructureError("Git merge-tree did not produce a tree")
        if result.returncode == 1:
            raise MergeConflict()
        commit = self._output(
            "commit-tree", tree, "-p", tip_sha, "-p", head_sha, "-m", message,
        ).decode("ascii", errors="replace")
        _validate_sha(commit)
        return commit

    def is_ancestor(self, base_sha: str, tip_sha: str) -> bool:
        _validate_sha(base_sha)
        _validate_sha(tip_sha)
        result = self._run("merge-base", "--is-ancestor", base_sha, tip_sha)
        if result.returncode not in (0, 1):
            raise InfrastructureError(f"Git merge-base failed with status {result.returncode}")
        return result.returncode == 0

    def push_lease(self, remote: str, base_ref: str, base_sha: str, tip_sha: str) -> bool:
        """Push a descendant with an exact expected remote base."""
        _validate_sha(base_sha)
        _validate_sha(tip_sha)
        if base_sha == tip_sha or not self.is_ancestor(base_sha, tip_sha):
            return False
        base_ref = self._ref(base_ref, push=True)
        url, protocol = self._remote(remote, push=True)
        result = self._run(*leased_push_args(url, base_ref, base_sha, tip_sha), protocol=protocol)
        destination = b":" + os.fsencode(base_ref)
        for line in result.stdout.splitlines():
            flag, _, rest = line.partition(b"\t")
            refspec, _, summary = rest.partition(b"\t")
            if not refspec.endswith(destination):
                continue
            if (flag == b"=" and result.returncode == 0) or (
                flag == b"!" and summary == b"[rejected] (stale info)"
            ):
                return False
            if flag == b" " and result.returncode == 0:
                return True
        raise InfrastructureError(f"Git push did not confirm the leased update (status {result.returncode})")
