# Relaunch only this workspace's idle console; never changes VM state.
#Requires -RunAsAdministrator
param([switch]$UpgradeCommands,[switch]$NoBrowser)
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
$url='http://127.0.0.1:8766'
$upgradeJournal=$null
if($UpgradeCommands){
    $upgradeJournal=Join-Path $root 'runtime\command-upgrade-last.json'
    $upgrade=@{started_at=[DateTimeOffset]::Now.ToString('o');completed=$false;phase='checking_idle_service';error=$null}
    $upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8
}
try {
    $listener=Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue|Select-Object -First 1
    if($listener){
        $state=Invoke-RestMethod ($url+'/api/state') -TimeoutSec 5
        if($state.active_task){throw 'A task is active. Stop it in the console before relaunching.'}
        $process=Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
        $python=Join-Path $root 'runtime\deepagents\venv\Scripts\python.exe'
        $pythonw=Join-Path $root 'runtime\deepagents\venv\Scripts\pythonw.exe'
        # Windows venv redirectors can report the base interpreter as the image.
        $config=Get-Content -LiteralPath (Join-Path $root 'runtime\deepagents\venv\pyvenv.cfg')
        $homeLine=$config|Where-Object {$_ -match '^home\s*='}|Select-Object -First 1
        $baseHome=($homeLine -split '=',2)[1].Trim()
        $allowed=@($python,$pythonw,(Join-Path $baseHome 'python.exe'),(Join-Path $baseHome 'pythonw.exe'))
        if($process.ExecutablePath -notin $allowed -or $process.CommandLine -notmatch 'acma_console\.pyw["\s]+--serve'){
            throw 'Port 8766 belongs to an unverified process; it was not stopped.'
        }
        Stop-Process -Id $process.ProcessId
        Start-Sleep -Seconds 1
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
    Start-Process -FilePath $pythonw -ArgumentList ('"'+$entry+'" --serve') -WorkingDirectory $root -WindowStyle Hidden
    $ready=$false
    for($i=0;$i -lt 40;$i++){
        try{$state=Invoke-RestMethod ($url+'/api/state') -TimeoutSec 1;$ready=$true;break}catch{Start-Sleep -Milliseconds 250}
    }
    if(-not $ready){throw 'Console startup failed. Inspect runtime/console/server.stderr.txt.'}
    if($UpgradeCommands){$upgrade.completed=$true;$upgrade.phase='ready';$upgrade.finished_at=[DateTimeOffset]::Now.ToString('o');$upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8}
    if(-not $NoBrowser){Start-Process $url}
}catch{
    if($upgradeJournal){$upgrade.error=$_.Exception.Message;$upgrade.phase='failed';$upgrade.finished_at=[DateTimeOffset]::Now.ToString('o');$upgrade|ConvertTo-Json -Depth 6|Set-Content -LiteralPath $upgradeJournal -Encoding UTF8}
    Add-Type -AssemblyName System.Windows.Forms
    [Windows.Forms.MessageBox]::Show($_.Exception.Message,'ACMA')|Out-Null
    exit 1
}
