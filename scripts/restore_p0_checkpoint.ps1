# One owned checkpoint recovery run; never select the latest checkpoint.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidatePattern('^[a-f0-9]{12}$')][string]$RunId,
 [Parameter(Mandatory=$true)][ValidateSet('Shutdown','RestoreAndStart')][string]$Phase
)
Set-StrictMode -Version Latest
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
$runDir=Join-Path $root ('artifacts\p0\recovery-'+$RunId)
$statePath=Join-Path $runDir 'state.json'
$state=Get-Content -LiteralPath $statePath -Raw -Encoding UTF8|ConvertFrom-Json -AsHashtable
if($state.run_id -cne $RunId -or $state.vm_id -ne '00000000-0000-0000-0000-000000000001' -or $state.vm_name -cne 'ACMA'){throw 'Run/VM identity mismatch.'}
if(-not $state.ContainsKey('marker_verified') -or -not $state.marker_verified){throw 'Observed marker evidence required before lifecycle actions.'}
if($state.actions.ContainsKey($Phase)){throw 'Action already journaled; observe/reconcile instead of repeating.'}
if(Test-Path -LiteralPath (Join-Path $root 'artifacts\p0\desktop.pause')){throw 'Input/lifecycle gate is paused.'}
$principal=[Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if(-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Host administrator token required.'}
$mutex=[Threading.Mutex]::new($false,'Local\ACMA-P0-268706B6-desktop')
if(-not $mutex.WaitOne(0)){$mutex.Dispose();throw 'Desktop controller is still active.'}
$jobs=[Collections.Generic.List[object]]::new()
$action=[ordered]@{id=[guid]::NewGuid().ToString();phase=$Phase;status='validating';started_at=[DateTimeOffset]::Now.ToString('o');shutdown_requests=0;restore_requests=0;start_requests=0}
function Save-State {$state|ConvertTo-Json -Depth 12|Set-Content -LiteralPath $statePath -Encoding UTF8}
function Wait-Operation($Job,[int]$Seconds){
 $jobs.Add($Job)
 $null=Wait-Job -Job $Job -Timeout $Seconds
 if($Job.State -ne 'Completed'){throw "Operation state $($Job.State); result unknown/failed, do not repeat."}
 $null=Receive-Job -Job $Job -ErrorAction Stop
}
try{
 Import-Module Hyper-V
 $vm=Get-VM -Id $state.vm_id
 if($vm.Name -cne 'ACMA'){throw 'Target name mismatch.'}
 $owned=@(Get-VMSnapshot -VM $vm|Where-Object {[string]$_.Id -eq $state.checkpoint_id})
 if($owned.Count -ne 1 -or $owned[0].Name -cne ('ACMA-P0-baseline-'+$RunId) -or [string]$owned[0].VMId -ne $state.vm_id){throw 'Owned checkpoint identity mismatch.'}
 $action.checkpoint=$owned[0]|Select-Object Name,Id,VMId,VMName,CreationTime,SnapshotType,State
 $action.checkpoint_disks=@(Get-VMHardDiskDrive -VMSnapshot $owned[0]|Select-Object Path)
 $action.active_disks=@(Get-VMHardDiskDrive -VM $vm|ForEach-Object {Get-VHD -Path $_.Path|Select-Object Path,FileSize,Size,ParentPath})
 if($action.active_disks.Count -ne 1 -or $action.active_disks[0].FileSize -gt 2GB){throw 'Active test delta exceeds 2 GiB; stop for review.'}
 $action.host_free_bytes=(Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='D:'").FreeSpace
 if($action.host_free_bytes -lt 21GB){throw 'Host reserve insufficient for recovery action.'}
 if($Phase -eq 'RestoreAndStart'){
  if($vm.State -ne 'Off'){throw 'Restore requires independently observed Off state.'}
  if(-not $state.ContainsKey('rollback_scope_confirmed') -or -not $state.rollback_scope_confirmed){throw 'Rollback scope not confirmed.'}
  foreach($e in $state.host_evidence){
   if((Get-FileHash -LiteralPath $e.path -Algorithm SHA256).Hash -ne $e.sha256){throw 'Host evidence missing or changed.'}
  }
 }
 $state.actions[$Phase]=$action;Save-State
 if($Phase -eq 'Shutdown'){
  if($vm.State -eq 'Running'){
   $action.status='shutdown_sending';$action.shutdown_requests=1;Save-State
   $job=Stop-VM -VM $vm -AsJob;$jobs.Add($job)
   $deadline=[DateTime]::UtcNow.AddSeconds(180)
   do{
    Start-Sleep -Seconds 1;$vm=Get-VM -Id $state.vm_id
    if($job.State -eq 'Failed'){throw 'Graceful shutdown job failed; inspect without retry.'}
   }while($vm.State -ne 'Off' -and [DateTime]::UtcNow -lt $deadline)
  }
  if($vm.State -ne 'Off'){throw 'Off not observed within deadline; no repeat or force.'}
  $action.observed_state='Off';$action.status='completed';$state.phase='off_ready_for_owned_restore'
 }else{
  $action.status='restore_sending';$action.restore_requests=1;Save-State
  $job=Restore-VMSnapshot -VMSnapshot $owned[0] -AsJob -Confirm:$false
  Wait-Operation $job 90
  $vm=Get-VM -Id $state.vm_id
  $action.state_after_restore=[string]$vm.State
  $action.disks_after_restore=@(Get-VMHardDiskDrive -VM $vm|Select-Object Path)
  $action.status='restore_observed';Save-State
  if($vm.State -in @('Off','Saved')){
   $action.status='start_sending';$action.start_requests=1;Save-State
   $job=Start-VM -VM $vm -AsJob
   Wait-Operation $job 30
  }
  $vm=Get-VM -Id $state.vm_id
  if($vm.State -ne 'Running'){throw 'Restored VM not Running; observe instead of repeating start.'}
  $action.final_state='Running';$action.status='completed';$state.phase='awaiting_post_restore_guest_verification'
 }
}catch{
 $action.status='failed_or_unknown';$action.error=($_|Out-String)
 $state.actions[$Phase]=$action;$state.phase='action_requires_observation'
 Write-Output $action.error
}finally{
 $action.finished_at=[DateTimeOffset]::Now.ToString('o')
 $action.job_observations=@(foreach($j in $jobs){@{state=[string]$j.State;errors=@($j.ChildJobs|ForEach-Object {$_.Error|ForEach-Object {[string]$_}})}})
 Save-State
 foreach($j in $jobs){if($j.State -in @('Completed','Failed','Stopped')){Remove-Job -Job $j}}
 $mutex.ReleaseMutex();$mutex.Dispose()
}
