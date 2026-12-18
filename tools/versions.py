"""Read local Paseo compatibility and project kit versions."""
import json
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tomllib
from xml.parsers.expat import ExpatError

from tools.machine import private_overlay_path
from tools.orchestrator import bounded_paseo
from tools.registry_paths import checkout_identity, registered_root


VERSION = re.compile(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                     r'(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?')


def version_key(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    match = VERSION.fullmatch(value)
    if not match:
        return None
    prerelease = match[4]
    parts = prerelease[1:].split('.') if prerelease else ()
    if any(not part or (part.isdigit() and len(part) > 1 and part.startswith('0')) for part in parts):
        return None
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts)
    return (*map(int, match.groups()[:3]), prerelease is None, identifiers)


def relation(version, reference):
    installed, required = version_key(version), version_key(reference)
    if installed is None or required is None:
        return 'unknown'
    if installed < required:
        return 'older'
    return 'newer' if installed > required else 'equal'


def desktop_version():
    if sys.platform != 'darwin':
        return None
    for applications in (Path.home()/'Applications', Path('/Applications')):
        try:
            with (applications/'Paseo.app/Contents/Info.plist').open('rb') as stream:
                data = plistlib.load(stream)
                version = data.get('CFBundleShortVersionString') if isinstance(data, dict) else None
                if version_key(version) is not None:
                    return version
        except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
            continue
    return None


def cli_version():
    try:
        return bounded_paseo(['paseo', '--version'], 'Paseo CLI version', timeout=2, limit=1024).decode().strip()
    except (ValueError, UnicodeError):
        return None


def paseo_compatibility(kit):
    manifest = json.loads((kit/'plugins/work-board/paseo-plugin.json').read_text())
    requirements = manifest.get('requirements', {})
    checks = []
    for component, requirement, discover in (
        ('cli', requirements.get('paseo'), cli_version),
        ('desktop', requirements.get('app'), desktop_version),
    ):
        minimum = requirement[2:] if isinstance(requirement, str) and requirement.startswith('>=') else None
        version = discover() if version_key(minimum) is not None else None
        status = relation(version, minimum)
        checks.append({'component': component, 'version': version if status != 'unknown' else None,
                       'minimum': minimum, 'status': status})
    return checks


def compatibility_warnings(checks):
    for check in checks:
        if check['status'] == 'older':
            component = 'CLI' if check['component'] == 'cli' else 'desktop app'
            yield (f"Paseo {component} {check['version']} is below Work Board’s minimum {check['minimum']}. "
                   f"Update the Paseo {component} to {check['minimum']} or later.")


def committed_version(repo, common):
    identity = checkout_identity(repo)
    if identity is None or identity[1] != Path(common).resolve():
        return None
    result = subprocess.run(
        ['git', '-C', str(repo), 'show', 'HEAD:.agent-kit/MANIFEST.json'],
        capture_output=True, check=False,
    )
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
            return data.get('version') if isinstance(data, dict) else None
        except ValueError:
            pass
    return None


def project_versions(kit, registry):
    installed = (kit/'VERSION').read_text().strip()
    projects = []
    for common, entry in sorted(registry.items()):
        mode = entry.get('mode')
        registered = entry.get('repo') or str(Path(common).parent)
        repo = registered_root(common, registered)
        overlay = private_overlay_path(common) if mode == 'private' else repo/'agent-kit.toml'
        try:
            project = tomllib.loads(overlay.read_text()).get('project')
        except (OSError, ValueError):
            project = None
        version = entry.get('version') if mode == 'private' else committed_version(repo, common)
        projects.append({'project': project if isinstance(project, str) and project else repo.name,
                         'repo': str(repo), 'mode': mode, 'version': version if version_key(version) else None,
                         'comparison': relation(version, installed)})
    projects.sort(key=lambda project: (project['project'].casefold(), project['repo']))
    return {'machine_version': installed, 'projects': projects}


def print_project_versions(report):
    print(f"Machine agent-kit {report['machine_version']}")
    if not report['projects']:
        print('No registered projects.')
    for project in report['projects']:
        version = project['version'] or 'unknown'
        comparison = {'older': 'behind machine', 'equal': 'matches machine',
                      'newer': 'ahead of machine', 'unknown': 'comparison unavailable'}
        print(f"{project['project']} ({project['mode']})  {version}  ·  "
              f"{comparison[project['comparison']]}  ·  {project['repo']}")
