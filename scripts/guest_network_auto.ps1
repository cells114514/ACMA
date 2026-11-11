# One-time: run in ACMA guest as guestuser administrator with -Install.
# Thereafter a fixed SYSTEM task maintains the single-host SSH source binding.
[CmdletBinding()]
param([switch]$Install, [switch]$DiagnoseOnly, [string]$RunId)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$utf8 = [Text.UTF8Encoding]::new($false)
$script:reportDirectory = Split-Path -Parent $PSCommandPath
$phase = 'startup'
if ($RunId -and $RunId -notmatch '^[a-f0-9]{32}$') { throw 'Invalid diagnostic run ID.' }
if (($Install -or $DiagnoseOnly) -and -not $RunId) { $RunId = [guid]::NewGuid().ToString('N') }
function Publish-RunReport($Record) {
    $json = $Record | ConvertTo-Json -Depth 8
    if ($RunId) {
        $reportPath = Join-Path $script:reportDirectory ('network-auto-report-' + $RunId + '.json')
        $stream = [IO.File]::Open($reportPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
        try { $bytes=$utf8.GetBytes($json); $stream.Write($bytes,0,$bytes.Length) } finally { $stream.Dispose() }
    }
    Write-Output $json
}
trap {
    $failure = @{completed=$false; phase=$phase; error=$_.Exception.Message;
        error_id=$_.FullyQualifiedErrorId; line=$_.InvocationInfo.ScriptLineNumber;
        position=$_.InvocationInfo.PositionMessage; mode=$(if($DiagnoseOnly){'diagnose_only'}elseif($Install){'install'}else{'maintain'});
        time=[DateTimeOffset]::Now.ToString('o')}
    try { Publish-RunReport $failure } catch { Write-Output ('Unable to save report: '+$_.Exception.Message) }
    Write-Output ($failure | ConvertTo-Json -Depth 5)
    exit 1
}
if ($Install -and $DiagnoseOnly) { throw 'Choose install or read-only diagnosis.' }
$transport = Join-Path $env:ProgramFiles 'ACMA\transport'
$directory = Join-Path $env:ProgramData 'ACMA-P1\network-auto'
$configPath = Join-Path $directory 'binding.json'
$destination = Join-Path $transport 'network-auto.ps1'
$authorized = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
$taskName = 'ACMA-NetworkBinding'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($env:COMPUTERNAME -cne 'ACMA-GUEST') { throw 'This installer only runs in the pinned ACMA guest.' }
if (($Install -or $DiagnoseOnly) -and -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $phase = 'elevation'
    $modeArgument = $(if($DiagnoseOnly){' -DiagnoseOnly'}else{' -Install'})
    $arguments = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + $PSCommandPath + '"' + $modeArgument + ' -RunId ' + $RunId
    $process = Start-Process -FilePath (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $arguments -Verb RunAs -WindowStyle Hidden -Wait -PassThru
    $reportPath = Join-Path (Split-Path -Parent $PSCommandPath) ('network-auto-report-' + $RunId + '.json')
    if (Test-Path -LiteralPath $reportPath) {
        Write-Output ([IO.File]::ReadAllText($reportPath))
        Write-Output ('Report: ' + $reportPath)
    } else {
        Write-Output ('Child exit code: ' + $process.ExitCode + '; no report returned. Installation state is unconfirmed.')
    }
    exit $process.ExitCode
}
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Network task requires its registered SYSTEM identity.' }
$phase = 'guest_binding'
$binding = Get-Content -LiteralPath (Join-Path $transport 'binding.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($binding.vm_id -cne '00000000-0000-0000-0000-000000000001' -or $binding.computer -cne $env:COMPUTERNAME -or
    ($identity.User.Value -ne 'S-1-5-18' -and $identity.User.Value -cne $binding.user_sid)) { throw 'Pinned guest/user differs.' }

function Get-KeyLine([string]$Content) {
    $lines = @($Content -split '\r?\n' | Where-Object { $_ -match ' acma-example-controller\s*$' })
    if ($lines.Count -ne 1 -or $lines[0] -notmatch '^restrict,from="[0-9.]+",command="' -or
        $lines[0] -notmatch 'ssh-entry\.ps1' -or $lines[0] -notmatch ' ssh-ed25519 ') { throw 'Dedicated forced key differs.' }
    return $lines[0]
}
function Get-KeyTemplateHash([string]$Line) {
    $normalized = [regex]::Replace($Line, 'from="[0-9.]+"', 'from="<gateway>"')
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($normalized))).Replace('-', '') }
    finally { $sha.Dispose() }
}
function Get-Network([string]$Guid) {
    if ($Guid) {
        $adapters = @(Get-NetAdapter | Where-Object { [string]$_.InterfaceGuid -eq $Guid -and $_.Status -eq 'Up' })
        if ($adapters.Count -ne 1) { throw 'Pinned network adapter is unavailable.' }
        $index = $adapters[0].ifIndex
    } else {
        $indices = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' |
            Where-Object { $_.NextHop -ne '0.0.0.0' } | Select-Object -ExpandProperty InterfaceIndex -Unique)
        if ($indices.Count -ne 1) { throw 'Default gateway adapter is ambiguous; no automatic selection.' }
        $index = $indices[0]
        $adapters = @(Get-NetAdapter | Where-Object ifIndex -eq $index)
    }
    $routes = @(Get-NetRoute -AddressFamily IPv4 -InterfaceIndex $index -DestinationPrefix '0.0.0.0/0' |
        Select-Object -ExpandProperty NextHop -Unique)
    $addresses = @(Get-NetIPAddress -InterfaceIndex $index -AddressFamily IPv4 |
        Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '169.254.*' })
    if ($routes.Count -ne 1 -or $addresses.Count -ne 1) { throw 'One IPv4/gateway pair is required.' }
    $gateway = [Net.IPAddress]::Parse($routes[0]); $local = [Net.IPAddress]::Parse($addresses[0].IPAddress)
    $g = $gateway.GetAddressBytes(); $a = $local.GetAddressBytes(); $prefix = [int]$addresses[0].PrefixLength
    $private = ($g[0] -eq 10 -or ($g[0] -eq 172 -and $g[1] -ge 16 -and $g[1] -le 31) -or ($g[0] -eq 192 -and $g[1] -eq 168))
    if (-not $private -or $gateway.Equals($local) -or $prefix -lt 8 -or $prefix -gt 30) { throw 'Invalid private host gateway.' }
    for ($i=0; $i -lt 4; $i++) {
        $bits = [Math]::Min([Math]::Max($prefix - $i*8, 0), 8); $mask = [int](256 - [Math]::Pow(2, 8-$bits))
        if (($g[$i] -band $mask) -ne ($a[$i] -band $mask)) { throw 'Gateway is outside the pinned local subnet.' }
    }
    return @{gateway=$gateway.ToString(); address=$local.ToString(); adapter_guid=[string]$adapters[0].InterfaceGuid}
}

