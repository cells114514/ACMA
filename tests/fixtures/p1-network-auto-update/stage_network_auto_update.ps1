# Stage the approved ACMA network maintenance component update: STAGING ONLY.
# Host side. One Copy-VMFile to an inert pending path; the registered production
# script is never written by this package, and nothing here makes an unsigned file
# executable. Default is -Plan: all checks run read-only and are reported.
param(
    [string]$PackageDirectory = $PSScriptRoot,
    [switch]$Apply
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

# Fixed, non-mutable contract. setup.json must agree with every value below.
$StagingPath = 'C:\Program Files\ACMA\transport\network-auto.pending.ps1'
$InstalledPath = 'C:\Program Files\ACMA\transport\network-auto.ps1'
$ExpectedVmId = '00000000-0000-0000-0000-000000000001'
$ExpectedVmName = 'ExampleVM'
$GuestServiceId = '*6C09BB55-D683-4DA0-8931-C9BF705F6480'

if (-not (Get-Command Get-HostElevation -ErrorAction SilentlyContinue)) {
    function Get-HostElevation {
        $principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
        return [bool]$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    }
}

$result = [ordered]@{
    mode = $(if ($Apply) { 'apply' } else { 'plan' })
    scope = 'staging_only'
    staging_path = $StagingPath
    installed_path_untouched = $InstalledPath
    refusals = @()
    checks = [ordered]@{
        admin = $null
        setup = $null
        hyperv = $null
        vm = $null
        guest_service = $null
        staging_target_state = 'unknown (host cannot read the guest filesystem)'
        delivered = $false
        replacement = 'not performed by this package'
    }
    instructions = @()
}
function Refuse([string]$Reason) { $result.refusals += $Reason }
function Finish {
    [pscustomobject]$result | ConvertTo-Json -Depth 6
    if ($result.refusals.Count -gt 0) { exit 1 }
    exit 0
}

# --- 1. package metadata must match the fixed contract ----------------------
$setupPath = Join-Path $PackageDirectory 'setup.json'
if (-not (Test-Path -LiteralPath $setupPath)) { Refuse 'setup_missing'; Finish }
try { $setup = Get-Content -LiteralPath $setupPath -Raw -Encoding UTF8 | ConvertFrom-Json }
catch { Refuse ('setup_unparseable:' + $_.Exception.GetType().Name); Finish }
$result.checks.setup = @{
    package = $setup.package; version = $setup.version
    vm_id_matches = ($setup.target.vm_id -ceq $ExpectedVmId)
    vm_name_matches = ($setup.target.vm_name -ceq $ExpectedVmName)
    staging_path_matches = ($setup.target.staging_path -ceq $StagingPath)
    installed_path_matches = ($setup.target.installed_path -ceq $InstalledPath)
}
foreach ($key in 'vm_id_matches', 'vm_name_matches', 'staging_path_matches', 'installed_path_matches') {
    if (-not $result.checks.setup[$key]) { Refuse ('setup_target_tampered:' + $key) }
}

# --- 2. payload identity ----------------------------------------------------
$payloadPath = Join-Path $PackageDirectory ([string]$setup.payload.name)
if (-not (Test-Path -LiteralPath $payloadPath)) { Refuse 'payload_missing' }
else {
    $bytes = [IO.File]::ReadAllBytes($payloadPath)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '') } finally { $sha.Dispose() }
    $result.checks.payload = @{bytes = $bytes.Length; sha256 = $actual; expected_sha256 = $setup.payload.sha256;
        expected_bytes = $setup.payload.bytes; ascii_only = -not @($bytes | Where-Object { $_ -gt 127 }).Count}
    if ($actual -ne $setup.payload.sha256 -or $bytes.Length -ne $setup.payload.bytes) { Refuse 'payload_hash_mismatch' }
    if (-not $result.checks.payload.ascii_only) { Refuse 'payload_not_ascii' }
    $text = [Text.Encoding]::ASCII.GetString($bytes)
    if ($text.Contains([char]45 + 'BEGIN ' + 'OPENSSH') -or $text.Contains('PRIVATE KEY' + [char]45)) { Refuse 'payload_contains_key' }
}

# --- 3. host elevation (read-only probe, reported in plan too) --------------
$result.checks.admin = [bool](Get-HostElevation)
if (-not $result.checks.admin) { Refuse 'host_administrator_required' }

# --- 4. Hyper-V, pinned VM identity and integration service -----------------
try {
    Import-Module Hyper-V -ErrorAction Stop
    $result.checks.hyperv = 'available'
} catch { $result.checks.hyperv = 'unavailable'; Refuse ('hyperv_unavailable:' + $_.Exception.GetType().Name) }

$vm = $null
if ($result.checks.hyperv -eq 'available') {
    try { $vm = Get-VM -Id $ExpectedVmId -ErrorAction Stop } catch { $vm = $null }
    if ($null -eq $vm) { $result.checks.vm = @{found = $false}; Refuse 'pinned_vm_not_found' }
    else {
        $result.checks.vm = @{found = $true; name = [string]$vm.Name; state = [string]$vm.State;
            name_matches = ([string]$vm.Name -ceq $ExpectedVmName); id = [string]$vm.Id}
        if ([string]$vm.Name -cne $ExpectedVmName) { Refuse 'pinned_vm_name_mismatch' }
        if ([string]$vm.State -ne 'Running') { Refuse 'vm_not_running' }
    }
}

if ($vm) {
    $service = $null
    try { $service = Get-VMIntegrationService -VM $vm | Where-Object { $_.Id -like $GuestServiceId } }
    catch { Refuse ('guest_service_probe_failed:' + $_.Exception.GetType().Name) }
    $result.checks.guest_service = @{present = [bool]$service; enabled = [bool]($service -and $service.Enabled)}
    if (-not $service) { Refuse 'guest_service_interface_missing' }
    elseif (-not $service.Enabled) { Refuse 'guest_service_interface_disabled' }   # never enabled here
}

# --- 5. staging delivery (only when every check passed and -Apply) ----------
if ($Apply) {
    if ($result.refusals.Count -gt 0) { Finish }
    try {
        # No -Force: an existing pending file must not be silently overwritten.
        Copy-VMFile -VM $vm -FileSource Host -SourcePath $payloadPath -DestinationPath $StagingPath -CreateFullPath
        $result.checks.delivered = $true
        $result.checks.destination = $StagingPath
    } catch { Refuse ('copy_vmfile_failed:' + $_.Exception.GetType().Name) }
} else {
    $result.instructions += 'plan only: nothing was copied; add -Apply to stage once'
}

$result.instructions += @(
    'The staged file is inert: no task, shortcut or service references network-auto.pending.ps1.',
    ('Revert staging: delete ' + $StagingPath + ' (guest administrator, single operation).'),
    ('Production replacement of ' + $InstalledPath + ' is NOT part of this package: it needs a full backup of the installed script plus its hash, a genuinely stopped task, and an atomic replace with independent readback.'),
    'Read the guest state afterwards only through an approved channel; this package performs no guest execution.'
)
Finish
