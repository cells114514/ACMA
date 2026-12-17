"""QQ 信号的可靠传输接收端（宿主机侧）。

独立于控制台服务：只从 event_runtime 取一个 History/EventRuntime 实例，向 qq_signals 写入。
默认只绑定回环地址；要接收客户机推送时显式指定 --host 10.44.1，并必须带 Bearer 令牌。

    python -m acma.qq_ingest --host 10.44.1 --port 8767 --token-file runtime/qq-ingest/token

客户机侧适配器把失败的事件留在本地 outbox 里重试，因此本服务短暂不可用不会丢事件；
重复投递由 (source, source_id) 唯一约束吸收，返回 duplicate。
"""
from __future__ import annotations

import argparse
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .conversation import ConversationStore
from .event_runtime import EventRuntime

MAX_BODY = 256 * 1024
ROOT = Path(__file__).resolve().parents[2]


def token_path() -> Path:
    return ROOT / 'runtime' / 'qq-ingest' / 'token'


def load_token(path: Path | None = None) -> str:
    path = Path(path or token_path())
    if path.exists():
        value = path.read_text(encoding='utf-8').strip()
        if len(value) >= 32:
            return value
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    path.write_text(value + '\n', encoding='utf-8')
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return value


class Ingest:
    def __init__(self, directory=None, token: str | None = None):
        self.history = ConversationStore(directory)
        self.runtime = EventRuntime(self.history)
        self.token = token or load_token()

    def signals(self, events) -> dict:
        return self.runtime.qq.ingest(events)

    def state(self) -> dict:
        return self.runtime.qq.state()

    def ack(self, generation: int) -> dict:
        return self.runtime.qq.ack(generation)


class Handler(BaseHTTPRequestHandler):
    server_version = 'acma-qq-ingest/1'
    app: Ingest

    def log_message(self, fmt, *args):  # 只保留在 stdout，避免污染协议体
        return

    def _reply(self, code: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        # 明确关闭连接：否则未读的请求体会让 Windows 在客户端读到响应前发 RST
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)

    def _drain(self) -> None:
        """拒绝请求前先读掉请求体，避免连接复位把 401 变成连接中断。"""
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if 0 < length <= MAX_BODY:
                self.rfile.read(length)
        except Exception:
            pass

    def _authorised(self) -> bool:
        header = self.headers.get('Authorization', '')
        expected = 'Bearer ' + self.app.token
        return secrets.compare_digest(header, expected)

    def _body(self) -> dict:
        length = int(self.headers.get('Content-Length') or 0)
        if length <= 0 or length > MAX_BODY:
            raise ValueError('请求体长度无效')
        raw = self.rfile.read(length)
        return json.loads(raw.decode('utf-8'))

    def do_GET(self):
        if self.path != '/api/qq/state':
            return self._reply(404, {'detail': 'not found'})
        if not self._authorised():
            return self._reply(401, {'detail': 'unauthorised'})
        return self._reply(200, self.app.state())

    def do_POST(self):
        if self.path not in {'/api/qq/signals', '/api/qq/ack'}:
            return self._reply(404, {'detail': 'not found'})
        # 先读完（有上限的）请求体，再判鉴权：否则关闭连接时未读数据会让 Windows
        # 发 RST，客户端看到的是连接中断而不是 401。
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as error:
            return self._reply(400, {'detail': str(error)})
        if not self._authorised():
            return self._reply(401, {'detail': 'unauthorised'})
        try:
            if self.path == '/api/qq/signals':
                return self._reply(200, self.app.signals(body.get('events')))
            return self._reply(200, self.app.ack(int(body.get('generation'))))
        except ValueError as error:
            return self._reply(409, {'detail': str(error)})


def serve(host: str, port: int, directory=None, token: str | None = None) -> ThreadingHTTPServer:
    app = Ingest(directory, token)
    handler = type('BoundHandler', (Handler,), {'app': app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8767)
    parser.add_argument('--directory')
    parser.add_argument('--token-file')
    parser.add_argument('--print-token', action='store_true')
    args = parser.parse_args()
    token = load_token(Path(args.token_file) if args.token_file else None)
    if args.print_token:
        print(token)
    if args.host not in {'127.0.0.1', 'localhost'}:
        print(f'警告：监听 {args.host}，仅应绑定 Hyper-V 宿主侧虚拟交换机地址，并用防火墙限制来源。')
    server = serve(args.host, args.port, args.directory, token)
    print(f'QQ 信号接收端已启动 http://{args.host}:{args.port}')
    threading.current_thread().name = 'qq-ingest'
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