if ($DiagnoseOnly) {
    $phase = 'read_only_diagnosis'
    $diagnostic = @{completed=$true; mode='diagnose_only'; phase=$phase;
        computer=$env:COMPUTERNAME; time=[DateTimeOffset]::Now.ToString('o'); errors=@();
        installs_task=$false; changes_firewall=$false; starts_service=$false}
    try { $diagnostic.network=Get-Network '' } catch { $diagnostic.errors += @{probe='network';error=$_.Exception.Message;line=$_.InvocationInfo.ScriptLineNumber} }
    try { $diagnostic.service=Get-Service sshd | Select-Object Name,Status,StartType } catch { $diagnostic.errors += @{probe='sshd';error=$_.Exception.Message} }
    $diagnostic.update_processes=@(Get-Process SetupHost,TiWorker,MoUsoCoreWorker -ErrorAction SilentlyContinue | Select-Object ProcessName,Id)
    try {
        $line=Get-KeyLine ([IO.File]::ReadAllText($authorized))
        $diagnostic.key_source=[regex]::Match($line,'from="([0-9.]+)"').Groups[1].Value
        $diagnostic.key_template_hash=Get-KeyTemplateHash $line
    } catch { $diagnostic.errors += @{probe='dedicated_key';error=$_.Exception.Message} }
    try {
        $rule=Get-NetFirewallRule -Name 'ACMA-P1-SSH-Host'
        $diagnostic.firewall=@{rule=($rule | Select-Object Name,Direction,Action,Enabled);
            ports=@($rule | Get-NetFirewallPortFilter | Select-Object Protocol,LocalPort);
            sources=@(($rule | Get-NetFirewallAddressFilter).RemoteAddress)}
    } catch { $diagnostic.errors += @{probe='firewall';error=$_.Exception.Message} }
    $existing=Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    $diagnostic.task_exists=($null -ne $existing)
    if($existing){$diagnostic.task_state=[string]$existing.State}
    $diagnostic.config_exists=Test-Path -LiteralPath $configPath
    $last=Join-Path $directory 'last-result.json'
    if(Test-Path -LiteralPath $last){
        try{$diagnostic.previous_result=Get-Content -LiteralPath $last -Raw -Encoding UTF8 | ConvertFrom-Json}
        catch{$diagnostic.errors += @{probe='previous_result';error=$_.Exception.Message}}
    }
    Publish-RunReport $diagnostic
    exit 0
}

