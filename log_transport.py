"""Versioned log bundles. Contains no application settings or credential files."""
import gzip
import hashlib
import json
from pathlib import Path
import re
import zlib
from datetime import datetime

MAX_BODY = 24 * 1024 * 1024
MAX_LOG = 20 * 1024 * 1024
MAX_REPORT = 3 * 1024 * 1024
CLIENT_ID = re.compile(r'[a-f0-9]{32}')
RUN_ID = re.compile(r'[a-f0-9]{12}')
PACKAGE = re.compile(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+')
SECRET_KEY = re.compile(r'(?i)(?:authorization|(?:access|refresh|api|x)[_-]?token|password|private[_-]?key|asana[_-]?pat|cp_adapt[_-]?token)')


def redact_text(text, secrets=()):
    for secret in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 6}, key=len, reverse=True):
        text = text.replace(secret, '[REDACTED]')
    text = re.sub(r'-----BEGIN (?:RSA |EC )?PRIVATE KEY-----.*?-----END (?:RSA |EC )?PRIVATE KEY-----', '[REDACTED PRIVATE KEY]', text, flags=re.S)
    text = re.sub(r'(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+', r'\1[REDACTED]', text)
    text = re.sub(r'(?i)(["\']?(?:access_token|refresh_token|api_token|x-token|x_token|password|private_key)["\']?\s*[:=]\s*["\']?)[^\s,"\'}&]+', r'\1[REDACTED]', text)
    return text


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {k: '[REDACTED]' if SECRET_KEY.search(k) else redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        return redact_text(value, secrets)
    return value


def validate_bundle(bundle):
    if not isinstance(bundle, dict) or bundle.get('schema_version') != 1:
        raise ValueError('不支持的日志包版本')
    if not CLIENT_ID.fullmatch(str(bundle.get('client_id', ''))):
        raise ValueError('客户端标识无效')
    if not isinstance(bundle.get('client_name'), str) or len(bundle['client_name']) > 64:
        raise ValueError('客户端名称无效')
    report = bundle.get('report')
    if not isinstance(report, dict) or not RUN_ID.fullmatch(str(report.get('report_id', ''))):
        raise ValueError('执行标识无效')
    if not PACKAGE.fullmatch(str(report.get('package_name', ''))):
        raise ValueError('包名无效')
    if report.get('status') not in {'success','failed','skipped','needs_review','requeued','deferred_retry','interrupted'}:
        raise ValueError('仅接收已结束的执行报告')
    try:
        started = datetime.fromisoformat(report['started_at'])
        if started.tzinfo is None:
            raise ValueError('执行时间缺少时区')
    except (KeyError, TypeError, ValueError):
        raise ValueError('执行时间无效') from None
    if len(json.dumps(report, ensure_ascii=False).encode()) > MAX_REPORT:
        raise ValueError('执行报告过大')
    if not isinstance(bundle.get('logcat'), str) or len(bundle['logcat'].encode()) > MAX_LOG:
        raise ValueError('原始日志过大或格式无效')
    if bundle.get('log_status') not in {'complete', 'partial', 'missing'}:
        raise ValueError('日志完整性标记无效')
    return started


def decode_bundle(body):
    if len(body) > MAX_BODY:
        raise ValueError('上传内容过大')
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    raw = decoder.decompress(body, MAX_BODY+1)
    if len(raw) > MAX_BODY or decoder.unconsumed_tail or not decoder.eof or decoder.unused_data:
        raise ValueError('压缩内容过大或不完整')
    bundle = json.loads(raw)
    validate_bundle(bundle)
    return bundle


def build_bundle(report_path, report_root, *, client_id, client_name, secrets=(), build_info=None):
    path, root = Path(report_path), Path(report_root).resolve()
    if path.is_symlink() or path.parent.parent.resolve() != root:
        raise ValueError('执行报告不属于当前日志目录')
    if path.stat().st_size > MAX_REPORT:
        raise ValueError('执行报告过大')
    report = json.loads(path.read_text())
    raw_path = root.parent/'automation_logs'/path.parent.name/(path.stem+'.logcat.log')
    status = 'complete'
    if not raw_path.exists():
        raw_path = Path(str(raw_path)+'.partial')
        status = 'partial'
    log = ''
    if raw_path.exists():
        if raw_path.is_symlink() or raw_path.parent.resolve() != (root.parent/'automation_logs'/path.parent.name).resolve():
            raise ValueError('原始日志路径无效')
        if raw_path.stat().st_size > MAX_LOG:
            raise ValueError('原始日志过大')
        log = raw_path.read_text(errors='replace')
        for event in report.get('events', []):
            if event.get('stage') == 'raw_log_archive_finished':
                archive = event.get('data', {}).get('details', {})
                if archive.get('had_interruptions') or archive.get('status') in {'size_limit_reached','write_failed','stream_ended','finalize_failed'}:
                    status = 'partial'
    else:
        status = 'missing'
    bundle = {'schema_version':1, 'client_id':client_id, 'client_name':client_name,
              'client_build':build_info or {},
              'report':redact(report, secrets), 'logcat':redact_text(log, secrets), 'log_status':status}
    validate_bundle(bundle)
    raw = json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if len(raw) > MAX_BODY:
        raise ValueError('日志包超过大小限制')
    body = gzip.compress(raw, compresslevel=5, mtime=0)
    if len(body) > MAX_BODY:
        raise ValueError('压缩日志包过大')
    return body


def bundle_digest(bundle):
    return hashlib.sha256(json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
