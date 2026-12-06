"""Native Windows shell and locking support; most assertions are platform-independent."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from freehand.runtime import filelock, shellcmd


def test_exit_statement_detection_covers_valid_powershell_forms():
    assert shellcmd.uses_exit_statement("exit 7 # failed")
    assert shellcmd.uses_exit_statement("exit (1 + 2)")
    assert shellcmd.uses_exit_statement("Write-Output before; EXIT 7")
    assert shellcmd.uses_exit_statement("if ($x) {\n  exit 7\n}")
    assert not shellcmd.uses_exit_statement('Write-Output "exit 7"')
    assert not shellcmd.uses_exit_statement("Write-Output exit")


def test_console_api_detection_allows_whitespace_in_type_names():
    assert shellcmd.uses_console_api("[ Console ]::WriteLine('x')")
    assert shellcmd.uses_console_api("[System.Console]::WriteLine('x')")
    assert not shellcmd.uses_console_api("Write-Output console")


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


@pytest.mark.skipif(os.name != "nt", reason="Windows persistent PowerShell prewarm")
def test_windows_persistent_powershell_prewarm_starts_the_host_without_a_command(tmp_path):
    runner = shellcmd.PowerShellRunner(str(tmp_path), dict(os.environ))
    try:
        runner.prewarm()
        assert runner.proc is not None and runner.proc.poll() is None
        assert runner.script_file is not None and runner.script_file.exists()
    finally:
        runner.close()
    assert runner.proc is None
    assert runner.script_file is None


@pytest.mark.skipif(os.name != "nt", reason="Windows persistent PowerShell runner")
def test_windows_persistent_powershell_isolates_commands_and_preserves_results(tmp_path):
    runner = shellcmd.PowerShellRunner(str(tmp_path), dict(os.environ))
    try:
        out, rc = runner.run('Write-Output "persistent-你好"', 20)
        text = out.decode("utf-8", "replace")
        assert rc == 0 and "persistent-你好" in text and "warmup" not in text

        native = ("python -c \"import sys; sys.stdout.write('out'); sys.stdout.flush(); "
                  "sys.stderr.write('err'); sys.exit(7)\"")
        out, rc = runner.run(native, 20)
        text = out.decode("utf-8", "replace")
        assert rc == 7 and "out" in text and "err" in text
        native_unicode = "python -c \"import sys; sys.stdout.buffer.write('native-你好'.encode('utf8'))\""
        assert "native-你好" in runner.run(native_unicode, 20)[0].decode("utf-8", "replace")

        assert runner.run("$freehand_leak='yes'", 20)[1] == 0
        assert "leak" not in runner.run("if (Test-Path variable:freehand_leak) { 'leak' }", 20)[0].decode()
        assert runner.run("$env:FREEHAND_LEAK='yes'", 20)[1] == 0
        assert "leak" not in runner.run("if ($env:FREEHAND_LEAK) { 'leak' }", 20)[0].decode()
        assert runner.run("Set-Location C:\\", 20)[1] == 0
        cwd = runner.run("(Get-Location).Path", 20)[0].decode("utf-8", "replace").strip().lower()
        assert cwd == str(tmp_path).lower()
        text = runner.run("Write-Host hostout; Write-Warning warnout", 20)[0].decode("utf-8", "replace")
        assert "hostout" in text and "warnout" in text
        assert runner.run("[Console]::WriteLine('console-swallowed')", 20)[1] == 0
        assert runner.run("exit 7", 20) == (b"", 7)
    finally:
        runner.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows persistent PowerShell timeout recovery")
def test_windows_persistent_powershell_timeout_kills_the_tree_and_recovers(tmp_path):
    pid_file = tmp_path / "child.pid"
    runner = shellcmd.PowerShellRunner(str(tmp_path), dict(os.environ))
    try:
        assert runner.run("Write-Output 'warm'", 20)[1] == 0
        command = (
            "$child = Start-Process powershell -WindowStyle Hidden -PassThru "
            "-ArgumentList '-NoProfile','-Command','Start-Sleep 30'; "
            f"$child.Id | Out-File -Encoding ascii '{pid_file}'; Wait-Process $child.Id"
        )
        with pytest.raises(shellcmd.PowerShellCommandTimeout):
            runner.run(command, 1)
        assert pid_file.exists()
        pid = pid_file.read_text().strip()
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32

        def child_running() -> bool:
            handle = kernel32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            exit_code = wintypes.DWORD()
            running = bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value == 259)
            kernel32.CloseHandle(handle)
            return running

        deadline = time.time() + 15
        while time.time() < deadline and child_running():
            time.sleep(0.1)
        assert not child_running()
        out, rc = runner.run("Write-Output 'recovered'", 20)
        assert rc == 0 and b"recovered" in out
    finally:
        runner.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows persistent PowerShell cancellation")
def test_windows_persistent_powershell_cancellation_recovers(tmp_path):
    runner = shellcmd.PowerShellRunner(str(tmp_path), dict(os.environ))
    outcomes = []
    try:
        assert runner.run("Write-Output 'warm'", 20)[1] == 0

        def rejected() -> None:
            raise RuntimeError("canceled before dispatch")

        with pytest.raises(RuntimeError, match="canceled before dispatch"):
            runner.run("Write-Output 'never'", 20, start_lock=threading.Lock(), start_check=rejected)
        assert runner.run("Write-Output 'still-idle'", 20)[1] == 0

        def sleeping() -> None:
            try:
                runner.run("Start-Sleep 30", 30)
            except Exception as exc:  # noqa: BLE001
                outcomes.append(exc)

        thread = threading.Thread(target=sleeping)
        thread.start()
        time.sleep(0.5)
        assert runner.proc is not None
        shellcmd.kill_process_tree(runner.proc)
        thread.join(10)
        assert not thread.is_alive()
        assert outcomes and isinstance(outcomes[0], shellcmd.PowerShellRunnerError)
        out, rc = runner.run("Write-Output 'after-cancel'", 20)
        assert rc == 0 and b"after-cancel" in out
    finally:
        runner.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows persistent PowerShell runner lifecycle")
def test_windows_persistent_powershell_cleans_the_script_of_an_exited_runner(tmp_path):
    runner = shellcmd.PowerShellRunner(str(tmp_path), dict(os.environ))
    try:
        runner.ensure()
        assert runner.proc is not None and runner.script_file is not None
        first = runner.script_file
        assert first.exists()
        shellcmd.kill_process_tree(runner.proc)
        runner.proc.wait(timeout=5)
        runner.ensure()
        assert not first.exists()
        assert runner.script_file is not None and runner.script_file != first and runner.script_file.exists()
    finally:
        runner.close()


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
