# Read only. Does not start, stop, create, import or alter any VM.
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
Import-Module Hyper-V
$rows=@(Get-VM | ForEach-Object { @{id=[string]$_.Id;name=$_.Name;state=[string]$_.State} })
ConvertTo-Json -InputObject $rows -Depth 3 -Compress
