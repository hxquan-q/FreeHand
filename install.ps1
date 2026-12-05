# Install Freehand with uv, which also provides the Python it runs on; nothing else needs to be installed first.
#
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/microsoft/FreeHand/main/install.ps1 | iex"
#
# FREEHAND_INSTALL_SPEC picks something else to install, for example a local checkout. Run it again, or
# `freehand update`, to upgrade.
$ErrorActionPreference = "Stop"

$spec = if ($env:FREEHAND_INSTALL_SPEC) { $env:FREEHAND_INSTALL_SPEC } else { "git+https://github.com/microsoft/FreeHand" }
$callerPath = $env:Path

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv (https://docs.astral.sh/uv/), which manages Freehand's Python environment..."
    powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
}

uv tool install --upgrade --python 3.12 $spec
if ($LASTEXITCODE -ne 0) {
    throw "uv tool install failed; Freehand was not installed. Git may be required to fetch the source."
}

$binDir = try { (uv tool dir --bin).Trim() } catch { "$env:USERPROFILE\.local\bin" }
Write-Host ""
Write-Host "Freehand is installed. Next:"
if (-not (($callerPath -split [IO.Path]::PathSeparator) -contains $binDir)) {
    Write-Host "  uv tool update-shell   # then open a new terminal: $binDir is not on PATH yet"
}
Write-Host "  freehand login      # Continue with ChatGPT (or an API key: freehand login openai | anthropic)"
Write-Host "  cd your/project && freehand"
