"""Read declared mirror mock-ups from a verified local design directory."""
from contextlib import ExitStack
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from .board_store import SLUG, same_repository

RASTER_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}
RASTER_LIMIT = 8 * 1024 * 1024
SNAPSHOT_LIMIT = 40 * 1024 * 1024
_BUNDLE_LIMIT = 5 * 1024 * 1024
_BUNDLE_TYPES = {*RASTER_TYPES, '.html', '.css', '.js', '.mjs', '.woff', '.woff2'}
_COMPONENT = re.compile(r'[A-Za-z0-9._-]{1,128}\Z')


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def _open(directory, components, stack):
    descriptor = directory
    for component in components[:-1]:
        descriptor = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
        stack.callback(os.close, descriptor)
    return os.open(components[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=descriptor)


def _read(directory, components, limit, verified, *, prefix=()):
    with ExitStack() as stack:
        with os.fdopen(_open(directory, components, stack), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise ValueError('mock-up file must be a regular file within the size limit')
            data = stream.read(limit + 1)
            identity = _identity(info)
            if len(data) != info.st_size or _identity(os.fstat(stream.fileno())) != identity:
                raise ValueError('mock-up input changed while reading')
            verified.append(([*prefix, *components], identity))
            return data


def _verify(root, identity, verified):
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        info = os.fstat(directory)
        if (info.st_dev, info.st_ino) != identity:
            raise ValueError('mock-up checkout changed while reading')
        for components, expected in verified:
            with ExitStack() as opened:
                fd = _open(directory, components, opened)
                opened.callback(os.close, fd)
                if _identity(os.fstat(fd)) != expected:
                    raise ValueError('mock-up input changed while reading')


def _parts(path, suffixes):
    if not isinstance(path, str):
        raise ValueError('invalid linked mock-up path')
    components = path.split('/')
    if (len(components) > 8 or any(part in ('.', '..') or not _COMPONENT.fullmatch(part) for part in components)
            or PurePosixPath(path).suffix.lower() not in suffixes):
        raise ValueError('invalid linked mock-up path')
    return components


def _bundle(directory, spec, mode, verified, prefix):
    files, screens = spec.get('files'), spec.get('screens')
    if (set(spec) != {'files', 'screens'} or not isinstance(files, list) or not 1 <= len(files) <= 200
            or not isinstance(screens, dict) or not 1 <= len(screens) <= 30):
        raise ValueError('invalid linked HTML mock-up bundle')
    size = 0
    data = []
    for path in files:
        contents = _read(directory, _parts(path, _BUNDLE_TYPES), _BUNDLE_LIMIT, verified, prefix=prefix)
        size += len(contents)
        if size > SNAPSHOT_LIMIT:
            raise ValueError('HTML mock-up bundle exceeds the snapshot upload limit')
        data.append({'kind': 'file', 'path': path, 'data': base64.b64encode(contents).decode('ascii')})
    return json.dumps({'mode': mode, 'files': data, 'screens': screens},
                      ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def mode_for(binding):
    mode = binding.get('mockups', 'auto')
    return binding.get('mockup_mode', 'static') if mode == 'auto' else mode


def _files(item, repository_key, mode, only_question):
    design = item.get('design')
    if not isinstance(design, dict) or design.get('source') != 'linked' or not SLUG.fullmatch(design.get('slug') or ''):
        return
    root = Path(item['worktree'])
    if not root.is_absolute() or not same_repository(root, repository_key):
        return
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        info = os.fstat(directory)
        identity = info.st_dev, info.st_ino
        verified = []
        prefix = ('design', design['slug'])
        try:
            for component in prefix:
                directory = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            raw = _read(directory, ['design.json'], 128 * 1024, verified, prefix=prefix)
        except FileNotFoundError:
            return
        manifest_hash = hashlib.sha256(raw).hexdigest()
        manifest = json.loads(raw)
        if not isinstance(manifest, dict):
            raise ValueError('invalid linked mock-up manifest')
        if design.get('preview_id') and manifest.get('preview_id') != design['preview_id']:
            raise ValueError('linked mock-up preview identity changed')
        if design.get('content_hash') and design['content_hash'].lower() != 'sha256:' + manifest_hash:
            raise ValueError('linked mock-up manifest hash changed')
        sections = manifest.get('mockups', {})
        if not isinstance(sections, dict):
            raise ValueError('invalid linked mock-up manifest')
        questions = {question['id'] for question in item.get('questions', ())}
        for question, paths in sections.items():
            if question not in questions or (only_question is not None and question != only_question):
                continue
            if not isinstance(paths, list) or not 1 <= len(paths) <= 8:
                raise ValueError('each question must declare between one and eight mock-ups')
            for path in paths:
                if isinstance(path, dict):
                    yield question, 'application/vnd.agent-kit.mockup+json', _bundle(directory, path, mode, verified, prefix), manifest_hash
                    continue
                contents = _read(directory, _parts(path, RASTER_TYPES), RASTER_LIMIT, verified, prefix=prefix)
                yield question, RASTER_TYPES[PurePosixPath(path).suffix.lower()], contents, manifest_hash
        _verify(root, identity, verified)


def collect(board, mode='static', *, deliverable=None, question=None):
    key = board['repository']['repository_key']
    objects = {}
    references = []
    size = 0
    for item in board['items'].values():
        if deliverable is not None and item['deliverable'] != deliverable:
            continue
        for question_id, mime, data, manifest_hash in _files(item, key, mode, question):
            asset = hashlib.sha256(data).hexdigest()
            if asset not in objects:
                size += len(data)
                if size > SNAPSHOT_LIMIT:
                    raise ValueError('mock-up files exceed the snapshot upload limit')
                objects[asset] = mime, data
            references.append({'deliverable': item['deliverable'], 'question': question_id,
                               'input_hash': asset, 'manifest_hash': manifest_hash})
            if len(references) > 500:
                raise ValueError('too many mock-up references in the Work Board')
    return objects, references
