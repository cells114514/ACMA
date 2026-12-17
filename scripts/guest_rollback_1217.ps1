# Example only: configure and review all identity and file pins before deployment.
# Fixed guest only. Restore bytes without executing the old payload.
#Requires -RunAsAdministrator
$ErrorActionPreference='Stop'
$root=Join-Path $env:ProgramFiles 'ACMA\transport'
$dir=Join-Path $env:ProgramData 'ACMA-P1\network-auto'
$file=Join-Path $root 'network-auto.ps1'
$cfg=Join-Path $dir 'binding.json'
$task='ACMA-NetworkBinding'
$hash='58659236622F65021A9D0751F635991C9FBAC1FCF94CE4A5E4188D3C7A3150D2'
$vm='00000000-0000-0000-0000-000000000001'
$binding=Get-Content -LiteralPath (Join-Path $root 'binding.json') -Raw | ConvertFrom-Json
if ($binding.vm_id -ne $vm -or $env:COMPUTERNAME -ne $binding.computer -or
    $binding.user_sid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {throw 'Wrong guest or operator'}
foreach($path in @($root,$dir,$file,$cfg)){
    if((Get-Item -LiteralPath $path).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected reparse point'}
}
$expected='-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "'+$file+'"'
$t=Get-ScheduledTask -TaskName $task -TaskPath '\'
if($t.State -ne 'Ready' -or $t.Principal.UserId -notin @('SYSTEM','S-1-5-18') -or
   @($t.Actions).Count -ne 1 -or $t.Actions[0].Arguments -ne $expected -or
   $t.Actions[0].Execute -ne (Join-Path $PSHOME 'powershell.exe')){throw 'Existing task is busy or differs from the expected task'}
$id='00000000000000000000000000000000'
$run=[guid]::NewGuid().ToString('N')
$receipt=Join-Path $dir 'last-result.json'
function Read-Digest($path) {
    if((Get-Item -LiteralPath $path).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected link'}
    (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
}
function Read-Maintenance {
    Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
}
function Assert-Maintenance($r) {
    if($r.completed -ne $true -or $r.phase -ne 'maintain_network' -or $r.update_state.active -ne $false -or
       $r.sshd_status -ne 'Running' -or $r.host_address -ne '10.48.96.1' -or $r.guest_address -ne '10.48.111.187'){
        throw 'Maintenance not healthy or address changed'
    }
}
function Invoke-RoundTrip($items,$run) {
    foreach($i in $items){
        if((Read-Digest $i.src) -ne $i.old -or (Read-Digest $i.path) -ne $i.current){throw 'Source mismatch'}
        $i.save=$i.path+'.saved-'+$run
        [IO.File]::Copy($i.path,$i.save)
        if((Read-Digest $i.save) -ne $i.current){throw 'Snapshot mismatch'}
        Write-Output "saved $($i.save) $($i.current)"
    }
    try {
        foreach($i in $items){
            $tmp=$i.path+'.stage-'+$run
            [IO.File]::Copy($i.src,$tmp)
            if((Read-Digest $tmp) -ne $i.old -or (Read-Digest $i.path) -ne $i.current){throw 'Changed before rollback'}
            [IO.File]::Replace($tmp,$i.path,$i.path+'.prior-'+$run)
            $actual=Read-Digest $i.path
            Write-Output "rollback $($i.path) $actual"
            if($actual -ne $i.old){throw 'Rollback mismatch'}
        }
    } finally {
        $errorsFound=@()
        foreach($i in $items){
            try {
                if((Read-Digest $i.path) -ne $i.current){
                    $tmp=$i.path+'.restore-'+$run
                    [IO.File]::Copy($i.save,$tmp)
                    if((Read-Digest $tmp) -ne $i.current){throw 'Restore source changed'}
                    [IO.File]::Replace($tmp,$i.path,$i.path+'.tested-'+$run)
                }
                $actual=Read-Digest $i.path
                Write-Output "restored $($i.path) $actual"
                if($actual -ne $i.current){throw 'Restore mismatch'}
            } catch {$errorsFound+=$_.Exception.Message}
        }
        if($errorsFound.Count){throw ($errorsFound -join ', ')}
    }
}
$items=@(
    @{path=$file;src=(Join-Path $root "network-auto.before-$id.bak");old='3333333333333333333333333333333333333333333333333333333333333333';current=$hash},
    @{path=$cfg;src=(Join-Path $dir "binding.before-$id.json");old='4444444444444444444444444444444444444444444444444444444444444444';current=(Read-Digest $cfg)}
)
foreach($i in $items){
    if((Read-Digest $i.src) -ne $i.old -or (Read-Digest $i.path) -ne $i.current){throw 'Preflight hash mismatch'}
}
$r=Read-Maintenance
Assert-Maintenance $r
$age=([datetimeoffset]::Now-[datetimeoffset]$r.time).TotalSeconds
if($age -lt 0 -or $age -gt 100){throw 'Stale receipt'}
if(@($t.Triggers | Where-Object {$_.Enabled -and $_.Repetition.Interval -eq 'PT1M'}).Count -ne 1){throw 'Missing retry'}
if(@(Get-Process -ErrorAction Stop | Where-Object ProcessName -in @('TiWorker','SetupHost')).Count){throw 'Servicing worker'}
try {$busy=(New-Object -ComObject Microsoft.Update.Installer).IsBusy} catch {$busy=$null}
if($busy -isnot [bool]){
    $svc=Get-CimInstance Win32_Service -Filter "Name='wuauserv'"
    if($svc.State -ne 'Stopped' -or $svc.StartMode -ne 'Disabled'){throw 'Update status unknown'}
} elseif($busy){throw 'Windows Update busy'}
$scheduler=New-Object -ComObject Schedule.Service
$scheduler.Connect()
function Read-RegisteredTask { $scheduler.GetFolder('\').GetTask($task) }
Write-Output "run=$run backup=$id start=$([datetimeoffset]::Now.ToString('o'))"
Disable-ScheduledTask -InputObject $t | Out-Null
$changedPossible=$false
try {
    if((Read-RegisteredTask).Enabled -or (Read-RegisteredTask).GetInstances(0).Count -ne 0){throw 'Task not quiescent'}
    $items[1].current=Read-Digest $cfg
    $state=Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
    if($state.vm_id -ne $vm -or $state.last_host -ne $r.host_address -or
       [guid]$state.adapter_guid -ne [guid]'00000000-0000-0000-0000-000000000002' -or
       $state.key_template_hash -ne '2222222222222222222222222222222222222222222222222222222222222222'){throw 'Binding mismatch'}
    $changedPossible=$true
    Invoke-RoundTrip $items $run
} finally {
    if($changedPossible){
        foreach($i in $items){
            if((Read-Digest $i.path) -ne $i.current){throw "STOP: task disabled, inspect $run"}
        }
    }
    $since=[datetimeoffset]::Now
    Enable-ScheduledTask -TaskName $task -TaskPath '\' | Out-Null
    Write-Output "enabled=$((Read-RegisteredTask).Enabled) since=$($since.ToString('o'))"
}
$timer=[diagnostics.stopwatch]::StartNew()
while($timer.Elapsed.TotalSeconds -lt 105){
    Start-Sleep -Seconds 3
    $r=Read-Maintenance
    $info=Get-ScheduledTaskInfo -TaskName $task -TaskPath '\'
    if([datetimeoffset]$r.time -gt $since -and $info.LastRunTime -gt $since.LocalDateTime -and $info.LastTaskResult -eq 0 -and (Read-RegisteredTask).Enabled -and (Read-RegisteredTask).GetInstances(0).Count -eq 0){
        Assert-Maintenance $r
        if((Read-Digest $file) -ne $hash){throw 'Payload changed'}
        $r | ConvertTo-Json -Depth 5
        Write-Output "PASS run=$run SYSTEM last=$($info.LastRunTime) result=0 enabled=True"
        return
    }
}
throw 'No paired fresh scheduler and receipt observations within 105s. Inspect, do not repeat.'
