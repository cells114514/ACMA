# Prepare the fixed ACMA digest task. Registration requires -Install.
[CmdletBinding()]
param(
    [switch]$Install,
    [string]$SmtpUser,
    [string]$Recipient,
    [string]$PasswordFile
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'runtime\deepagents\venv\Scripts\python.exe'
$digest = Join-Path $PSScriptRoot 'send_digest.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
    -not (Test-Path -LiteralPath $digest -PathType Leaf)) {
    throw 'ACMA digest script or workspace Python interpreter is missing.'
}

$name = 'ACMA-ActivityDigest'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = '-B "' + $digest + '"'
if ($SmtpUser -or $Recipient -or $PasswordFile) {
    foreach ($address in @($SmtpUser, $Recipient)) {
        if ($address -notmatch '^[^\s"<>]+@[^\s"<>]+\.[^\s"<>]+$') {
            throw 'Provide plain SMTP sender and recipient addresses.'
        }
    }
    if (-not $PasswordFile -or -not (Test-Path -LiteralPath $PasswordFile -PathType Leaf)) {
        throw 'SMTP authorization file is missing.'
    }
    $resolvedPasswordFile = (Resolve-Path -LiteralPath $PasswordFile).Path
    $arguments += ' --smtp-user "' + $SmtpUser + '" --recipient "' + $Recipient + '" --password-file "' + $resolvedPasswordFile + '"'
}
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At '09:00'
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings

if ($Install) {
    if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) {
        throw 'This task name is already registered. Review the existing task before changing it.'
    }
    Register-ScheduledTask -TaskName $name -TaskPath '\' -InputObject $task | Out-Null
}

[pscustomobject]@{
    task_name = $name
    registered = [bool]$Install
    interpreter = $task.Actions[0].Execute
    arguments = $task.Actions[0].Arguments
    working_directory = $task.Actions[0].WorkingDirectory
    start_boundary = $task.Triggers[0].StartBoundary
    interval_days = $task.Triggers[0].DaysInterval
    start_when_available = $task.Settings.StartWhenAvailable
    multiple_instances = [string]$task.Settings.MultipleInstances
    logon_type = [string]$task.Principal.LogonType
} | ConvertTo-Json
