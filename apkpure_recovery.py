"""Shared third-party download policies and APKPure artifact installation."""

from http.client import IncompleteRead, parse_headers
import io
from ipaddress import ip_address
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

from aptoide_recovery import download_and_install_aptoide

from adb_pusher import (
    download_and_install_apkcombo,
    extract_package_name_from_artifact,
    push_apk_with_acceptance,
    resolve_google_play_package,
)


THIRD_PARTY_RETRY_STATUSES = frozenset({
    "APKCombo待确认", "APKCombo有包", "APKPure待确认", "Aptoide待确认", "第三方下载待确认",
})
DOWNLOAD_MODES = {
    "fallback": "自动兜底：Aptoide → APKPure（APKCombo暂时停用）",
    "aptoide": "仅 Aptoide",
    "apkpure": "仅 APKPure",
    "apkcombo": "仅 APKCombo",
}
APKPURE_FILE_HOST = "data.winudf.com"
APKPURE_ALTERNATE_TIMEOUT_SECONDS = 600

# Explicit operational policy, not a package-level inference from TLS errors.
# Keep manual APKCombo access available for diagnostics and future recovery.
FALLBACK_DISABLED_PROVIDERS = {'apkcombo': '站点持续不可用，2026-10-22起暂时退出自动兜底'}


def third_party_download_result(package_name):
    return {
        "code": "THIRD_PARTY_DOWNLOAD",
        "title": "第三方包体下载待重试",
        "detail": "按所选下载策略获取精确包名的包体；安装验收后继续适配。",
        "package_name": package_name,
        "source": "第三方下载",
    }


def apkcombo_recovery_candidate(task, status):
    return (
        not getattr(task, "completed", False)
        and not getattr(task, "workflow_terminal", False)
        and status in THIRD_PARTY_RETRY_STATUSES
        and bool(resolve_google_play_package(getattr(task, "package_name", "")))
    )


def download_and_install_third_party(
    package_name, *, mode="fallback", on_progress=None, cancelled=None,
    force_reinstall=False, apkcombo_installer=None, apkpure_installer=None,
    aptoide_installer=None, disabled_fallback_providers=None, site_failures=None,
):
    """One policy for all desktop third-party installation entry points."""
    if mode not in DOWNLOAD_MODES:
        mode = "fallback"
    combo = apkcombo_installer or download_and_install_apkcombo
    pure = apkpure_installer or download_and_install_apkpure
    aptoide = aptoide_installer or download_and_install_aptoide
    disabled = dict(FALLBACK_DISABLED_PROVIDERS if disabled_fallback_providers is None
                    else disabled_fallback_providers) if mode == 'fallback' else {}
    providers = tuple(p for p in ('aptoide', 'apkpure', 'apkcombo') if p not in disabled) if mode == 'fallback' else (mode,)
    if mode == 'fallback' and on_progress and disabled:
        on_progress('自动兜底停用渠道：' + '；'.join(f'{p}：{reason}' for p, reason in disabled.items()))
    attempts = []
    for provider in providers:
        if cancelled and cancelled():
            return {"ok": False, "code": "DOWNLOAD_CANCELLED", "message": "用户已停止下载", "download_attempts": attempts}
        if on_progress:
            on_progress(f"下载策略：{DOWNLOAD_MODES[mode]}；正在使用 {provider}")
        try:
            if provider == "apkcombo":
                kwargs = {"on_progress": on_progress, "force_reinstall": force_reinstall}
                if mode == "fallback":
                    # Automated fallback must not wait for a manual browser download.
                    kwargs["allow_browser_fallback"] = False
                result = combo(package_name, **kwargs)
            else:
                installer = aptoide if provider == "aptoide" else pure
                result = installer(package_name, on_progress=on_progress, cancelled=cancelled)
        except Exception as exc:
            result = {"ok": False, "message": f"{provider} 下载异常：{exc}"}
        if provider == 'apkpure' and site_failures is not None:
            now = time.monotonic()
            for pkg, observed_at in list(site_failures.items()):
                if now - observed_at > 900:
                    site_failures.pop(pkg, None)
            if result.get('code') == 'APKPURE_ENDPOINT_DISCONNECTED':
                exact_package = resolve_google_play_package(package_name)
                if exact_package:
                    site_failures[exact_package] = now
                if exact_package and len(site_failures) >= 2:
                    result = {**result, 'code': 'APKPURE_SITE_UNAVAILABLE',
                              'message': '本机实测 APKPure 下载站持续断链（15 分钟内至少两个不同包的 XAPK 和 APK 均出现下载服务异常）。'
                                         + result['message']}
            elif result.get('ok') or result.get('code') == 'APKPURE_NOT_FOUND':
                site_failures.clear()
        attempts.append({"provider": provider, "ok": bool(result.get("ok")),
                         "code": result.get('code', ''), "message": result.get("message", "")})
        if result.get("ok"):
            return {**result, "provider": provider, "download_attempts": attempts,
                    'providers_checked': [a['provider'] for a in attempts], 'providers_disabled': disabled}
        if cancelled and cancelled():
            return {"ok": False, "code": "DOWNLOAD_CANCELLED", "message": "用户已停止下载", "download_attempts": attempts}
        if mode == "fallback" and provider != providers[-1] and on_progress:
            next_provider = providers[providers.index(provider) + 1]
            on_progress(f"{provider} 未成功：{result.get('message', '')}；切换到 {next_provider}...")
    missing_codes = {'aptoide': 'APTOIDE_NOT_FOUND', 'apkpure': 'APKPURE_NOT_FOUND',
                     'apkcombo': 'APKCOMBO_NOT_FOUND'}
    confirmed_missing = (mode == 'fallback' and len(attempts) >= 2
                         and all(a['code'] == missing_codes[a['provider']] for a in attempts))
    code = 'THIRD_PARTY_NOT_FOUND' if confirmed_missing else 'THIRD_PARTY_CHECK_FAILED'
    return {
        "ok": False, "code": code,
        "message": "；".join(f"{attempt['provider']}：{attempt['message']}" for attempt in attempts),
        "download_mode": mode, "download_attempts": attempts,
        'providers_checked': [a['provider'] for a in attempts], 'providers_disabled': disabled,
    }


