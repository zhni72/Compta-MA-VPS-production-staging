param(
    [Parameter(Mandatory=$true)][string]$State,
    [switch]$Online
)
$ErrorActionPreference = 'Stop'
if (-not $Online) { throw 'Activation explicite -Online obligatoire.' }
$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Interpreteur projet absent.' }
# This wrapper is not registered as a scheduled task by the installer.
# Each daily invocation monitors the last success, then collects only if due.
& $python -B -m regulatory.cli --state $State monitor
$monitorCode = $LASTEXITCODE
& $python -B -m regulatory.cli --state $State sync --online --due
$syncCode = $LASTEXITCODE
if ($monitorCode -ne 0 -or $syncCode -ne 0) { exit 2 }
exit 0
