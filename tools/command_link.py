"""Plan, install, and verify the machine-local agent-kit command."""
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess


@dataclass(frozen=True)
class LinkPlan:
    source: Path
    destination: Path
    installed: bool


def default_destination():
    return Path.home() / '.local/bin/agent-kit'


def plan_link(source, bin_dir=None):
    source = source.resolve()
    if not source.is_file() or not os.access(source, os.X_OK):
        raise ValueError(f'agent-kit launcher is missing or not executable at {source}')
    if os.path.lexists(source.parent / 'MANIFEST.json'):
        raise ValueError('Run agent-kit link from a persistent agent-kit checkout. A pinned or vendored release cannot serve as the current kit.')
    directory = (bin_dir if bin_dir is not None else default_destination().parent).expanduser().resolve()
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


def installed_launcher(source):
    try:
        plan = plan_link(source)
    except ValueError:
        raise ValueError('Verify the default agent-kit link points to this checkout before installing this integration.') from None
    if not plan.installed:
        raise ValueError('Apply the command-link setup step before installing this integration.')
    return plan.destination


def background_python():
    """Find an absolute Python entry point without dereferencing package symlinks."""
    override = os.environ.get('AGENT_KIT_PYTHON')
    if override and not Path(override).is_absolute():
        raise ValueError('Use an absolute AGENT_KIT_PYTHON path to set up background commands.')
    # Ignore relative directories, which would resolve in the hook's project.
    directories = [path for path in os.get_exec_path() if Path(path).is_absolute()]
    for candidate in dict.fromkeys((override, shutil.which('python3', path=os.pathsep.join(directories)))):
        if not candidate:
            continue
        try:
            subprocess.run([candidate, '-IB', '-c', 'import sys; sys.exit(sys.version_info < (3, 11))'],
                           stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        return candidate
    raise ValueError('Put Python 3.11+ on an absolute PATH directory or set AGENT_KIT_PYTHON.')


def background_environment():
    return {'AGENT_KIT_PYTHON': background_python(), 'PATH': os.defpath}