if ($Install) {
    $phase = 'install_preconditions'
    if ($env:USERNAME -cne 'guestuser') { throw 'Install once from the guestuser administrator desktop.' }
    if (@(Get-Process SetupHost,TiWorker,MoUsoCoreWorker -ErrorAction SilentlyContinue).Count) { throw 'Windows update active; installation left unchanged.' }
    $phase = 'network_discovery'
    $network = Get-Network ''
    $phase = 'key_and_task_validation'
    $line = Get-KeyLine ([IO.File]::ReadAllText($authorized))
    $source = [regex]::Match($line, 'from="([0-9.]+)"').Groups[1].Value
    $expectedArguments = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "' + $destination + '"'
    $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($existing -and (@($existing.Actions).Count -ne 1 -or $existing.Actions[0].Arguments -cne $expectedArguments -or
        $existing.Principal.UserId -notin @('SYSTEM', 'S-1-5-18'))) { throw 'Existing task differs; not replacing it.' }
    if ($existing -and $existing.State -eq 'Running') { throw 'Existing network task is running; installation stopped.' }
    $phase = 'protect_configuration_directory'
    [IO.Directory]::CreateDirectory($directory) | Out-Null
    foreach ($checkedPath in @($directory, $authorized, $transport)) {
        if ((Get-Item -LiteralPath $checkedPath).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Reparse network configuration path refused.' }
    }
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($sid in 'S-1-5-18','S-1-5-32-544') {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            [Security.Principal.SecurityIdentifier]::new($sid), 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
    }
    Set-Acl -LiteralPath $directory -AclObject $acl
    $phase = 'write_configuration'
    $config = @{vm_id=$binding.vm_id; adapter_guid=$network.adapter_guid; key_template_hash=(Get-KeyTemplateHash $line); last_host=$source; service_attempt_boot=''}
    [IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json), $utf8)
    if ([IO.Path]::GetFullPath($PSCommandPath) -cne [IO.Path]::GetFullPath($destination)) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $destination -Force
    }
    $action = New-ScheduledTaskAction -Execute (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') -Argument $expectedArguments
    $phase = 'register_task'
    $triggers = @((New-ScheduledTaskTrigger -AtStartup), (New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)))
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Seconds 30) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers -Settings $settings -User 'SYSTEM' -RunLevel Highest -Force | Out-Null
}

