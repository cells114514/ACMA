# One-file recovery for the ACMA guest network binding state file (production form).
# Read-only unless -Apply is given.
#
# Deliberately fixed inputs: this script never accepts evidence overrides, alternate
# task names or alternate paths. Everything it trusts about the guest is read live:
#   - the scheduled task ACMA-NetworkBinding (state + enabled flag)
#   - the live IPv4 default-route adapter
#   - transport\binding.json (pinned VM id)
#   - the existing authorized-key line (pinned by SHA256 fingerprint, never printed)
# Fixture injection lives only in a test-only copy under tests/, never here.
[CmdletBinding()]
param(
    [switch]$Apply,
    [string]$ExpectKeyFingerprintSha256,
    [string]$ExpectFileSha256,
    [string]$ExpectedAdapterGuid
)
$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)

# --- fixed production targets (no overrides) --------------------------------
$TaskName = 'ACMA-NetworkBinding'
$TransportDirectory = Join-Path $env:ProgramFiles 'ACMA\transport'
$StateDirectory = Join-Path $env:ProgramData 'ACMA-P1\network-auto'
$AuthorizedKeysPath = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
$PinnedVmId = '00000000-0000-0000-0000-000000000001'
$Marker = 'acma-example-controller'
$TransportBindingPath = Join-Path $TransportDirectory 'binding.json'
$StateBindingPath = Join-Path $StateDirectory 'binding.json'
$ExpectedKeys = @('vm_id', 'adapter_guid', 'key_template_hash', 'last_host', 'service_attempt_boot')

$global:AcmaRestorePlan = [ordered]@{
    mode = $(if ($Apply) { 'apply' } else { 'dry_run' })
    script = 'guest_network_binding_restore.ps1'
    pinned_vm_id = $PinnedVmId
    task_name = $TaskName
    refusals = @()
    checks = [ordered]@{}
    instructions = @()
}
function Refuse([string]$Reason) { $global:AcmaRestorePlan.refusals += $Reason }
function Done {
    [pscustomobject]$global:AcmaRestorePlan | ConvertTo-Json -Depth 6 -Compress
    $refusals = @($global:AcmaRestorePlan.refusals)
    Remove-Variable -Name AcmaRestorePlan -Scope Global -ErrorAction SilentlyContinue
    if ($refusals.Count -gt 0) { exit 1 }
    exit 0
}
function Sha256Hex([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '') } finally { $sha.Dispose() }
}
function FileSha256([string]$Path) { return Sha256Hex ([IO.File]::ReadAllBytes($Path)) }
function TemplateHash([string]$Line) {
    return Sha256Hex ($utf8.GetBytes([regex]::Replace($Line, 'from="[0-9.]+"', 'from="<gateway>"')))
}
function Read-JsonOrNull([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    try { return ([IO.File]::ReadAllText($Path) | ConvertFrom-Json) }
    catch { Refuse ('evidence_unparseable:' + (Split-Path -Leaf $Path) + ':' + $_.Exception.GetType().Name); return $null }
}
function Get-Readback([string]$Path) {
    $text = [IO.File]::ReadAllText($Path)
    $parsed = $text | ConvertFrom-Json
    if ($null -eq $parsed) { throw 'readback_empty' }
    return $parsed
}
function Get-LiveTaskState([string]$Name) {
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($null -eq $task) { return [pscustomobject]@{exists = $false; enabled = $false; state = 'Absent'} }
    return [pscustomobject]@{exists = $true; enabled = [bool]$task.Settings.Enabled; state = [string]$task.State}
}
function Get-LiveDefaultRouteAdapter {
    $indices = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' |
        Where-Object { $_.NextHop -ne '0.0.0.0' } | Select-Object -ExpandProperty InterfaceIndex -Unique)
    if ($indices.Count -ne 1) { return [pscustomobject]@{status = 'ambiguous'; adapters = @()} }
    $rows = @(Get-NetAdapter | Where-Object ifIndex -eq $indices[0])
    $routes = @(Get-NetRoute -AddressFamily IPv4 -InterfaceIndex $indices[0] -DestinationPrefix '0.0.0.0/0' | Select-Object -ExpandProperty NextHop -Unique)
    $addresses = @(Get-NetIPAddress -InterfaceIndex $indices[0] -AddressFamily IPv4 |
        Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '169.254.*' })
    if ($rows.Count -ne 1 -or $routes.Count -ne 1 -or $addresses.Count -ne 1) {
        return [pscustomobject]@{status = 'unresolved'; adapters = @()}
    }
    return [pscustomobject]@{status = 'ok'; adapters = @([pscustomobject]@{
        guid = [string]$rows[0].InterfaceGuid; status = [string]$rows[0].Status; is_default_route = $true
        address = [string]$addresses[0].IPAddress; prefix_length = [int]$addresses[0].PrefixLength
        gateway = [string]$routes[0]})}
}

