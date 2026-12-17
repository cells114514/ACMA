"""guest_network_auto.ps1 的 JSON 原子写/读诊断：临时夹具验证（不触碰客户机）。

用 PowerShell 5.1 的 AST 从实际脚本里取出函数定义，再在内联命令里执行
（-Command 不受脚本文件执行策略约束，也不修改任何策略/签名设置）。
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'guest_network_auto.ps1'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
SENSITIVE = 'S3CRET-PREFIX-268706B6'   # synthetic sensitive prefix, only used to assert it is never echoed


def run_ps(command: str, timeout=60):
    return subprocess.run([str(POWERSHELL), '-NoProfile', '-NonInteractive', '-Command', command],
                          capture_output=True, text=True, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW)


HARNESS = r"""
$ErrorActionPreference = 'Stop'
$file = '@@SCRIPT@@'
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors)
if ($errors) { throw ('parse: ' + ($errors | Out-String)) }
foreach ($name in 'Write-JsonAtomic', 'Read-JsonFile', 'Test-JsonFileState') {
    $node = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $name }, $true)
    if (-not $node) { throw ('missing function ' + $name) }
    . ([scriptblock]::Create($node.Extent.Text))
}
$utf8 = [Text.UTF8Encoding]::new($false)
$work = '@@WORK@@'
$result = @{ checks = @() }
function Check([string]$Name, [bool]$Ok, $Detail) {
    $script:result.checks += @{name = $Name; ok = $Ok; detail = $Detail}
}
# 1) 原子写：写入后内容可解析、不残留 .tmp
$target = Join-Path $work 'binding.json'
Write-JsonAtomic $target @{vm_id = 'old'; n = 1}
Write-JsonAtomic $target @{vm_id = 'vm-1'; computer = 'X'; n = 2}
$state = Test-JsonFileState $target
Check 'atomic_write_parses' ($state.parses -and $state.length -gt 0) $state
Check 'atomic_write_no_tmp' (@(Get-ChildItem -LiteralPath $work -Filter '.*.tmp' -Force).Count -eq 0) $null
Check 'atomic_write_replaces' ((Get-Content -LiteralPath $target -Raw) -match 'vm-1') $null
# 2) 空文件：错误必须带路径、字符数与 phase
$empty = Join-Path $work 'empty.json'
[IO.File]::WriteAllText($empty, '', $utf8)
try { $null = Read-JsonFile $empty 'maintain_network'; Check 'empty_raises' $false $null }
catch { $m = $_.Exception.Message; Check 'empty_reports_path_and_length' ($m -match 'blank' -and $m -match 'characters=0' -and $m -match 'maintain_network') $m }
# 3) 只有 BOM/空白：同样按空处理
$blank = Join-Path $work 'blank.json'
[IO.File]::WriteAllText($blank, ([string][char]0xFEFF + "`r`n   "), $utf8)
try { $null = Read-JsonFile $blank 'guest_binding'; Check 'blank_raises' $false $null }
catch { $m = $_.Exception.Message; Check 'blank_reports_length' ($m -match 'blank' -and $m -match 'guest_binding') $m }
# 4) 半截 JSON 且带合成敏感前缀：只能报异常类别，不能回显内容
$partial = Join-Path $work 'partial.json'
[IO.File]::WriteAllText($partial, '{"vm_id": "@@SENSITIVE@@"', $utf8)
try { $null = Read-JsonFile $partial 'guest_binding'; Check 'partial_raises' $false $null }
catch { $m = $_.Exception.Message
    Check 'partial_reports_class_only' ($m -match 'unparseable' -and $m -match 'exception=' -and $m -match 'label=partial.json' -and $m -notmatch '@@SENSITIVE@@') $m }
# 5) 缺失文件：错误带路径
try { $null = Read-JsonFile (Join-Path $work 'nope.json') 'maintain_network'; Check 'missing_raises' $false $null }
catch { $m = $_.Exception.Message; Check 'missing_reports_path' ($m -match 'missing' -and $m -match 'label=nope.json') $m }
# 6) 诊断字段：只读且不返回内容
$state = Test-JsonFileState $target
Check 'state_fields_only' (-not $state.ContainsKey('head') -and -not $state.ContainsKey('sha256') -and -not $state.ContainsKey('error') -and $state.ContainsKey('error_type')) (($state.Keys | Sort-Object) -join ',')
$result | ConvertTo-Json -Depth 6 -Compress
"""


@unittest.skipUnless(os.name == 'nt' and POWERSHELL.exists(), 'Windows PowerShell required')
class GuestNetworkAutoAtomicTests(unittest.TestCase):
    def test_fixture_checks(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            command = (HARNESS.replace('@@SCRIPT@@', str(SCRIPT).replace("'", "''"))
                              .replace('@@WORK@@', str(tmp).replace("'", "''"))
                              .replace('@@SENSITIVE@@', SENSITIVE))
            result = run_ps(command)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            payload = json.loads(result.stdout.strip().splitlines()[-1])
            self.assertIn('checks', payload)
            failed = [check for check in payload['checks'] if not check['ok']]
            self.assertEqual(failed, [], failed)
            self.assertGreaterEqual(len(payload['checks']), 8)
            blob = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(SENSITIVE, blob, 'diagnostic receipt echoed configuration content')
            self.assertNotIn('268706', blob.replace('268706b6', ''), 'receipt leaked a pinned id fragment')

    def test_script_is_ascii_only(self):
        """PowerShell 5.1 按 ANSI 读取无 BOM 文件：脚本必须保持 ASCII。"""
        data = SCRIPT.read_bytes()
        self.assertFalse(data.startswith(b'\xef\xbb\xbf'), 'unexpected BOM')
        data.decode('ascii')  # raises if any non-ASCII byte slipped in


if __name__ == '__main__':
    unittest.main()
