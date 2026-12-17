# ACMA-owned installer; fixed Driver version, no upstream installation scripts.
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$utf8=[Text.UTF8Encoding]::new($false)
$setup=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'setup.json') -Raw -Encoding UTF8|ConvertFrom-Json
if($setup.id -notmatch '^[a-f0-9]{32}$'){throw 'Invalid installation id'}
$journal=Join-Path $PSScriptRoot ('result-'+$setup.id+'.json')
if(Test-Path -LiteralPath $journal){throw 'Prior installation result exists; inspect it instead of running again'}
$report=@{id=$setup.id;vm_id=$setup.binding.vm_id;completed=$false;phase='preconditions'}
function Protect-Directory([string]$Path,[string]$ReadSid){
    [IO.Directory]::CreateDirectory($Path)|Out-Null
    if((Get-Item -LiteralPath $Path).Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Reparse destination refused'}
    $acl=[Security.AccessControl.DirectorySecurity]::new();$acl.SetAccessRuleProtection($true,$false)
    foreach($sid in 'S-1-5-18','S-1-5-32-544'){$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($sid),'FullControl','ContainerInherit,ObjectInherit','None','Allow'))}
    if($ReadSid){$acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($ReadSid),'ReadAndExecute','ContainerInherit,ObjectInherit','None','Allow'))}
    Set-Acl -LiteralPath $Path -AclObject $acl
}
function Get-AcmaUpdateState {
    # IsBusy is the Windows Update Agent installation/uninstallation signal.
    # MoUsoCoreWorker can remain alive while idle; its presence is diagnostic only.
    $installer = $null
    try {
        try {
            $installer = New-Object -ComObject Microsoft.Update.Installer -ErrorAction Stop
            $busy = $installer.IsBusy
        } catch {
            $busy = $null
        }
        if ($busy -isnot [bool]) {
            # A disabled update agent may expose no IsBusy value. Require
            # independent service evidence and no setup or servicing workers.
            $service = Get-CimInstance -ClassName Win32_Service -Filter "Name='wuauserv'" -ErrorAction Stop
            if ($service.StartMode -ne 'Disabled' -or $service.State -ne 'Stopped') {
                throw 'Windows Update status unavailable; maintenance deferred'
            }
            $workers = @(Get-Process -ErrorAction Stop | Where-Object ProcessName -in @('SetupHost','TiWorker','MoUsoCoreWorker'))
            $blocking = @($workers | Where-Object ProcessName -in @('SetupHost','TiWorker'))
            return @{
                active = ($blocking.Count -gt 0)
                wua_busy = $null
                service_disabled_and_stopped = $true
                processes = @($workers.ProcessName)
            }
        }
        $processes=@(Get-Process -Name SetupHost,TiWorker,MoUsoCoreWorker -ErrorAction SilentlyContinue)
        $servicing=@($processes|Where-Object ProcessName -eq 'TiWorker')
        $activeServicing=$false
        if($servicing.Count){
            $before=@{}
            foreach($p in $servicing){if($null -eq $p.CPU){throw 'Cannot inspect servicing activity; installation deferred'};$before[$p.Id]=[double]$p.CPU}
            Start-Sleep -Seconds 2
            foreach($p in @(Get-Process -Name TiWorker -ErrorAction SilentlyContinue)){
                if($null -eq $p.CPU){throw 'Cannot inspect servicing activity; installation deferred'}
                if(-not $before.ContainsKey($p.Id) -or ([double]$p.CPU-$before[$p.Id]) -gt 0.02){$activeServicing=$true}
            }
        }
        $sample=$installer.IsBusy
        if($sample -isnot [bool]){throw 'Windows Update status unavailable; maintenance deferred'}
        $busy=$busy -or $sample
        $setupActive=@($processes|Where-Object ProcessName -eq 'SetupHost').Count -gt 0
        return @{active=($busy -or $setupActive -or $activeServicing);wua_busy=$busy;setup_host=$setupActive;servicing_cpu_active=$activeServicing;processes=@($processes.ProcessName)}
    }finally{if($null -ne $installer -and [Runtime.InteropServices.Marshal]::IsComObject($installer)){[void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($installer)}}
}
try{
    $identity=[Security.Principal.WindowsIdentity]::GetCurrent()
    $principal=[Security.Principal.WindowsPrincipal]::new($identity)
    if(-not [Environment]::Is64BitProcess -or -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){throw 'Run the guest launcher as the configured local administrator'}
    if($env:COMPUTERNAME -cne $setup.binding.guest_computer -or $env:USERNAME -cne $setup.binding.guest_user){throw 'Guest computer/account differs from selected binding'}
    $report.update_state=Get-AcmaUpdateState
    if($report.update_state.active){throw 'Windows update installation/servicing is active; no installation performed'}
    $report.computer=$env:COMPUTERNAME;$report.user=$env:USERNAME;$report.user_sid=$identity.User.Value
    foreach($file in $setup.files.PSObject.Properties){
        if($file.Name -notin @('install.ps1','ssh-entry.ps1','command-worker.ps1','command-runner.cs','LICENSE.md','cua-driver.zip')){throw 'Unexpected installation asset'}
        if((Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $file.Name) -Algorithm SHA256).Hash.ToLowerInvariant() -cne $file.Value){throw ('Staged asset digest mismatch: '+$file.Name)}
    }
    if($setup.driver_sha256 -cne 'ffa58d88779ee219304b0c307f4cfa970fe822f830c6ecf9254eda5c29e22bf2' -or $setup.files.'cua-driver.zip' -cne '5edaa74d0afa1b55a9668dbc4f32736507bd2bd4d75b18ca1dc8881bb12402b5'){throw 'Unsupported driver package'}
    if ($setup.control_mac) {
        $links = @(Get-NetAdapter | Where-Object {
            $_.Status -eq 'Up' -and ($_.MacAddress -replace '-', '') -eq $setup.control_mac
        })
        if ($links.Count -ne 1 -or $setup.host_address -ne '192.168.250.1') { throw 'Control adapter mismatch' }
        $index = $links[0].ifIndex
        $addresses = @(Get-NetIPAddress -InterfaceIndex $index -AddressFamily IPv4 |
            Where-Object AddressState -eq 'Preferred')
        if ($addresses.Count -ne 1 -or $addresses[0].IPAddress -ne '192.168.250.2' -or
            $addresses[0].PrefixLength -ne 30 -or $addresses[0].PrefixOrigin -ne 'Manual' -or
            @(Get-NetRoute -InterfaceIndex $index -AddressFamily IPv4 |
                Where-Object DestinationPrefix -eq '0.0.0.0/0').Count) { throw 'Expected isolated static control link' }
        $maintenanceTask = Get-ScheduledTask -TaskName ACMA-NetworkBinding -ErrorAction SilentlyContinue
        if ($maintenanceTask -and $maintenanceTask.State -ne 'Disabled') { throw 'Dynamic network maintenance still enabled' }
    } else {
        $routes=@(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0'|Where-Object NextHop -eq $setup.host_address)
        if($routes.Count -ne 1){throw 'Expected host gateway not found'}
        $addresses=@(Get-NetIPAddress -InterfaceIndex $routes[0].InterfaceIndex -AddressFamily IPv4|Where-Object AddressState -eq 'Preferred')
        if($addresses.Count -ne 1){throw 'Guest IPv4 is ambiguous'}
    }
    $report.address=$addresses[0].IPAddress;$report.host_address=$setup.host_address
    $transport=Join-Path $env:ProgramFiles 'ACMA\transport'
    $driverDir=Join-Path $env:ProgramFiles 'ACMA\CuaDriver\0.38.0'
    $driver=Join-Path $driverDir 'cua-driver.exe'
    $bindingPath=Join-Path $transport 'binding.json'
    if(Test-Path -LiteralPath $bindingPath){
        $old=Get-Content -LiteralPath $bindingPath -Raw|ConvertFrom-Json
        if($old.vm_id -cne $setup.binding.vm_id -or $old.computer -cne $env:COMPUTERNAME -or $old.user_sid -cne $identity.User.Value -or $old.driver_sha256 -cne $setup.driver_sha256){throw 'Existing protected binding differs; not overwritten'}
    }
    $report.phase='driver'
    if(-not(Test-Path -LiteralPath $driver)){
        Protect-Directory $driverDir $identity.User.Value
        Expand-Archive -LiteralPath (Join-Path $PSScriptRoot 'cua-driver.zip') -DestinationPath $driverDir
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'LICENSE.md') -Destination $driverDir
    }
    if((Get-FileHash -LiteralPath $driver -Algorithm SHA256).Hash.ToLowerInvariant() -cne $setup.driver_sha256){throw 'Installed Driver digest differs'}
    $sig=Get-AuthenticodeSignature -LiteralPath $driver
    if($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike '*Cua AI, Inc.*'){throw 'Driver publisher signature not verified'}
    $report.driver_sha256=$setup.driver_sha256
    $report.phase='openssh'
    $cap=Get-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'
    $hadDefaultRule=$null -ne (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)
    if($cap.State -ne 'Installed'){
        $installed=Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'
        if($installed.RestartNeeded){throw 'OpenSSH requires a Windows restart; no automatic restart performed'}
        if((Get-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0').State -ne 'Installed'){throw 'OpenSSH installation incomplete'}
    }
    if(-not $hadDefaultRule){Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue|Disable-NetFirewallRule}
    $report.phase='bridge'
    Protect-Directory $transport $identity.User.Value
    $report.files=@{}
    foreach($name in 'ssh-entry.ps1','command-worker.ps1','command-runner.cs'){
        $target=Join-Path $transport $name
        if((Test-Path -LiteralPath $target) -and ((Get-Item -LiteralPath $target).Attributes -band [IO.FileAttributes]::ReparsePoint)){throw 'Reparse component refused'}
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $target -Force
        $hash=(Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant()
        if($hash -cne $setup.files.$name){throw 'Installed bridge readback mismatch'}
        $report.files[$name]=$hash
    }
    [IO.Directory]::CreateDirectory($setup.binding.guest_workspace)|Out-Null
    @{vm_id=$setup.binding.vm_id;computer=$env:COMPUTERNAME;user_sid=$identity.User.Value;driver=$driver;driver_sha256=$setup.driver_sha256;guest_workspace=$setup.binding.guest_workspace}|ConvertTo-Json|Set-Content -LiteralPath $bindingPath -Encoding UTF8
    $report.phase='ssh_configuration'
    $sshDir=Join-Path $env:ProgramData 'ssh';[IO.Directory]::CreateDirectory($sshDir)|Out-Null
    $keygen=Join-Path $env:WINDIR 'System32\OpenSSH\ssh-keygen.exe'
    $created=@()
    foreach($name in 'ssh_host_rsa_key','ssh_host_ecdsa_key','ssh_host_ed25519_key'){if(-not(Test-Path -LiteralPath (Join-Path $sshDir $name))){$created+=$name}}
    & $keygen -A|Out-Null
    if($LASTEXITCODE -ne 0){throw 'Host key generation failed'}
    foreach($name in $created){
        $path=Join-Path $sshDir $name
        & icacls.exe $path /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)'|Out-Null
        if($LASTEXITCODE -ne 0){throw 'Host key ACL setup failed'}
        & icacls.exe $path /setowner '*S-1-5-18'|Out-Null
        if($LASTEXITCODE -ne 0){throw 'Host key owner setup failed'}
        & icacls.exe $path /remove:g ('*'+$identity.User.Value)|Out-Null
        if($LASTEXITCODE -ne 0){throw 'Host key ACL cleanup failed'}
    }
    $sshd=Join-Path $env:WINDIR 'System32\OpenSSH\sshd.exe'
    $config=Join-Path $sshDir 'sshd_config'
    if(-not(Test-Path -LiteralPath $config)){Copy-Item -LiteralPath (Join-Path $env:WINDIR 'System32\OpenSSH\sshd_config_default') -Destination $config}
    $effective=(& $sshd -T -f $config -C ('user='+$env:USERNAME+',host='+$env:COMPUTERNAME+',addr='+$setup.host_address)) -join "`n"
    if($LASTEXITCODE -ne 0 -or $effective -notmatch '(?m)^pubkeyauthentication yes\s*$' -or $effective -notmatch '(?mi)^authorizedkeysfile .*administrators_authorized_keys' -or $effective -notmatch '(?m)^forcecommand none\s*$'){throw 'Existing sshd configuration incompatible; not changed'}
    $marker='acma-'+$setup.binding.vm_id.ToLowerInvariant()+'-controller'
    if($setup.public_key -notmatch ('^ssh-ed25519 [A-Za-z0-9+/=]+ '+[regex]::Escape($marker)+'$')){throw 'Unexpected dedicated public key'}
    $authorized=Join-Path $sshDir 'administrators_authorized_keys'
    $original=if(Test-Path -LiteralPath $authorized){[IO.File]::ReadAllText($authorized)}else{''}
    $forced=(Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe')+' -NoProfile -ExecutionPolicy RemoteSigned -File "'+(Join-Path $transport 'ssh-entry.ps1')+'"'
    # Legacy ACMA marker is allowed only for the exact same dedicated public key.
    $publicParts=($setup.public_key -split ' ')[0..1] -join ' '
    $lines=@($original -split '\r?\n');$matches=@($lines|Where-Object {$_ -match [regex]::Escape($publicParts)})
    if($matches.Count -gt 1){throw 'Duplicate dedicated keys; inspect before update'}
    $publicToUse=if($matches.Count -eq 1){$matches[0].Substring($matches[0].IndexOf($publicParts))}else{$setup.public_key}
    $line='restrict,from="'+$setup.host_address+'",command="'+$forced.Replace('\','\\').Replace('"','\"')+'" '+$publicToUse
    if($matches.Count -eq 1){$next=$original.Replace($matches[0],$line)}
    elseif($original -match [regex]::Escape($marker)){throw 'Dedicated key changed; refused'}
    else{$next=$original.TrimEnd()+"`r`n"+$line+"`r`n"}
    [IO.File]::WriteAllText((Join-Path $PSScriptRoot 'authorized.before'),$original,$utf8)
    [IO.File]::WriteAllText($authorized,$next,$utf8)
    if(-not $original){& icacls.exe $authorized /inheritance:r /grant:r '*S-1-5-18:(F)' '*S-1-5-32-544:(F)'|Out-Null;if($LASTEXITCODE -ne 0){throw 'Authorized key ACL failed'}}
    $rule=Get-NetFirewallRule -Name 'ACMA-P1-SSH-Host' -ErrorAction SilentlyContinue
    if($rule){
        $ports=@($rule|Get-NetFirewallPortFilter)
        if($rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow' -or $ports.Count -ne 1 -or $ports[0].LocalPort -ne '22'){throw 'Existing ACMA firewall rule differs'}
        $rule|Set-NetFirewallRule -RemoteAddress $setup.host_address -Enabled True|Out-Null
    }else{New-NetFirewallRule -Name 'ACMA-P1-SSH-Host' -DisplayName 'ACMA SSH from Hyper-V host' -Direction Inbound -Action Allow -Protocol TCP -LocalPort 22 -RemoteAddress $setup.host_address -Profile Any|Out-Null}
    Set-Service sshd -StartupType Automatic
    $service=Get-Service sshd
    if($service.Status -eq 'Stopped'){Start-Service sshd}elseif($service.Status -ne 'Running'){throw 'sshd transitioning; no repeated service start'}
    $report.phase='desktop_service'
    $env:DO_NOT_TRACK='1';$env:CUA_TELEMETRY='0'
    & $driver telemetry disable|Out-Null
    if($LASTEXITCODE -ne 0){throw 'Driver telemetry opt-out failed'}
    $task=Get-ScheduledTask -TaskName 'cua-driver-serve' -ErrorAction SilentlyContinue
    if($task){
        $taskSid=([Security.Principal.NTAccount]::new($task.Principal.UserId)).Translate([Security.Principal.SecurityIdentifier]).Value
        if($taskSid -cne $identity.User.Value){throw 'Existing Driver task belongs to another account'}
    }
    & $driver autostart enable|Out-Null
    if($LASTEXITCODE -ne 0){throw 'Driver interactive task registration failed'}
    $processes=@(Get-Process cua-driver -ErrorAction SilentlyContinue)
    if($processes.Count -gt 1){throw 'Multiple Driver daemons; no process stopped'}
    if($processes.Count -eq 0){& $driver autostart kick|Out-Null;if($LASTEXITCODE -ne 0){throw 'Driver interactive start unconfirmed'}}
    $report.phase='maintenance_task'
    $maintenance=Join-Path $env:ProgramFiles 'ACMA\maintenance'
    Protect-Directory $maintenance
    Protect-Directory (Join-Path $maintenance 'pending')
    $runner=Join-Path $maintenance 'run.ps1'
    [IO.File]::WriteAllText($runner,('$ErrorActionPreference=''Stop''; & '''+(Join-Path $maintenance 'pending\install.ps1')+''''),$utf8)
    $action=New-ScheduledTaskAction -Execute (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "'+$runner+'"')
    $taskPrincipal=New-ScheduledTaskPrincipal -UserId $identity.User.Value -LogonType Interactive -RunLevel Highest
    $settings=New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    $existingMaintenance=Get-ScheduledTask -TaskName 'ACMA-BridgeMaintenance' -ErrorAction SilentlyContinue
    if($existingMaintenance -and $existingMaintenance.Principal.UserId -notin @($identity.User.Value,$identity.Name,$env:USERNAME)){throw 'Existing maintenance task belongs to another account'}
    if($existingMaintenance){
        if(@($existingMaintenance.Actions).Count -ne 1 -or $existingMaintenance.Actions[0].Execute -ine $action.Execute -or $existingMaintenance.Actions[0].Arguments -cne $action.Arguments){throw 'Existing maintenance action differs; not overwritten'}
    }else{Register-ScheduledTask -TaskName 'ACMA-BridgeMaintenance' -Action $action -Principal $taskPrincipal -Settings $settings|Out-Null}
    # The normal guest account may request this fixed task, but cannot edit its
    # elevated action or protected package. Only host Copy-VMFile/admin can stage it.
    $scheduler=New-Object -ComObject Schedule.Service;$scheduler.Connect()
    $registered=$scheduler.GetFolder('\').GetTask('ACMA-BridgeMaintenance')
    $registered.SetSecurityDescriptor(('D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;GRGX;;;'+$identity.User.Value+')'),0)
    $report.maintenance_registered=$true
    $report.host_key=([IO.File]::ReadAllText((Join-Path $sshDir 'ssh_host_ed25519_key.pub'))).Trim()
    $report.completed=$true;$report.phase='installed'
}catch{$report.error=$_.Exception.Message.Substring(0,[Math]::Min(600,$_.Exception.Message.Length))}
finally{
    $report.finished_at=[DateTimeOffset]::Now.ToString('o')
    $json=$report|ConvertTo-Json -Depth 6 -Compress
    [IO.File]::WriteAllText($journal,$json,$utf8)
    # Hyper-V guest KVP is read out-of-band by the host; no private keys or passwords.
    $kvp='HKLM:\SOFTWARE\Microsoft\Virtual Machine\Guest'
    try{
        if(-not(Test-Path -LiteralPath $kvp)){New-Item -Path $kvp -Force|Out-Null}
        New-ItemProperty -Path $kvp -Name ('ACMA.BridgeSetup.'+$setup.id) -Value $json -PropertyType String -Force|Out-Null
    }catch{[Console]::Error.WriteLine('KVP receipt publication failed; local journal retained: '+$_.Exception.Message)}
    Write-Output $json
}
