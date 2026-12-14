"""Verify a shared preview with bounded HTTPS requests to its own origin."""
from html.parser import HTMLParser
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urljoin, urlsplit

from .preview_lease import VERIFY_HEADER

MAX_ASSETS = 5


class PreviewAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.base = None
        self.assets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'base' and self.base is None:
            self.base = attrs.get('href')
        if tag == 'script' and attrs.get('src'):
            self.assets.append((attrs['src'], 'script'))
        if tag != 'link' or not attrs.get('href'):
            return
        rel = (attrs.get('rel') or '').lower().split()
        kind = (attrs.get('as') or '').lower()
        if 'stylesheet' in rel or ('preload' in rel and kind == 'style'):
            self.assets.append((attrs['href'], 'style'))
        elif 'modulepreload' in rel or ('preload' in rel and kind == 'script'):
            self.assets.append((attrs['href'], 'script'))


def same_origin_url(reference, base, origin):
    if not reference or '\\' in reference or any(char.isspace() or ord(char) < 32 for char in reference):
        return None
    try:
        target = urlsplit(urljoin(base, reference))
        port = 443 if target.port is None else target.port
        if (target.scheme == 'https' and target.hostname == origin.hostname
                and port == (origin.port or 443) and target.username is None):
            return target._replace(netloc=origin.netloc, path=target.path or '/', fragment='').geturl()
    except ValueError:
        pass
    return None


def fetch(url, origin, deadline, headers, *, label, output=os.devnull, head=False):
    for _ in range(4):
        budget = min(8, deadline - time.monotonic())
        if budget <= 0:
            raise ValueError(f'Tailnet HTTPS {label} verification timed out')
        command = ['curl', '--disable', '--noproxy', '*', '--silent', '--globoff', '--proto', '=https',
                   '--max-time', str(budget), '--output', output, '--write-out', '%{http_code}\n%{redirect_url}']
        if head:
            command.append('--head')
        if output != os.devnull:
            command.extend(['--max-filesize', str(8 * 1024 * 1024)])
        for header, value in headers.items():
            command.extend(['--header', f'{header}: {value}'])
        try:
            result = subprocess.run([*command, url], stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, timeout=budget + 1, check=True)
            code, _, redirect = result.stdout.partition('\n')
            status = int(code)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ValueError(f'Tailnet HTTPS {label} verification failed') from None
        if 200 <= status < 300:
            return url
        if 300 <= status < 400 and (target := same_origin_url(redirect, url, origin)):
            url = target
            continue
        raise ValueError(f'Tailnet HTTPS {label} returned HTTP {status}')
    raise ValueError(f'Tailnet HTTPS {label} exceeded the redirect limit')


def verify(url, identifier):
    origin = urlsplit(url)
    page = url.rstrip('/') + '/'
    deadline = time.monotonic() + 20
    headers = {VERIFY_HEADER: identifier}
    fetch(page, origin, deadline, headers, label='HEAD', head=True)
    with TemporaryDirectory() as directory:
        output = Path(directory) / 'page.html'
        page = fetch(page, origin, deadline, headers, label='page', output=str(output))
        parser = PreviewAssets()
        parser.feed(output.read_text(encoding='utf-8', errors='replace'))
        parser.close()

    try:
        base = urljoin(page, parser.base) if parser.base else page
    except ValueError:
        raise ValueError('Tailnet HTTPS page contains an invalid base URL') from None
    assets = {}
    for source, kind in parser.assets:
        if target := same_origin_url(source, base, origin):
            assets.setdefault(target, kind)
    paths = [urlsplit(target).path for target in assets]
    if any('/_next/' in path for path in paths):
        hint = f' For Next.js, add {origin.hostname} to allowedDevOrigins in next.config.'
    elif any(path.endswith('/@vite/client') for path in paths):
        hint = f' For Vite, add {origin.hostname} to server.allowedHosts.'
    else:
        hint = ''
    for target, kind in list(assets.items())[:MAX_ASSETS]:
        path = urlsplit(target).path.encode('unicode_escape').decode('ascii')[:200]
        request_headers = {**headers, 'Origin': url, 'Referer': page, 'Sec-Fetch-Site': 'same-origin',
                           'Sec-Fetch-Mode': 'cors', 'Sec-Fetch-Dest': kind}
        try:
            fetch(target, origin, deadline, request_headers, label=f'asset {path}')
        except ValueError as exc:
            raise ValueError(str(exc) + '.' + hint) from None
