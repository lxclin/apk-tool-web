"""Opt-in background log delivery with a persistent, bounded offline queue."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

import requests
from app_version import get_build_info
from log_transport import build_bundle, RUN_ID, MAX_BODY

MAX_QUEUE_BYTES = 1024**3
MAX_PENDING = 500


def atomic_write(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def validate_config(url, token, name):
    parts = urlsplit(url.strip())
    if (parts.scheme not in {'http','https'} or not parts.hostname or parts.username or parts.password
            or parts.path not in {'', '/'} or parts.query or parts.fragment):
        raise ValueError('接收地址应为 http://局域网IP:端口，不含路径或账号')
    try:
        parts.port
    except ValueError:
        raise ValueError('接收端口无效') from None
    if not 32 <= len(token) <= 512 or any(c.isspace() for c in token) or not token.isascii():
        raise ValueError('接入密钥需要 32～512 个非空白 ASCII 字符')
    if len(name) > 64:
        raise ValueError('客户端名称最多 64 个字符')
    return url.strip().rstrip('/')


def check_receiver(url, token):
    url = validate_config(url, token, '')
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(url+'/health', headers={'X-Log-Token':token}, timeout=(3, 5), allow_redirects=False, stream=True)
        if response.status_code != 200:
            response.close()
            raise ValueError('接收端返回 HTTP '+str(response.status_code)+'，请检查地址和密钥')
        data = response_json(response)
        if data.get('service') != 'apk-tool-log-receiver' or data.get('schema_version') != 1:
            raise ValueError('该地址不是兼容的日志接收端')
    return '连接成功，接收端和密钥已验证'


def response_json(response):
    try:
        raw = response.raw.read(65537, decode_content=True)
        if len(raw) > 65536:
            raise ValueError('接收端响应过大')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError('接收端响应格式无效')
        return value
    finally:
        response.close()


class LogUploadManager:
    def __init__(self, data_dir, report_root, *, secret_supplier=lambda: ()):
        self.directory = Path(data_dir)/'log_delivery'
        self.config_path = self.directory/'config.json'
        self.spool = self.directory/'queue'
        self.report_root = Path(report_root).resolve()
        self.secret_supplier = secret_supplier
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.thread = None
        self.last_error = ''
        self.sent = 0
        try:
            self.config = json.loads(self.config_path.read_text())
            if not re.fullmatch(r'[a-f0-9]{32}', self.config['client_id']):
                raise ValueError('客户端标识无效')
            if self.config.get('enabled'):
                validate_config(self.config['url'], self.config['token'], self.config['client_name'])
        except (OSError, ValueError, TypeError, KeyError):
            self.config = {'enabled':False, 'client_id':uuid.uuid4().hex, 'client_name':'',
                           'url':'', 'token':'', 'enabled_since':''}

    def configure(self, *, enabled, url, token, client_name):
        if enabled:
            url = validate_config(url, token, client_name)
        with self.lock:
            config = dict(self.config)
            if enabled and not config.get('enabled'):
                config['enabled_since'] = datetime.now(timezone.utc).isoformat()
            config.update(enabled=bool(enabled), url=url.strip().rstrip('/'), token=token.strip(), client_name=client_name.strip())
            atomic_write(self.config_path, json.dumps(config, ensure_ascii=False).encode())
            self.config = config
            self.last_error = ''
        self.wake.set()
        self.retry_now()

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name='log-delivery')
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def enqueue(self, report_path):
        with self.lock:
            if not self.config.get('enabled'):
                return False
            path = Path(report_path).absolute()
            match = re.search(r'_([a-f0-9]{12})$', path.stem)
            if path.is_symlink() or path.parent.parent.resolve() != self.report_root or not match:
                raise ValueError('日志报告路径无效')
            run = match[1]
            if any((self.spool/(run+suffix)).exists() for suffix in ('.pending.json','.gz','.sent','.rejected.gz','.pending.rejected')):
                return True
            if self.spool.exists() and (len(list(self.spool.glob('*.pending.json'))) + len(list(self.spool.glob('*.gz'))) >= MAX_PENDING
                    or sum(p.stat().st_size for p in self.spool.glob('*') if p.is_file()) >= MAX_QUEUE_BYTES):
                self.last_error = '上传队列已满，本轮报告仍保留在原日志目录'
                return False
            pending = {'day':path.parent.name, 'file':path.name, 'build':get_build_info()}
            atomic_write(self.spool/(run+'.pending.json'), json.dumps(pending).encode())
        self.wake.set()
        return True

    def status(self):
        with self.lock:
            return {'enabled':bool(self.config.get('enabled')), 'client_id':self.config['client_id'],
                    'pending':len(list(self.spool.glob('*.pending.json'))) + len(list(self.spool.glob('*.gz')))-len(list(self.spool.glob('*.rejected.gz'))),
                    'rejected':len(list(self.spool.glob('*.rejected.gz')))+len(list(self.spool.glob('*.pending.rejected'))),
                    'sent_this_session':self.sent, 'last_error':self.last_error}

    def _recover_interrupted(self):
        since = self.config.get('enabled_since', '')
        if not since:
            return
        for path in self.report_root.glob('*/*.json'):
            try:
                report = json.loads(path.read_text())
                if (report.get('result_code') == 'AUTOMATION_INTERRUPTED'
                        and datetime.fromisoformat(report['started_at']) >= datetime.fromisoformat(since)):
                    self.enqueue(path)
            except (OSError, ValueError, TypeError):
                continue

    def _prepare(self, config):
        for path in sorted(self.spool.glob('*.pending.json'))[:10]:
            if self.stop_event.is_set():
                break
            try:
                item = json.loads(path.read_text())
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', item['day']) or Path(item['file']).name != item['file']:
                    raise ValueError('待上传路径无效')
                source = self.report_root/item['day']/item['file']
                body = build_bundle(source, self.report_root, client_id=config['client_id'], client_name=config['client_name'],
                                    secrets=tuple(self.secret_supplier())+(config['token'],), build_info=item.get('build', {}))
                # Build identity was captured at enqueue time. No settings
                # file or arbitrary attachments can enter the bundle.
                with self.lock:
                    used = sum(p.stat().st_size for p in self.spool.glob('*') if p.is_file())
                    if used+len(body) > MAX_QUEUE_BYTES:
                        self.last_error = '上传缓存容量不足；原报告和待上传记录已保留'
                        break
                # One worker owns large bundle writes. Do not hold the small
                # enqueue/config lock while flushing a potentially large file.
                atomic_write(self.spool/(path.name.removesuffix('.pending.json')+'.gz'), body)
                path.unlink()
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                self.last_error = '日志包准备失败；请检查原报告与日志大小'
                path.rename(path.with_suffix('.rejected'))

    def process_once(self):
        with self.lock:
            config = dict(self.config)
        if not config.get('enabled'):
            return
        self._recover_interrupted()
        self._prepare(config)
        with requests.Session() as session:
            session.trust_env = False
            attempted = 0
            for path in sorted(self.spool.glob('*.gz')):
                with self.lock:
                    if self.stop_event.is_set() or self.config != config or not self.config.get('enabled'):
                        break
                if path.name.endswith('.rejected.gz'):
                    continue
                state_path = path.with_suffix('.retry.json')
                state = {}
                try:
                    state = json.loads(state_path.read_text()) if state_path.exists() else {}
                    if not isinstance(state, dict):
                        state = {}
                    if state.get('next_retry', 0) > time.time():
                        continue
                    if attempted >= 10:
                        break
                    attempted += 1
                    if path.stat().st_size > MAX_BODY:
                        raise ValueError('缓存日志包过大')
                    with path.open('rb') as body:
                        response = session.post(config['url']+'/api/logs/v1/runs', data=body,
                            headers={'X-Log-Token':config['token'], 'Content-Type':'application/json', 'Content-Encoding':'gzip'},
                            timeout=(3, 12), allow_redirects=False, stream=True)
                    reply = response_json(response) if response.status_code == 200 else {}
                    response.close()
                    if response.status_code == 200 and reply.get('ok') is True and reply.get('report_id') == path.stem:
                        atomic_write(path.with_suffix('.sent'), b'ok\n')
                        path.unlink()
                        state_path.unlink(missing_ok=True)
                        self.sent += 1
                        self.last_error = ''
                        continue
                    if response.status_code in {400, 409, 413, 415}:
                        path.rename(path.with_suffix('.rejected.gz'))
                        state_path.unlink(missing_ok=True)
                        self.last_error = '接收端拒绝日志包（HTTP '+str(response.status_code)+'），已保留失败包'
                        continue
                    error = '接收端 HTTP '+str(response.status_code)
                except (requests.RequestException, OSError, ValueError, TypeError):
                    error = '接收端暂不可用或响应无效'
                try:
                    attempts = max(1, int(state.get('attempts', 0))+1)
                except (ValueError, TypeError):
                    attempts = 1
                atomic_write(state_path, json.dumps({'attempts':attempts, 'next_retry':time.time()+min(3600, 30*2**min(attempts-1, 7))}).encode())
                self.last_error = error+'；日志已缓存，将自动重试'

    def retry_now(self):
        for path in self.spool.glob('*.retry.json'):
            path.unlink(missing_ok=True)
        self.wake.set()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.process_once()
            except Exception:
                # Transport can never abort the adaptation worker or GUI.
                self.last_error = '日志上传服务异常，缓存保留，下轮重试'
            self.wake.wait(30)
            self.wake.clear()
