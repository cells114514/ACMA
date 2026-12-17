param([Parameter(Mandatory = $true)][int]$QqProcessId,
      [Parameter(Mandatory = $true)][long]$QqWindowId)

$ErrorActionPreference = 'Stop'
$entry = Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal\qq_activate_tray_guest.ps1'
if (-not (Test-Path -LiteralPath $entry -PathType Leaf) -or
    (Get-FileHash -LiteralPath $entry -Algorithm SHA256).Hash -ne 'A5ED74A3317DEB5A6AADDEA1B1769D22D2E0268072D318CEC43755143E0226B1') {
    throw 'Verified QQ tray activation component is unavailable.'
}
& $entry -QqProcessId $QqProcessId -QqWindowId $QqWindowId
