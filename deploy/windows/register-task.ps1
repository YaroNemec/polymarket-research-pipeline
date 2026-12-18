<#
  Registers (or removes) the Windows scheduled task that runs pmidas every N minutes.
  YOU run this script, in your own PowerShell: pmidas never registers tasks by itself.
  Pure ASCII on purpose (PowerShell 5.1 reads scripts without a BOM as Latin-1).

  Usage (from the project folder):
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Mode paper
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Mode paper -EveryMinutes 30
      powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Unregister

  -Mode          dry | paper | live (default paper). live = REAL MONEY and needs -ConfirmLive.
  -EveryMinutes  5..1440 (default 15)
  -TaskName      default "pmidas"
  -S4U           run even when you are logged off (needs an elevated PowerShell; the task
                 then has no access to network drives). Without it, it runs while you are
                 logged on, and no password is stored.
  -Unregister    remove the task.

  The task calls deploy\run.ps1, which writes logs\run-YYYYMMDD.log. If a run is still going
  when the next one is due, the new one is skipped (and pmidas has its own lock too).
#>
param(
    [ValidateSet('dry', 'paper', 'live')]
    [string]$Mode = 'paper',
    [ValidateRange(5, 1440)]
    [int]$EveryMinutes = 15,
    [string]$TaskName = 'pmidas',
    [switch]$S4U,
    [switch]$ConfirmLive,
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

if ($Mode -eq 'live' -and -not $ConfirmLive) {
    Write-Host 'El modo live opera con DINERO REAL. Si de verdad lo quieres, repite con -ConfirmLive.'
    Write-Host 'Antes: semanas en paper, una orden minima colocada a mano y los topes SAFETY_* revisados.'
    exit 2
}

$RunPs1 = Join-Path $Root 'deploy\run.ps1'
if (-not (Test-Path $RunPs1)) { throw "No existe $RunPs1" }
if (-not (Test-Path (Join-Path $Root '.venv\Scripts\python.exe'))) {
    throw 'Falta .venv: ejecuta primero deploy\install.ps1'
}

$Arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunPs1`" -Mode $Mode"
$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $Arguments -WorkingDirectory $Root
# -Once plus a repetition interval without a duration repeats indefinitely (Windows 10 and later).
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes ([Math]::Max($EveryMinutes * 2, 30))) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$User = "$env:USERDOMAIN\$env:USERNAME"
if ($S4U) {
    $Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
} else {
    $Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
}

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description "Midas para Polymarket: pmidas run ($Mode) cada $EveryMinutes min" -Force | Out-Null

Write-Host "Tarea '$TaskName' registrada: modo $Mode cada $EveryMinutes minutos, empieza en 1 minuto."
Write-Host "Ver:      Get-ScheduledTaskInfo -TaskName $TaskName"
Write-Host "Logs:     $Root\logs\run-AAAAMMDD.log y logs\last_run.json"
Write-Host "Quitarla: powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\register-task.ps1 -Unregister"
