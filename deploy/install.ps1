<#
  Installs Midas for Polymarket on Windows: uv, Python 3.13 and the .venv environment.
  Usage (from any folder):
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\install.ps1
  Idempotent: run it again to update dependencies. It never trades and never touches .env.
#>
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $local = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
    if (Test-Path $local) { return $local }
    return $null
}

$uv = Find-Uv
if (-not $uv) {
    Write-Host '==> installing uv (official installer from astral.sh)'
    powershell -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
    $uv = Find-Uv
    if (-not $uv) { throw 'uv is still missing: read the installer output above' }
}
Write-Host "==> uv: $uv"
& $uv --version

Write-Host '==> Python 3.13 managed by uv'
& $uv python install 3.13
if ($LASTEXITCODE -ne 0) { throw 'uv python install failed' }

Write-Host '==> .venv and dependencies (uv sync)'
& $uv sync
if ($LASTEXITCODE -ne 0) { throw 'uv sync failed' }

Write-Host '==> tests (offline)'
& $uv run pytest -q
# exit code 5 = no tests collected yet (fresh skeleton); anything else non-zero is a failure
if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne 5) { throw "tests failed (exit $LASTEXITCODE)" }

Write-Host ''
Write-Host 'OK. Dry run (reads public data, never trades):'
Write-Host '    .venv\Scripts\python.exe -m pmidas run'
