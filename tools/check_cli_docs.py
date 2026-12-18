"""Check Markdown agent-kit examples against the checkout's command help."""
from functools import lru_cache
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
INVOCATION = re.compile(r'^\s*(?:\$\s+)?(?:\./)?agent-kit\s+(.+)$')
FENCE = re.compile(r'^\s*(`{3,}|~{3,})\s*(\w*)')
FLAG = re.compile(r'--?[a-zA-Z][\w-]*')
FLAG_DEFINITION = re.compile(r'^  (--?[a-zA-Z][\w-]*(?:, --?[a-zA-Z][\w-]*)*)(?: ([^ ].*?))?(?:  +|$)')
CHOICES = re.compile(r'^\s*\{([\w,-]+)\}')
RELEASE_TAG = re.compile(r'v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')
TAG_PLACEHOLDER = re.compile(r'(?:[A-Z][A-Z_0-9]*|<[\w-]+>|\$\w+|\$\{\w+\}|vX\.Y\.Z)')
# These leading verbs have their own parsers outside the top-level help.
DISPATCHED = {
    ('release',): {'prepare', 'abort'},
    ('worktrees',): {'archive', 'evacuate', 'keep-until'},
}


def inline_examples(prose, start):
    text = '\n'.join(prose)
    for span in re.finditer(r'`([^`]+)`', text):
        command = re.sub(r'\n[\t ]*', ' ', span[1])
        if invocation := INVOCATION.fullmatch(command):
            yield start + text.count('\n', 0, span.start()), invocation[1]


def examples(text):
    fence = None
    shell = False
    pending = ''
    start = 0
    prose = []
    prose_start = 0
    for line_number, line in enumerate(text.splitlines(), 1):
        marker = FENCE.match(line)
        if marker:
            yield from inline_examples(prose, prose_start)
            prose.clear()
            if fence and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
                pending = ''
            elif not fence:
                fence = marker[1]
                shell = marker[2] in ('', 'sh', 'bash', 'zsh', 'shell', 'console')
            continue
        if fence:
            if not shell:
                continue
            if not pending:
                start = line_number
            pending += line.strip()
            if pending.endswith('\\'):
                pending = pending[:-1] + ' '
                continue
            if invocation := INVOCATION.fullmatch(pending):
                yield start, invocation[1]
            pending = ''
        elif line.strip():
            if not prose:
                prose_start = line_number
            prose.append(line)
        else:
            yield from inline_examples(prose, prose_start)
            prose.clear()
    yield from inline_examples(prose, prose_start)


def checker(launcher):
    @lru_cache(maxsize=None)
    def help_signature(path):
        result = subprocess.run([str(launcher), *path, '--help'], capture_output=True,
                                env={**os.environ, 'COLUMNS': '100', 'NO_COLOR': '1'},
                                text=True, timeout=10)
        if result.returncode:
            raise ValueError(f'could not read help for agent-kit {" ".join(path)}')
        if not result.stdout.startswith('usage:'):
            raise ValueError(f'unrecognized help for agent-kit {" ".join(path)}')
        if path[:-1] in DISPATCHED and path[-1] in DISPATCHED[path[:-1]]:
            if not result.stdout.startswith(f'usage: agent-kit {" ".join(path)} '):
                raise ValueError(f'no command help for agent-kit {" ".join(path)}')
        options = {}
        for line in result.stdout.splitlines():
            if match := FLAG_DEFINITION.match(line):
                for flag in match[1].split(', '):
                    options[flag] = bool(match[2])
        positional = result.stdout.partition('positional arguments:')[2].strip()
        choices = CHOICES.match(positional)
        return options, set(choices[1].split(',')) if choices else set()

    def check(command):
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|')
        lexer.whitespace_split = True
        tokens = iter(lexer)
        path = ()
        release_tag_seen = False
        options, choices = help_signature(path)
        # Some shell entry points document an explicit delimiter only.
        globals_ = {}
        for raw in tokens:
            token = raw.strip('[]')
            if token and all(char in ';&|' for char in token):
                break
            if token == '--':
                break
            flag, equals, _ = token.partition('=')
            if FLAG.fullmatch(flag):
                supported = options if flag in options else globals_
                if flag not in supported:
                    return f'unknown option {flag} for agent-kit {" ".join(path)}'
                if supported[flag] and not equals and not raw.endswith(']'):
                    next(tokens, None)
            elif token in DISPATCHED.get(path, ()) and not release_tag_seen:
                path += (token,)
                options, choices = help_signature(path)
            elif token and path == ('release',):
                if release_tag_seen:
                    return f'unexpected argument {token!r} after the release tag'
                if not (RELEASE_TAG.fullmatch(token) or TAG_PLACEHOLDER.fullmatch(token)):
                    return f'unknown release command or invalid tag {token!r}'
                release_tag_seen = True
            elif token and choices:
                # Upper-case positional placeholders are common in usage templates.
                if token.isupper():
                    choices = set()
                    continue
                if token not in choices:
                    return f'unknown command or choice {token!r} for agent-kit {" ".join(path)}'.rstrip()
                globals_.update(options)
                path += (token,)
                options, choices = help_signature(path)
        return None

    return check


def check_docs(root):
    check = checker(root/'agent-kit')
    documents = [root/'README.md', *sorted((root/'docs').rglob('*.md'))]
    errors = []
    for path in documents:
        for line, command in examples(path.read_text(encoding='utf-8')):
            try:
                error = check(command)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                error = str(exc)
            if error:
                errors.append(f'{path.relative_to(root)}:{line}: {error}')
    return errors


if __name__ == '__main__':
    errors = check_docs(ROOT)
    for error in errors:
        print(error, file=sys.stderr)
    sys.exit(bool(errors))
