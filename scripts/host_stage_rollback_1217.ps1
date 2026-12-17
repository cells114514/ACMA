# Example only: configure and review all identity and file pins before deployment.
#Requires -RunAsAdministrator
$ErrorActionPreference='Stop'
$report=Join-Path $PSScriptRoot '..\runtime\private\acma-rollback-1217-stage.txt'
try {
    $vm=Get-VM -Id '00000000-0000-0000-0000-000000000001'
    if ($vm.Name -cne 'ACMA' -or $vm.State -ne 'Running'){throw 'Pinned VM unavailable'}
    $service=@(Get-VMIntegrationService -VM $vm | Where-Object Id -like '*6C09BB55-D683-4DA0-8931-C9BF705F6480')
    if ($service.Count -ne 1){throw 'Missing guest service'}
    $restore=-not $service[0].Enabled
    try {
        if ($restore){$service[0] | Enable-VMIntegrationService}
        $src=Join-Path $PSScriptRoot 'guest_rollback_1217.ps1'
        if((Get-FileHash -LiteralPath $src).Hash -ne '4C2575F28C2953DA0F190916752A708E06EDA059B8A14897FD4C43E9D02FE117'){throw 'Unexpected drill hash'}
        Copy-VMFile -VM $vm -FileSource Host -SourcePath $src -DestinationPath 'C:\Program Files\ACMA\transport\rollback-1217.ps1' -CreateFullPath -Force
    } finally {
        if ($restore){$service[0] | Disable-VMIntegrationService}
    }
    if((Get-VMIntegrationService -VM $vm | Where-Object Id -eq $service[0].Id).Enabled -ne (-not $restore)){throw "Integration state differs"}
    'staged' | Set-Content $report
} catch {
    $_.Exception.Message | Set-Content $report
    exit 1
}
