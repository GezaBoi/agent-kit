"""Plan, install, and verify the machine-local agent-kit command."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil


@dataclass(frozen=True)
class LinkPlan:
    source: Path
    destination: Path
    installed: bool


def plan_link(source, bin_dir=None):
    source = source.resolve()
    if not source.is_file() or not os.access(source, os.X_OK):
        raise ValueError(f'agent-kit launcher is missing or not executable at {source}')
    if os.path.lexists(source.parent / 'MANIFEST.json'):
        raise ValueError('Run agent-kit link from a persistent agent-kit checkout. A pinned or vendored release cannot serve as the current kit.')
    directory = (bin_dir if bin_dir is not None else Path.home() / '.local/bin').expanduser().resolve()
    for ancestor in (directory, *directory.parents):
        if ancestor.exists() and not ancestor.is_dir():
            raise ValueError(f'{ancestor} is not a directory. Choose a directory for the agent-kit link.')
    destination = directory / 'agent-kit'
    if destination.is_symlink():
        try:
            if destination.resolve() == source:
                return LinkPlan(source, destination, installed=True)
        except (OSError, RuntimeError):
            pass
    if os.path.lexists(destination):
        raise ValueError(f'{destination} is already occupied. Select another directory with --bin-dir or reconcile the existing entry.')
    return LinkPlan(source, destination, installed=False)


def apply_link(plan):
    current = plan_link(plan.source, plan.destination.parent)
    if current.source != plan.source or current.destination != plan.destination:
        raise ValueError('The link target or destination changed. Review a new link preview.')
    if current.installed:
        return current
    current.destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        current.destination.symlink_to(current.source)
    except FileExistsError:
        # Another process may have installed the same link after our preview.
        return plan_link(current.source, current.destination.parent)
    return LinkPlan(current.source, current.destination, installed=True)


def check_link(plan):
    if not plan.installed:
        raise ValueError(f'agent-kit link is missing at {plan.destination}. Preview with agent-kit link, then install with --apply.')
    found = shutil.which('agent-kit')
    if found is None:
        raise ValueError(f'{plan.destination} exists, but this process cannot find agent-kit on PATH. Add {plan.destination.parent} to its PATH.')
    executable = Path(found)
    selected = executable.parent.resolve() / executable.name
    if selected != plan.destination:
        raise ValueError(f'PATH finds {selected} first. Put {plan.destination.parent} ahead of its directory on PATH.')
    return plan
