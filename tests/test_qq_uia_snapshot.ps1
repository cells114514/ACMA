# Exercise the production C# sampler without attaching to a desktop.
$ErrorActionPreference = 'Stop'
$source = Get-Content (Join-Path $PSScriptRoot '..\scripts\qq_uia_adapter.ps1') -Raw -Encoding UTF8
$start = $source.IndexOf('Add-Type -ReferencedAssemblies')
$end = $source.IndexOf('$token =', $start)
& ([scriptblock]::Create($source.Substring($start, $end-$start)))
$prior = [Collections.Generic.List[string]]@('human','10:21','prior')
$after = [Collections.Generic.List[string]]@('human','11:01','incoming','prior','incoming')
$clock = [datetime]'2026-12-17T11:02:00'
$inbound = [Func[int,bool]]{param($i) $i -eq 4}
if ([UQ]::Candidate($prior,$after,$inbound,$clock) -ne 'incoming') {throw 'Fresh pair missed'}
if ([UQ]::Candidate($prior,$after,$inbound,$clock.AddMinutes(6))) {throw 'Stale history accepted'}
if ([UQ]::Candidate($prior,$after,[Func[int,bool]]{param($i) $false},$clock)) {throw 'Outgoing accepted'}
if ([UQ]::Candidate($after,$after,$inbound,$clock)) {throw 'Unchanged preview accepted'}
$after[4] = 'different'
if ([UQ]::Candidate($prior,$after,$inbound,$clock)) {throw 'Unpaired preview accepted'}
'5 QQ UIA sampler checks passed'

$listener = Get-Content (Join-Path $PSScriptRoot '..\scripts\qq_listener.ps1') -Raw -Encoding UTF8
$tokens=$null
$errors=$null
$null=[System.Management.Automation.Language.Parser]::ParseInput($listener,[ref]$tokens,[ref]$errors)
if ($errors) { throw $errors }
$start=$listener.IndexOf('function Resolve-AcmaReceiver')
. ([scriptblock]::Create($listener.Substring($start,$listener.IndexOf('$lock =')-$start)))
& {
  function Test-Path([string]$LiteralPath) { return $true }
  function Get-Content([switch]$Raw,[string]$LiteralPath) {
    if ($LiteralPath.EndsWith('binding.json')) {return (@{last_host=$bound} | ConvertTo-Json)}
    return '{"completed":true,"host_address":"172.29.96.1","guest_address":"172.29.97.5"}'
  }
  function Get-CimInstance($ClassName) { return @{LastBootUpTime=[datetime]'2026-12-17'} }
  function Get-Item([string]$LiteralPath) {return @{LastWriteTime=$written}}
  function Get-NetRoute($DestinationPrefix,$AddressFamily) {return @{NextHop=$hop;InterfaceIndex=8}}
  function Get-NetIPAddress($InterfaceIndex,$AddressFamily) {return @{IPAddress=$guest}}
  $url='http://172.17.0.1:8767'
  $written=[datetime]'2026-12-17T01:00:00'
  $hop=$bound='172.29.96.1'
  $guest='172.29.97.5'
  if ((Resolve-AcmaReceiver $url) -ne 'http://172.29.96.1:8767') {throw 'Rebind missed'}
  if (Resolve-AcmaReceiver 'http://127.0.0.1:8767') {throw 'Replaced loopback'}
  $bound='172.17.0.1'
  if (Resolve-AcmaReceiver $url) {throw 'Ignored mismatch'}
  $bound=$hop
  $written=[datetime]'2026-12-16'
  if (Resolve-AcmaReceiver $url) {throw 'Accepted old boot'}
  $written=[datetime]'2026-12-17T01:00:00'
  $guest='172.29.97.6'
  if (Resolve-AcmaReceiver $url) {throw 'Accepted other guest'}
}
'5 receiver address checks passed'
