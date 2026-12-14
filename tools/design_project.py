"""Owner decisions and local context for the optional Impeccable workflow."""
import json
import os
import re
import stat
import tomllib
from pathlib import Path, PurePosixPath

from tools import board_store, design_enrollment
from tools.cli import ArgumentParser
from tools.instructions_check import HEADING, markdown_lines
from tools.machine import impeccable_policy, project_overlay_path
from tools.registry_paths import checkout_identity

DOCUMENTS = ('PRODUCT.md', 'DESIGN.md')
PLATFORMS = ('web', 'ios', 'android', 'adaptive')


def product_platforms(text, *, default='web'):
    """Read the skill's default platform and the kit's optional surface overrides."""
    values = {}
    section = None
    for _, line in markdown_lines(text):
        if heading := HEADING.match(line):
            section = None
            title = heading[2]
            if heading[1] == '##' and title in ('Platform', 'Surface Platforms'):
                if title in values:
                    raise ValueError(f'PRODUCT.md has more than one ## {title} section')
                section = values[title] = []
        elif section is not None:
            section.append(line)
    platform = '\n'.join(values['Platform']).strip() if 'Platform' in values else default
    if platform is not None and platform not in PLATFORMS:
        raise ValueError('PRODUCT.md ## Platform must be web, ios, android, or adaptive')
    surfaces = {}
    for line in values.get('Surface Platforms', []):
        if not line.strip():
            continue
        match = re.fullmatch(r'- `([^`]+)`:[ \t]*(web|ios|android|adaptive)', line.strip())
        if not match:
            raise ValueError('PRODUCT.md ## Surface Platforms entries must use - `path`: platform')
        name, target = match.groups()
        if any(character in name for character in '*?[]{}'):
            raise ValueError('PRODUCT.md surface overrides require literal repository-relative paths, without globs')
        path = PurePosixPath(name)
        if (path.is_absolute() or '..' in path.parts or path.as_posix() != name
                or name == '.' or name in surfaces):
            raise ValueError('PRODUCT.md surface paths must be unique, normalized, and repository-relative')
        surfaces[name] = target
    return {'platform': platform, 'surface_platforms': surfaces}


def enrolled_overlay(kit, root, common):
    entry = kit.load_registry().get(str(common), {})
    mode = entry.get('mode')
    if mode not in ('shared', 'private'):
        raise ValueError('project is not enrolled; run agent-kit sync first')
    path = project_overlay_path(root, common, entry=entry)
    if path.is_symlink() or not path.is_file():
        raise ValueError('project overlay must be an existing regular file')
    if mode == 'shared' and checkout_identity(path.parent) != (path.parent.resolve(), common):
        raise ValueError('shared overlay is outside the registered repository')
    if mode == 'private' and path.parent.is_symlink():
        raise ValueError('private overlay directory cannot be a symlink')
    return mode, path


def decision_text(source, decision):
    """Add the choice without serializing unrelated TOML or losing comments."""
    data = tomllib.loads(source)
    expected = {**data, 'design': {'impeccable': decision}}
    assignment = 'impeccable = ' + str(decision).lower()
    newline = '\r\n' if '\r\n' in source else '\n'
    if 'design' not in data:
        return source + newline*2 + '[design]' + newline + assignment + newline

    # An empty design table can be a header or an inline table, even with
    # quoted keys. Compare the parsed result to rule out edits inside strings.
    lines = source.splitlines(keepends=True)
    for index, line in enumerate(lines):
        try:
            if tomllib.loads(line) != {'design': {}}:
                continue
        except tomllib.TOMLDecodeError:
            continue
        if line.lstrip().startswith('['):
            replacement = line.rstrip('\r\n') + newline + assignment + newline
        else:
            replacement = re.sub(r'\{[ \t]*\}', '{ '+assignment+' }', line, count=1)
        candidate = ''.join([*lines[:index], replacement, *lines[index+1:]])
        try:
            if tomllib.loads(candidate) == expected:
                return candidate
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError('cannot add the design decision without changing other overlay fields')


def record_decision(kit, root, common):
    with kit.registry_lock():
        _, path = enrolled_overlay(kit, root, common)
        source = path.read_bytes().decode('utf-8')
        overlay = tomllib.loads(source)
        current = impeccable_policy(overlay)
        if current is not None:
            return current
        choice = design_enrollment.recorded_choice(common, overlay)
        if choice is None:
            raise ValueError('no eligible project owner answer on the routed design enrollment question')
        decision = choice == 'Yes'
        kit.atomic(path, decision_text(source, decision))
        return decision


def regular_document(path, root):
    """Treat redirected or non-regular context files as errors, even when dangling."""
    for part in reversed(path.parents):
        if part == root or not part.is_relative_to(root):
            continue
        try:
            mode = part.lstat().st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(mode):
            raise ValueError(f'design document directory must be a real directory: {part}')
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError(f'design document must be a regular file: {path}')
    return True


