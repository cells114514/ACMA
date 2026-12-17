$ErrorActionPreference='Stop'
$src=Get-Content (Join-Path $PSScriptRoot '..\scripts\guest_rollback_1217.ps1') -Raw
$ast=[scriptblock]::Create($src).Ast
foreach($fn in $ast.FindAll({param($a) $a -is [Management.Automation.Language.FunctionDefinitionAst]},$true)){
    . ([scriptblock]::Create($fn.Extent.Text))
}
foreach($case in 'ok','badbackup','midway','afterboth'){
    $run=[guid]::NewGuid().ToString('N')
    $base=Join-Path $env:TEMP "acma-trip-$run"
    [IO.Directory]::CreateDirectory($base) | Out-Null
    try {
        $items=@(foreach($n in 1,2){
            $p=Join-Path $base "$n"
            [IO.File]::WriteAllText($p,"current$n")
            [IO.File]::WriteAllText("$p.old","old$n")
            @{path=$p;src="$p.old";current=(Read-Digest $p);old=(Read-Digest "$p.old")}
        })
        if($case -eq 'badbackup'){[IO.File]::AppendAllText($items[1].src,'bad')}
        if($case -eq 'midway'){[IO.File]::WriteAllText($items[1].path+'.stage-'+$run,'collision')}
        $failure=$null
        $script:seen=0
        try {
            Invoke-RoundTrip $items $run | ForEach-Object {
                if($_ -like 'rollback *'){
                    $script:seen++
                    if($case -eq 'afterboth' -and $script:seen -eq 2){throw 'injected'}
                }
            }
        } catch {$failure=$_.Exception.Message}
        if(($case -eq 'ok') -ne ($null -eq $failure) -or $script:seen -ne @{ok=2;badbackup=0;midway=1;afterboth=2}[$case]){throw "$case $failure count=$script:seen"}
        foreach($i in $items){if((Read-Digest $i.path) -ne $i.current){throw 'Not restored'}}
        "$case passed"
    } finally {
        if((Resolve-Path -LiteralPath $base).Path -eq $base -and (Split-Path $base -Leaf) -eq "acma-trip-$run"){Remove-Item -LiteralPath $base -Recurse -Force}
    }
}
$sample='{"completed":true,"phase":"maintain_network","update_state":{"active":false},"sshd_status":"Running","host_address":"10.48.96.1","guest_address":"10.48.111.187"}'
Assert-Maintenance ($sample | ConvertFrom-Json)
'healthy receipt passed'
foreach($case in 'update','address','failed'){
    $r=$sample | ConvertFrom-Json
    switch($case){
        update {$r.update_state.active=$true}
        address {$r.guest_address='10.48.111.188'}
        failed {$r.completed=$false}
    }
    $refused=$false
    try {Assert-Maintenance $r} catch {$refused=$true}
    if(!$refused){throw "Unexpected acceptance $case"}
    "$case rejected"
}
