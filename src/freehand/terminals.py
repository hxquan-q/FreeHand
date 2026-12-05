"""User-operated terminals. They do not send commands or output to the agent."""
from __future__ import annotations

import codecs
from collections import deque
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from freehand.runtime import shellcmd


class TerminalOutput:
    """A bounded logical output stream kept in chunks, so appending output does not copy the whole transcript."""

    LIMIT = 1_000_000

    def __init__(self) -> None:
        self.chunks: deque[str] = deque()
        self.size = 0
        self.offset = 0

    @property
    def cursor(self) -> int:
        return self.offset + self.size

    def append(self, text: str) -> None:
        self.chunks.append(text)
        self.size += len(text)
        overflow = self.size - self.LIMIT
        while overflow > 0 and self.chunks:
            first = self.chunks[0]
            cut = min(len(first), overflow)
            if cut == len(first):
                self.chunks.popleft()
            else:
                self.chunks[0] = first[cut:]
            self.size -= cut
            self.offset += cut
            overflow -= cut

    def text_from(self, start: int) -> str:
        skip = max(0, start)
        parts = []
        for chunk in self.chunks:
            if skip >= len(chunk):
                skip -= len(chunk)
                continue
            parts.append(chunk[skip:])
            skip = 0
        return "".join(parts)


class WindowsPtyProcess:
    """The small part of subprocess.Popen the workbench uses, backed by pywinpty."""

    def __init__(self, pty: Any) -> None:
        self.pty = pty
        self.pid = pty.pid

    def poll(self) -> int | None:
        return None if self.pty.isalive() else self.pty.exitstatus

    def wait(self, timeout: float | None = None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.pty.isalive():
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(["terminal"], timeout)
            time.sleep(0.05)
        return self.pty.exitstatus


class Terminal:
    def __init__(self, cwd: Path, owner: str) -> None:
        if os.name not in ("posix", "nt"):
            raise ValueError("Integrated terminals currently require macOS, Linux or Windows.")
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self.output = TerminalOutput()
        self.started = time.time()
        self.pty: Any = None
        if os.name == "nt":
            self._start_windows(cwd)
            reader = self._read_windows
        else:
            self._start_posix(cwd)
            reader = self._read
        threading.Thread(target=reader, daemon=True, name="freehand-terminal").start()

    def _start_windows(self, cwd: Path) -> None:
        try:
            from winpty import PtyProcess
        except ImportError:
            raise ValueError("Integrated terminals on Windows require the pywinpty package.") from None
        shell = shellcmd.shell_path()
        argv = [shell, "-NoLogo", "-NoProfile"]
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        self.pty = PtyProcess.spawn(argv, cwd=str(cwd), env=env, dimensions=(30, 100))
        self.process = WindowsPtyProcess(self.pty)

    def _start_posix(self, cwd: Path) -> None:
        import fcntl
        import termios
        self.fd, slave = os.openpty()
        try:
            os.set_blocking(self.fd, False)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            shell = os.environ.get("SHELL") or "/bin/bash"
            env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
            command = ([sys.executable, "__terminal__", shell] if getattr(sys, "frozen", False)
                       else [sys.executable, "-m", "freehand.terminal_child", shell])
            self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                            start_new_session=True, env=env)
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)

    def _append(self, text: str) -> None:
        with self.lock:
            self.output.append(text)

    def _read_windows(self) -> None:
        try:
            while True:
                try:
                    data = self.pty.read(16384)
                except Exception:  # noqa: BLE001  (EOF and a close while read is blocked both end the terminal)
                    break
                if not data:
                    break
                self._append(data)
        finally:
            try:
                self.process.wait()
            except Exception:  # noqa: BLE001
                pass
            try:
                self.pty.close(force=True)
            except Exception:  # noqa: BLE001
                pass

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while True:
                select.select([self.fd], [], [])
                try:
                    data = os.read(self.fd, 16384)
                except BlockingIOError:
                    continue
                if not data:
                    break
                self._append(decoder.decode(data))
        except OSError:
            pass
        finally:
            self.process.wait()
            os.close(self.fd)

    def read(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": self.output.text_from(after - self.output.offset),
                    "reset": after < self.output.offset, "cursor": self.output.cursor, "exit": self.process.poll()}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        data = text.encode()
        if len(data) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        if os.name == "nt":
            try:
                self.pty.write(text)
            except Exception as exc:  # noqa: BLE001
                raise ValueError("This terminal has closed.") from exc
            return
        deadline = time.monotonic() + 2
        while data:
            if time.monotonic() >= deadline:
                raise ValueError("Terminal input is blocked; only part of the paste may have been accepted.")
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)
            except OSError:
                raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        rows, cols = max(2, min(rows, 200)), max(10, min(cols, 500))
        if os.name == "nt":
            if self.process.poll() is None:
                self.pty.setwinsize(rows, cols)
            return
        import fcntl
        import termios
        if self.process.poll() is None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.killpg(self.process.pid, signal.SIGWINCH)

    def close(self) -> None:
        if self.process.poll() is not None:
            return
        if os.name == "nt":
            self.pty.close(force=True)
            return
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=2)
        except ProcessLookupError:
            pass
