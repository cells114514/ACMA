param(
  [Parameter(Mandatory = $true)][string]$Url,
  [string]$OutboxDirectory = (Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal')
)
$ErrorActionPreference = 'Stop'
[IO.Directory]::CreateDirectory($OutboxDirectory) | Out-Null
# Only follow a replacement address after ACMA network maintenance verified
# the dedicated SSH key and firewall binding on this boot.
function Resolve-AcmaReceiver([string]$Configured) {
  if ($Configured -notmatch '^http://172\.(1[6-9]|2[0-9]|3[01])\.\d{1,3}\.1:8767$') { return $null }
  $root = Join-Path $env:ProgramData 'ACMA-P1\network-auto'
  $receiptPath = Join-Path $root 'last-result.json'
  if (-not (Test-Path -LiteralPath $receiptPath)) { return $null }
  $receipt = Get-Content -Raw -LiteralPath $receiptPath | ConvertFrom-Json
  $binding = Get-Content -Raw -LiteralPath (Join-Path $root 'binding.json') | ConvertFrom-Json
  $address = [string]$receipt.host_address
  if ($receipt.completed -ne $true -or $address -ne $binding.last_host -or
      $address -notmatch '^172\.(1[6-9]|2[0-9]|3[01])\.\d{1,3}\.1$') { return $null }
  $boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
  if ((Get-Item -LiteralPath $receiptPath).LastWriteTime -lt $boot) { return $null }
  $routes = @(Get-NetRoute -DestinationPrefix '0.0.0.0/0' -AddressFamily IPv4 |
    Where-Object { $_.NextHop -eq $address })
  if ($routes.Count -ne 1) { return $null }
  $local = @(Get-NetIPAddress -InterfaceIndex $routes[0].InterfaceIndex -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -eq $receipt.guest_address })
  if ($local.Count -ne 1) { return $null }
  return "http://${address}:8767"
}

$lock = [IO.File]::Open((Join-Path $OutboxDirectory 'listener.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
$children = @{}
try {
  $exe = Join-Path $PSHOME 'powershell.exe'
  $target = $Url
  $nextCheck = [datetime]::MinValue
  while ($true) {
    if ([datetime]::UtcNow -ge $nextCheck) {
      $nextCheck = [datetime]::UtcNow.AddSeconds(60)
      try { $resolved = Resolve-AcmaReceiver $Url } catch { $resolved = $null }
      if ($resolved -and $resolved -ne $target) {
        $target = $resolved
        foreach ($child in $children.Values) {
          if (-not $child.HasExited) { $child.Kill(); $child.WaitForExit() }
        }
      }
    }
    foreach ($channel in 'toast', 'uia') {
      $previous = $children[$channel]
      if ($previous -and -not $previous.HasExited) { continue }
      if ($previous) { $previous.Dispose() }
      $adapter = Join-Path $PSScriptRoot "qq_${channel}_adapter.ps1"
      $arguments = "-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File `"$adapter`" -Seconds 86400 -Url `"$target`" -OutboxDirectory `"$OutboxDirectory`""
      $children[$channel] = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru -WindowStyle Hidden
    }
    Start-Sleep -Seconds 5
  }
} finally {
  foreach ($child in $children.Values) {
    if (-not $child.HasExited) { $child.Kill(); $child.WaitForExit() }
    $child.Dispose()
  }
  $lock.Dispose()
}
