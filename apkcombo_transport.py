"""A bounded alternate TLS transport for APKCombo page requests only."""
import io
import os
import shutil
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
from automation_timing import operation_timeout


def is_tls_failure(exc):
    reason = getattr(exc, 'reason', exc)
    return isinstance(reason, (ssl.SSLError, ConnectionResetError))


def fetch_with_curl(url, headers, *, timeout_seconds, data=None):
    curl = shutil.which('curl')
    if not curl or urllib.parse.urlparse(url).scheme != 'https':
        raise urllib.error.URLError('无法使用备用 HTTPS 传输')
    limit = operation_timeout(max(0.1, timeout_seconds))
    with tempfile.TemporaryDirectory(prefix='apkcombo_page_') as folder:
        body = os.path.join(folder, 'body')
        # -q disables user curlrc, including any insecure TLS option.
        cmd = [curl, '-q', '--silent', '--show-error', '--location', '--http1.1',
               '--proto', '=https', '--proto-redir', '=https', '--max-redirs', '5',
               '--connect-timeout', str(min(5, limit)), '--max-time', str(limit),
               '--max-filesize', str(4*1024*1024), '--output', body,
               '--write-out', '%{http_code}\n%{url_effective}']
        for key, value in headers.items():
            cmd.extend(['--header', key+': '+value])
        if data is not None:
            request_path = os.path.join(folder, 'request')
            with open(request_path, 'wb') as f:
                f.write(data)
            cmd.extend(['--data-binary', '@'+request_path])
        cmd.extend(['--url', url])
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=limit+0.5)
            if result.returncode:
                raise urllib.error.URLError('备用 HTTPS 传输失败（curl '+str(result.returncode)+'）')
            status, final_url = result.stdout.strip().split('\n', 1)
            with open(body, 'rb') as f:
                raw = f.read(4*1024*1024+1)
            if len(raw) > 4*1024*1024:
                raise ValueError('APKCombo 页面超出大小限制')
            code = int(status)
            if code >= 400 and code != 404:
                raise urllib.error.HTTPError(final_url, code, 'APKCombo HTTP '+status, {}, io.BytesIO(raw))
            if code not in {200, 404}:
                raise ValueError('备用 HTTPS 未取得有效响应')
            return raw.decode('utf-8', errors='replace'), final_url
        except urllib.error.URLError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise urllib.error.URLError('备用 HTTPS 检查未完成') from exc