# --- 1. pinned vm id from the transport binding -----------------------------
$plan = $global:AcmaRestorePlan
if (-not (Test-Path -LiteralPath $TransportBindingPath)) { Refuse 'transport_binding_missing'; Done }
$transportBinding = Read-JsonOrNull $TransportBindingPath
if ($null -eq $transportBinding) { Done }
if ($transportBinding.vm_id -cne $PinnedVmId) { Refuse 'transport_binding_vm_id_mismatch'; Done }

# --- 2. pinned public key fingerprint + exact forced command ----------------
if (-not $ExpectKeyFingerprintSha256) { Refuse 'pinned_key_fingerprint_required'; Done }
if ($ExpectKeyFingerprintSha256 -notmatch '^[0-9A-Fa-f]{64}$') { Refuse 'pinned_key_fingerprint_malformed'; Done }
if (-not (Test-Path -LiteralPath $AuthorizedKeysPath)) { Refuse 'authorized_keys_missing'; Done }
$authorizedText = [IO.File]::ReadAllText($AuthorizedKeysPath)
$lines = @($authorizedText -split '\r?\n' | Where-Object { $_ -match (' ' + [regex]::Escape($Marker) + '\s*$') })
if ($lines.Count -ne 1) { Refuse 'dedicated_key_not_unique'; Done }
$line = $lines[0].TrimEnd()
$parts = @($line -split '\s+')
if ($parts.Count -lt 3 -or $parts[-1] -cne $Marker) { Refuse 'dedicated_key_not_unique'; Done }
$keyIndex = -1
for ($i = 0; $i -lt $parts.Count; $i++) {
    if ($parts[$i] -in @('ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256')) { $keyIndex = $i; break }
}
if ($keyIndex -lt 1 -or $parts.Count -le ($keyIndex + 1)) { Refuse 'dedicated_key_shape_unexpected'; Done }
$fingerprint = Sha256Hex ($utf8.GetBytes($parts[$keyIndex] + ' ' + $parts[$keyIndex + 1]))
$plan.checks.key_fingerprint_sha256 = $fingerprint
if ($fingerprint -ne $ExpectKeyFingerprintSha256.ToUpperInvariant()) { Refuse 'dedicated_key_fingerprint_mismatch'; Done }
$forced = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') +
    ' -NoProfile -ExecutionPolicy RemoteSigned -File "' + (Join-Path $TransportDirectory 'ssh-entry.ps1') + '"'
