param(
  [int]$Seconds = 1800,
  [int]$IntervalMs = 1000,
  [string]$Url = 'http://127.0.0.1:8767',
  [string]$AppMatch = 'QQ',
  [string]$OutboxDirectory = (Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal')
)
# QQ Toast 适配器：本地账本 = 未确认发件箱；推送失败保留并退避重试，接收端负责持久化与去重。
$ErrorActionPreference = 'Continue'
$dir = $OutboxDirectory
[IO.Directory]::CreateDirectory($dir) | Out-Null
$ledger = Join-Path $dir 'toast-outbox.jsonl'
$tokenFile = Join-Path $dir 'ingest.token'

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.UI.Notifications.Management.UserNotificationListener, Windows.UI.Notifications.Management, ContentType = WindowsRuntime]
$null = [Windows.UI.Notifications.UserNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.UI.Notifications.KnownNotificationBindings, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.UI.Notifications.NotificationKinds, Windows.UI.Notifications, ContentType = WindowsRuntime]

function Await($op, [Type]$t) {
  if ($null -eq $op) { throw 'WinRT operation unavailable' }
  $m = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
  $task = $m.MakeGenericMethod($t).Invoke($null, @($op))
  if (-not $task.Wait(4000)) { throw 'WinRT operation timed out' }
  return $task
}
function Append($obj) { Add-Content -LiteralPath $ledger -Value ($obj | ConvertTo-Json -Compress -Depth 6) -Encoding UTF8 -ErrorAction Stop }
function Read-Sent {
  $sent = @{}
  if (Test-Path $ledger) {
    foreach ($line in (Get-Content $ledger -Encoding UTF8)) {
      if (-not $line) { continue }
      try { $o = $line | ConvertFrom-Json } catch { continue }
      if ($o.kind -eq 'sent') { foreach ($id in $o.ids) { $sent[[string]$id] = $true } }
    }
  }
  return $sent
}
function Read-Unsent {
  $sent = Read-Sent
  $rows = @()
  if (Test-Path $ledger) {
    foreach ($line in (Get-Content $ledger -Encoding UTF8)) {
      if (-not $line) { continue }
      try { $o = $line | ConvertFrom-Json } catch { continue }
      if ($o.kind -eq 'signal' -and -not $sent.ContainsKey([string]$o.id)) { $rows += $o }
    }
  }
  return $rows
}

$token = ''
if (Test-Path $tokenFile) { $token = (Get-Content $tokenFile -Raw).Trim() }

try {
  $acc = Await ([Windows.UI.Notifications.Management.UserNotificationListener]::Current.RequestAccessAsync()) ([Windows.UI.Notifications.Management.UserNotificationListenerAccessStatus])
  $access = [string]$acc.Result
} catch { $access = 'throw' }
Append ([ordered]@{ kind = 'start'; t = (Get-Date).ToString('o'); access = $access; url = $Url; have_token = [bool]$token })

# 已采集和已推送是两种状态，推送重试由 outbox 回执决定。
$seenFile = Join-Path $dir 'toast-seen.json'
$script:toastSeen = @{}
if (Test-Path $seenFile) {
  try {
    $previousSeen = Get-Content -LiteralPath $seenFile -Raw | ConvertFrom-Json
    foreach ($property in $previousSeen.PSObject.Properties) {
      $script:toastSeen[$property.Name] = $true
    }
  } catch { }
}
foreach ($row in @(Read-Unsent)) {
  if ($row.source_id) { $script:toastSeen[[string]$row.source_id] = $true }
}

