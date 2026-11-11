# P0 fixed-target input probe. Host management API only; no host input fallback.
[CmdletBinding()]
param([string]$PlanPath = (Join-Path (Split-Path $PSScriptRoot -Parent) 'artifacts\p0\desktop-plan.json'))
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$outDir = Join-Path $root 'artifacts\p0'
$fullPlan = [IO.Path]::GetFullPath($PlanPath)
if (-not $fullPlan.StartsWith($outDir + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Plan must be inside project artifacts/p0.'
}
$plan = Get-Content -LiteralPath $fullPlan -Raw -Encoding UTF8 | ConvertFrom-Json
if ($plan.vm_id -ne '00000000-0000-0000-0000-000000000001' -or $plan.vm_name -cne 'ACMA') {
    throw 'Unregistered VM target.'
}
$actions = @($plan.actions)
if ($actions.Count -gt 80 -or $actions.Count -lt 1) { throw 'Invalid action budget.' }
foreach ($a in $actions) {
    if ($a.op -notin @('move','click','drag','scroll','text','key','chord','wait','capture','pause','resume')) { throw 'Unknown action.' }
    if ($a.op -in @('move','click','drag')) {
        if ($a.x -lt 0 -or $a.x -ge 1024 -or $a.y -lt 0 -or $a.y -ge 768) { throw 'Coordinates outside baseline.' }
    }
    if ($a.op -eq 'drag' -and ($a.to_x -lt 0 -or $a.to_x -ge 1024 -or $a.to_y -lt 0 -or $a.to_y -ge 768)) { throw 'Drag outside baseline.' }
    if ($a.op -eq 'drag' -and $a.PSObject.Properties['interrupt_after_step'] -and ($a.interrupt_after_step -lt 1 -or $a.interrupt_after_step -ge 20)) { throw 'Invalid P0 drag fault point.' }
    if ($a.op -eq 'click' -and ($a.button -notin @(1,2) -or $a.count -notin @(1,2))) { throw 'Invalid click.' }
    if ($a.op -eq 'text' -and $a.text.Length -gt 256) { throw 'Text exceeds conservative per-action limit.' }
    if ($a.op -eq 'key' -and ($a.code -lt 1 -or $a.code -gt 254)) { throw 'Invalid key.' }
    if ($a.op -eq 'chord' -and (@($a.codes).Count -gt 4 -or @($a.codes).Count -lt 1 -or @($a.codes | Where-Object {$_ -lt 1 -or $_ -gt 254}).Count)) { throw 'Invalid chord.' }
    if ($a.op -eq 'wait' -and ($a.ms -lt 0 -or $a.ms -gt 5000)) { throw 'Wait exceeds per-action budget.' }
    if ($a.op -eq 'scroll' -and [Math]::Abs([double]$a.delta) -gt 1200) { throw 'Scroll exceeds budget.' }
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Host administrator token required.' }
$mutex = [Threading.Mutex]::new($false, 'Local\ACMA-P0-268706B6-desktop')
if (-not $mutex.WaitOne(0)) { $mutex.Dispose(); throw 'Another ACMA desktop probe holds control.' }
$pausePath = Join-Path $outDir 'desktop.pause'
$audit = [Collections.Generic.List[object]]::new()
$heldKeys = [Collections.Generic.List[int]]::new()
$heldButtons = [Collections.Generic.List[int]]::new()
$timer = [Diagnostics.Stopwatch]::StartNew()
$keyboard = $null; $mouse = $null; $vm = $null
$state = 'running'; $failure = $null
Add-Type -AssemblyName System.Management
function Call-Device($device, [string]$method, [hashtable]$values) {
    $inputArgs = $device.GetMethodParameters($method)
    $reply = $null
    try {
        foreach ($k in $values.Keys) { $inputArgs[$k] = $values[$k] }
        $reply = $device.InvokeMethod($method, $inputArgs, $null)
        $code = [uint32]$reply['ReturnValue']
        $audit.Add(@{time=[DateTimeOffset]::Now.ToString('o');method=$method;arguments=$values;return_value=$code})
        if ($code -ne 0) { throw "Input method $method returned $code. Result unknown; no retry." }
    } finally { if($null -ne $reply){$reply.Dispose()}; $inputArgs.Dispose() }
}
function Check-Gate {
    if ($timer.Elapsed.TotalSeconds -gt 90) { throw 'Probe time budget exhausted.' }
    if (Test-Path -LiteralPath $pausePath) { throw 'Input paused; no device call sent.' }
    $vm.Get()
    if ([string]$vm['ElementName'] -cne 'ACMA' -or [int]$vm['EnabledState'] -ne 2) { throw 'Target identity/state changed.' }
}
function Move-To([int]$x,[int]$y) {
    Check-Gate
    Call-Device $mouse 'SetAbsolutePosition' @{HorizontalPosition=$x;VerticalPosition=$y}
}
function Button-Down([int]$button) {
    Check-Gate
    $heldButtons.Add($button)
    Call-Device $mouse 'SetButtonState' @{ButtonIndex=[uint32]$button;IsDown=$true}
}
function Button-Up([int]$button) {
    Call-Device $mouse 'SetButtonState' @{ButtonIndex=[uint32]$button;IsDown=$false}
    $null=$heldButtons.Remove($button)
}
try {
    $vm = Get-CimInstance -Namespace root/virtualization/v2 -ClassName Msvm_ComputerSystem -Filter "Name='$($plan.vm_id)'"
    if ($null -eq $vm -or $vm.ElementName -cne 'ACMA' -or [int]$vm.EnabledState -ne 2) { throw 'Target identity/state mismatch.' }
    # Use native ManagementObject so method calls never fall back to host keys.
    $scope = [Management.ManagementScope]::new('\\.\root\virtualization\v2')
    $vm = [Management.ManagementObject]::new($scope,
        [Management.ManagementPath]::new("Msvm_ComputerSystem.CreationClassName='Msvm_ComputerSystem',Name='$($plan.vm_id)'"),$null)
    $vm.Get()
    foreach ($spec in @(@('Msvm_Keyboard','keyboard'),@('Msvm_SyntheticMouse','mouse'))) {
        $collection = $vm.GetRelated($spec[0])
        try {
            $items=@($collection)
            if($items.Count -ne 1){throw "Expected one $($spec[0])"}
            Set-Variable -Name $spec[1] -Value $items[0]
        } finally { $collection.Dispose() }
    }
    $heads=@(Get-CimInstance -Namespace root/virtualization/v2 -ClassName Msvm_VideoHead | Where-Object { $_.SystemName -eq $plan.vm_id -and $_.EnabledState -eq 2 })
    if ($heads.Count -ne 1 -or $heads[0].CurrentHorizontalResolution -ne 1024 -or $heads[0].CurrentVerticalResolution -ne 768) { throw 'Display no longer matches tested baseline.' }
    $index=0
    foreach($a in $actions){
        $audit.Add(@{action_index=$index;op=$a.op;phase='created';time=[DateTimeOffset]::Now.ToString('o')})
        if($a.op -notin @('capture','pause','resume','wait')) { Check-Gate }
        switch($a.op){
            'move' { Move-To $a.x $a.y; $mouse.Get(); $audit.Add(@{observed_pointer_x=$mouse['HorizontalPosition'];observed_pointer_y=$mouse['VerticalPosition']}) }
            'click' {
                Move-To $a.x $a.y
                for($i=0;$i -lt $a.count;$i++){Button-Down $a.button;Start-Sleep -Milliseconds 70;Button-Up $a.button;Start-Sleep -Milliseconds 90}
            }
            'drag' {
                Move-To $a.x $a.y;Button-Down 1
                try{for($i=1;$i -le 20;$i++){
                    Move-To ([int]($a.x+($a.to_x-$a.x)*$i/20)) ([int]($a.y+($a.to_y-$a.y)*$i/20))
                    if($a.PSObject.Properties['interrupt_after_step'] -and $i -eq $a.interrupt_after_step){
                        Set-Content -LiteralPath $pausePath -Value 'P0 drag fault injection' -Encoding UTF8
                        $audit.Add(@{fault_injected='pause_during_real_drag';step=$i})
                    }
                    Start-Sleep -Milliseconds 40
                }}
                finally{Button-Up 1}
            }
            'scroll' {Call-Device $mouse 'SetScrollPosition' @{ScrollPositionDelta=[int]$a.delta}}
            'text' {
                Call-Device $keyboard 'TypeText' @{AsciiText=[string]$a.text}
                # ReturnValue=0 means accepted; the guest consumes queued key
                # events later. Allow bounded delivery time before observing.
                Start-Sleep -Milliseconds ([Math]::Min(25000, 300 + $a.text.Length * 100))
            }
            'key' {Call-Device $keyboard 'TypeKey' @{KeyCode=[uint32]$a.code}}
            'chord' {
                try{
                    foreach($code in $a.codes){Check-Gate;$heldKeys.Add([int]$code);Call-Device $keyboard 'PressKey' @{KeyCode=[uint32]$code}}
                } finally {
                    for($i=$heldKeys.Count-1;$i -ge 0;$i--){$code=$heldKeys[$i];Call-Device $keyboard 'ReleaseKey' @{KeyCode=[uint32]$code};$heldKeys.RemoveAt($i)}
                }
            }
            'wait' {Start-Sleep -Milliseconds $a.ms}
            'capture' { & (Join-Path $PSScriptRoot 'capture_hyperv.ps1') }
            'pause' {Set-Content -LiteralPath $pausePath -Value 'P0 test pause' -Encoding UTF8}
            'resume' {if(Test-Path -LiteralPath $pausePath){Remove-Item -LiteralPath $pausePath}}
        }
        $audit.Add(@{action_index=$index;op=$a.op;phase='completed';time=[DateTimeOffset]::Now.ToString('o')})
        $index++
    }
    $state='completed'
} catch {
    $state=if($_.Exception.Message -eq 'Input paused; no device call sent.'){'paused'}else{'failed_or_unknown'}
    $failure=($_|Out-String);Write-Output $failure
}
finally{
    foreach($code in @($heldKeys)){try{Call-Device $keyboard 'ReleaseKey' @{KeyCode=[uint32]$code}}catch{$audit.Add(@{cleanup_error="key $code"})}}
    foreach($button in @($heldButtons)){try{Call-Device $mouse 'SetButtonState' @{ButtonIndex=[uint32]$button;IsDown=$false}}catch{$audit.Add(@{cleanup_error="button $button"})}}
    if($null -ne $mouse){
        foreach($button in @(1,2)){
            $q=$null;$reply=$null
            try{
                $q=$mouse.GetMethodParameters('GetButtonState');$q['ButtonIndex']=[uint32]$button
                $reply=$mouse.InvokeMethod('GetButtonState',$q,$null)
                $audit.Add(@{button_readback=$button;is_down=$reply['IsDown'];return_value=$reply['ReturnValue']})
            }catch{$audit.Add(@{button_readback_error=$button})}
            finally{if($null -ne $reply){$reply.Dispose()};if($null -ne $q){$q.Dispose()}}
        }
    }
    foreach($device in @($keyboard,$mouse,$vm)){if($null -ne $device -and $device -is [IDisposable]){$device.Dispose()}}
    $mutex.ReleaseMutex();$mutex.Dispose()
    $report=@{recorded_at=[DateTimeOffset]::Now.ToString('o');vm_id=$plan.vm_id;vm_name='ACMA';state=$state;error=$failure;actions=$audit.ToArray();plan_path=$fullPlan;scope='P0 fixed-target probe, not a production controller';p0_accepted=$false}
    $report|ConvertTo-Json -Depth 9|Set-Content -LiteralPath ([IO.Path]::ChangeExtension($fullPlan,'.result.json')) -Encoding UTF8
}