def _fetch_apkpure_with_alternate_dns(request, path, cancelled):
    """Retry this exact URL with a fresh DNS route and normal TLS validation."""
    curl = shutil.which("curl")
    if not curl:
        raise urllib.error.URLError("备用下载需要 curl")
    endpoint = f"https://dns.google/resolve?name={APKPURE_FILE_HOST}&type=A"
    try:
        with urllib.request.urlopen(endpoint, timeout=5) as response:
            answers = json.load(response).get("Answer", [])
        addresses = list(dict.fromkeys(
            address for answer in answers if answer.get("type") == 1
            and (address := ip_address(answer["data"])).version == 4 and address.is_global
        ))
    except (OSError, ValueError, KeyError) as exc:
        raise urllib.error.URLError("无法解析 APKPure 备用文件节点") from exc
    if not addresses:
        raise urllib.error.URLError("APKPure 备用 DNS 未返回文件节点")

    header_path = os.fspath(path) + ".headers"
    command = [
        curl, "-q", "--silent", "--fail", "--location", "--max-redirs", "5",
        "--proto", "=https", "--proto-redir", "=https",
        "--connect-timeout", "8", "--speed-limit", "1024", "--speed-time", "15",
        "--output", path, "--dump-header", header_path, "--write-out", "%{http_code}",
    ]
    for key, value in request.header_items():
        command.extend(["--header", f"{key}: {value}"])
    command.extend(["--url", request.full_url])
    deadline = time.monotonic() + APKPURE_ALTERNATE_TIMEOUT_SECONDS
    resume = None
    for address in addresses[:2]:
        if cancelled and cancelled():
            return False
        limit = deadline - time.monotonic()
        if limit <= 0:
            raise urllib.error.URLError("APKPure 备用下载超时")
        route = ["--resolve", f"{APKPURE_FILE_HOST}:443:{address}", "--max-time", str(limit)]
        if resume:
            offset, total, etag = resume
            route.extend(["--continue-at", str(offset), "--header", f"If-Range: {etag}"])
        with subprocess.Popen(command + route, stdout=subprocess.PIPE) as proc:
            try:
                while True:
                    if cancelled and cancelled():
                        return False
                    try:
                        status, _ = proc.communicate(timeout=0.25 if cancelled else None)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                code = proc.returncode
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if code == 0:
            if not resume and status == b"200":
                return True
            if resume and status == b"206":
                headers = _apkpure_response_headers(header_path)
                if (headers.get("ETag") == etag
                        and headers.get("Content-Range") == f"bytes {offset}-{total - 1}/{total}"
                        and os.path.getsize(path) == total):
                    return True
                raise urllib.error.URLError("APKPure 续传响应与原文件不一致")
        if code not in {7, 18, 28, 35, 52, 55, 56} and status not in {b"502", b"503", b"504"}:
            break
        if status == b"200" and os.path.isfile(path):
            headers = _apkpure_response_headers(header_path)
            etag = headers.get("ETag", "")
            length = headers.get("Content-Length", "")
            offset = os.path.getsize(path)
            if re.fullmatch(r'"[^"\r\n]+"', etag) and length.isascii() and length.isdecimal():
                total = int(length)
                if 0 < offset < total:
                    resume = (offset, total, etag)
    raise urllib.error.URLError(
        f"备用下载未完成（curl {code}，HTTP {status.decode(errors='replace')}）"
    )


def _apkpure_response_headers(path):
    with open(path, "rb") as stream:
        # curl includes redirects and proxy response headers before the final response.
        last = stream.read().strip().split(b"\r\n\r\n")[-1]
    return parse_headers(io.BytesIO(last.partition(b"\r\n")[2] + b"\r\n\r\n"))


