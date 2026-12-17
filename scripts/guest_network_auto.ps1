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
    # Early maintenance failures (e.g. reading binding.json) used to leave a stale last-result.json;
    # persist them atomically too, only in maintenance mode when the folder and helpers exist.
    if (-not $Install -and -not $DiagnoseOnly -and $directory -and
        (Get-Command Write-JsonAtomic -ErrorAction SilentlyContinue) -and (Test-Path -LiteralPath $directory)) {
        try { Write-JsonAtomic (Join-Path $directory 'last-result.json') $failure }
        catch { Write-Output ('Unable to save maintenance receipt: ' + $_.Exception.Message) }
    }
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
# The maintenance receipt exists from startup so any early failure keeps phase/line.
$record = @{time=[DateTimeOffset]::Now.ToString('o'); completed=$false; desktop_input=$false; phase=$phase}

function Write-JsonAtomic([string]$Path, $Value, [int]$Depth = 8) {
    # Atomic write: temp file in the same folder, then replace (no truncated JSON for readers).
    $text = ($Value | ConvertTo-Json -Depth $Depth)
    $target = [IO.Path]::GetFullPath($Path)
    $folder = [IO.Path]::GetDirectoryName($target)
    $temp = Join-Path $folder ('.{0}.{1}.tmp' -f [IO.Path]::GetFileName($target), [guid]::NewGuid().ToString('N'))
    [IO.File]::WriteAllText($temp, $text, $utf8)
    try {
        if (Test-Path -LiteralPath $target) { [IO.File]::Replace($temp, $target, [System.Management.Automation.Language.NullString]::Value) }
        else { [IO.File]::Move($temp, $target) }
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
    }
}

function Sha256Hex([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($Bytes)).Replace('-', '') } finally { $sha.Dispose() }
}
function Read-JsonFile([string]$Path, [string]$Phase) {
    # Read errors carry a path LABEL, length, blank/parse state, phase and the exception CLASS.
    # Never echo file content (no head preview) and never echo the parser message: ConvertFrom-Json
    # messages can quote the offending input.
    $full = [IO.Path]::GetFullPath($Path)
    if (-not (Test-Path -LiteralPath $full)) {
        throw ('JSON file missing: label={0} (phase={1})' -f (Split-Path -Leaf $full), $Phase)
    }
    $raw = [IO.File]::ReadAllText($full)
    $length = $raw.Length
    $trimmed = $raw.Trim([char]0xFEFF, ' ', [char]9, [char]13, [char]10)
    if (-not $trimmed) {
        throw ('JSON file blank: label={0} (characters={1}, phase={2}, snapshot_invalid=true)' -f (Split-Path -Leaf $full), $length, $Phase)
    }
    try { return ($raw | ConvertFrom-Json) }
    catch {
        throw ('JSON file unparseable: label={0} (characters={1}, phase={2}, exception={3}, snapshot_invalid=true)' -f (Split-Path -Leaf $full), $length, $Phase, $_.Exception.GetType().Name)
    }
}

function Test-JsonFileState([string]$Path) {
    # Read-only metadata only: label/length/blank/parses/error class. No content, no parser message.
    $full = [IO.Path]::GetFullPath($Path)
    $state = @{label=(Split-Path -Leaf $full); exists=(Test-Path -LiteralPath $full); characters=$null;
        blank=$null; parses=$false; error_type=$null}
    if (-not $state.exists) { return $state }
    $raw = [IO.File]::ReadAllText($full)
    $state.characters = $raw.Length
    $trimmed = $raw.Trim([char]0xFEFF, ' ', [char]9, [char]13, [char]10)
    $state.blank = -not $trimmed
    if (-not $state.blank) {
        try {
            $null = $raw | ConvertFrom-Json
            $state.parses = $true
        } catch { $state.error_type = $_.Exception.GetType().Name }
    }
    return $state
}$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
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
$binding = Read-JsonFile (Join-Path $transport 'binding.json') 'guest_binding'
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

