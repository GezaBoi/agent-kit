"""Provider paths shared by local usage reports and context audits."""
from pathlib import Path

from tools.orchestrator import local_directory


def provider_directories(home=None):
    if home is not None:
        home = Path(home).expanduser()
        return home / '.claude', home / '.codex', home / '.local/share/opencode'
    home = Path.home()
    return (
        local_directory('CLAUDE_CONFIG_DIR', home / '.claude'),
        local_directory('CODEX_HOME', home / '.codex'),
        local_directory('XDG_DATA_HOME', home / '.local/share') / 'opencode',
    )
