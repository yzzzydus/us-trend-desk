#Requires -Version 5.1
# Run manually as the desktop user; this script never starts a task or self-test.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ((Get-TimeZone).Id -ne 'Singapore Standard Time') {
    throw 'Refused: Windows timezone must be Singapore Standard Time; no settings were changed.'
}

$Root = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$WScript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$Launcher = Join-Path $Root 'scripts\run-hidden.vbs'
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Watchdog = Join-Path $Root 'scripts\watchdog.py'
foreach ($File in @($WScript, $Launcher, $Python, $Watchdog)) {
    if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
        throw 'Missing: absolute local Python executable or watchdog script.'
    }
}

$Until = '2026-11-29'
$PrimaryExpires = '2026-11-28T06:00:00+08:00'
$EndBoundary = '2026-11-30T00:00:00+08:00'
if ([DateTimeOffset]::Now -ge [DateTimeOffset]::Parse($EndBoundary)) {
    throw 'Refused: the approved inclusive watchdog period has ended.'
}

$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable:$false -WakeToRun:$false `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$Jobs = @(
    @{ Run = 'pre_market'; Time = '21:55' }
    @{ Run = 'us_open'; Time = '23:15' }
    @{ Run = 'us_mid'; Time = '01:55' }
    @{ Run = 'us_close'; Time = '04:55' }
    @{ Run = 'daily_review'; Time = '09:25' }
)

# Preflight the entire set before registering anything. Even an apparently known
# task is refused: never overwrite an owner's task or silently change its action.
$Existing = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop)
foreach ($Job in $Jobs) {
    $Name = 'US Trend Desk Watchdog - ' + $Job.Run
    if (@($Existing | Where-Object { $_.TaskName -eq $Name }).Count -ne 0) {
        throw ('Refused: task already exists; inspect it manually. Nothing overwritten: ' + $Name)
    }
}

foreach ($Job in $Jobs) {
    $Name = 'US Trend Desk Watchdog - ' + $Job.Run
    # wscript + run-hidden.vbs keeps the console window hidden (window style 0).
    $Arguments = '//B //Nologo "' + $Launcher + '" "' + $Python + '" ' +
        '-B "' + $Watchdog + '" --run ' + $Job.Run + ' --until ' + $Until +
        ' --primary-expires-sgt ' + $PrimaryExpires
    $Action = New-ScheduledTaskAction -Execute $WScript -Argument $Arguments -WorkingDirectory $Root
    $Trigger = New-ScheduledTaskTrigger -Daily -At ([DateTime]::Today.Add([TimeSpan]::Parse($Job.Time)))
    $Trigger.EndBoundary = $EndBoundary
    $Definition = New-ScheduledTask -Action $Action -Trigger $Trigger -Principal $Principal `
        -Settings $Settings -Description 'US Trend Desk independent result watchdog; paper desk; no catch-up or wake.'
    # No -Force, credentials, elevation, schedule changes, or immediate execution.
    Register-ScheduledTask -TaskName $Name -TaskPath '\' -InputObject $Definition -ErrorAction Stop | Out-Null
}

# Read back actual registered definitions and next times, not planned values.
foreach ($Job in $Jobs) {
    $Name = 'US Trend Desk Watchdog - ' + $Job.Run
    $Task = Get-ScheduledTask -TaskName $Name -TaskPath '\' -ErrorAction Stop
    $Info = Get-ScheduledTaskInfo -TaskName $Name -TaskPath '\' -ErrorAction Stop
    [PSCustomObject]@{
        TaskName = $Task.TaskName
        TaskPath = $Task.TaskPath
        State = $Task.State
        Execute = ($Task.Actions | ForEach-Object { $_.Execute }) -join '; '
        Arguments = ($Task.Actions | ForEach-Object { $_.Arguments }) -join '; '
        WorkingDirectory = ($Task.Actions | ForEach-Object { $_.WorkingDirectory }) -join '; '
        UserId = $Task.Principal.UserId
        LogonType = $Task.Principal.LogonType
        RunLevel = $Task.Principal.RunLevel
        StartBoundary = ($Task.Triggers | ForEach-Object { $_.StartBoundary }) -join '; '
        EndBoundary = ($Task.Triggers | ForEach-Object { $_.EndBoundary }) -join '; '
        StartWhenAvailable = $Task.Settings.StartWhenAvailable
        WakeToRun = $Task.Settings.WakeToRun
        NextRunTime = $Info.NextRunTime
    } | Format-List
}
