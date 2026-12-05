"""Advisory file locks on POSIX (flock) and Windows (msvcrt byte-range locks). Standard library only."""
from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

if os.name == "nt":
    import msvcrt
else:
    msvcrt = None  # type: ignore[assignment]


def _open(path: Path) -> Any:
    if msvcrt is None:
        return open(path, "a+b")
    # FILE_SHARE_DELETE lets a locked session folder move; Python's normal open() does not share deletion on Windows.
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(str(path), 0x80000000 | 0x40000000, 0x1 | 0x2 | 0x4, None, 4, 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_APPEND)
    except BaseException:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "a+b")


def acquire(stream: Any, *, blocking: bool = True, shared: bool = False) -> None:
    """Lock the first byte of *stream*, or raise BlockingIOError when non-blocking and already locked."""
    if msvcrt is not None:
        while True:
            try:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not blocking:
                    raise BlockingIOError("file is locked") from exc
                time.sleep(0.05)
    assert fcntl is not None
    fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))


def release(stream: Any) -> None:
    try:
        if msvcrt is not None:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            assert fcntl is not None
            fcntl.flock(stream, fcntl.LOCK_UN)
    except OSError:
        pass


def is_locked(path: Path) -> bool:
    """Whether another process holds *path*'s lock, without keeping it."""
    try:
        stream = open(path, "a+b")
    except OSError:
        return False
    with stream:
        try:
            acquire(stream, blocking=False, shared=True)
        except BlockingIOError:
            return True
        release(stream)
        return False


@contextlib.contextmanager
def locked(path: Path, *, blocking: bool = True, shared: bool = False) -> Iterator[Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _open(path) as stream:
        acquire(stream, blocking=blocking, shared=shared)
        try:
            yield stream
        finally:
            release(stream)