$pinnedKeyFingerprint = '0000000000000000000000000000000000000000000000000000000000000000'
function Get-KeyFingerprint([string]$Line) {
    # SHA256 over "<type> <blob>" only: the pin is a hash, no key material is logged.
    $parts = @($Line -split '\s+')
    $index = -1
    for ($i = 0; $i -lt $parts.Count; $i++) {
        if ($parts[$i] -in @('ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256')) { $index = $i; break }
    }
    if ($index -lt 0 -or $parts.Count -le ($index + 1)) { throw 'Dedicated key shape differs.' }
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($parts[$index] + ' ' + $parts[$index + 1]))).Replace('-', '') }
    finally { $sha.Dispose() }
}
function Get-ExactKeyLine([string]$Line) {
    # Rebuild the installer's exact line and compare: options, escaped forced command, key, marker.
    $parts = @($Line.TrimEnd() -split '\s+')
    $index = -1
    for ($i = 0; $i -lt $parts.Count; $i++) {
        if ($parts[$i] -in @('ssh-ed25519','ssh-rsa','ecdsa-sha2-nistp256')) { $index = $i; break }
    }
    if ($index -lt 1 -or $parts.Count -le ($index + 1)) { throw 'Dedicated key shape differs.' }
    $options = ($parts[0..($index - 1)] -join ' ')
    $from = [regex]::Match($options, 'from="([0-9.]+)"')
    if (-not $from.Success) { throw 'Dedicated key source missing.' }
    $forced = (Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe') +
        ' -NoProfile -ExecutionPolicy RemoteSigned -File "' + (Join-Path $transport 'ssh-entry.ps1') + '"'
    $expected = 'restrict,from="' + $from.Groups[1].Value + '",command="' +
        $forced.Replace('\', '\\').Replace('"', '\"') + '"'
    if ($options -cne $expected) { throw 'Forced command differs from the pinned template.' }
    $expectedLine = $expected + ' ' + $parts[$index] + ' ' + $parts[$index + 1] + ' acma-example-controller'
    if ($Line.TrimEnd() -cne $expectedLine) { throw 'Dedicated key line differs from the pinned template.' }
    return $Line.TrimEnd()
}
function Repair-NetworkBinding([string]$Reason) {
    # Verified rebuild of a missing/invalid binding.json. Only live, independently checkable
    # evidence is used; the invalid bytes are kept verbatim and the write is atomic.
    $mutex = [Threading.Mutex]::new($false, ('Local\ACMA-NetworkAuto-' + $binding.vm_id))
    if (-not $mutex.WaitOne(0)) { $mutex.Dispose(); throw 'Another maintenance instance holds the network binding lock.' }
    try {
        if ($binding.vm_id -cne '00000000-0000-0000-0000-000000000001') { throw 'Transport binding VM differs from the pin.' }
        $original = [IO.File]::ReadAllText($authorized)
        $line = Get-ExactKeyLine (Get-KeyLine $original)
        if ((Get-KeyFingerprint $line) -cne $pinnedKeyFingerprint) { throw 'Dedicated key fingerprint differs from the pin.' }
        $network = Get-Network ''
        # The verified key still names the previous host until both writes succeed.
        $priorHost = [regex]::Match($line, 'from="([0-9.]+)"').Groups[1].Value
        $config = @{vm_id=$binding.vm_id; adapter_guid=$network.adapter_guid;
            key_template_hash=(Get-KeyTemplateHash $line); last_host=$priorHost; service_attempt_boot=''}
        $shaBefore = $null; $backupLabel = $null
        if (Test-Path -LiteralPath $configPath) {
            $shaBefore = Sha256Hex ([IO.File]::ReadAllBytes($configPath))
            $backup = Join-Path $directory ('binding.invalid-' + (Get-Date -Format 'yyyyMMddTHHmmss') + '-' +
                [guid]::NewGuid().ToString('N').Substring(0, 8) + '.json')
            $temp = Join-Path $directory ('.binding.repair.' + [guid]::NewGuid().ToString('N') + '.tmp')
            [IO.File]::WriteAllText($temp, ($config | ConvertTo-Json -Depth 8), $utf8)
            try {
                $stillBad = $true
                try { $null = [IO.File]::ReadAllText($configPath) | ConvertFrom-Json; $stillBad = $false } catch { $stillBad = $true }
                if (-not $stillBad) { throw 'Binding became valid before repair; refused.' }
                if ((Sha256Hex ([IO.File]::ReadAllBytes($configPath))) -ne $shaBefore) { throw 'Binding changed before repair; refused.' }
                [IO.File]::Replace($temp, $configPath, $backup)
            } finally {
                if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
            }
            $backupLabel = Split-Path -Leaf $backup
        } else {
            Write-JsonAtomic $configPath $config
        }
        $readback = $null
        try { $readback = [IO.File]::ReadAllText($configPath) | ConvertFrom-Json }
        catch {
            $record.repair=@{reason=$Reason; backup=$backupLabel; sha256_before=$shaBefore; readback='failed';
                error=$_.Exception.GetType().Name; written_unverified=$true}
            throw ('Rebuilt binding readback failed; do not retry: ' + $_.Exception.GetType().Name)
        }
        if ([string]$readback.vm_id -cne $binding.vm_id -or [string]$readback.adapter_guid -cne $network.adapter_guid -or
            [string]$readback.key_template_hash -cne $config.key_template_hash -or [string]$readback.last_host -cne $priorHost) {
            $record.repair=@{reason=$Reason; backup=$backupLabel; sha256_before=$shaBefore; readback='differs'; written_unverified=$true}
            throw 'Rebuilt binding readback differs; do not retry.'
        }
        $record.repair=@{reason=$Reason; backup=$backupLabel; sha256_before=$shaBefore; readback='ok';
            sha256_after=(Sha256Hex ([IO.File]::ReadAllBytes($configPath)))}
        return $config
    } finally { $mutex.ReleaseMutex(); $mutex.Dispose() }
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
    try {
        $info=Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop
        $diagnostic.task_last_run=@{last=$info.LastRunTime.ToString('o'); result=$info.LastTaskResult;
            missed=$info.NumberOfMissedRuns}
    } catch { $diagnostic.errors += @{probe='task_info';error=$_.Exception.Message} }
    $diagnostic.config_exists=Test-Path -LiteralPath $configPath
    # Read-only: identify which file fails JSON parsing (length/parses/hash only, no content).
    $bindingCandidates = @()
    if ($transport) { $bindingCandidates += (Join-Path $transport 'binding.json') }
    if ($configPath) { $bindingCandidates += $configPath }
    if ($directory) { $bindingCandidates += (Join-Path $directory 'last-result.json') }
    $diagnostic.json_files = @(foreach ($candidate in $bindingCandidates) {
        try { Test-JsonFileState $candidate }
        catch { $diagnostic.errors += @{probe='json_files';label=(Split-Path -Leaf $candidate);error=$_.Exception.Message} }
    })
    # Read-only: which version of the installed script is deployed (does it record phase/line/sshd_status).
    if ($transport -and (Test-Path -LiteralPath (Join-Path $transport 'network-auto.ps1'))) {
        $installed = Join-Path $transport 'network-auto.ps1'
        $text=[IO.File]::ReadAllText($installed)
        $sha=[Security.Cryptography.SHA256]::Create()
        try { $digest=[BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($text))).Replace('-','') } finally { $sha.Dispose() }
        $diagnostic.installed_script=@{label='network-auto.ps1'; characters=$text.Length; sha256=$digest;
            records_phase=$text.Contains('record.phase = $phase');
            records_sshd_status=$text.Contains('sshd_status');
            atomic_writes=$text.Contains('function Write-JsonAtomic')}
    }
    $last=Join-Path $directory 'last-result.json'
    if(Test-Path -LiteralPath $last){
        try{$diagnostic.previous_result=Read-JsonFile $last 'read_only_diagnosis'}
        catch{$diagnostic.errors += @{probe='previous_result';error=$_.Exception.Message}}
    }
    Publish-RunReport $diagnostic
    exit 0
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

if ($Install) {
    $phase = 'install_preconditions'
    if ($env:USERNAME -cne 'guestuser') { throw 'Install once from the guestuser administrator desktop.' }
    $record.update_state = Get-AcmaUpdateState
    if ($record.update_state.active) { throw 'Windows update active; installation left unchanged.' }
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
    Write-JsonAtomic $configPath $config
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
    $record.update_state = Get-AcmaUpdateState
    if ($record.update_state.active) { throw 'Windows update active; no repair attempted.' }
    $config = $null
    $repairReason = $null
    try { $config = Read-JsonFile $configPath 'maintain_network' }
    catch {
        $repairReason = $(if (Test-Path -LiteralPath $configPath) { 'binding_invalid' } else { 'binding_missing' })
        $record.previous_error = $_.Exception.Message
    }
    if ($null -eq $config) { $config = Repair-NetworkBinding $repairReason }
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
        Write-JsonAtomic $backup @{authorized_keys=$original; remote_address=$remote}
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
        Write-JsonAtomic $configPath $config
        Start-Service sshd # At most once per boot, no restart or timeout resend.
    }
    Write-JsonAtomic $configPath $config
    $ping = [Net.NetworkInformation.Ping]::new()
    try { $null = $ping.Send($network.gateway, 500) } finally { $ping.Dispose() }
    $record.completed = $true; $record.guest_address=$network.address; $record.host_address=$network.gateway
    $record.sshd_status=[string](Get-Service sshd).Status
    if ($record.sshd_status -ne 'Running') { $record.completed=$false; $record.error='sshd not Running; start not repeated.' }
} catch { $record.error=$_.Exception.Message; $record.line=$_.InvocationInfo.ScriptLineNumber; $record.error_id=$_.FullyQualifiedErrorId; $record.position=$_.InvocationInfo.PositionMessage }
finally {
    $record.phase = $phase
    if (-not $record.ContainsKey('sshd_status')) {
        try { $record.sshd_status = [string](Get-Service sshd -ErrorAction SilentlyContinue).Status } catch { $record.sshd_status = 'unknown' }
    }
    if (Test-Path -LiteralPath $directory) { Write-JsonAtomic (Join-Path $directory 'last-result.json') $record }
    $json = $record | ConvertTo-Json -Depth 8
    if($Install){Publish-RunReport $record}else{Write-Output $json}
}
if (-not $record.completed) { exit 1 }
