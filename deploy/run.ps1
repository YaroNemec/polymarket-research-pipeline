<#
  One run of pmidas, for Task Scheduler or by hand. Pure ASCII on purpose (PowerShell 5.1
  reads scripts without a BOM as Latin-1).

  Usage:
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\run.ps1 -Mode paper
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\run.ps1 -Mode dry
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\run.ps1 -Mode paper -Dry

  -Mode dry    plan only, on a virtual account (never trades)
  -Mode paper  paper trading against real books (state\paper.json)
  -Mode live   REAL MONEY: sets PMIDAS_LIVE=1 for THIS process only and passes --live
  -Dry         with paper or live: read the account and print the plan, send nothing

  Output: the console and logs\run-YYYYMMDD.log (UTC date, UTF-8), written by pmidas itself.
  Exit code: the one pmidas returns (0 ok, 1 problems or a guard stopped the run,
  2 configuration, 3 another run in progress). Task Scheduler shows it as "Last Run Result".
#>
param(
    [ValidateSet('dry', 'paper', 'live')]
    [string]$Mode = 'dry',
    [switch]$Dry
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Python)) {
    Write-Host "No existe $Python. Instala primero: deploy\install.ps1"
    exit 2
}

$LogDir = Join-Path $Root 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir ('run-{0}.log' -f (Get-Date).ToUniversalTime().ToString('yyyyMMdd'))

$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
if ($Mode -eq 'live') {
    $env:PMIDAS_LIVE = '1'   # this process only; it dies with it
} elseif (Test-Path Env:PMIDAS_LIVE) {
    Remove-Item Env:PMIDAS_LIVE
}

$PmArgs = @('-m', 'pmidas', '--log-file', $Log, 'run')
if ($Mode -eq 'paper') { $PmArgs += '--paper' }
if ($Mode -eq 'live') { $PmArgs += '--live' }
if ($Dry -and $Mode -ne 'dry') { $PmArgs += '--dry' }

& $Python @PmArgs
$code = $LASTEXITCODE

if ($code -gt 3) {
    # pmidas crashed before it could log (import error, broken .venv...): leave a trace.
    $stamp = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    $line = "$stamp run.ps1: pmidas termino con codigo $code (fallo antes de registrar nada?). " +
            "Ejecutalo a mano para ver el error: .venv\Scripts\python.exe -m pmidas run`n"
    [System.IO.File]::AppendAllText($Log, $line, (New-Object System.Text.UTF8Encoding $false))
}
exit $code