$phase = 'maintain_network'
$record = @{time=[DateTimeOffset]::Now.ToString('o'); completed=$false; desktop_input=$false; phase=$phase}
try {
    if (@(Get-Process SetupHost,TiWorker,MoUsoCoreWorker -ErrorAction SilentlyContinue).Count) { throw 'Windows update active; no repair attempted.' }
    $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($config.vm_id -cne $binding.vm_id) { throw 'Network config VM mismatch.' }
    $network = Get-Network $config.adapter_guid
    $original = [IO.File]::ReadAllText($authorized); $line = Get-KeyLine $original
    if ((Get-KeyTemplateHash $line) -cne $config.key_template_hash) { throw 'Pinned key/forced command changed; refused.' }
    $source = [regex]::Match($line, 'from="([0-9.]+)"').Groups[1].Value
    if ($source -notin @($config.last_host, $network.gateway)) { throw 'Unexpected dedicated key source.' }
    $rule = Get-NetFirewallRule -Name 'ACMA-P1-SSH-Host'
    $ports = @($rule | Get-NetFirewallPortFilter); $remote = @(($rule | Get-NetFirewallAddressFilter).RemoteAddress)
    if ($rule.Direction -ne 'Inbound' -or $rule.Action -ne 'Allow' -or $rule.Enabled -ne 'True' -or
        $ports.Count -ne 1 -or $ports[0].LocalPort -ne '22' -or $ports[0].Protocol -notin @('TCP','6') -or
        $remote.Count -ne 1 -or $remote[0] -notin @($config.last_host, $network.gateway)) { throw 'Dedicated firewall rule differs.' }
    $replacement = $original.Replace($line, $line.Replace(('from="'+$source+'"'), ('from="'+$network.gateway+'"')))
    if ($replacement -cne $original -or $remote[0] -ne $network.gateway) {
        $backup = Join-Path $directory ('before-' + [guid]::NewGuid().ToString('N') + '.json')
        [IO.File]::WriteAllText($backup, (@{authorized_keys=$original; remote_address=$remote} | ConvertTo-Json), $utf8)
        if ([IO.File]::ReadAllText($authorized) -cne $original) { throw 'Key file changed during repair.' }
        [IO.File]::WriteAllText($authorized, $replacement, $utf8)
        $rule | Set-NetFirewallRule -RemoteAddress $network.gateway | Out-Null
    }
    if ([IO.File]::ReadAllText($authorized) -cne $replacement -or
        @((Get-NetFirewallRule -Name 'ACMA-P1-SSH-Host' | Get-NetFirewallAddressFilter).RemoteAddress)[0] -ne $network.gateway) { throw 'Network binding readback differs.' }
    $config.last_host = $network.gateway
    $service = Get-Service sshd
    $boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('o')
    if ($service.Status -eq 'Stopped' -and $config.service_attempt_boot -ne $boot -and
        -not @(Get-Process sshd -ErrorAction SilentlyContinue).Count) {
        $config.service_attempt_boot = $boot
        [IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json), $utf8)
        Start-Service sshd # At most once per boot, no restart or timeout resend.
    }
    [IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json), $utf8)
    $ping = [Net.NetworkInformation.Ping]::new()
    try { $null = $ping.Send($network.gateway, 500) } finally { $ping.Dispose() }
    $record.completed = $true; $record.guest_address=$network.address; $record.host_address=$network.gateway
    $record.sshd_status=[string](Get-Service sshd).Status
    if ($record.sshd_status -ne 'Running') { $record.completed=$false; $record.error='sshd not Running; start not repeated.' }
} catch { $record.error=$_.Exception.Message; $record.line=$_.InvocationInfo.ScriptLineNumber; $record.error_id=$_.FullyQualifiedErrorId; $record.position=$_.InvocationInfo.PositionMessage }
finally {
    $json = $record | ConvertTo-Json
    if (Test-Path -LiteralPath $directory) { [IO.File]::WriteAllText((Join-Path $directory 'last-result.json'), $json, $utf8) }
    if($Install){Publish-RunReport $record}else{Write-Output $json}
}
if (-not $record.completed) { exit 1 }