def context_document(root, name):
    """Find existing project context in the locations supported by the pinned skill."""
    stem = Path(name).stem
    for directory in (root, root/'.agents/context', root/'docs'):
        for alias in (name, stem.title()+'.md', name.lower()):
            path = directory/alias
            if regular_document(path, root):
                return path
    return None


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if create or path.exists() or path.is_symlink():
        try:
            board_store.ensure_private(path.lstat(), 0o700, stat.S_ISDIR)
        except ValueError:
            raise ValueError('design directories must be real, owner-only directories') from None


def design_context(kit, root, common, *, prepare=False):
    mode, overlay = enrolled_overlay(kit, root, common)
    enabled = impeccable_policy(tomllib.loads(overlay.read_text()))
    storage = common/'agent-kit-design'
    if any(storage.is_relative_to(tree) and storage.relative_to(tree).parts[0] != '.git'
           for tree in kit.existing_worktrees(root)):
        raise ValueError('private design storage must be outside trackable worktree paths')
    drafts = storage/('draft-'+kit.digest(str(root).encode())[:24])
    private = storage/'context'
    if prepare and enabled is not True:
        raise ValueError('the project owner must enable design review before preparing context')
    for path in (storage, drafts, private):
        private_directory(path, create=prepare)
    documents = {}
    has_local = False
    for name in DOCUMENTS:
        existing = context_document(root, name)
        has_local = has_local or existing is not None
        destination = (root if mode == 'shared' else private)/name
        saved = regular_document(destination, root if mode == 'shared' else common)
        documents[name] = {'read': str(existing or destination), 'destination': str(destination),
                           'exists': existing is not None or saved}
    product = documents['PRODUCT.md']
    platforms = product_platforms(Path(product['read']).read_text(encoding='utf-8') if product['exists'] else '')
    return {'impeccable': enabled, 'mode': mode, 'draft_directory': str(drafts), 'documents': documents, **platforms,
            'impeccable_context_dir': str(private) if mode == 'private' and not has_local else None}


def publish_documents(kit, root, common):
    """Promote only new context documents, leaving skill sidecars in scratch."""
    with kit.registry_lock():
        context = design_context(kit, root, common)
        if context['impeccable'] is not True:
            raise ValueError('the project owner must enable design review before publishing context')
        drafts = Path(context['draft_directory'])
        published = []
        for name, document in context['documents'].items():
            source = drafts/name
            destination = Path(document['destination'])
            if document['exists'] or not regular_document(source, common):
                continue
            # A missing tracked document may be a pending deletion. Preserve it.
            if (kit.tracked(root, name)
                    or board_store.git(root, 'cat-file', '-e', 'HEAD:'+name) is not None):
                continue
            text = source.read_text(encoding='utf-8')
            if not text.strip():
                raise ValueError('design drafts must contain context')
            if name == 'PRODUCT.md' and product_platforms(text, default=None)['platform'] is None:
                text = text.rstrip()+'\n\n## Platform\n\nweb\n'
            if context['mode'] == 'private':
                private_directory(destination.parent, create=True)
            kit.atomic(destination, text, replace_file=os.link)
            published.append(str(destination))
        return published


def main(argv, kit):
    parser = ArgumentParser(prog='agent-kit design', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('decide', help='persist the routed project owner’s enrollment answer')
    detector = commands.add_parser('check', help='check supported source in the review diff')
    detector.add_argument('--base', required=True, help='local target ref for the review merge base')
    detector.add_argument('--sarif', action='store_true', help='emit the pinned detector’s SARIF report')
    context = commands.add_parser('context', help='report effective policy and design document paths')
    context.add_argument('--json', action='store_true', help='report paths as structured data')
    action = context.add_mutually_exclusive_group()
    action.add_argument('--prepare', action='store_true', help='create private document and draft directories')
    action.add_argument('--publish', action='store_true', help='promote new Markdown drafts without staging them')
    args = parser.parse_args(argv)
    root, common = board_store.identity(Path.cwd())
    if args.command == 'check':
        from tools.design_check import check
        if kit.load_registry().get(str(common), {}).get('mode') in ('shared', 'private'):
            context = design_context(kit, root, common)
            platforms = {key: context[key] for key in ('platform', 'surface_platforms')}
        else:
            product = context_document(root, 'PRODUCT.md')
            platforms = product_platforms(product.read_text(encoding='utf-8') if product else '')
        return check(root, args.base, sarif=args.sarif, **platforms)
    if args.command == 'decide':
        print('design.impeccable = '+str(record_decision(kit, root, common)).lower())
    elif args.publish:
        published = publish_documents(kit, root, common)
        if args.json:
            print(json.dumps({'published': published}, indent=2))
        else:
            print('\n'.join(published) or 'No new context documents to publish.')
    else:
        result = design_context(kit, root, common, prepare=args.prepare)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            policy = result['impeccable']
            print('Impeccable: '+('unasked' if policy is None else 'enabled' if policy else 'declined'))
            print('Platform: '+result['platform'])
            for path, platform in result['surface_platforms'].items():
                print(f'  {path}: {platform}')
            for name, document in result['documents'].items():
                print(name+': '+document['read']+('' if document['exists'] else ' (missing)'))
            print('Private draft directory: '+result['draft_directory'])
    return 0
