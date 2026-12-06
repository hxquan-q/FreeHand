"""The operating-system shell behind the one command tool. Standard library only, Python 3.9+."""
from __future__ import annotations

import codecs
import os
import queue
import re
import shutil
import struct
import subprocess
import tempfile
import threading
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


POWERSHELL_RUNNER = r'''
$stdin = [Console]::OpenStandardInput()
$stdout = [Console]::OpenStandardOutput()
$utf8 = [System.Text.UTF8Encoding]::new($false)
[Console]::SetOut([System.IO.TextWriter]::Null)
$initialValues = [System.Environment]::GetEnvironmentVariables('Process')
$initialEnv = @{}
foreach ($key in @($initialValues.Keys)) { $initialEnv[$key] = $initialValues[$key] }

function Read-Exact($stream, $count) {
  $buf = New-Object byte[] $count
  $at = 0
  while ($at -lt $count) {
    $n = $stream.Read($buf, $at, $count - $at)
    if ($n -le 0) { return $null }
    $at += $n
  }
  return $buf
}

function Write-Exact($stream, $bytes) { $stream.Write($bytes, 0, $bytes.Length) }

function Restore-InitialEnvironment {
  $current = [System.Environment]::GetEnvironmentVariables('Process')
  foreach ($key in @($current.Keys)) {
    if (-not $initialEnv.ContainsKey($key)) { [System.Environment]::SetEnvironmentVariable($key, $null, 'Process') }
  }
  foreach ($key in $initialEnv.Keys) {
    if ($current[$key] -ne $initialEnv[$key]) {
      [System.Environment]::SetEnvironmentVariable($key, $initialEnv[$key], 'Process')
    }
  }
}

$encodingSetup = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " +
  "`$OutputEncoding = [System.Text.Encoding]::UTF8"
$candidateRs = $null
$warmup = $null
try {
  $candidateRs = [runspacefactory]::CreateRunspace()
  $candidateRs.Open()
  $warmup = [powershell]::Create()
  $warmup.Runspace = $candidateRs
  [void]$warmup.AddScript($encodingSetup + "; Write-Output 'warmup' | Out-String")
  [void]$warmup.Invoke()
} catch {
  # A failed warm-up must not disable commands; they can still create their own runspace.
} finally {
  if ($null -ne $warmup) { $warmup.Dispose() }
  if ($null -ne $candidateRs) {
    $candidateRs.Close()
    $candidateRs.Dispose()
  }
}

while ($true) {
  $firstByte = New-Object byte[] 1
  $readHeader = $stdin.ReadAsync($firstByte, 0, 1)
  if (-not $readHeader.Wait(900000)) { break }
  if ($readHeader.Result -le 0) { break }
  $restOfHeader = Read-Exact $stdin 3
  if ($null -eq $restOfHeader) { break }
  $lenBytes = $firstByte + $restOfHeader
  $len = [BitConverter]::ToInt32($lenBytes, 0)
  $cmdBytes = Read-Exact $stdin $len
  if ($null -eq $cmdBytes) { break }
  $cmd = $utf8.GetString($cmdBytes)
  $text = [System.Text.StringBuilder]::new()
  $rc = 0
  $exitPattern = '^\s*exit(?:\s+(-?\d+))?\s*$'
  $ignoreCase = [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
  $directExit = [regex]::Match($cmd, $exitPattern, $ignoreCase)
  if ($directExit.Success) {
    if ($directExit.Groups[1].Success) { $rc = [int]$directExit.Groups[1].Value }
  } else {
    $marker = '__FREEHAND_RC_' + [Guid]::NewGuid().ToString('N') + '__'
    $rs = [runspacefactory]::CreateRunspace()
    $rs.Open()
    $setup = [powershell]::Create()
    $setup.Runspace = $rs
    [void]$setup.AddScript($encodingSetup)
    [void]$setup.Invoke()
    $setup.Dispose()
    $ps = [powershell]::Create()
    $ps.Runspace = $rs
    $wrapped = "& {`n" + $cmd + "`n`$__freehand_ok = `$?`n`$__freehand_exit = `$global:LASTEXITCODE`n" +
      "`$__freehand_rc = 0`nif (-not `$__freehand_ok) {`n" +
      "  `$__freehand_rc = 1`n" +
      "  if (`$null -ne `$__freehand_exit -and `$__freehand_exit -ne 0) { `$__freehand_rc = `$__freehand_exit }`n" +
      "}`nWrite-Output ('" + $marker + "' + `$__freehand_rc)`n} *>&1"
    [void]$ps.AddScript($wrapped)
    try {
      $objects = $ps.Invoke()
      $pending = New-Object 'System.Collections.Generic.List[object]'
      foreach ($obj in $objects) {
        if ($obj -is [System.Management.Automation.ErrorRecord]) {
          if ($pending.Count) {
            [void]$text.Append((($pending | Out-String) -join ''))
            $pending.Clear()
          }
          [void]$text.Append($obj.ToString())
          [void]$text.Append("`n")
        } else {
          [void]$pending.Add($obj)
        }
      }
      if ($pending.Count) { [void]$text.Append((($pending | Out-String) -join '')) }
    } catch {
      [void]$text.Append("`n")
      [void]$text.Append($_.ToString())
    }
    $result = $text.ToString()
    $pos = $result.LastIndexOf($marker)
    if ($pos -ge 0) {
      $tail = $result.Substring($pos + $marker.Length)
      $m = [regex]::Match($tail, '^\d+')
      if ($m.Success) { $rc = [int]$m.Value }
      [void]$text.Remove($pos, $result.Length - $pos)
    } elseif ($ps.InvocationStateInfo.State -eq 'Failed' -or $ps.Streams.Error.Count -gt 0) {
      $rc = 1
    }
    $ps.Dispose()
    $rs.Close()
    $rs.Dispose()
    Restore-InitialEnvironment
  }
  $outBytes = $utf8.GetBytes($text.ToString())
  Write-Exact $stdout ([BitConverter]::GetBytes([int]$outBytes.Length))
  Write-Exact $stdout $outBytes
  Write-Exact $stdout ([BitConverter]::GetBytes([int]$rc))
  $stdout.Flush()
}
'''


