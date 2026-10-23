"""Authenticated LAN receiver. Independent of ADB, Asana and the adaptation API."""
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import threading
import zlib

from log_transport import MAX_BODY, decode_bundle, validate_bundle, bundle_digest


def receiver_token(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/'access_token.txt'
    if not path.exists():
        try:
            fd = os.open(path, os.O_CREAT|os.O_EXCL|os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, 'w') as out:
                out.write(secrets.token_urlsafe(32)+'\n')
    token = path.read_text().strip()
    if len(token) < 32:
        raise ValueError('接入密钥至少需要 32 个字符')
    return token


class ReceiverStore:
    def __init__(self, directory, *, max_bytes=10*1024**3):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max_bytes
        self.lock = threading.Lock()
        self.received = self.duplicates = 0
        self.used_bytes = sum(p.stat().st_size for p in self.directory.rglob('*') if p.is_file() and not p.is_symlink())

    def save(self, bundle):
        started = validate_bundle(bundle)
        report = bundle['report']
        # Identity does not depend on supplied package/date: the same client
        # and run can never create another copy by changing metadata.
        target = self.directory/bundle['client_id']/report['report_id']
        digest = bundle_digest(bundle)
        with self.lock:
            if target.exists():
                old = json.loads((target/'manifest.json').read_text())
                if old['sha256'] != digest:
                    raise FileExistsError('相同执行标识的内容不同')
                self.duplicates += 1
                return {'ok':True, 'duplicate':True, 'report_id':report['report_id']}
            if self.used_bytes + MAX_BODY > self.max_bytes or shutil.disk_usage(self.directory).free < MAX_BODY*2:
                raise OSError('接收目录容量不足')
            target.parent.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix='.incoming-', dir=target.parent))
            try:
                manifest = {k:bundle[k] for k in ('schema_version','client_id','client_name','log_status')}
                manifest.update(sha256=digest, client_build=bundle.get('client_build', {}), package_name=report['package_name'], report_id=report['report_id'],
                                started_at=report['started_at'], day=started.strftime('%Y-%m-%d'),
                                received_at=datetime.now(timezone.utc).isoformat())
                (staging/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
                (staging/'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
                (staging/'logcat.log').write_text(bundle['logcat'])
                os.replace(staging, target)
                self.used_bytes += sum(p.stat().st_size for p in target.iterdir())
                self.received += 1
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        return {'ok':True, 'duplicate':False, 'report_id':report['report_id']}


def create_server(address, store, token):
    if len(token) < 32:
        raise ValueError('接入密钥至少需要 32 个字符')
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, value):
            body = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            return hmac.compare_digest(self.headers.get('X-Log-Token', '').encode(), token.encode())

        def do_GET(self):
            if self.path != '/health':
                return self.reply(404, {'ok':False})
            if not self.authorized():
                return self.reply(401, {'ok':False, 'error':'接入密钥不匹配'})
            self.reply(200, {'ok':True, 'service':'apk-tool-log-receiver', 'schema_version':1})

        def do_POST(self):
            if self.path != '/api/logs/v1/runs':
                return self.reply(404, {'ok':False})
            if not self.authorized():
                return self.reply(401, {'ok':False, 'error':'接入密钥不匹配'})
            try:
                size = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                size = 0
            if not 0 < size <= MAX_BODY:
                return self.reply(413, {'ok':False, 'error':'上传大小无效'})
            if self.headers.get('Content-Encoding') != 'gzip':
                return self.reply(415, {'ok':False, 'error':'需要 gzip 日志包'})
            try:
                self.connection.settimeout(15)
                body = self.rfile.read(size)
                if len(body) != size:
                    raise ValueError('上传内容不完整')
                result = store.save(decode_bundle(body))
            except FileExistsError:
                return self.reply(409, {'ok':False, 'error':'执行标识内容冲突'})
            except (ValueError, TypeError, UnicodeError, zlib.error, RecursionError):
                return self.reply(400, {'ok':False, 'error':'日志包格式无效'})
            except OSError:
                return self.reply(507, {'ok':False, 'error':'接收端存储或读取失败'})
            self.reply(200, result)
    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server
