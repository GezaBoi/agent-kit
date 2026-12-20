"""Store Work Board server credentials without passing them through argv."""
from contextlib import contextmanager, suppress
import ctypes
import stat
import os

from .board_store import ensure_private


_SERVICE = b'org.agent-kit.work-board'
_NOT_FOUND = -25300


@contextmanager
def _keychain_item(account):
    security = ctypes.CDLL('/System/Library/Frameworks/Security.framework/Security')
    core = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    pointer = ctypes.c_void_p
    size = ctypes.c_uint32
    key = account.encode('ascii')
    match = (None, len(_SERVICE), _SERVICE, len(key), key)
    security.SecKeychainFindGenericPassword.argtypes = [
        pointer, size, ctypes.c_char_p, size, ctypes.c_char_p,
        ctypes.POINTER(size), ctypes.POINTER(pointer), ctypes.POINTER(pointer),
    ]
    security.SecKeychainAddGenericPassword.argtypes = [
        pointer, size, ctypes.c_char_p, size, ctypes.c_char_p, size, ctypes.c_char_p, ctypes.POINTER(pointer),
    ]
    security.SecKeychainItemFreeContent.argtypes = [pointer, pointer]
    security.SecKeychainItemDelete.argtypes = [pointer]
    core.CFRelease.argtypes = [pointer]
    core.CFRelease.restype = None
    length, content, item = size(), pointer(), pointer()
    result = security.SecKeychainFindGenericPassword(*match, ctypes.byref(length), ctypes.byref(content),
                                                    ctypes.byref(item))
    try:
        if result not in (0, _NOT_FOUND):
            raise ValueError('Keychain access failed. Use --credential-file to opt into private file storage.')
        yield security, match, item, ctypes.string_at(content, length.value) if content else None
    finally:
        if content:
            security.SecKeychainItemFreeContent(None, content)
        if item:
            core.CFRelease(item)


def store(directory, method, account, token):
    if method == 'keychain':
        with _keychain_item(account) as (security, match, _, existing):
            if existing is None and security.SecKeychainAddGenericPassword(*match, len(token), token, None) != 0:
                raise ValueError('Keychain storage failed. Use --credential-file to opt into private file storage.')
        return
    path = directory / (account + '.secret')
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        if read(directory, method, account) != token:
            raise ValueError('stored server credential is invalid')
        return
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(token)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def read(directory, method, account):
    if method == 'keychain':
        with _keychain_item(account) as (_, _, _, token):
            if token is not None:
                return token
    else:
        path = directory / (account + '.secret')
        with suppress(FileNotFoundError):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                ensure_private(os.fstat(stream.fileno()), 0o600, stat.S_ISREG)
                return stream.read(48)
    raise ValueError('server credential is missing')


def remove(directory, method, account):
    if method == 'keychain':
        with _keychain_item(account) as (security, _, item, _):
            if item and security.SecKeychainItemDelete(item) != 0:
                raise ValueError('Keychain credential removal failed')
    else:
        (directory / (account + '.secret')).unlink(missing_ok=True)
