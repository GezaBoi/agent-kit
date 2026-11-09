"""Shared machine-local discovery for the portable runner and doctor."""
import os
from pathlib import Path
import tomllib


def config_dir():
    override = os.environ.get('AGENT_KIT_CONFIG_HOME')
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get('XDG_CONFIG_HOME') or Path.home()/'.config')/'agent-kit'


def heavy_mode():
    """An explicit environment setting wins, including empty to disable scheduling."""
    if 'HEAVY_SCHEDULER' in os.environ:
        value = os.environ['HEAVY_SCHEDULER']
        source = 'HEAVY_SCHEDULER'
    else:
        path = config_dir()/'machine.toml'
        data = tomllib.loads(path.read_text()) if path.exists() else {}
        value = data.get('heavy_scheduler', '')
        source = str(path) if 'heavy_scheduler' in data else 'unconfigured'
    if not isinstance(value, str):
        raise ValueError('heavy_scheduler must be a string executable path')
    value = os.path.expanduser(value.strip())
    return {'mode': 'scheduler' if value else 'direct', 'source': source, 'path': value or None}
