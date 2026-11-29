#Requires -Version 5.1
# Run manually as the desktop user; this script never starts a task or changes settings.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$WScript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$Launcher = Join-Path $Root 'scripts\run-hidden.vbs'
$PowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$Worker = Join-Path $Root 'scripts\net_keepalive.ps1'
foreach ($File in @($WScript, $Launcher, $PowerShell, $Worker)) {
    if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
        throw 'Missing: absolute local powershell executable or keepalive script.'
    }
}

$Name = 'US Trend Desk Network Keepalive'
$Interval = '00:05:00'
$EndBoundary = '2026-11-30T00:00:00+08:00'
if ([DateTimeOffset]::Now -ge [DateTimeOffset]::Parse($EndBoundary)) {
    throw 'Refused: the approved keepalive period has ended.'
}

# Preflight the target name before registering anything. An existing task is refused:
# never overwrite an owner's task or silently change its action.
$Existing = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop)
if (@($Existing | Where-Object { $_.TaskName -eq $Name }).Count -ne 0) {
    throw ('Refused: task already exists; inspect it manually. Nothing overwritten: ' + $Name)
}

$UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$Principal = New-ScheduledTaskPrincipal -UserId $UserId -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -StartWhenAvailable:$false -WakeToRun:$false `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
# wscript + run-hidden.vbs keeps the console window hidden (window style 0).
$Action = New-ScheduledTaskAction -Execute $WScript `
    -Argument ('//B //Nologo "' + $Launcher + '" "' + $PowerShell +
        '" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $Worker + '"') `
    -WorkingDirectory $Root
$Start = [DateTime]::Now.AddMinutes(1)
$Trigger = New-ScheduledTaskTrigger -Once -At $Start `
    -RepetitionInterval ([TimeSpan]::Parse($Interval)) -RepetitionDuration (New-TimeSpan -Days 3650)
$Trigger.EndBoundary = $EndBoundary
$Definition = New-ScheduledTask -Action $Action -Trigger $Trigger -Principal $Principal `
    -Settings $Settings -Description 'US Trend Desk network keepalive; user-level; no catch-up or wake.'
# No -Force, credentials, elevation, schedule changes, or immediate execution.
Register-ScheduledTask -TaskName $Name -TaskPath '\' -InputObject $Definition -ErrorAction Stop | Out-Null

# Read back the actual registered definition and next time, not planned values.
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
    RepetitionInterval = ($Task.Triggers | ForEach-Object { $_.Repetition.Interval }) -join '; '
    StartWhenAvailable = $Task.Settings.StartWhenAvailable
    WakeToRun = $Task.Settings.WakeToRun
    NextRunTime = $Info.NextRunTime
} | Format-List
