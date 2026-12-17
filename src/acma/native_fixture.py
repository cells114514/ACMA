"""Fixed test-application API, carried over the ordinary guest command ledger."""
import re


TOOL = 'apply_native_write_fixture'
EXE = r'C:\acma-e2e\fixtures\p4-native-write\AcmaNativeWriteFixture.exe'


def definition():
    return {'name': TOOL, 'description': '仅对指定测试夹具进程请求 Apply；独立读取同一窗口核验。',
            'parameters': {'type': 'object', 'properties': {'pid': {'type': 'integer', 'minimum': 1,
                                                                    'maximum': 2147483647}},
                           'required': ['pid'], 'additionalProperties': False}}


def command(pid, expected_hash):
    if type(pid) is not int or not 1 <= pid <= 2147483647:
        raise ValueError('invalid fixture process identity')
    if not isinstance(expected_hash, str) or not re.fullmatch('[0-9a-fA-F]{64}', expected_hash):
        raise ValueError('fixture binary hash must be pinned')
    return (
        "$ErrorActionPreference='Stop'; "
        f"$exe='{EXE}'; $p=Get-Process -Id {pid}; "
        f"if ($p.Path -ne $exe -or (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ne '{expected_hash}') "
        "{throw 'fixture identity mismatch'}; "
        "$started=$p.StartTime.ToUniversalTime().Ticks; "
        "$sender=Start-Process -FilePath $exe -ArgumentList @('--apply',$p.Id,$started) -PassThru -Wait; "
        "if ($sender.ExitCode -ne 0) {throw ('fixture API rejected: '+$sender.ExitCode)}; "
        "[pscustomobject]@{requested=$true;pid=$p.Id;verified=$false}|ConvertTo-Json -Compress"
    )
