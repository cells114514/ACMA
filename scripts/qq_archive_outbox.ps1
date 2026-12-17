param(
  [string]$OutboxDirectory = (Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal')
)
$ErrorActionPreference = 'Stop'
$lock = [IO.File]::Open((Join-Path $OutboxDirectory 'listener.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
try {
  $workers = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object {
    $_.CommandLine -match 'qq_(toast|uia)_adapter\.ps1'
  })
  if ($workers.Count) { throw 'Stop the QQ adapter processes before archiving the outbox.' }
  $archive = Join-Path $OutboxDirectory 'archive'
  [IO.Directory]::CreateDirectory($archive) | Out-Null
  $stamp = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssfffZ') + '-' + [Guid]::NewGuid().ToString('N')
  foreach ($channel in 'toast', 'uia') {
    $name = "$channel-outbox.jsonl"
    $ledger = Join-Path $OutboxDirectory $name
    if (-not (Test-Path -LiteralPath $ledger)) { continue }
    $lines = [IO.File]::ReadAllLines($ledger)
    $rows = foreach ($line in $lines) {
      $data = $null
      try { $data = ConvertFrom-Json -InputObject $line -ErrorAction Stop } catch {}
      @{ Line = $line; Data = $data }
    }
    $confirmed = @{}
    foreach ($row in $rows) {
      if ($row.Data.kind -eq 'sent') {
        foreach ($id in $row.Data.ids) {
          if ($id) { $confirmed[[string]$id] = $true }
        }
      }
    }
    $pending = @(foreach ($row in $rows) {
      if ($row.Data.kind -eq 'signal') {
        if (-not $confirmed.ContainsKey([string]$row.Data.source_id) -and
            -not $confirmed.ContainsKey([string]$row.Data.id)) { $row.Line }
      } elseif (-not $row.Data -and $row.Line.Trim()) {
        $row.Line
      }
    })
    $backup = Join-Path $archive "$stamp-$name"
    $temp = "$ledger.$stamp.tmp"
    try {
      [IO.File]::WriteAllLines($temp, [string[]]$pending, [Text.UTF8Encoding]::new($false))
      [IO.File]::Replace($temp, $ledger, $backup)
    } finally {
      if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
    }
    [pscustomobject]@{ Channel = $channel; ArchivedRows = $lines.Count; RetainedRows = $pending.Count; Archive = $backup }
  }
} finally {
  $lock.Dispose()
}
