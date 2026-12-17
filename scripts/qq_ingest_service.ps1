param([Parameter(Mandatory = $true)][string]$BindAddress)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $repo 'src'
$python = Join-Path $repo 'runtime\deepagents\venv\Scripts\python.exe'
& $python -m acma.qq_ingest --host $BindAddress --port 8767
exit $LASTEXITCODE
