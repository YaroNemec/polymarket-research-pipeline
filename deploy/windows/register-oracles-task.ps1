<#
  Registers (or removes) the Windows scheduled task that feeds the oracle journal every N hours.
  YOU run this script, in your own PowerShell: pmidas never registers tasks by itself.
  The task never trades: it only writes forecasts and outcomes to state\oracle_journal.sqlite.
  Pure ASCII on purpose (PowerShell 5.1 reads scripts without a BOM as Latin-1).

  Usage (from the project folder):
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-oracles-task.ps1
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-oracles-task.ps1 -EveryHours 3
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-oracles-task.ps1 -Unregister

  -EveryHours  1..24 (default 6)
  -Days        markets that end within this many days (default 7)
  -TaskName    default "pmidas-oraculos"
  -S4U         run even when you are logged off (needs an elevated PowerShell)
  -Unregister  remove the task.

  The task calls deploy\oracles.ps1, which writes logs\oraculos-YYYYMMDD.log.
#>
param(
    [ValidateRange(1, 24)]
    [int]$EveryHours = 6,
    [ValidateRange(1, 60)]
    [double]$Days = 7,
    [string]$TaskName = 'pmidas-oraculos',
    [switch]$S4U,
    [switch]$Unregister
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Tarea '$TaskName' eliminada."
    } else {
        Write-Host "No hay ninguna tarea '$TaskName'."
    }
    exit 0
}

$Script = Join-Path $Root 'deploy\oracles.ps1'
if (-not (Test-Path $Script)) { throw "No existe $Script" }
if (-not (Test-Path (Join-Path $Root '.venv\Scripts\python.exe'))) {
    throw 'Falta .venv: ejecuta primero deploy\install.ps1'
}

$DaysText = $Days.ToString([System.Globalization.CultureInfo]::InvariantCulture)
$Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`" -Days $DaysText"
$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $Arguments -WorkingDirectory $Root
# -Once plus a repetition interval without a duration repeats indefinitely (Windows 10 and later).
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Hours $EveryHours)
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$User = "$env:USERDOMAIN\$env:USERNAME"
if ($S4U) {
    $Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
} else {
    $Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
}

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description "Midas para Polymarket: diario de oraculos cada $EveryHours h (no opera)" -Force | Out-Null

Write-Host "Tarea '$TaskName' registrada: cada $EveryHours horas, empieza en 2 minutos. No opera."
Write-Host "Ver:      Get-ScheduledTaskInfo -TaskName $TaskName"
Write-Host "Logs:     $Root\logs\oraculos-AAAAMMDD.log"
Write-Host "Puntaje:  .venv\Scripts\python.exe -m pmidas oracle puntaje"
Write-Host "Quitarla: powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-oracles-task.ps1 -Unregister"
