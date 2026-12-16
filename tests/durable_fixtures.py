"""Disposable test checkouts rooted outside the OS temporary directory."""
from pathlib import Path
import shutil
import tempfile
import time


def durable_fixture(prefix):
    root = Path.home()/'.cache/agent-kit-tests'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - 24 * 60 * 60
    for path in root.glob(prefix+'*'):
        try:
            if not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path)
        except FileNotFoundError:
            pass
    return tempfile.TemporaryDirectory(prefix=prefix, dir=root)
