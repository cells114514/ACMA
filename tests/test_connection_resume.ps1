# Pure guard evaluation only. Does not execute the guest installer.
$ErrorActionPreference='Stop'
$file=Join-Path $PSScriptRoot '..\scripts\guest_cua_connect_setup.ps1'
$tokens=$null;$errors=$null
$ast=[Management.Automation.Language.Parser]::ParseFile($file,[ref]$tokens,[ref]$errors)
if($errors){throw ($errors | Out-String)}
$guard=$ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-AcmaOpenSshResume'},$true)
if(-not $guard){throw 'Resume guard not found'}
. ([scriptblock]::Create($guard.Extent.Text))
$valid=@{completed=$false;steps=@('signed_driver_installed_in_protected_directory');error='OpenSSH capability installation failed; inspect test.log'}
if(-not (Test-AcmaOpenSshResume $valid 'Installed')){throw 'Verified prior stage should be resumable'}
if(Test-AcmaOpenSshResume $valid 'NotPresent'){throw 'Absent capability must not trigger another install'}
if(Test-AcmaOpenSshResume $valid 'InstallPending'){throw 'Pending capability must not continue configuration'}
$finished=@{completed=$true;steps=$valid.steps;error=$valid.error}
if(Test-AcmaOpenSshResume $finished 'Installed'){throw 'Completed run must not repeat'}
$later=@{completed=$false;steps=@('signed_driver_installed_in_protected_directory','openssh_server_available');error=$valid.error}
if(Test-AcmaOpenSshResume $later 'Installed'){throw 'Later partial phase requires separate reconciliation'}
$timeout=@{completed=$false;steps=$valid.steps;error='OpenSSH servicing child still running after 180 seconds'}
if(Test-AcmaOpenSshResume $timeout 'Installed'){throw 'Unknown servicing timeout must not resume automatically'}
Write-Output 'PASS: 6 pure resume guard cases; no guest installer executed'
