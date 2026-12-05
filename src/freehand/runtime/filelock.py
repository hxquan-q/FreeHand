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
    with open(path, "a+b") as stream:
        acquire(stream, blocking=blocking, shared=shared)
        try:
            yield stream
        finally:
            release(stream)
