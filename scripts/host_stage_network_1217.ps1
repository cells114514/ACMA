# Example only: configure and review all identity and file pins before deployment.
#Requires -RunAsAdministrator
$ErrorActionPreference='Stop'
$report=Join-Path $PSScriptRoot '..\runtime\private\acma-network-1217-stage.txt'
try {
    $vm=Get-VM -Id '00000000-0000-0000-0000-000000000001'
    if ($vm.Name -cne 'ACMA' -or $vm.State -ne 'Running'){throw 'Pinned VM unavailable'}
    $service=@(Get-VMIntegrationService -VM $vm | Where-Object Id -like '*6C09BB55-D683-4DA0-8931-C9BF705F6480')
    if ($service.Count -ne 1){throw 'Missing guest service'}
    $restore=-not $service[0].Enabled
    try {
        if ($restore){$service[0] | Enable-VMIntegrationService}
        foreach ($item in @(
            @{file='guest_network_auto.ps1';target='network-1217.pending.ps1';hash='58659236622F65021A9D0751F635991C9FBAC1FCF94CE4A5E4188D3C7A3150D2'},
            @{file='guest_update_network_1217.ps1';target='update-1217.ps1';hash='6E85DA2488C3BED15D4EC02B729A77FFA9A1F20ECCA812D57E25B2ED33CDC18F'})){
            $src=Join-Path $PSScriptRoot $item.file
            if((Get-FileHash -LiteralPath $src).Hash -ne $item.hash){throw 'Unexpected component hash'}
            Copy-VMFile -VM $vm -FileSource Host -SourcePath $src -DestinationPath ('C:\Program Files\ACMA\transport\'+$item.target) -CreateFullPath -Force
        }
    } finally {
        if ($restore){$service[0] | Disable-VMIntegrationService}
    }
    'staged' | Set-Content $report
} catch {
    $_.Exception.Message | Set-Content $report
    exit 1
}
