"""Native Windows shell and locking support; most assertions are platform-independent."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from freehand.runtime import filelock, shellcmd


def test_filelock_excludes_a_second_holder_and_can_be_probed(tmp_path):
    path = tmp_path / "held.lock"
    with filelock.locked(path):
        assert filelock.is_locked(path)
        with pytest.raises(BlockingIOError):
            with filelock.locked(path, blocking=False):
                pass
    assert not filelock.is_locked(path)


def test_shell_invocation_reports_the_command_exit_code_and_unicode_output(tmp_path):
    if os.name == "nt":
        command = 'Write-Output "native-你好"; exit 3'
    else:
        command = 'printf "native-你好"; exit 3'
    argv, script_file = shellcmd.shell_invocation(command)
    try:
        done = subprocess.run(argv, cwd=tmp_path, capture_output=True, timeout=20, **shellcmd.process_kwargs())
    finally:
        shellcmd.cleanup_invocation(script_file)
    assert done.returncode == 3
    assert "native-你好" in done.stdout.decode("utf-8", "replace")


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree termination")
def test_windows_timeout_kills_the_powershell_process_tree(tmp_path):
    pid_file = tmp_path / "child.pid"
    command = (
        "$child = Start-Process powershell -PassThru -ArgumentList '-NoProfile','-Command','Start-Sleep 30'; "
        f"$child.Id | Out-File -Encoding ascii '{pid_file}'; Wait-Process $child.Id"
    )
    argv, script_file = shellcmd.shell_invocation(command)
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **shellcmd.process_kwargs())
    deadline = time.time() + 10
    while time.time() < deadline and not pid_file.exists():
        time.sleep(0.05)
    assert pid_file.exists()
    shellcmd.kill_process_tree(proc)
    assert proc.wait(timeout=5) is not None
    assert pid_file.read_text().strip().isdigit()
    shellcmd.cleanup_invocation(script_file)


@pytest.mark.skipif(os.name != "nt", reason="Windows ConPTY integrated terminal")
def test_windows_integrated_terminal_runs_powershell(tmp_path):
    from freehand.terminals import Terminal

    terminal = Terminal(tmp_path, "test")
    try:
        terminal.write('Write-Output "integrated-terminal-ok"\r')
        deadline = time.time() + 10
        while time.time() < deadline and "integrated-terminal-ok" not in terminal.read()["output"]:
            time.sleep(0.05)
        assert "integrated-terminal-ok" in terminal.read()["output"]
        terminal.resize(40, 120)
    finally:
        terminal.close()
    deadline = time.time() + 5
    while time.time() < deadline and terminal.process.poll() is None:
        time.sleep(0.05)
    assert terminal.process.poll() is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell resolution")
def test_windows_powershell_comes_from_system32_not_the_project():
    shell = shellcmd.shell_path().lower()
    assert shell.endswith(r"\system32\windowspowershell\v1.0\powershell.exe")
    assert Path(shell).is_absolute()


@pytest.mark.skipif(os.name != "nt", reason="Windows console-window suppression")
def test_windows_background_processes_are_hidden():
    flags = shellcmd.process_kwargs()["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert shellcmd.hidden_kwargs()["creationflags"] == subprocess.CREATE_NO_WINDOW
