# Upgrade only the already-bootstrapped fixed ACMA guest. No downloads or key changes.
param([switch]$BridgeOnly,[switch]$FixtureOnly,[switch]$CommandOnly)
if(([int]$BridgeOnly.IsPresent+[int]$FixtureOnly.IsPresent+[int]$CommandOnly.IsPresent) -gt 1){throw 'Choose only one deployment mode'}
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'host_binding.ps1')
$principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Host administrator token required for Copy-VMFile'}
$created=$false
$probe=[Threading.Mutex]::new($false,('Local\ACMA-P1-input-'+$acmaHostBinding.vm_id),[ref]$created)
if(-not $created){$probe.Dispose();throw 'Close the ACMA viewer/worker before upgrading the guest bridge'}
$record=@{started_at=[DateTimeOffset]::Now.ToString('o');completed=$false;guest_service_restored=$false;purpose='upgrade fixed guest P1 bridge, ordinary command worker and local fixture';files=@()}
$changed=$false;$service=$null
try {
    Import-Module Hyper-V
    $vm=Get-VM -Id $acmaHostBinding.vm_id
    if($vm.Name -cne $acmaHostBinding.vm_name -or $vm.State -ne 'Running'){throw 'Fixed VM identity/state mismatch'}
    $record.vm_id=[string]$vm.Id
    $service=Get-VMIntegrationService -VM $vm|Where-Object {$_.Id -like '*6C09BB55-D683-4DA0-8931-C9BF705F6480'}
    if(-not $service){throw 'Guest service interface missing'}
    $record.original_guest_service_enabled=$service.Enabled
    if(-not $service.Enabled){$service|Enable-VMIntegrationService;$changed=$true}
    $manifest=@(
        @('guest_cua_ssh_entry.ps1','C:\Program Files\ACMA\transport\ssh-entry.ps1'),
        @('guest_command_worker.ps1','C:\Program Files\ACMA\transport\command-worker.ps1'),
        @('guest_command_runner.cs','C:\Program Files\ACMA\transport\command-runner.cs'),
        @('fixtures\browser-control.html','C:\Program Files\ACMA\tests\browser-control.html'),
        @('fixtures\p2-upload.js','C:\Program Files\ACMA\tests\p2-upload.js')
    )
    if($FixtureOnly){$manifest=@($manifest|Where-Object {$_[0] -like 'fixtures\*'})}
    if($BridgeOnly){$manifest=@($manifest | Where-Object {$_[0] -ceq 'guest_cua_ssh_entry.ps1'})}
    if($CommandOnly){$manifest=@($manifest | Where-Object {$_[0] -in @('guest_cua_ssh_entry.ps1','guest_command_worker.ps1','guest_command_runner.cs')})}
    foreach($file in $manifest){
        $source=Join-Path $PSScriptRoot $file[0]
        $digest=(Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant()
        Copy-VMFile -VM $vm -SourcePath $source -DestinationPath $file[1] -FileSource Host -CreateFullPath -Force
        $record.files+=@{source=$file[0];destination=$file[1];sha256=$digest}
    }
    $record.completed=$true
}catch{$record.error=($_|Out-String)}finally{
    if($changed){try{$service|Disable-VMIntegrationService;$record.guest_service_restored=$true}catch{$record.restore_error=($_|Out-String)}}else{$record.guest_service_restored=$true}
    $record.finished_at=[DateTimeOffset]::Now.ToString('o')
    $dir=Join-Path $root 'artifacts\p1'
    New-Item -ItemType Directory -Path $dir -Force|Out-Null
    $record|ConvertTo-Json -Depth 8|Set-Content -LiteralPath (Join-Path $dir ('deployment-'+[guid]::NewGuid().ToString('N')+'.json')) -Encoding UTF8
    $probe.Dispose()
}
if(-not $record.completed -or -not $record.guest_service_restored){throw 'Guest upgrade incomplete; inspect the deployment record; do not blindly retry'}
