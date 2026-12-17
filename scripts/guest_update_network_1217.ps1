# Example only: configure and review all identity and file pins before deployment.
# Install the reviewed payload only on the existing pinned ACMA guest.
#Requires -RunAsAdministrator
$ErrorActionPreference='Stop'
$root=Join-Path $env:ProgramFiles 'ACMA\transport'
$dir=Join-Path $env:ProgramData 'ACMA-P1\network-auto'
$file=Join-Path $root 'network-auto.ps1'
$new=Join-Path $root 'network-1217.pending.ps1'
$cfg=Join-Path $dir 'binding.json'
$task='ACMA-NetworkBinding'
$hash='58659236622F65021A9D0751F635991C9FBAC1FCF94CE4A5E4188D3C7A3150D2'
$vm='00000000-0000-0000-0000-000000000001'
$binding=Get-Content -LiteralPath (Join-Path $root 'binding.json') -Raw | ConvertFrom-Json
if ($binding.vm_id -ne $vm -or $env:COMPUTERNAME -ne $binding.computer -or
    $binding.user_sid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {throw 'Wrong guest or operator'}
foreach($path in @($root,$dir,$file,$new,$cfg)){
    if((Get-Item -LiteralPath $path).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Unexpected reparse point'}
}
if((Get-FileHash -LiteralPath $new).Hash -ne $hash){throw 'Wrong maintenance payload'}
$expected='-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "'+$file+'"'
$t=Get-ScheduledTask -TaskName $task -TaskPath '\'
if($t.State -ne 'Ready' -or $t.Principal.UserId -notin @('SYSTEM','S-1-5-18') -or
   @($t.Actions).Count -ne 1 -or $t.Actions[0].Arguments -ne $expected -or
   $t.Actions[0].Execute -ne (Join-Path $PSHOME 'powershell.exe')){throw 'Existing task is busy or differs from the expected task'}
$id=[guid]::NewGuid().ToString('N')
$backup=Join-Path $root "network-auto.before-$id.bak"
$stateBackup=Join-Path $dir "binding.before-$id.json"
$old=(Get-FileHash -LiteralPath $file).Hash
$changed=$false
$moved=$false
try {
    Disable-ScheduledTask -InputObject $t | Out-Null
    $scheduler=New-Object -ComObject Schedule.Service
    $scheduler.Connect()
    $registered=$scheduler.GetFolder('\').GetTask($task)
    if($registered.Enabled -or $registered.GetInstances(0).Count -ne 0){throw 'Task not quiescent'}
    if((Get-FileHash -LiteralPath $file).Hash -ne $old){throw 'Component changed during update'}
    $config=Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
    if($config.vm_id -ne $vm -or [guid]$config.adapter_guid -ne [guid]'00000000-0000-0000-0000-000000000002' -or
       $config.key_template_hash -ne '2222222222222222222222222222222222222222222222222222222222222222'){throw 'Binding identity mismatch'}
    $adapter=Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and [guid]$_.InterfaceGuid -eq [guid]$config.adapter_guid }
    if(@($adapter).Count -ne 1){throw 'Pinned adapter unavailable'}
    $route=@(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' | Where-Object NextHop -ne '0.0.0.0')
    if($route.Count -ne 1 -or $route[0].InterfaceIndex -ne $adapter.ifIndex){throw 'Unexpected default adapter'}
    $stateHash=(Get-FileHash -LiteralPath $cfg).Hash
    [IO.File]::Replace($new,$file,$backup)
    $changed=$true
    if((Get-FileHash -LiteralPath $file).Hash -ne $hash -or (Get-FileHash -LiteralPath $backup).Hash -ne $old){throw 'Component readback failed'}
    # Rebuild the stale last_host from the independently pinned key. The payload
    # checks the exact forced command, fingerprint and firewall before rebinding.
    [IO.File]::Move($cfg,$stateBackup)
    $moved=$true
    if((Get-FileHash -LiteralPath $stateBackup).Hash -ne $stateHash){throw 'Binding backup mismatch'}
    Write-Output "Backup $id component=$old config=$stateHash"
    $attempt=[DateTimeOffset]::Now
    & (Join-Path $PSHOME 'powershell.exe') -NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File $file
    if($LASTEXITCODE -ne 0){
        $receipt=Join-Path $dir 'last-result.json'
        $r=$null
        if(Test-Path -LiteralPath $receipt){
            $r=Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
        }
        $repeat=@($t.Triggers | Where-Object { $_.Enabled -and $_.Repetition.Interval -eq 'PT1M' })
        if($LASTEXITCODE -ne 1 -or -not $r -or $r.phase -ne 'maintain_network' -or
           $r.error -ne 'Windows update active; no repair attempted.' -or
           $r.update_state.active -ne $true -or $r.completed -ne $false -or
           [DateTimeOffset]$r.time -lt $attempt -or [DateTimeOffset]$r.time -gt [DateTimeOffset]::Now -or
           $repeat.Count -lt 1 -or (Test-Path -LiteralPath $cfg)){
            throw 'Maintenance failed. Check last-result.json'
        }
        Write-Output 'Network repair deferred. Keeping verified component for the one-minute SYSTEM retry.'
    }
} catch {
    if($moved -and -not (Test-Path -LiteralPath $cfg)){[IO.File]::Copy($stateBackup,$cfg)}
    if($changed -and (Get-FileHash -LiteralPath $backup).Hash -eq $old){
        [IO.File]::Replace($backup,$file,$new)
        if((Get-FileHash -LiteralPath $file).Hash -ne $old){throw 'Rollback readback failed'}
    }
    throw
} finally {
    Enable-ScheduledTask -TaskName $task -TaskPath '\' | Out-Null
}
Start-ScheduledTask -TaskName $task -TaskPath '\'
Write-Output 'Component installed. SYSTEM maintenance requested.'
