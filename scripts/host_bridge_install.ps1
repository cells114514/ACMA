# Host-only Hyper-V staging and out-of-band receipt collection. No guest credentials.
param([Parameter(Mandatory=$true)][string]$StageDirectory,[ValidateSet('Stage','Read')][string]$Mode)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$setup=Get-Content -LiteralPath (Join-Path $StageDirectory 'setup.json') -Raw -Encoding UTF8|ConvertFrom-Json
if($setup.id -notmatch '^[a-f0-9]{32}$'){throw 'Invalid installation id'}
Import-Module Hyper-V
$vm=Get-VM -Id $setup.binding.vm_id
if($vm.Name -cne $setup.binding.vm_name -or $vm.State -ne 'Running'){throw 'Registered VM must be running'}
if($Mode -eq 'Read'){
    $system=Get-CimInstance -Namespace root/virtualization/v2 -ClassName Msvm_ComputerSystem -Filter ("Name='"+$vm.Id+"'")
    $kvp=Get-CimAssociatedInstance -InputObject $system -ResultClassName Msvm_KvpExchangeComponent
    $report=$null
    foreach($item in $kvp.GuestExchangeItems){
        $xml=[xml]$item
        $name=($xml.INSTANCE.PROPERTY|Where-Object NAME -eq 'Name').VALUE
        if($name -ceq ('ACMA.BridgeSetup.'+$setup.id)){
            $text=[string](($xml.INSTANCE.PROPERTY|Where-Object NAME -eq 'Data').VALUE)
            if($text.Length -gt 4096){throw 'Oversized guest installation receipt'}
            $report=$text|ConvertFrom-Json
        }
    }
    @{report=$report}|ConvertTo-Json -Depth 8 -Compress
    exit
}
$principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Host administrator permission required; start ACMA using its original administrator entry'}
$adapters=@(Get-VMNetworkAdapter -VM $vm|Where-Object SwitchName -eq 'Default Switch')
if($adapters.Count -ne 1){throw 'This installer currently requires one Hyper-V Default Switch adapter'}
$addresses=@(Get-NetIPAddress -InterfaceAlias 'vEthernet (Default Switch)' -AddressFamily IPv4|Where-Object {$_.IPAddress -notlike '169.254.*'})
if($addresses.Count -ne 1){throw 'Host switch address is ambiguous'}
$setup|Add-Member -NotePropertyName host_address -NotePropertyValue $addresses[0].IPAddress -Force
# Explicit opt-in: a dedicated adapter and an isolated, preconfigured /30.
$control = @(Get-VMNetworkAdapter -VM $vm | Where-Object Name -eq 'ACMA-Control')
if ($control.Count) {
    if ($control.Count -ne 1 -or $control[0].SwitchName -ne 'ACMA-Internal' -or
        (Get-VMSwitch -Name 'ACMA-Internal').SwitchType -ne 'Internal') { throw 'Invalid ACMA control switch' }
    $fixed = @(Get-NetIPAddress -InterfaceAlias 'vEthernet (ACMA-Internal)' -AddressFamily IPv4 |
        Where-Object { $_.AddressState -eq 'Preferred' -and $_.PrefixLength -eq 30 -and $_.IPAddress -eq '192.168.250.1' })
    if ($fixed.Count -ne 1 -or $control[0].MacAddress -notmatch '^[0-9A-F]{12}$' -or
        $control[0].MacAddress -eq '000000000000') { throw 'Fixed control link is not ready' }
    $setup | Add-Member -NotePropertyName control_mac -NotePropertyValue $control[0].MacAddress -Force
    $setup.host_address = '192.168.250.1'
}
$setup|ConvertTo-Json -Depth 8|Set-Content -LiteralPath (Join-Path $StageDirectory 'setup.json') -Encoding UTF8
$destination='C:\ProgramData\ACMA-Setup\'+$setup.id
$installer=Join-Path $destination 'install.ps1'
$launcher=Join-Path $destination 'install.cmd'
# Only the user's explicit first-install launcher requests UAC; updates run via existing SSH.
$encoded=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(('Start-Process powershell.exe -Verb RunAs -WindowStyle Hidden -ArgumentList ''-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "'+$installer+'"''')))
('@powershell.exe -NoProfile -EncodedCommand '+$encoded)|Set-Content -LiteralPath (Join-Path $StageDirectory 'install.cmd') -Encoding ASCII
$service=Get-VMIntegrationService -VM $vm|Where-Object {$_.Id -like '*6C09BB55-D683-4DA0-8931-C9BF705F6480'}
if(-not $service){throw 'Hyper-V Guest Service Interface missing'}
$changed=-not $service.Enabled
try{
    if($changed){$service|Enable-VMIntegrationService}
    foreach($file in Get-ChildItem -LiteralPath $StageDirectory -File){
        if($file.Name -notin @('setup.json','install.cmd','install.ps1','ssh-entry.ps1','command-worker.ps1','command-runner.cs','LICENSE.md','cua-driver.zip')){continue}
        Copy-VMFile -VM $vm -FileSource Host -SourcePath $file.FullName -DestinationPath (Join-Path $destination $file.Name) -CreateFullPath -Force
        Copy-VMFile -VM $vm -FileSource Host -SourcePath $file.FullName -DestinationPath (Join-Path 'C:\Program Files\ACMA\maintenance\pending' $file.Name) -CreateFullPath -Force
        # Upgrade the backward-compatible forced entry before asking it to start
        # maintenance. The old entry may not know maintenance_start yet.
        if($setup.update -and $file.Name -ceq 'ssh-entry.ps1'){
            Copy-VMFile -VM $vm -FileSource Host -SourcePath $file.FullName -DestinationPath 'C:\Program Files\ACMA\transport\ssh-entry.ps1' -Force
        }
    }
}finally{if($changed){$service|Disable-VMIntegrationService}}
@{installer=$installer;launcher=$launcher}|ConvertTo-Json -Compress
