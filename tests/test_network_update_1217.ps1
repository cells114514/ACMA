# Synthetic guest and task scheduler. Use real temporary files for replacement.
$ErrorActionPreference='Stop'
$src=Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '..\scripts\guest_update_network_1217.ps1')
$src=$src.Replace('#Requires -RunAsAdministrator','').Replace('$env:ProgramFiles','$sandbox').Replace('$env:ProgramData','$sandbox')
$src=$src.Replace("New-Object -ComObject Schedule.Service",'New-FakeScheduler')
$src=$src -replace '(?m)^    & .* -File \$file\r?$', '    Invoke-FakeMaintenance'
function Get-ScheduledTask { [pscustomobject]@{State='Ready';Triggers=@(@{Enabled=$case -ne 'no-retry';Repetition=@{Interval='PT1M'}});Principal=@{UserId='SYSTEM'};Actions=@(@{Arguments=$expected;Execute=(Join-Path $PSHOME 'powershell.exe')})} }
function Disable-ScheduledTask { $script:disabled=$true }
function Enable-ScheduledTask { $script:disabled=$false }
function Start-ScheduledTask { $script:started=$true }
function New-FakeScheduler {
 $obj=[pscustomobject]@{Enabled=$false}
 $obj | Add-Member ScriptMethod Connect {}
 $obj | Add-Member ScriptMethod GetFolder {return $this}
 $obj | Add-Member ScriptMethod GetTask {return $this}
 $obj | Add-Member ScriptMethod GetInstances {if($busy){'running'}}
 return $obj
}
function Get-NetAdapter { [pscustomobject]@{Status='Up';InterfaceGuid=$guid;ifIndex=3} }
function Get-NetRoute { [pscustomobject]@{NextHop='10.48.96.1';InterfaceIndex=3} }
function Invoke-FakeMaintenance {
 if(-not $script:disabled -or (Test-Path $cfg)){throw 'Unexpected update phase'}
 $script:LASTEXITCODE=[int]$fail
 if($case -in 'deferred','stale','no-retry'){
    $at=[datetimeoffset]::Now
    if($case -eq 'stale'){$at=$at.AddMinutes(-5)}
    @{time=$at.ToString('o');phase='maintain_network';error='Windows update active; no repair attempted.';completed=$false;update_state=@{active=$true;processes=@('TiWorker')}} | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $dir 'last-result.json')
 }
 if(-not $fail){Set-Content -LiteralPath $cfg -Value 'repaired'}
}
if($src.Contains('& (Join-Path') -or $src.Contains('New-Object -ComObject') -or $src.Contains('$env:Program')){throw 'Isolation failed'}
$guid='00000000-0000-0000-0000-000000000002'
foreach($case in 'normal','rollback','busy','deferred','stale','no-retry'){
 $busy=$case -eq 'busy'
 $fail=$case -in 'rollback','deferred','stale','no-retry'
 $script:started=$false
 $script:disabled=$false
 $sandbox=Join-Path $env:TEMP ('acma-network-test-'+[guid]::NewGuid().ToString('N'))
 $root=New-Item -Type Directory -Path (Join-Path $sandbox 'ACMA\transport') -Force
 $dir=New-Item -Type Directory -Path (Join-Path $sandbox 'ACMA-P1\network-auto') -Force
 $vm='00000000-0000-0000-0000-000000000001'
 @{vm_id=$vm;computer=$env:COMPUTERNAME;user_sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value} | ConvertTo-Json | Set-Content (Join-Path $root 'binding.json')
 $cfg=Join-Path $dir 'binding.json'
 @{vm_id=$vm;adapter_guid=$guid;key_template_hash='2222222222222222222222222222222222222222222222222222222222222222'} | ConvertTo-Json | Set-Content $cfg
 $orig=(Get-FileHash $cfg).Hash
 $file=Join-Path $root 'network-auto.ps1'
 Set-Content $file 'old'
 Copy-Item (Join-Path $PSScriptRoot '..\scripts\guest_network_auto.ps1') (Join-Path $root 'network-1217.pending.ps1')
 $errorText=''
 try {& ([scriptblock]::Create($src))} catch {$errorText=$_.Exception.Message}
 if($script:disabled -or $script:started -ne ($case -in 'normal','deferred')){throw "Task failure $case $errorText"}
 if($case -eq 'normal' -and ($errorText -or (Get-Content $cfg) -ne 'repaired')){throw "Normal failure $errorText"}
 if($case -eq 'deferred'){
  if($errorText -or (Test-Path $cfg) -or (Get-FileHash $file).Hash -ne (Get-FileHash (Join-Path $PSScriptRoot '..\scripts\guest_network_auto.ps1')).Hash){throw 'Deferred install failed'}
  Write-Output 'deferred passed'
  continue
 }
 if($case -ne 'normal' -and ((Get-Content $file) -ne 'old' -or (Get-FileHash $cfg).Hash -ne $orig)){throw 'Rollback failed'}
 if($busy -and $errorText -notlike '*quiescent*'){throw "Busy failure $errorText"}
 if($fail -and $errorText -notlike '*Maintenance failed*'){throw "Injection failure $errorText"}
 Write-Output "$case passed"
}