def _fetch_apkpure_artifact(request, path, cancelled, on_progress):
    try:
        with urllib.request.urlopen(request, timeout=30) as response, open(path, "wb") as artifact:
            while True:
                if cancelled and cancelled():
                    return False
                chunk = response.read(128 * 1024)
                if not chunk:
                    return True
                if artifact.tell() == 0 and not chunk.startswith(b"PK"):
                    raise ValueError("返回内容不是 APK/XAPK，可能遇到人机验证")
                artifact.write(chunk)
    except (OSError, IncompleteRead) as exc:
        if not isinstance(getattr(exc, "reason", exc),
                          (ssl.SSLEOFError, ConnectionResetError, IncompleteRead, TimeoutError)):
            raise
        if cancelled and cancelled():
            return False
        if on_progress:
            on_progress("APKPure 下载连接中断，尝试备用 DNS 路径")
        try:
            return _fetch_apkpure_with_alternate_dns(request, path, cancelled)
        except OSError as retry_error:
            if on_progress:
                on_progress(f"APKPure {retry_error}")
            # The retry is transport recovery, not an independent absence check.
            raise exc from retry_error


def download_and_install_apkpure(package_name, on_progress=None, cancelled=None):
    """Try exact-package APKPure artifacts; validate identity before installation."""
    package_name = resolve_google_play_package(package_name)
    failure = {"ok": False, "code": "APKPURE_CHECK_FAILED"}
    if not package_name:
        return {**failure, "message": "无效包名"}
    errors = []
    missing_formats = []
    disconnected_formats = []
    for kind in ("XAPK", "APK"):
        if cancelled and cancelled():
            return {**failure, "message": "用户已停止 APKPure 重试"}
        url = f"https://d.apkpure.net/b/{kind}/{package_name}?version=latest"
        try:
            with tempfile.TemporaryDirectory(prefix="apkpure_") as directory:
                path = os.path.join(directory, "package.apk")
                if on_progress:
                    on_progress(f"APKPure 正在下载 {package_name}（{kind}）...")
                request = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://apkpure.com/",
                })
                if not _fetch_apkpure_artifact(request, path, cancelled, on_progress):
                    return {**failure, "message": "用户已停止 APKPure 重试"}
                with zipfile.ZipFile(path) as archive:
                    if any(name.lower().endswith(".apk") for name in archive.namelist()):
                        xapk_path = os.path.join(directory, "package.xapk")
                        os.rename(path, xapk_path)
                        path = xapk_path
                actual_package = extract_package_name_from_artifact(path)
                if actual_package != package_name:
                    return {**failure, "message": (
                        f"下载包名核验失败：期望 {package_name}，"
                        f"实际 {actual_package or '无法读取'}；未安装"
                    )}
                if cancelled and cancelled():
                    return {**failure, "message": "用户已停止 APKPure 重试"}
                ok, message = push_apk_with_acceptance(
                    path, expected_package=package_name, on_progress=on_progress
                )
                return {
                    "ok": ok,
                    "code": "APKPURE_INSTALLED" if ok else "APKPURE_CHECK_FAILED",
                    "message": f"APKPure：{message}",
                }
        except urllib.error.HTTPError as exc:
            errors.append(f"{kind}: HTTP {exc.code}")
            if exc.code in {404, 410} and exc.geturl() == url:
                missing_formats.append(kind)
            elif exc.code in {404, 410}:
                # A redirected file can disappear while the listing still exists.
                continue
            elif exc.code in {502, 503, 504}:
                disconnected_formats.append(kind)
            else:
                break
        except (OSError, IncompleteRead) as exc:
            reason = getattr(exc, 'reason', exc)
            if isinstance(reason, (ssl.SSLEOFError, ConnectionResetError, IncompleteRead, TimeoutError)):
                detail = f"{kind}: 下载连接中断（{exc}）"
                if isinstance(exc.__cause__, urllib.error.URLError):
                    detail += f"；备用路径：{exc.__cause__.reason}"
                errors.append(detail)
                if isinstance(reason, ssl.SSLEOFError):
                    disconnected_formats.append(kind)
                # Try the other format once. This failure supplies no
                # evidence of package absence, even if that format is missing.
                continue
            errors.append(f"{kind}: {exc}")
            break
        except (ValueError, zipfile.BadZipFile) as exc:
            errors.append(f"{kind}: {exc}")
            break
    if missing_formats == ['XAPK', 'APK']:
        return {'ok':False,'code':'APKPURE_NOT_FOUND','message':'APKPure 的 APK/XAPK 均明确返回无包（404/410）'}
    if disconnected_formats == ['XAPK', 'APK']:
        return {**failure, 'code': 'APKPURE_ENDPOINT_DISCONNECTED', 'message': '；'.join(errors)}
    return {**failure, "message": "APKPure 下载未成功，保留待确认；" + "；".join(errors)}
