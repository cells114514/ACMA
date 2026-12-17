# Relaunch only this workspace's idle console; never changes VM state.
#Requires -RunAsAdministrator
param([switch]$UpgradeCommands,[switch]$NoBrowser,[string]$ReceiptId)
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
$url='http://127.0.0.1:8766'
$serviceReceipt=$null
if($ReceiptId){
    if($ReceiptId -notmatch '^[a-f0-9]{32}$'){throw 'Invalid desktop service receipt id'}
    $receiptDirectory=Join-Path $root 'runtime\desktop-service'
    [IO.Directory]::CreateDirectory($receiptDirectory)|Out-Null
    $serviceReceipt=Join-Path $receiptDirectory ($ReceiptId+'.json')
    if(Test-Path -LiteralPath $serviceReceipt){throw 'Service request ID already exists; not replaying'}
}
$launchDirectory=Join-Path $root 'runtime\launch'
function Write-LaunchLog([string]$Message){
    [IO.Directory]::CreateDirectory($launchDirectory)|Out-Null
    $line='['+[DateTimeOffset]::Now.ToString('o')+'] '+$Message+[Environment]::NewLine
    [IO.File]::AppendAllText((Join-Path $launchDirectory 'console-admin.ps1.log'),$line,[Text.UTF8Encoding]::new($false))
}
function Write-ServiceState([hashtable]$Value){
    $target=Join-Path $launchDirectory 'console-admin-service.json'
    $temp=$target+'.tmp'
    [IO.File]::WriteAllText($temp,($Value|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temp -Destination $target -Force
}
function Write-ServiceReceipt([string]$State,[string]$Phase,[string]$Failure){
    if(-not $serviceReceipt){return}
    $value=@{id=$ReceiptId;state=$State;phase=$Phase;completed=($State -eq 'succeeded');error=$Failure;time=[DateTimeOffset]::Now.ToString('o')}
    $temp=$serviceReceipt+'.tmp'
    [IO.File]::WriteAllText($temp,($value|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temp -Destination $serviceReceipt -Force
}
$createdLaunchMutex=$false
$launchMutex=[Threading.Mutex]::new($true,'Local\ACMA-Console-Admin-8766',[ref]$createdLaunchMutex)
if(-not $createdLaunchMutex){
    $launchMutex.Dispose()
    Write-ServiceReceipt 'failed' 'launch_already_running' 'Another ACMA administrator launch is already running.'
    Write-LaunchLog 'refused duplicate administrator launch'
    exit 1
}
$upgradeJournal=$null
try {
    Write-ServiceReceipt 'running' 'checking_idle_service' ''
    Write-LaunchLog ('begin receipt='+([bool]$ReceiptId)+' upgrade='+([bool]$UpgradeCommands)+' elevated='+([bool](New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)))
    if($UpgradeCommands){
        $upgradeJournal=Join-Path $root 'runtime\command-upgrade-last.json'
        $upgrade=@{started_at=[DateTimeOffset]::Now.ToString('o');completed=$false;phase='checking_idle_service';error=$null}
        $upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8
    }
    $listener=Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue|Select-Object -First 1
    if($listener){
        $state=Invoke-RestMethod ($url+'/api/state') -TimeoutSec 5
        if($state.active_task){throw 'A task is active. Stop it in the console before relaunching.'}
        try{$install=Invoke-RestMethod ($url+'/api/vm/install') -TimeoutSec 5}catch{
            if(-not $_.Exception.Response -or [int]$_.Exception.Response.StatusCode -ne 404){throw}
        }
        if($install.state -in @('preparing','copying','installing','waiting_guest','verifying')){throw 'Guest component maintenance is active; wait for its receipt before restarting the service.'}
        $process=Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        $python=Join-Path $root 'runtime\deepagents\venv\Scripts\python.exe'
        $pythonw=Join-Path $root 'runtime\deepagents\venv\Scripts\pythonw.exe'
        # Windows venv redirectors can report the base interpreter as the image.
        $config=Get-Content -LiteralPath (Join-Path $root 'runtime\deepagents\venv\pyvenv.cfg')
        $homeLine=$config|Where-Object {$_ -match '^home\s*='}|Select-Object -First 1
        $baseHome=($homeLine -split '=',2)[1].Trim()
        $allowed=@($python,$pythonw,(Join-Path $baseHome 'python.exe'),(Join-Path $baseHome 'pythonw.exe'))
        $expectedEntry=Join-Path $root 'scripts\acma_console.pyw'
        $expectedCommand='^(?:"[^"]+"|\S+)\s+"?'+[regex]::Escape($expectedEntry)+'"?\s+--serve(?:\s|$)'
        if($process.ExecutablePath -notin $allowed -or $process.CommandLine -notmatch $expectedCommand){
            throw 'Port 8766 belongs to an unverified process; it was not stopped.'
        }
        Write-ServiceReceipt 'running' 'stopping_verified_service' ''
        $oldService=Get-Process -Id $process.ProcessId
        Stop-Process -InputObject $oldService
        if(-not $oldService.WaitForExit(10000)){throw 'Verified old console process has not exited; refusing to start a replacement.'}
    }
    if($UpgradeCommands){
        $upgrade.phase='deploying_guest_components';$upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8
        $deployStarted=Get-Date
        & (Join-Path $PSScriptRoot 'deploy_p1.ps1') -CommandOnly
        $proof=Get-ChildItem -LiteralPath (Join-Path $root 'artifacts\p1') -Filter 'deployment-*.json'|Where-Object {$_.LastWriteTime -ge $deployStarted}|Sort-Object LastWriteTime -Descending|Select-Object -First 1
        if(-not $proof){throw 'No new guest command deployment receipt; console was not restarted.'}
        $receipt=Get-Content -Raw -LiteralPath $proof.FullName|ConvertFrom-Json
        $expected=@('guest_cua_ssh_entry.ps1','guest_command_worker.ps1','guest_command_runner.cs')
        if(-not $receipt.completed -or -not $receipt.guest_service_restored -or @($receipt.files).Count -ne 3){throw 'Guest command deployment receipt incomplete.'}
        foreach($name in $expected){
            $file=@($receipt.files|Where-Object {$_.source -ceq $name})
            if($file.Count -ne 1 -or $file[0].sha256 -cne (Get-FileHash -LiteralPath (Join-Path $PSScriptRoot $name) -Algorithm SHA256).Hash.ToLowerInvariant()){throw 'Guest command deployment files/hash mismatch.'}
        }
        $upgrade.phase='restarting_console';$upgrade.deployment_record=$proof.Name
        $upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8
    }
    $pythonw=Join-Path $root 'runtime\deepagents\venv\Scripts\pythonw.exe'
    $entry=Join-Path $PSScriptRoot 'acma_console.pyw'
    Write-ServiceReceipt 'running' 'starting_service' ''
    Start-Process -FilePath $pythonw -ArgumentList ('"'+$entry+'" --serve') -WorkingDirectory $root -WindowStyle Hidden
    $ready=$false
    for($i=0;$i -lt 40;$i++){
        try{$state=Invoke-RestMethod ($url+'/api/state') -TimeoutSec 1}catch{Start-Sleep -Milliseconds 250;continue}
        if($state.worker_error){throw ('Console worker failed to start: '+$state.worker_error)}
        if($state.worker_ready -eq $true){$ready=$true;break}
        Start-Sleep -Milliseconds 250
    }
    if(-not $ready){throw 'Console startup failed. Inspect runtime/console/server.stderr.txt.'}
    $listener=Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue|Select-Object -First 1
    $identityExpected=Join-Path $PSScriptRoot 'acma_console.pyw'
    if($listener){
        try{
            $started=Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
            if($started.CommandLine -notmatch [regex]::Escape($identityExpected)){
                throw 'Port 8766 answers but its process is not this workspace entry; refusing to report ready.'
            }
            Write-ServiceState @{time=[DateTimeOffset]::Now.ToString('o');pid=$listener.OwningProcess;port=8766;url=$url;entry=$identityExpected;verified=$true;elevated=$true}
            Write-LaunchLog ('ready pid='+$listener.OwningProcess)
        }catch{
            Write-LaunchLog ('identity_check_failed: '+$_.Exception.Message)
            throw
        }
    }else{
        Write-LaunchLog 'ready without a visible listener in this context; identity check deferred'
    }
    Write-ServiceReceipt 'succeeded' 'ready' ''
    if($UpgradeCommands){$upgrade.completed=$true;$upgrade.phase='ready';$upgrade.finished_at=[DateTimeOffset]::Now.ToString('o');$upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8}
    if(-not $NoBrowser){Start-Process $url}
}catch{
    Write-LaunchLog ('failed: '+$_.Exception.Message)
    Write-ServiceReceipt 'failed' 'stopped_with_error' $_.Exception.Message
    if($upgradeJournal){$upgrade.error=$_.Exception.Message;$upgrade.phase='failed';$upgrade.finished_at=[DateTimeOffset]::Now.ToString('o');$upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8}
    if(-not $ReceiptId){Add-Type -AssemblyName System.Windows.Forms
    [Windows.Forms.MessageBox]::Show($_.Exception.Message,'ACMA')|Out-Null}
    exit 1
}finally{
    $launchMutex.ReleaseMutex()
    $launchMutex.Dispose()
}