$until = [DateTime]::UtcNow.AddSeconds($Seconds)
$i = 0
$fail = 0
$dirty = $false
$nextPush = [DateTime]::UtcNow
while ([DateTime]::UtcNow -lt $until) {
  $i++
  if ($access -eq 'Allowed') {
    $stage = 'get-listener'
    $items = @()
    try {
      $cur = [Windows.UI.Notifications.Management.UserNotificationListener]::Current
      if ($null -eq $cur) { throw 'WinRT notification listener unavailable' }
      $stage = 'get-notifications'
      $operation = $cur.GetNotificationsAsync([Windows.UI.Notifications.NotificationKinds]::Toast)
      $list = (Await $operation ([System.Collections.Generic.IReadOnlyList[Windows.UI.Notifications.UserNotification]])).Result
      if ($null -ne $list) { $items = @($list | ForEach-Object { $_ }) }
    } catch { Append ([ordered]@{ kind = 'error'; t = (Get-Date).ToString('o'); stage = $stage; line = $_.InvocationInfo.ScriptLineNumber; msg = $_.Exception.Message }) }
    foreach ($n in $items) {
      $stage = 'read-app'
      try {
        if ($null -eq $n -or $null -eq $n.AppInfo -or $null -eq $n.Id) { continue }
        $app = [string]$n.AppInfo.AppUserModelId
        if (-not $app) { $app = [string]$n.AppInfo.DisplayName }
        if ($app -ne $AppMatch -and [string]$n.AppInfo.DisplayName -ne $AppMatch) { continue }
        $stage = 'read-creation'
        $creationTime = $n.CreationTime
        if ($null -eq $creationTime) {
          Append ([ordered]@{ kind = 'skip'; t = (Get-Date).ToString('o'); reason = 'notification_creation_unavailable' })
          continue
        }
        $stage = 'format-creation'
        $created = [string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0:o}', $creationTime)
        if (-not $created) { continue }
        $sid = "$app|$($n.Id)|$created"
        $stage = 'dedup-notification'
        if ($script:toastSeen[$sid]) { continue }
        $text = @()
        try { $text = @($n.Notification.Visual.GetBinding([Windows.UI.Notifications.KnownNotificationBindings]::ToastGeneric).GetTextElements() | ForEach-Object { $_.Text }) } catch { }
        $stage = 'append-notification'
        Append ([ordered]@{ kind = 'signal'; id = $sid; channel = 'toast'; source_id = $sid
            payload = [ordered]@{ aumid = $app; notification_id = "$($n.Id)"; created = $created; text = ($text -join ' / ') }
            observed_at = (Get-Date).ToString('o') })
        $script:toastSeen[$sid] = $true
        $dirty = $true
      } catch { Append ([ordered]@{ kind = 'error'; t = (Get-Date).ToString('o'); stage = $stage; line = $_.InvocationInfo.ScriptLineNumber; msg = $_.Exception.Message }) }
    }
  }
  if ([DateTime]::UtcNow -ge $nextPush) {
    $pending = @(Read-Unsent | Select-Object -First 50)
    if ($pending.Count -gt 0 -and $token -and $Url) {
      $body = @{ events = @($pending | ForEach-Object { [ordered]@{ channel = $_.channel; source_id = $_.source_id; payload = $_.payload; observed_at = $_.observed_at } }) } | ConvertTo-Json -Compress -Depth 8
      try {
        $reply = Invoke-RestMethod -Method Post -Uri ($Url + '/api/qq/signals') -TimeoutSec 10 -Headers @{ Authorization = 'Bearer ' + $token } -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body))
        $ids = @($reply.results | Where-Object { $_.state -eq 'accepted' -or $_.state -eq 'duplicate' } | ForEach-Object { $_.source_id })
        Append ([ordered]@{ kind = 'sent'; t = (Get-Date).ToString('o'); ids = $ids; accepted = $reply.accepted; duplicate = $reply.duplicate })
        $fail = 0
        $nextPush = [DateTime]::UtcNow
      } catch {
        $fail++
        $delay = [Math]::Min(60, 5 * $fail)
        Append ([ordered]@{ kind = 'retry'; t = (Get-Date).ToString('o'); n = $fail; pending = $pending.Count; delay_s = $delay; msg = $_.Exception.Message })
        $nextPush = [DateTime]::UtcNow.AddSeconds($delay)
      }
    }
  }
  if ($dirty) {
    [IO.File]::WriteAllText($seenFile, ($script:toastSeen | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
    $dirty = $false
  }
  Start-Sleep -Milliseconds $IntervalMs
}
Append ([ordered]@{ kind = 'stop'; t = (Get-Date).ToString('o'); loops = $i })