$forcedEscaped = $forced.Replace('\', '\\').Replace('"', '\"')
$options = ($parts[0..($keyIndex - 1)] -join ' ')
$fromMatch = [regex]::Match($options, 'from="([0-9.]+)"')
if (-not $fromMatch.Success) { Refuse 'dedicated_key_from_missing'; Done }
$hostSource = $fromMatch.Groups[1].Value
$expectedOptions = 'restrict,from="' + $hostSource + '",command="' + $forcedEscaped + '"'
if ($options -cne $expectedOptions) { Refuse 'authorized_line_options_not_exact_template'; Done }
$expectedLine = $expectedOptions + ' ' + $parts[$keyIndex] + ' ' + $parts[$keyIndex + 1] + ' ' + $Marker
if ($line -cne $expectedLine) { Refuse 'authorized_line_not_exact_template'; Done }
$templateHash = TemplateHash $line
$plan.checks.template_hash = $templateHash
$plan.checks.last_host = $hostSource
$plan.checks.key_type = $parts[$keyIndex]

# --- 3. live defaults (adapter) --------------------------------------------
$live = Get-LiveDefaultRouteAdapter
$plan.checks.adapter_probe = $live.status
if ($live.status -ne 'ok') { Refuse ('default_gateway_adapter_' + $live.status); Done }
$chosen = @($live.adapters)[0]
if ([string]$chosen.guid -notmatch '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$') { Refuse 'adapter_guid_malformed'; Done }
$gatewayIp = $null; $localIp = $null
if (-not [Net.IPAddress]::TryParse([string]$chosen.gateway, [ref]$gatewayIp) -or
    -not [Net.IPAddress]::TryParse([string]$chosen.address, [ref]$localIp)) { Refuse 'adapter_address_unparseable'; Done }
$prefix = [int]$chosen.prefix_length
$g = $gatewayIp.GetAddressBytes(); $a = $localIp.GetAddressBytes()
$privateGateway = ($g[0] -eq 10 -or ($g[0] -eq 172 -and $g[1] -ge 16 -and $g[1] -le 31) -or ($g[0] -eq 192 -and $g[1] -eq 168))
if (-not $privateGateway -or $gatewayIp.Equals($localIp) -or $prefix -lt 8 -or $prefix -gt 30) { Refuse 'adapter_gateway_not_supported'; Done }
for ($i = 0; $i -lt 4; $i++) {
    $bits = [Math]::Min([Math]::Max($prefix - $i * 8, 0), 8)
    $mask = [int](256 - [Math]::Pow(2, 8 - $bits))
    if (($g[$i] -band $mask) -ne ($a[$i] -band $mask)) { Refuse 'adapter_gateway_outside_subnet'; Done }
}
if ($ExpectedAdapterGuid -and ([string]$chosen.guid -cne $ExpectedAdapterGuid)) { Refuse 'expected_adapter_guid_mismatch'; Done }
$guid = [string]$chosen.guid
$plan.checks.adapter_guid = $guid
$plan.checks.gateway = [string]$chosen.gateway

# --- 4. live maintenance task state ---------------------------------------
$taskState = Get-LiveTaskState $TaskName
$plan.checks.task_state = $taskState
if (-not $taskState.exists) { Refuse 'maintenance_task_missing'; Done }
# Dry run reports the live state and completes; only Apply requires disabled + not running.
if (-not $Apply) {
    $plan.instructions += ('task_state: enabled=' + $taskState.enabled + ', state=' + $taskState.state)
    if ($taskState.enabled -ne $false) {
        $plan.instructions += ('apply requires the task disabled: Disable-ScheduledTask -TaskName ' + $TaskName + '   (operator action, not performed here)')
    }
    if ([string]$taskState.state -eq 'Running') { $plan.instructions += 'task is running; wait for it to finish before Apply' }
}

# --- 5. state file and dry-run binding ------------------------------------
if (-not (Test-Path -LiteralPath $StateBindingPath)) { Refuse 'state_config_missing'; Done }
$before = FileSha256 $StateBindingPath
$plan.checks.state_sha256 = $before
$plan.checks.state_characters = ([IO.File]::ReadAllText($StateBindingPath)).Length
$currentValid = $false
try {
    $current = Get-Readback $StateBindingPath
    $present = @($current.PSObject.Properties.Name)
    $currentValid = (@(Compare-Object $ExpectedKeys $present).Count -eq 0)
} catch { $currentValid = $false }
if ($currentValid) { Refuse 'already_recovered'; Done }
if ($ExpectFileSha256) {
    if ($ExpectFileSha256.ToUpperInvariant() -ne $before) { Refuse 'state_changed_since_inspection'; Done }
}

$config = [ordered]@{vm_id = $PinnedVmId; adapter_guid = $guid; key_template_hash = $templateHash;
    last_host = $hostSource; service_attempt_boot = ''}
$plan.checks.rebuilt_keys = @($config.Keys)

if (-not $Apply) {
    $plan.instructions += 'apply: re-run with -Apply -ExpectFileSha256 ' + $before
    Done
}
if (-not $ExpectFileSha256) { Refuse 'expect_hash_required_for_apply'; Done }

# --- 6. Apply gates: task and adapter are re-read live, right before the write
$taskState = Get-LiveTaskState $TaskName
$plan.checks.task_state_at_write = $taskState
if (-not $taskState.exists) { Refuse 'maintenance_task_missing'; Done }
if ($taskState.enabled -ne $false) { Refuse 'maintenance_task_not_disabled'; Done }
if ([string]$taskState.state -eq 'Running') { Refuse 'maintenance_task_running'; Done }
$live = Get-LiveDefaultRouteAdapter
if ($live.status -ne 'ok') { Refuse ('default_gateway_adapter_' + $live.status); Done }
if ([string](@($live.adapters)[0].guid) -cne $guid) { Refuse 'adapter_changed_before_write'; Done }
$recheck = FileSha256 $StateBindingPath
if ($recheck -ne $before) { Refuse 'state_changed_before_write'; Done }
try { $null = Get-Readback $StateBindingPath; Refuse 'state_became_valid_before_write'; Done } catch { }

# --- 7. single atomic write, then readback with an explicit receipt --------
$backupPath = Join-Path $StateDirectory ('binding.invalid-' + (Get-Date -Format 'yyyyMMddTHHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8) + '.json')
while (Test-Path -LiteralPath $backupPath) {
    $backupPath = Join-Path $StateDirectory ('binding.invalid-' + (Get-Date -Format 'yyyyMMddTHHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8) + '.json')
}
$temp = Join-Path $StateDirectory ('.binding.restore.' + [guid]::NewGuid().ToString('N') + '.tmp')
[IO.File]::WriteAllText($temp, ($config | ConvertTo-Json), $utf8)
try {
    # Single atomic step: keeps the target ACL and writes the old bytes to the backup path.
    [IO.File]::Replace($temp, $StateBindingPath, $backupPath)
} catch {
    Refuse ('replace_failed:' + $_.Exception.GetType().Name)
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    Done
}
if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }

$plan.outcome = 'written'
$plan.checks.applied = $true
$plan.checks.backup_path = $backupPath
$plan.checks.state_sha256_after = $null
$plan.checks.changed = $null
$plan.checks.readback_ok = $false
$plan.checks.backup_sha256 = $null
$plan.checks.backup_matches_original = $false
$plan.instructions += 'do not re-run -Apply: the file has already been replaced; use the rollback line if verification fails'
$plan.instructions += ('rollback: Copy-Item -LiteralPath "' + $backupPath + '" -Destination "' + $StateBindingPath + '" -Force')
$plan.instructions += ('teardown: Enable-ScheduledTask -TaskName ' + $TaskName + '   (operator action after verification)')
try {
    $plan.checks.state_sha256_after = FileSha256 $StateBindingPath
    $plan.checks.changed = ($plan.checks.state_sha256_after -ne $before)
    try { $plan.checks.backup_sha256 = FileSha256 $backupPath } catch { $plan.checks.backup_sha256 = $null }
    $plan.checks.backup_matches_original = ($plan.checks.backup_sha256 -eq $before)
    $readback = Get-Readback $StateBindingPath
    $plan.checks.readback_ok = ([string]$readback.vm_id -ceq $PinnedVmId -and
        [string]$readback.adapter_guid -ceq $guid -and
        [string]$readback.key_template_hash -ceq $templateHash -and
        [string]$readback.last_host -ceq $hostSource)
} catch {
    $plan.outcome = 'written_unverified'
    Refuse ('readback_failed:' + $_.Exception.GetType().Name)
    Done
}
if (-not $plan.checks.readback_ok -or -not $plan.checks.backup_matches_original) {
    $plan.outcome = 'written_unverified'
    Refuse 'readback_or_backup_mismatch'
}
Done
