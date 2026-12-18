<#
  One pass of the oracle journal, for Task Scheduler or by hand. Pure ASCII on purpose
  (PowerShell 5.1 reads scripts without a BOM as Latin-1). It never trades: it writes
  forecasts and outcomes to state\oracle_journal.sqlite.

  Usage:
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\oracles.ps1
      powershell -NoProfile -ExecutionPolicy Bypass -File <project>\deploy\oracles.ps1 -Days 3

  1. pmidas oracle pronosticar: every oracle forecasts the open markets it covers that end
     within -Days days, and each forecast is stored with the market price of that moment.
  2. pmidas oracle resolver: fetches the outcomes of the markets that already ended.

  Output: the console and logs\oraculos-YYYYMMDD.log (UTC date, UTF-8), written by pmidas.
  Exit code: the worst of the two steps (0 ok).
#>
param(
    [double]$Days = 7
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
$Log = Join-Path $LogDir ('oraculos-{0}.log' -f (Get-Date).ToUniversalTime().ToString('yyyyMMdd'))

$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
if (Test-Path Env:PMIDAS_LIVE) { Remove-Item Env:PMIDAS_LIVE }

$DaysText = $Days.ToString([System.Globalization.CultureInfo]::InvariantCulture)
& $Python -m pmidas --log-file $Log oracle pronosticar --dias $DaysText
$first = $LASTEXITCODE
& $Python -m pmidas --log-file $Log oracle resolver
$second = $LASTEXITCODE
exit ([Math]::Max($first, $second))
