// Use the same host Python dependency as the board CLI. Directory-relative
// opens with O_NOFOLLOW keep a symlink swap from redirecting the file read.
export const readFilePreview = String.raw`
import base64, fcntl, hashlib, json, os, re, shutil, stat, subprocess, sys, tempfile
from contextlib import ExitStack
from pathlib import Path
if sys.version_info < (3, 11):
    sys.exit(78)

TEXT_LIMIT = 256 * 1024
IMAGE_LIMIT = 4 * 1024 * 1024
SECRET_BASENAME = re.compile(
    r'(?:\.env.*|auth\.json|\.?credentials.*|\.?secrets?(?:[._-].*)?|'
    r'\.(?:ssh|gnupg|aws|kube|docker|netrc|npmrc|pypirc|git-credentials)|'
    r'id_(?:rsa|ed25519)(?:[._-].*)?|.*\.(?:pem|p12|pfx|key|keychain(?:-db)?)|'
    r'keychains|machine\.toml|config\.worktree)', re.I)
DRAFT_DIRECTORY = re.compile(r'draft-[0-9a-f]{24}')
TEXT = set('txt text log md markdown mdx rst adoc csv tsv json jsonl yaml yml toml ini cfg conf '
           'xml html css scss js jsx ts tsx py sh bash zsh go rs rb php java kt swift c h cpp cs '
           'sql diff patch'.split())

DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

def descriptor_path(fd):
    if sys.platform == 'darwin':
        data = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(data.split(b'\0', 1)[0]))
    return Path(os.readlink(f'/proc/self/fd/{fd}'))

def open_directory(stack, path, parent=None):
    fd = os.open('/', DIRECTORY_FLAGS) if parent is None else os.dup(parent)
    try:
        for component in (path.parts[1:] if parent is None else path.parts):
            child = os.open(component, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError:
        os.close(fd)
        raise
    stack.callback(os.close, fd)
    return fd

def git(directory, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    # This subprocess inherits the opened checkout as its working directory,
    # even if a different object appears at the same path.
    previous = os.open('.', DIRECTORY_FLAGS)
    try:
        os.fchdir(directory)
        return subprocess.check_output(['git', '--no-optional-locks', *args],
                                       env=env, stderr=subprocess.DEVNULL, timeout=2)
    finally:
        os.fchdir(previous)
        os.close(previous)

def git_path(directory, *args):
    return Path(os.fsdecode(git(directory, 'rev-parse', *args).removesuffix(b'\n'))).resolve(strict=True)

def allowed_roots(stack, origin, raw, request):
    common = git_path(origin, '--path-format=absolute', '--git-common-dir')
    key = hashlib.sha256(os.fsencode(common)).hexdigest()
    if key != request['repositoryKey'] or common in (Path('/'), Path.home().resolve()):
        raise ValueError()
    common_fd = open_directory(stack, common)
    if descriptor_path(common_fd) != common:
        raise ValueError()
    roots = []
    home = Path.home().resolve()
    for field in git(origin, 'worktree', 'list', '--porcelain', '-z').split(b'\0'):
        if not field.startswith(b'worktree '):
            continue
        path = Path(os.fsdecode(field.removeprefix(b'worktree ')))
        if (not path.is_absolute() or '..' in path.parts or path in (Path('/'), home)
                or not raw.is_relative_to(path)):
            continue
        try:
            worktree = open_directory(stack, path)
            if (git_path(worktree, '--show-toplevel') == path
                    and git_path(worktree, '--path-format=absolute', '--git-common-dir') == common
                    and descriptor_path(worktree) == path
                    and os.path.samestat(os.stat(common), os.fstat(common_fd))):
                roots.append((path, worktree))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
    for path in request['extraRoots']:
        path = Path(path).expanduser()
        anchor = home if path.is_relative_to(home) else Path('/')
        if (not path.is_absolute() or '..' in path.parts or path in (Path('/'), home)
                or not raw.is_relative_to(path) or git_internal(path, common) or forbidden(path, anchor)):
            continue
        try:
            fd = open_directory(stack, path)
            if descriptor_path(fd) == path:
                roots.append((path, fd))
        except OSError:
            continue
    return roots, common, common_fd

def git_internal(path, common):
    return path.is_relative_to(common) or any(part.casefold() == '.git' for part in path.parts)

def design_draft(path, common):
    if not path.is_relative_to(common):
        return False
    parts = path.relative_to(common).parts
    return (len(parts) == 3 and parts[0] == 'agent-kit-design' and DRAFT_DIRECTORY.fullmatch(parts[1])
            and parts[2] in ('PRODUCT.md', 'DESIGN.md'))

def forbidden(path, root):
    parts = tuple(part.casefold() for part in path.relative_to(root).parts)
    if any(SECRET_BASENAME.fullmatch(part) for part in parts):
        return True
    full = tuple(part.casefold() for part in path.parts)
    return full[-2:] in (('gh', 'hosts.yml'), ('gh', 'hosts.yaml'))

def image_mime(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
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

def allowed_file_root(raw, resolved, roots):
    # Check every containing boundary. An overlapping root must not hide a
    # secret directory component from a broader approved root.
    approved = None
    for root, fd in roots:
        spelled_inside = raw.is_relative_to(root)
        resolved_inside = resolved.is_relative_to(root)
        if ((spelled_inside and forbidden(raw, root)) or (resolved_inside and forbidden(resolved, root))):
            raise ValueError()
        if spelled_inside and resolved_inside:
            approved = root, fd
    if not approved:
        raise ValueError()
    return approved

def authorized_file(stack, raw, resolved, roots, common, common_fd):
    home = Path.home().resolve()
    for path in (raw, resolved):
        if path.is_relative_to(home):
            first = path.relative_to(home).parts[:1]
            if first and first[0].casefold() in ('.ssh', '.gnupg', '.aws', '.kube'):
                raise ValueError()
    if git_internal(raw, common) or git_internal(resolved, common):
        # A draft must use its direct path under this repo's pinned Git directory.
        if raw != resolved or not design_draft(resolved, common):
            raise ValueError()
        root, root_fd = common, common_fd
    else:
        root, root_fd = allowed_file_root(raw, resolved, roots)
    relative = resolved.relative_to(root)
    if not relative.parts or descriptor_path(root_fd) != root:
        raise ValueError()
    directory = open_directory(stack, relative.parent, root_fd)
    fd = os.open(relative.name, FILE_FLAGS, dir_fd=directory)
    stream = stack.enter_context(os.fdopen(fd, 'rb'))
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or descriptor_path(fd) != resolved or descriptor_path(root_fd) != root):
        raise ValueError()
    return stream, info

def preview(request):
    raw = Path(request['path'])
    if '..' in raw.parts:
        raise ValueError()
    with ExitStack() as stack:
        # Keep the verified checkout and all candidate roots open across lookup,
        # authorization, and read. Path resolution never selects a replacement root.
        origin = os.open('.', DIRECTORY_FLAGS)
        stack.callback(os.close, origin)
        if not raw.is_absolute():
            raw = git_path(origin, '--show-toplevel') / raw
        roots, common, common_fd = allowed_roots(stack, origin, raw, request)
        resolved = raw.resolve(strict=True)
        stream, info = authorized_file(stack, raw, resolved, roots, common, common_fd)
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
    result = preview(json.load(sys.stdin))
except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
    result = None
print(json.dumps(result, ensure_ascii=False))
`;