EXIT_STATEMENT = re.compile(r"(?:^|[;{}\r\n])\s*exit\b", re.IGNORECASE)
CONSOLE_API = re.compile(r"\[[^\]]*\bconsole\b[^\]]*\]\s*::", re.IGNORECASE)


def uses_console_api(command: str) -> bool:
    """Whether *command* visibly writes through .NET Console rather than PowerShell's output streams."""
    return bool(CONSOLE_API.search(command))


def uses_exit_statement(command: str) -> bool:
    """Whether *command* appears to use PowerShell's process-exit keyword.

    A false positive only falls back to the ordinary one-process-per-command path; a false negative would lose the
    requested exit code in a runspace, because PowerShell does not expose that code to the invoking runspace.
    """
    return bool(EXIT_STATEMENT.search(command))


class PowerShellCommandTimeout(Exception):
    """A persistent PowerShell command reached its timeout; its runner was killed to stop the process tree."""


class PowerShellRunnerError(Exception):
    """The persistent PowerShell runner stopped answering its framing protocol."""


class PowerShellRunner:
    """One hidden PowerShell process that executes commands in fresh runspaces.

    The runner is experimental: PowerShell can reorder native stdout and stderr while merging them, and PowerShell
    errors are reduced to their message because the formatting host belongs to the outer runner rather than each
    runspace.
    """

    def __init__(self, cwd: str, env: dict[str, str]):
        self.cwd = cwd
        self.env = env
        self.proc: subprocess.Popen | None = None
        self.script_file: Path | None = None
        self.results: queue.Queue | None = None
        self.lock = threading.Lock()
        self.closed = False

    def ensure(self) -> subprocess.Popen:
        self._ensure()
        assert self.proc is not None
        return self.proc

    def prewarm(self) -> None:
        """Start the host process without running a command, so startup overlaps other work."""
        with self.lock:
            self._ensure()

    def kill(self) -> None:
        """Force-stop the runner and its child processes; the next command starts a new runner."""
        self._kill()

    def _ensure(self) -> None:
        if self.closed:
            raise PowerShellRunnerError("persistent PowerShell runner is closed")
        if self.proc is not None and self.proc.poll() is None:
            return
        cleanup_invocation(self.script_file)
        self.script_file = None
        fd, name = tempfile.mkstemp(prefix="freehand-runner-", suffix=".ps1")
        self.script_file = Path(name)
        with os.fdopen(fd, "wb") as f:
            f.write(codecs.BOM_UTF8 + POWERSHELL_RUNNER.encode("utf-8"))
        argv = [shell_path(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(self.script_file)]
        self.proc = subprocess.Popen(argv, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, **process_kwargs())
        self.results = queue.Queue()
        threading.Thread(target=self._read_results, args=(self.proc, self.results), daemon=True).start()

    @staticmethod
    def _exact(stream: Any, count: int) -> bytes | None:
        parts = []
        remaining = count
        while remaining:
            part = stream.read(remaining)
            if not part:
                return None
            parts.append(part)
            remaining -= len(part)
        return b"".join(parts)

    def _read_results(self, proc: subprocess.Popen, results: queue.Queue) -> None:
        assert proc.stdout is not None
        try:
            while True:
                header = self._exact(proc.stdout, 4)
                if header is None:
                    results.put(("error", PowerShellRunnerError("persistent PowerShell runner exited"), 1))
                    return
                size = struct.unpack("<I", header)[0]
                output = self._exact(proc.stdout, size)
                rc_bytes = self._exact(proc.stdout, 4)
                if output is None or rc_bytes is None:
                    results.put(("error", PowerShellRunnerError("persistent PowerShell runner truncated a result"), 1))
                    return
                results.put(("result", output, struct.unpack("<I", rc_bytes)[0]))
        except BaseException as exc:  # noqa: BLE001
            results.put(("error", exc, 1))

    def _kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            kill_process_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        cleanup_invocation(self.script_file)
        self.script_file = None

    def run(self, command: str, timeout: int, start_lock: Any = None, start_check: Any = None) -> tuple[bytes, int]:
        """Run *command* in a fresh runspace. On timeout the runner is killed; the next call starts another one."""
        with self.lock:
            self._ensure()
            assert self.proc is not None and self.proc.stdin is not None and self.results is not None

            def send() -> None:
                if start_check is not None:
                    start_check()
                payload = command.encode("utf-8")
                assert self.proc is not None and self.proc.stdin is not None
                self.proc.stdin.write(struct.pack("<I", len(payload)) + payload)
                self.proc.stdin.flush()

            try:
                if start_lock is None:
                    send()
                else:
                    with start_lock:
                        send()
                kind, output, rc = self.results.get(timeout=timeout)
            except queue.Empty:
                self._kill()
                raise PowerShellCommandTimeout() from None
            except (BrokenPipeError, OSError) as exc:
                self._kill()
                raise PowerShellRunnerError(str(exc)) from exc
            if kind == "error":
                self._kill()
                error = PowerShellRunnerError(str(output))
                if isinstance(output, BaseException):
                    raise error from output
                raise error
            return output, rc

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        with self.lock:
            proc = self.proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.close()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    self._kill()
            cleanup_invocation(self.script_file)
            self.script_file = None
            self.proc = None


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
