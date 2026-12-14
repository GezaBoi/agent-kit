// Use the same host Python dependency as the board CLI. Directory-relative
// opens with O_NOFOLLOW keep a symlink swap from redirecting the file read.
export const readFilePreview = String.raw`
import base64, hashlib, json, os, re, shutil, stat, subprocess, sys, tempfile
from contextlib import ExitStack
from pathlib import Path
if sys.version_info < (3, 11):
    sys.exit(78)

TEXT_LIMIT = 256 * 1024
IMAGE_LIMIT = 4 * 1024 * 1024
SECRET = re.compile(r'^\.env|\.pem$|\.p12$|\.pfx$|key|^credentials|^secrets?(?:[._-]|$)|'
                    r'^\.(?:ssh|gnupg|aws|kube|docker|netrc|npmrc|pypirc|git-credentials)$|'
                    r'^(?:machine\.toml|config\.worktree|id_rsa|id_ed25519)$', re.I)
TEXT = set('txt text log md markdown mdx rst adoc csv tsv json jsonl yaml yml toml ini cfg conf '
           'xml html css scss js jsx ts tsx py sh bash zsh go rs rb php java kt swift c h cpp cs '
           'sql diff patch'.split())

def git(cwd, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(['git', '--no-optional-locks', *args], cwd=cwd,
                                   env=env, stderr=subprocess.DEVNULL, timeout=2)

def git_path(cwd, *args):
    return Path(os.fsdecode(git(cwd, 'rev-parse', *args).removesuffix(b'\n'))).resolve(strict=True)

def add_root(roots, path, *, reject_redirect=False):
    if not path.is_absolute() or '..' in path.parts:
        return
    try:
        resolved = path.resolve(strict=True)
        if resolved not in (Path('/'), Path.home().resolve()) and resolved.is_dir():
            if not reject_redirect or resolved == path:
                roots.append((path, resolved))
    except (OSError, RuntimeError):
        pass

def allowed_roots(cwd, request):
    common = git_path(cwd, '--path-format=absolute', '--git-common-dir')
    key = hashlib.sha256(os.fsencode(common)).hexdigest()
    if key != request['repositoryKey']:
        raise ValueError()
    requested = Path(request['path'])
    roots = [(common, common)]
    for field in git(cwd, 'worktree', 'list', '--porcelain', '-z').split(b'\0'):
        if not field.startswith(b'worktree '):
            continue
        path = Path(os.fsdecode(field.removeprefix(b'worktree ')))
        # A stale worktree registration or a repo at the old location grants nothing.
        try:
            canonical = path.resolve()
            if not requested.is_relative_to(path) and not requested.is_relative_to(canonical):
                continue
            if git_path(path, '--show-toplevel') == canonical and git_path(
                    path, '--path-format=absolute', '--git-common-dir') == common:
                add_root(roots, path)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home()/'.local/state').expanduser()/'agent-kit'
    data_default = Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')/'agent-kit'
    data = Path(os.environ.get('AGENT_KIT_DATA_HOME') or data_default).expanduser()
    for path in (state, data):
        add_root(roots, path, reject_redirect=True)
    home = Path.home().resolve()
    for path in request['extraRoots']:
        path = Path(path).expanduser()
        anchor = home if path.is_relative_to(home) else Path('/')
        if path.is_absolute() and not forbidden(path, anchor, common):
            add_root(roots, path, reject_redirect=True)
    return roots, common

def forbidden(path, root, common):
    parts = tuple(part.casefold() for part in path.relative_to(root).parts)
    if any(SECRET.search(part) for part in parts):
        return True
    if '.git' in parts and 'config' in parts[parts.index('.git') + 1:]:
        return True
    return path.is_relative_to(common) and tuple(part.casefold() for part in path.relative_to(common).parts[:1]) == ('config',)

def image_mime(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    return None

def native_webp(data):
    # React Native's WebP decoder is platform-dependent. Convert authorized
    # bytes in a private scratch directory, never pass a board path to a decoder.
    try:
        with tempfile.TemporaryDirectory(prefix='board-webp-') as scratch:
            source, output = Path(scratch)/'input.webp', Path(scratch)/'output.png'
            if sys.platform == 'darwin':
                source.write_bytes(data)
                command = ['/usr/bin/sips', '-Z', '1800', '-s', 'format', 'png', str(source), '--out', str(output)]
                input_data = None
            else:
                ffmpeg = shutil.which('ffmpeg')
                if not ffmpeg:
                    return None
                command = [ffmpeg, '-nostdin', '-protocol_whitelist', 'pipe,file', '-f', 'webp_pipe', '-i', 'pipe:0',
                           '-frames:v', '1', '-vf', 'scale=1800:1800:force_original_aspect_ratio=decrease', str(output)]
                input_data = data
            subprocess.run(command, input=input_data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           cwd=scratch, check=True, timeout=4)
            with output.open('rb') as stream:
                preview = stream.read(IMAGE_LIMIT + 1)
            if len(preview) <= IMAGE_LIMIT and image_mime(preview) == 'image/png':
                return preview
    except (OSError, subprocess.SubprocessError):
        pass
    return None

def preview(cwd, request):
    raw = Path(request['path'])
    if not raw.is_absolute() or '..' in raw.parts:
        raise ValueError()
    roots, common = allowed_roots(cwd, request)
    resolved = raw.resolve(strict=True)
    home = Path.home().resolve()
    for path in (raw, resolved):
        if path.is_relative_to(home):
            first = path.relative_to(home).parts[:1]
            if first and first[0].casefold() in ('.ssh', '.gnupg', '.aws', '.kube'):
                raise ValueError()
    # Check every containing boundary. An overlapping root must not hide a
    # secret directory component from a broader approved root.
    approved = False
    for alias, root in roots:
        spelling = alias if raw.is_relative_to(alias) else root
        spelled_inside = raw.is_relative_to(spelling)
        resolved_inside = resolved.is_relative_to(root)
        if ((spelled_inside and forbidden(raw, spelling, common))
                or (resolved_inside and forbidden(resolved, root, common))):
            raise ValueError()
        approved |= spelled_inside and resolved_inside
    if not approved:
        raise ValueError()
    # Open canonical components without following links and cap the bytes read from the descriptor.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open('/', directory_flags)
        stack.callback(os.close, directory)
        for component in resolved.parts[1:-1]:
            directory = os.open(component, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(resolved.name, flags, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError()
            meta = {'name': raw.name, 'size': info.st_size}
            header = stream.read(12)
            mime = image_mime(header)
            limit = IMAGE_LIMIT if mime else TEXT_LIMIT
            if info.st_size > limit:
                return dict(meta, kind='too-large', limit=limit)
            data = header + stream.read(limit + 1 - len(header))
    if len(data) > limit:
        return dict(meta, kind='too-large', limit=limit, size=len(data))
    if mime:
        if mime == 'image/webp' and request.get('compatibleImages'):
            compatible = native_webp(data)
            if compatible:
                mime, data = 'image/png', compatible
        return dict(meta, kind='image', mime=mime, data=base64.b64encode(data).decode('ascii'))
    suffix = resolved.suffix.lower().lstrip('.')
    if suffix in TEXT or not suffix:
        try:
            text = data.decode('utf-8-sig')
            if not re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text):
                return dict(meta, kind='markdown' if suffix in ('md', 'markdown', 'mdx') else 'text', text=text)
        except UnicodeDecodeError:
            pass
    return dict(meta, kind='metadata')

try:
    result = preview(os.getcwd(), json.load(sys.stdin))
except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
    result = None
print(json.dumps(result, ensure_ascii=False))
`;
