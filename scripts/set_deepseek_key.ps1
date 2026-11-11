# Run on the host as the same Windows user that runs ACMA. No API call is made.
$ErrorActionPreference = 'Stop'
$secretDirectory = Join-Path $env:LOCALAPPDATA 'ACMA\secrets'
$secretPath = Join-Path $secretDirectory 'deepseek-api-key.dpapi'
$secureKey = Read-Host 'DeepSeek API Key (hidden; stored with Windows DPAPI)' -AsSecureString
if ($secureKey.Length -lt 8 -or $secureKey.Length -gt 512) { throw 'Invalid key length; nothing saved' }
try {
    [IO.Directory]::CreateDirectory($secretDirectory) | Out-Null
    $encryptedKey = ConvertFrom-SecureString -SecureString $secureKey
    [IO.File]::WriteAllText($secretPath, $encryptedKey, [Text.UTF8Encoding]::new($false))
    Write-Host 'DeepSeek key saved for this Windows user. No API request was sent.'
} finally {
    $secureKey.Dispose()
    $encryptedKey = $null
}
