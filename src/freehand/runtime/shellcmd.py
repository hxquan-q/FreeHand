"""The operating-system shell behind the one command tool. Standard library only, Python 3.9+."""
from __future__ import annotations

import codecs
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

POWERSHELL_PREAMBLE = (
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
    "$OutputEncoding = [System.Text.Encoding]::UTF8\n"
)
POWERSHELL_EPILOGUE = (
    "\n$__freehand_ok = $?\n"
    "$__freehand_exit = $global:LASTEXITCODE\n"
    "if (-not $__freehand_ok) {\n"
    "  if ($null -ne $__freehand_exit -and $__freehand_exit -ne 0) { exit $__freehand_exit }\n"
    "  exit 1\n"
    "}\n"
    "exit 0\n"
)


def windows() -> bool:
    return os.name == "nt"


def shell_name() -> str:
    return "PowerShell" if windows() else "bash"


def shell_path() -> str:
    if windows():
        if os.environ.get("FREEHAND_POWERSHELL"):
            return os.environ["FREEHAND_POWERSHELL"]
        root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        return str(root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return shutil.which("bash") or shutil.which("sh") or "bash"


def shell_invocation(command: str) -> tuple[list[str], Path | None]:
    """Argv for *command* and a temporary file to remove after it exits.

    Windows PowerShell has no trustworthy way to receive a large, exactly quoted script as one command-line argument;
    a UTF-8-with-BOM .ps1 file keeps Unicode and long here-strings intact without depending on a console code page.
    """
    if not windows():
        return [shell_path(), "-lc", command], None
    script = POWERSHELL_PREAMBLE + command + POWERSHELL_EPILOGUE
    fd, name = tempfile.mkstemp(prefix="freehand-", suffix=".ps1")
    path = Path(name)
    with os.fdopen(fd, "wb") as f:
        f.write(codecs.BOM_UTF8 + script.encode("utf-8"))
    return [shell_path(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)], path


def cleanup_invocation(path: Path | None) -> None:
    if path is not None:
        try:
            path.unlink()
        except OSError:
            pass


def hidden_kwargs() -> dict[str, Any]:
    """No transient console window for a helper process launched by a GUI or background service."""
    if windows():
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def process_kwargs() -> dict[str, Any]:
    """A separate process group/session, so timeout and cancellation do not reach the harness itself."""
    if windows():
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def detached_kwargs() -> dict[str, Any]:
    """A child that is not taken down with its parent process group."""
    if windows():
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS |
                subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


def terminate_process_tree(proc: subprocess.Popen) -> None:
    """Best-effort graceful stop of *proc* and the children it started."""
    if windows():
        kill_process_tree(proc)
        return
    import signal
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Best-effort forced stop of *proc* and the children it started."""
    if windows():
        if proc.poll() is None:
            try:
                subprocess.run(["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, **hidden_kwargs())
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
        return
    import signal
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
