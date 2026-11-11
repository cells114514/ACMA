# Local, host-owned binding. This file is not a model command argument.
$acmaBindingRoot=Split-Path $PSScriptRoot -Parent
$acmaBindingFile=Join-Path $acmaBindingRoot 'configs\guest.local.json'
if(Test-Path -LiteralPath $acmaBindingFile){
    $acmaHostBinding=Get-Content -LiteralPath $acmaBindingFile -Raw -Encoding UTF8|ConvertFrom-Json
}else{
    $acmaHostBinding=[pscustomobject]@{vm_id='00000000-0000-0000-0000-000000000001';vm_name='ACMA'}
}
if(-not [guid]::TryParse([string]$acmaHostBinding.vm_id,[ref]([guid]::Empty)) -or -not $acmaHostBinding.vm_name){throw 'Invalid host VM binding'}
