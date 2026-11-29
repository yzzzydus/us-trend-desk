#Requires -Version 5.1
# Scheduled every 5 minutes by scripts/register_keepalive.ps1; one check per run.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = (Resolve-Path -LiteralPath (Split-Path -Parent $PSScriptRoot)).Path
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Keepalive = Join-Path $Root 'scripts\net_keepalive.py'
foreach ($File in @($Python, $Keepalive)) {
    if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
        throw 'Missing: local Python executable or keepalive script.'
    }
}

& $Python -B $Keepalive
exit $LASTEXITCODE
