"""QQ 适配器的拉取传输：复用已固定的 SSH 桥，不新开监听端口。

客户机侧适配器只负责把信号写进本地 outbox（append-only）。本模块按需读取 outbox，
把未确认的信号交给 event_runtime.qq.ingest，再把已处理的 id 写回 outbox 的 sent 行。
客户机侧的适配器把 sent 行视为已确认；因此宿主短暂不可用时信号留在本地，恢复后补送。
"""
from __future__ import annotations

import json
from .qq_signals import QqSignalError

OUTBOXES = ('toast-outbox.jsonl', 'uia-outbox.jsonl')
READ = r'''$ErrorActionPreference='Stop'
$p=Join-Path (Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal') '@OUTBOX@'
if(-not (Test-Path -LiteralPath $p -PathType Leaf)){ return }
function Read-Row($line) {
  try { return ($line.TrimStart([char]0xFEFF) | ConvertFrom-Json -ErrorAction Stop) } catch { return }
}
function Open-Outbox {
  $stream=[IO.File]::Open($p,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite)
  return [IO.StreamReader]::new($stream,[Text.Encoding]::UTF8)
}
$sent=@{}
$reader=Open-Outbox
try {
  while($null -ne ($line=$reader.ReadLine())){
    $row=Read-Row $line
    if($row.kind -eq 'sent'){ foreach($id in $row.ids){ $sent[[string]$id]=$true } }
  }
} finally { $reader.Dispose() }
$selected=@{}
$bytes=0
$reader=Open-Outbox
try {
while($null -ne ($line=$reader.ReadLine())){
  $row=Read-Row $line
  if($row.kind -ne 'signal'){ continue }
  $id=[string]$row.id
  $source=[string]$row.source_id
  if(-not $source){ $source=$id }
  if(-not $id -or $sent.ContainsKey($id) -or $sent.ContainsKey($source) -or $selected.ContainsKey($source)){
    continue
  }
  $line=$line.TrimStart([char]0xFEFF)
  $size=[Text.Encoding]::UTF8.GetByteCount($line)+2
  if($size -gt 62500){ continue }
  if(($bytes+$size) -gt 62500 -or $selected.Count -ge 50){ break }
  $selected[$source]=$true
  $bytes+=$size
  $line
}
} finally { $reader.Dispose() }'''
ACK = r'''$d=Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal'
$line='@LINE@'
$p=Join-Path $d '@OUTBOX@'
Add-Content -LiteralPath $p -Value $line -Encoding UTF8 -ErrorAction Stop'''


class QqPull:
    """`run(script) -> stdout` 由调用方注入（生产用控制队列，测试用桩）。"""

    def __init__(self, runtime, run):
        self.runtime = runtime
        self.run = run

    def read(self) -> dict:
        pending = []
        for name in OUTBOXES:
            for line in (self.run(READ.replace('@OUTBOX@', name)) or '').splitlines():
                try:
                    item = json.loads(line.lstrip('\ufeff'))
                except ValueError:
                    continue
                if isinstance(item, dict) and item.get('kind') == 'signal' and item.get('id'):
                    pending.append({**item, '_outbox': name})
        return {'pending': pending}

    def push(self, name, ids) -> None:
        if not ids:
            return
        line = json.dumps({'kind': 'sent', 'ids': list(ids)}, ensure_ascii=False)
        self.run(ACK.replace('@OUTBOX@', name).replace('@LINE@', line.replace("'", "''")))

    def once(self) -> dict:
        snapshot = self.read()
        pending = snapshot['pending']
        if not pending:
            return {'accepted': 0, 'duplicate': 0, 'pending': 0}
        events = [{'channel': item.get('channel') or 'toast',
                   'source_id': item.get('source_id') or item.get('id'),
                   'payload': item.get('payload') or {},
                   'observed_at': item.get('observed_at')} for item in pending]
        rejected = 0
        confirmed = []
        try:
            result = self.runtime.qq.ingest(events)
            confirmed = list(zip(pending, events, result['results'], strict=True))
        except QqSignalError:
            # The inbox rejects malformed or conflicting rows atomically. Preserve
            # those rows and let unrelated signals in this batch still progress.
            result = {'accepted': 0, 'duplicate': 0, 'results': []}
            for item, event in zip(pending, events):
                try:
                    single = self.runtime.qq.ingest([event])
                except QqSignalError:
                    rejected += 1
                    continue
                result['accepted'] += single['accepted']
                result['duplicate'] += single['duplicate']
                result['results'].extend(single['results'])
                confirmed.append((item, event, single['results'][0]))
        for name in OUTBOXES:
            self.push(name, sorted({row['source_id'] for item, event, row in confirmed
                                    if item['_outbox'] == name and row['source_id'] == event['source_id']
                                    and row['state'] in {'accepted', 'duplicate'}}))
        return {**result, 'pending': len(pending), 'rejected': rejected}
