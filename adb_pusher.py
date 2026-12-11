import os
import re
import sys
import shutil
import shlex
import subprocess
import threading
import urllib.request
import urllib.parse
import urllib.error

from backend_origin import backend_web_origin
import json
import copy
import html
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
import glob
from contextvars import ContextVar
from contextlib import contextmanager
from pathlib import Path
from device_selection import selected_serial, bind_command
from app_paths import app_data_dir
from device_operation_audit import (CommandAudit, run_audited, operation_context,
                                    resolve_command_serial)

_bound_device_serial = ContextVar('apk_tool_bound_device_serial', default=None)


@contextmanager
def bound_adb_serial(serial):
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
        raise ValueError('设备序列号无效')
    token = _bound_device_serial.set(serial)
    try:
        yield
    finally:
        _bound_device_serial.reset(token)


def active_adb_serial():
    return _bound_device_serial.get() or selected_serial() or None


def _adb_prefix(adb):
    serial = active_adb_serial()
    return [adb, '-s', serial] if serial else [adb]

from crash_rules import classify_crash_log
from mediation_config import supplement_family_config
from admob_assets import supplement_admob_assets
from admob_preferences import supplement_admob_preferences
from max_preferences import overlapping_max_units, supplement_max_preferences, supplement_applovin_sdk_key_static
from tradplus_fields import supplement_tradplus_fields
from tradplus_apk import supplement_tradplus_apk
from tradplus_config import supplement_tradplus_config
from topon_apk import supplement_topon_apk
from initial_activity import supplement_initial_activity
from af_key_validation import (RUNTIME_KEY_SOURCES, apply_sdk_runtime_key, apply_unity_runtime_init,
                               value_check as af_value_check, sanitize_detector_key, usable_af_key)
from host_admob_evidence import supplement_host_admob_callbacks
from mediation_ownership import reconcile_admob_parent
from firebase_ad_config import supplement_firebase_ad_config
from appsflyer_supplement import supplement_af_key
from recognition_rules import AUTODETECTOR_ROUND_START, rule_identity
from max_log_events import (parse_max_log_event, extract_max_runtime_ad_unit_ids,
                            unity_max_replaces_failed_levelplay, corroborate_max_external_config)
from ad_unit_validation import normalize_ad_unit_id, ADMOB_UNIT
from apk_mediation_probe import probe_installed_apk, apply_topon_preset_candidates
from automation_timing import ElapsedBudget, operation_budget, operation_timeout, precheck_timeout_result
from workflow_engine import google_login_screen

DEFAULT_KEEP_THIRD_PARTY_PACKAGES = [
    "com.apktool.sharereceiver",
    "com.github.kr328.clash",
    "com.google.android.contactkeys",
    "com.google.android.safetycore",
    "com.google.ar.core",
    "org.telegram.messenger",
]
SHARE_RECEIVER_PACKAGE = "com.apktool.sharereceiver"
SHARE_RECEIVER_URI = "content://com.apktool.sharereceiver.data/latest"

# 常见 adb 安装位置
_COMMON_ADB_PATHS = [
    "/opt/homebrew/bin/adb",
    "/usr/local/bin/adb",
    os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
    os.path.expanduser("~/Android/Sdk/platform-tools/adb"),
    "/opt/homebrew/Caskroom/android-platform-tools/37.0.0/platform-tools/adb",
]

_adb_path: str | None = None

FIRST_ACTION_MIN_DELAY_MS = 15000
DEFAULT_FOLLOWING_ACTION_MIN_DELAY_MS = 5000
APK_INSTALL_TIMEOUT_SECONDS = 90
SPLIT_APK_INSTALL_TIMEOUT_SECONDS_PER_APK = 30
INSTALL_RESULT_RECHECK_SECONDS = 30
INSTALL_RESULT_RECHECK_INTERVAL_SECONDS = 2
LOGCAT_READ_TIMEOUT_SECONDS = 15
LOGCAT_READ_ATTEMPTS = 2
LOGCAT_READ_MAX_LINES = 20000
ZYGOTEHOLE_PERMISSION_FIX_SCRIPT = (
    "chmod 777 /data/local/tmp/zygotehole/config.json; "
    "chmod 444 /data/local/tmp/zygotehole/zygotehole.apk; "
    "chmod 777 /data/local/tmp/zygotehole; "
    "chown root:root /data/local/tmp/zygotehole/zygotehole.apk"
)
ZYGOTEHOLE_CONFIG_PATH = "/data/local/tmp/zygotehole/config.json"
ZYGOTEHOLE_CONFIG_TEMP_PATH = "/data/local/tmp/zygotehole/config.json.cancel.tmp"


def remove_package_from_zygotehole_config(
    config: dict,
    package_name: str,
) -> tuple[dict, int]:
    """Return a config without entries matching ``package_name``.

    Other games and unknown top-level fields are preserved. A copy is returned
    so callers can safely retain the original configuration for diagnostics.
    """
    package_name = package_name.strip()
    if not package_name:
        raise ValueError("请输入包名")
    if not isinstance(config, dict) or not isinstance(config.get("data"), list):
        raise ValueError("注入配置格式错误：data 必须是数组")

    updated = copy.deepcopy(config)
    original_entries = updated["data"]
    updated["data"] = [
        entry
        for entry in original_entries
        if not (
            isinstance(entry, dict)
            and str(entry.get("packageName", "")).strip() == package_name
        )
    ]
    return updated, len(original_entries) - len(updated["data"])


def extract_uid_from_dumpsys(output: str, package_name: str = "") -> str | None:
    """Extract an app UID from dumpsys package output.

    Android builds may print the app identifier as either userId=... or
    appId=... inside the package block. Both are the UID value used by logcat
    --uid for a normal single-user install.
    """
    if package_name:
        package_match = re.search(
            rf"Package \[{re.escape(package_name)}\].*?(?=\n\s*Package \[|\nQueries:|\Z)",
            output,
            re.S,
        )
        if package_match:
            package_block = package_match.group(0)
            uid_match = re.search(r"\b(?:userId|appId)=(\d+)\b", package_block)
            if uid_match:
                return uid_match.group(1)

    uid_match = re.search(r"\b(?:userId|appId)=(\d+)\b", output)
    if uid_match:
        return uid_match.group(1)
    return None


MISSING_PARAMETER_VALUES = frozenset(
    {
        "未找到",
        "未提取到",
        "暂未找到",
        "暂未提取到",
        "暂未检测到",
        "未知",
        "无",
        "-",
        "n/a",
        "na",
        "none",
        "null",
        "undefined",
        "unknown",
    }
)


def normalize_optional_parameter(value) -> str:
    """Convert detector placeholder text to an omitted backend parameter."""
    cleaned = str(value or "").strip()
    if cleaned.lower() in MISSING_PARAMETER_VALUES:
        return ""
    return cleaned


def get_applovin_sdk_key(fields: dict | None) -> str:
    """Read the detected AppLovin Key, including the static supplement field."""
    fields = fields or {}
    for field_name in ("AppLovin SDK Key", "AppLovin SDK key", "applovin_sdk_key"):
        key = normalize_optional_parameter(fields.get(field_name))
        if key:
            return key
    for sdk in fields.get("SDK列表") or []:
        if not isinstance(sdk, dict):
            continue
        name = str(sdk.get("名称") or "").strip().casefold().replace(" ", "")
        if name in {"applovin", "applovinmax", "max"}:
            key = normalize_optional_parameter(sdk.get("key"))
            if key:
                return key
    return ""


def first_csv_value(value: str) -> str:
    """Return the first comma-separated value for backend fields that accept one item."""
    return normalize_optional_parameter(str(value or "").split(",", 1)[0])


def extract_google_play_package(url: str) -> str:
    """Extract the package id from a Google Play details URL."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.netloc not in {"play.google.com", "www.play.google.com"}:
        return ""
    if not parsed.path.startswith("/store/apps/details"):
        return ""
    params = urllib.parse.parse_qs(parsed.query)
    return (params.get("id") or [""])[0].strip()


PLAY_STORE_AD_TEXTS = (
    "包含广告",
    "含广告",
    "contains ads",
)
PLAY_STORE_IAP_TEXTS = (
    "应用内购",
    "应用内购商品",
    "in-app purchases",
    "offers in-app purchases",
)
PLAY_STORE_DEVICE_UNSUPPORTED_TEXTS = (
    "您的设备与此版本不兼容",
    "您的设备暂不支持此应用",
    "此应用不适用于您的设备",
    "your device isn't compatible with this version",
    "your device is not compatible with this version",
    "this app isn't compatible with your device",
    "this app is not compatible with your device",
    "this app is available only for your other devices",
    "this app is only available for your other devices",
    "此应用仅适用于您的其他设备",
    "此应用仅适用于你的其他设备",
    "此应用仅可在您的其他设备上使用",
)
PLAY_STORE_COUNTRY_UNSUPPORTED_TEXTS = (
    "您所在的国家或地区无法使用此应用",
    "您所在的地区无法使用此应用",
    "此应用在您所在的国家/地区不可用",
    "this item isn't available in your country",
    "this item is not available in your country",
    "this app isn't available in your country",
    "this app is not available in your country",
    "this item isn't available in your region",
    "this item is not available in your region",
)
PLAY_STORE_ITEM_NOT_FOUND_TEXTS = (
    "item not found",
    "找不到此商品",
    "未找到此商品",
    "未找到商品",
    "此商品不存在",
    "应用不存在",
)
PLAY_STORE_READY_TEXTS = {
    "安装",
    "更新",
    "打开",
    "卸载",
    "install",
    "update",
    "open",
    "uninstall",
}
PLAY_STORE_AUTH_REQUIRED_TEXTS = (
    "验证您的身份",
    "验证身份",
    "需要进行身份验证",
    "登录您的 google 账号",
    "verify it's you",
    "verify your identity",
    "authentication is required",
    "sign in to your google account",
)


def resolve_google_play_package(value: str) -> str:
    """Resolve a package name from either a GP URL or a raw package name."""
    text = value.strip()
    package_name = extract_google_play_package(text) if "://" in text else text
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", package_name):
        return ""
    return package_name


def build_apkcombo_search_url(value: str) -> str:
    """Build APKCombo's search-result URL for a GP URL or package name."""
    text = str(value or "").strip()
    package_name = resolve_google_play_package(text)
    if not package_name:
        return ""
    search_value = (text if extract_google_play_package(text) else package_name).lower()
    path_value = urllib.parse.quote(search_value, safe=":=")
    query_value = urllib.parse.quote(search_value, safe="")
    return (
        f"https://apkcombo.com/search/{path_value}"
        f"#gsc.tab=0&gsc.q={query_value}&gsc.sort="
    )


def build_apkcombo_downloader_url(value: str) -> str:
    """Backward-compatible alias for the APKCombo button target URL."""
    return build_apkcombo_search_url(value)


APKCOMBO_NOT_FOUND_TEXTS = (
    "sorry, the application was not found",
    "apk not found",
    "we couldn't find anything for your search",
    "we're sorry, the app was not found on apkcombo",
)


def _apkcombo_fetch_text(
    url: str,
    *,
    timeout_seconds: float = 15,
    data: bytes | None = None,
    referer: str = "",
) -> tuple[str, str]:
    """Fetch one APKCombo page and return decoded HTML plus its final URL."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(url, data=data, headers=headers)
    started = time.monotonic()
    timeout = operation_timeout(max(1, timeout_seconds))
    try:
        response = urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # APKCombo uses HTTP 404 together with a meaningful HTML body for an
        # app detail that exists but has no downloadable artifact.
        if exc.code != 404:
            raise
        raw = exc.read()
        if not raw:
            raise
        charset = exc.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace"), exc.geturl()
    except urllib.error.URLError as exc:
        from apkcombo_transport import is_tls_failure, fetch_with_curl
        remaining = timeout - (time.monotonic() - started)
        if not is_tls_failure(exc) or remaining <= 0.5:
            raise
        return fetch_with_curl(url, headers, timeout_seconds=remaining, data=data)
    with response:
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace"), response.geturl()


def _apkcombo_page_says_not_found(html_text: str) -> bool:
    lowered = re.sub(r"\s+", " ", str(html_text or "")).casefold()
    return any(phrase in lowered for phrase in APKCOMBO_NOT_FOUND_TEXTS)


def _apkcombo_reject_unavailable_page(text):
    lowered = str(text or '').casefold()
    if not lowered.strip() or any(token in lowered for token in (
        '<title>just a moment', 'cf-chl-', 'cf-challenge', 'verify you are human',
        'checking your browser', 'captcha', '<title>access denied', '<title>service unavailable')):
        raise ValueError('APKCombo 页面为空、访问受限或需要验证，尚未确认有无包')


def _apkcombo_final_url_matches_package(final_url: str, package_name: str) -> bool:
    segments = [
        urllib.parse.unquote(segment).casefold()
        for segment in urllib.parse.urlparse(final_url).path.split("/")
        if segment
    ]
    package = package_name.casefold()
    return package in segments and not (
        len(segments) >= 2 and segments[-2] == "search" and segments[-1] == package
    )


def _apkcombo_artifact_urls(
    html_text: str,
    page_url: str,
    package_name: str,
) -> list[str]:
    """Extract APKCombo's short-lived signed artifact links from a page."""
    candidates = []
    for anchor in re.findall(r"<a\b[^>]*>", str(html_text or ""), re.I):
        href_match = re.search(r'href=["\']([^"\']+)["\']', anchor, re.I)
        if not href_match:
            continue
        href = html.unescape(href_match.group(1)).strip()
        parsed_href = urllib.parse.urlparse(href)
        if not (
            parsed_href.path.casefold() in {"/d", "/r2"}
            and "u=" in parsed_href.query.casefold()
        ):
            continue
        artifact_url = urllib.parse.urljoin(page_url, href)
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(artifact_url).query,
            keep_blank_values=True,
        )
        linked_packages = query.get("package_name") or query.get("package") or []
        if linked_packages and all(
            str(value).casefold() != package_name.casefold()
            for value in linked_packages
        ):
            continue
        if artifact_url not in candidates:
            candidates.append(artifact_url)
    return candidates


def inspect_apkcombo_package(
    package_name: str,
    *,
    attempts: int = 2,
    timeout_seconds: float = 15,
    retry_interval_seconds: float = 2,
) -> dict:
    """Check whether APKCombo has an exact package with a real download.

    APKCombo may expose an app detail page whose download panel later reports
    that the application was not found.  This checker therefore validates both
    the exact package redirect and the download page/dynamic download response.
    """
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {
            "code": "APKCOMBO_CHECK_FAILED",
            "available": None,
            "message": "无效的应用包名，无法检查 APKCombo",
            "package_name": package_name,
        }

    search_url = f"https://apkcombo.com/search/{urllib.parse.quote(package_name, safe='.')}"
    last_error = ""
    for attempt in range(max(1, attempts)):
        try:
            detail_html, detail_url = _apkcombo_fetch_text(
                search_url,
                timeout_seconds=timeout_seconds,
            )
            _apkcombo_reject_unavailable_page(detail_html)
            if not _apkcombo_page_says_not_found(detail_html) and not _apkcombo_final_url_matches_package(detail_url, package_name):
                raise ValueError('APKCombo 未取得精确包名详情或明确无包提示，保留待确认')
            if _apkcombo_page_says_not_found(detail_html):
                not_found_result = {
                    "code": "APKCOMBO_NOT_FOUND",
                    "available": False,
                    "message": "APKCombo 搜索未找到完全一致的包名",
                    "package_name": package_name,
                    "search_url": search_url,
                    "detail_url": detail_url,
                }
                if attempt + 1 < max(1, attempts):
                    if retry_interval_seconds > 0:
                        time.sleep(retry_interval_seconds)
                    continue
                return not_found_result

            escaped_package = re.escape(package_name)
            download_match = re.search(
                rf'href=["\']([^"\']*/{escaped_package}/download/(?:apk|xapk)[^"\']*)["\']',
                detail_html,
                re.I,
            )
            if not download_match:
                not_found_result = {
                    "code": "APKCOMBO_NOT_FOUND",
                    "available": False,
                    "message": "APKCombo 存在应用资料，但没有可用下载版本",
                    "package_name": package_name,
                    "search_url": search_url,
                    "detail_url": detail_url,
                }
                if attempt + 1 < max(1, attempts):
                    if retry_interval_seconds > 0:
                        time.sleep(retry_interval_seconds)
                    continue
                return not_found_result

            download_url = urllib.parse.urljoin(detail_url, download_match.group(1))
            download_html, final_download_url = _apkcombo_fetch_text(
                download_url,
                timeout_seconds=timeout_seconds,
                referer=detail_url,
            )
            _apkcombo_reject_unavailable_page(download_html)
            if _apkcombo_page_says_not_found(download_html):
                not_found_result = {
                    "code": "APKCOMBO_NOT_FOUND",
                    "available": False,
                    "message": "APKCombo 下载页提示 application was not found",
                    "package_name": package_name,
                    "search_url": search_url,
                    "detail_url": detail_url,
                    "download_url": final_download_url,
                }
                if attempt + 1 < max(1, attempts):
                    if retry_interval_seconds > 0:
                        time.sleep(retry_interval_seconds)
                    continue
                return not_found_result

            # Current APKCombo pages expose short-lived signed /d or /r2 links.
            artifact_urls = _apkcombo_artifact_urls(
                download_html,
                final_download_url,
                package_name,
            )
            if artifact_urls or re.search(
                r'class=["\'][^"\']*\bvariant\b', download_html, re.I
            ):
                return {
                    "code": "APKCOMBO_AVAILABLE",
                    "available": True,
                    "message": "APKCombo 已找到完全一致的包名和可下载版本",
                    "package_name": package_name,
                    "search_url": search_url,
                    "detail_url": detail_url,
                    "download_url": final_download_url,
                    "artifact_url": artifact_urls[0] if artifact_urls else "",
                    "artifact_urls": artifact_urls,
                }

            # Some old app pages load the real download result through a POST.
            dynamic_path = ""
            dynamic_match = re.search(
                r'fetchData\(["\']([^"\']+)["\']\)', download_html
            )
            if dynamic_match:
                dynamic_path = dynamic_match.group(1)
            else:
                # Legacy pages concatenate a per-app xid in JavaScript:
                # fetchData("/slug/package/" + xid + "/dl")
                xid_match = re.search(
                    r'var\s+xid\s*=\s*["\']([^"\']+)["\']', download_html
                )
                base_match = re.search(
                    r'fetchData\(["\']([^"\']+)["\']\s*\+\s*xid\s*\+\s*["\']([^"\']+)["\']\)',
                    download_html,
                )
                if xid_match and base_match:
                    dynamic_path = (
                        base_match.group(1) + xid_match.group(1) + base_match.group(2)
                    )
            if dynamic_path:
                dynamic_url = urllib.parse.urljoin(final_download_url, dynamic_path)
                form_data = urllib.parse.urlencode({
                    "package_name": package_name,
                    "version": "",
                }).encode("utf-8")
                dynamic_html, _ = _apkcombo_fetch_text(
                    dynamic_url,
                    timeout_seconds=timeout_seconds,
                    data=form_data,
                    referer=final_download_url,
                )
                _apkcombo_reject_unavailable_page(dynamic_html)
                if _apkcombo_page_says_not_found(dynamic_html):
                    not_found_result = {
                        "code": "APKCOMBO_NOT_FOUND",
                        "available": False,
                        "message": "APKCombo 下载数据提示 application was not found",
                        "package_name": package_name,
                        "search_url": search_url,
                        "detail_url": detail_url,
                        "download_url": final_download_url,
                    }
                    if attempt + 1 < max(1, attempts):
                        if retry_interval_seconds > 0:
                            time.sleep(retry_interval_seconds)
                        continue
                    return not_found_result
                artifact_urls = _apkcombo_artifact_urls(
                    dynamic_html,
                    dynamic_url,
                    package_name,
                )
                if artifact_urls or re.search(
                    r'class=["\'][^"\']*\bvariant\b', dynamic_html, re.I
                ):
                    return {
                        "code": "APKCOMBO_AVAILABLE",
                        "available": True,
                        "message": "APKCombo 已找到完全一致的包名和可下载版本",
                        "package_name": package_name,
                        "search_url": search_url,
                        "detail_url": detail_url,
                        "download_url": final_download_url,
                        "artifact_url": artifact_urls[0] if artifact_urls else "",
                        "artifact_urls": artifact_urls,
                    }

            last_error = "APKCombo 页面已打开，但未取得明确的下载结果"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = str(exc) or exc.__class__.__name__
        if attempt + 1 < max(1, attempts) and retry_interval_seconds > 0:
            time.sleep(retry_interval_seconds)

    return {
        "code": "APKCOMBO_CHECK_FAILED",
        "available": None,
        "message": last_error or "APKCombo 自动检查失败，需要人工确认",
        "package_name": package_name,
        "search_url": search_url,
    }


def apply_apkcombo_check_to_precheck_result(result: dict) -> dict:
    """Resolve Play download restrictions through APKCombo when appropriate."""
    if result.get("code") not in {
        "GOOGLE_NO_PACKAGE",
        "DEVICE_UNSUPPORTED",
        "COUNTRY_UNSUPPORTED",
    }:
        return result
    package_name = str(result.get("package_name") or "").strip()
    apkcombo = inspect_apkcombo_package(package_name)
    original_title = str(result.get("title") or result.get("code") or "Google Play 无法下载")
    evidence = list(result.get("evidence") or [])
    evidence.append(apkcombo.get("message") or "已检查 APKCombo")
    source = str(result.get("source") or "").strip()
    source = f"{source} + APKCombo" if source else "APKCombo"

    if apkcombo.get("available") is False:
        return {
            **result,
            "code": "ALL_NETWORK_NO_PACKAGE",
            "title": "全网无包",
            "detail": (
                f"Google Play 结论：{original_title}；"
                f"{apkcombo.get('message')}。按当前规则判定全网无包，暂不适配。"
            ),
            "continue_adaptation": False,
            "evidence": evidence,
            "source": source,
            "apkcombo_result": apkcombo,
        }
    if apkcombo.get("available") is True:
        return {
            **result,
            "code": "APKCOMBO_AVAILABLE",
            "title": "Google Play 无法下载，但 APKCombo 有包",
            "detail": (
                f"Google Play 结论：{original_title}；APKCombo 已找到完全一致包名的"
                "可下载版本，请通过第三方包体继续后续检查。"
            ),
            "continue_adaptation": False,
            "evidence": evidence,
            "source": source,
            "apkcombo_result": apkcombo,
        }
    return {
        **result,
        "code": "APKCOMBO_CHECK_FAILED",
        "title": "APKCombo 自动核验未完成",
        "detail": (
            f"Google Play 结论：{original_title}；APKCombo 自动检查没有取得明确结果，"
            "为避免误判全网无包，需要人工确认。"
        ),
        "continue_adaptation": None,
        "evidence": evidence,
        "source": source,
        "apkcombo_result": apkcombo,
    }


def _normalized_play_store_texts(texts: list[str]) -> list[str]:
    result = []
    seen = set()
    for raw in texts:
        value = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _play_store_has_phrase(texts: list[str], phrases: tuple[str, ...]) -> bool:
    lowered = [text.casefold() for text in texts]
    return any(phrase.casefold() in text for text in lowered for phrase in phrases)


def _is_japanese_play_store_listing(package_name: str, texts: list[str]) -> bool:
    """Recognize a Japanese-targeted package using both package and page text."""
    segments = [part.casefold() for part in str(package_name or "").split(".")]
    if "jp" not in segments:
        return False
    joined = "\n".join(texts)
    # Kana is specific enough to distinguish Japanese copy from Chinese UI
    # text, which shares many CJK ideographs.  Require several characters so a
    # single developer symbol cannot blacklist an otherwise unrelated app.
    kana = re.findall(r"[\u3040-\u30ff\uff66-\uff9f]", joined)
    japanese_lines = sum(
        bool(re.search(r"[\u3040-\u30ff\uff66-\uff9f]", text)) for text in texts
    )
    return len(kana) >= 6 or japanese_lines >= 2


def classify_google_play_page_texts(
    texts: list[str], package_name: str = ""
) -> dict:
    """Classify the visible Play Store page from UI/OCR text.

    Absence of a monetization label is only treated as meaningful after an
    action button or another conclusive Play Store state proves the page loaded.
    """
    visible_texts = _normalized_play_store_texts(texts)
    normalized = [text.casefold() for text in visible_texts]
    has_ads = _play_store_has_phrase(visible_texts, PLAY_STORE_AD_TEXTS)
    has_iap = _play_store_has_phrase(visible_texts, PLAY_STORE_IAP_TEXTS)
    device_unsupported = _play_store_has_phrase(
        visible_texts, PLAY_STORE_DEVICE_UNSUPPORTED_TEXTS
    )
    country_unsupported = _play_store_has_phrase(
        visible_texts, PLAY_STORE_COUNTRY_UNSUPPORTED_TEXTS
    )
    item_not_found = _play_store_has_phrase(
        visible_texts, PLAY_STORE_ITEM_NOT_FOUND_TEXTS
    )
    japanese_package = _is_japanese_play_store_listing(
        package_name, visible_texts
    )
    page_ready = (
        has_ads
        or has_iap
        or device_unsupported
        or country_unsupported
        or item_not_found
        or any(text in PLAY_STORE_READY_TEXTS for text in normalized)
    )

    # The requested listing does not exist, so no download or adaptation can run.
    # This is more conclusive than any cached metadata on the screen.
    if item_not_found:
        code = "GOOGLE_NO_PACKAGE"
        title = "Google Play 无包"
        detail = "Google Play 提示 Item not found，链接对应的应用不存在、已下架或无法获取。"
        continue_adaptation = False
    elif japanese_package:
        code = "JAPANESE_PACKAGE"
        title = "检测到日本包体"
        detail = (
            "包名包含独立的 jp 段，且 Google Play 页面检测到明显日文内容；"
            "按当前规则直接加黑并跳过下载和适配。"
        )
        continue_adaptation = False
    # Monetization is the primary business decision for a real Play page.
    # When ads are visible, preserve both the monetization and restriction in
    # the result. IAP-only remains a blacklist result even on a restricted page.
    elif has_ads:
        if country_unsupported:
            code = "COUNTRY_UNSUPPORTED"
            title = "包含广告，但所在国家或地区不支持"
            detail = "页面标注包含广告，但当前账号所在国家或地区无法下载此应用。"
            continue_adaptation = False
        elif device_unsupported:
            code = "DEVICE_UNSUPPORTED"
            title = "包含广告，但当前设备不支持"
            detail = "页面标注包含广告，但当前设备与此应用不兼容。"
            continue_adaptation = False
        else:
            code = "HAS_ADS"
            title = "检测到包含广告"
            detail = "页面明确标注包含广告，可以继续下载安装和适配。"
            continue_adaptation = True
    elif has_iap and page_ready:
        code = "IAP_ONLY"
        title = "仅检测到应用内购"
        detail = "页面标注应用内购，但未标注包含广告；按当前规则应加黑并跳过。"
        continue_adaptation = False
    # A restriction page often omits the normal monetization labels entirely.
    # Once the restriction copy itself is visible, treating the page as
    # NO_ADS_OR_IAP would incorrectly start an installation that cannot run.
    # Keep IAP_ONLY above these branches so the business rule "IAP only wins"
    # remains unchanged.
    elif country_unsupported:
        code = "COUNTRY_UNSUPPORTED"
        title = "所在国家或地区不支持"
        detail = "当前账号所在国家或地区无法下载此应用。"
        continue_adaptation = False
    elif device_unsupported:
        code = "DEVICE_UNSUPPORTED"
        title = "当前设备不支持"
        detail = "当前设备与此应用不兼容，无法下载此应用。"
        continue_adaptation = False
    elif page_ready:
        code = "NO_ADS_OR_IAP"
        title = "未发现广告或应用内购标识（继续自动适配）"
        detail = (
            "页面已加载，但未发现包含广告或应用内购标识；该结果可能是页面信息未完整展示，"
            "不能据此加黑。将继续下载安装，启动检查后自动检测聚合参数并适配。"
        )
        continue_adaptation = True
    else:
        code = "UNKNOWN"
        title = "暂时无法判断"
        detail = "没有取得足够的 Play Store 页面信息，请等待页面加载后重试。"
        continue_adaptation = None

    evidence = []
    if has_ads:
        evidence.append("发现“包含广告 / Contains ads”标识")
    if has_iap:
        evidence.append("发现“应用内购 / In-app purchases”标识")
    if device_unsupported:
        evidence.append("发现设备不兼容提示")
    if country_unsupported:
        evidence.append("发现国家或地区不可用提示")
    if item_not_found:
        evidence.append("发现“Item not found / 找不到此商品”提示")
    if japanese_package:
        evidence.append("包名包含独立的“jp”段")
        evidence.append("Google Play 页面包含明显日文内容")
    if page_ready:
        evidence.append("Play Store 页面已加载")

    return {
        "code": code,
        "title": title,
        "detail": detail,
        "continue_adaptation": continue_adaptation,
        "page_ready": page_ready,
        "contains_ads": has_ads,
        "contains_iap": has_iap,
        "device_supported": False if device_unsupported else None,
        "country_supported": False if country_unsupported else None,
        "item_found": not item_not_found if item_not_found else None,
        "is_japanese_package": japanese_package,
        "evidence": evidence,
        "visible_texts": visible_texts,
    }


def parse_uiautomator_texts(xml_text: str) -> list[str]:
    """Extract visible text and accessibility descriptions from a UI dump."""
    nodes = parse_uiautomator_nodes(xml_text)
    values = []
    for node in nodes:
        values.extend((node.get("text", ""), node.get("content_desc", "")))
    return _normalized_play_store_texts(values)


def parse_uiautomator_nodes(xml_text: str) -> list[dict]:
    """Extract UI node text, clickability and screen bounds from a dump."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    nodes = []
    for node in root.iter("node"):
        nodes.append({
            "text": node.attrib.get("text", "").strip(),
            "content_desc": node.attrib.get("content-desc", "").strip(),
            "resource_id": node.attrib.get("resource-id", "").strip(),
            "clickable": node.attrib.get("clickable", "false").lower() == "true",
            "enabled": node.attrib.get("enabled", "true").lower() == "true",
            "bounds": node.attrib.get("bounds", "").strip(),
        })
    return nodes


def open_google_play_page(value: str) -> tuple[bool, str, str]:
    """Open a Google Play details page on the connected Android device."""
    package_name = resolve_google_play_package(value)
    if not package_name:
        return False, "请输入有效的 Google Play 链接或应用包名", ""
    try:
        result = _run_adb(
            [
                "shell", "am", "start", "-W",
                "-a", "android.intent.action.VIEW",
                "-d", f"market://details?id={package_name}",
                "-p", "com.android.vending",
            ],
            timeout=15,
        )
    except FileNotFoundError:
        return False, "未找到 ADB 工具", package_name
    except subprocess.TimeoutExpired:
        return False, "打开 Google Play 页面超时", package_name
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "打开失败").strip()
        return False, message, package_name
    return True, "已在手机上打开 Google Play 页面", package_name


def collect_device_ui_nodes() -> list[dict]:
    """Dump the Android UI hierarchy, retrying one transient dump timeout."""
    remote_path = "/sdcard/apk_tool_precheck_window.xml"
    dump_result = None
    for attempt in range(2):
        try:
            dump_result = _run_adb(
                ["shell", "uiautomator", "dump", remote_path], timeout=10
            )
            break
        except subprocess.TimeoutExpired:
            try:
                _run_adb(["shell", "rm", "-f", remote_path], timeout=3)
            except Exception:
                pass
            if attempt >= 1:
                raise
            time.sleep(operation_timeout(0.5))
    if dump_result is None:
        return []
    if dump_result.returncode != 0:
        return []
    try:
        read_result = _run_adb(["shell", "cat", remote_path], timeout=5)
        if read_result.returncode != 0:
            return []
        return parse_uiautomator_nodes(read_result.stdout)
    finally:
        try:
            _run_adb(["shell", "rm", "-f", remote_path], timeout=3)
        except Exception:
            pass


def collect_device_ui_texts() -> list[str]:
    """Dump the current Android UI hierarchy and return visible text."""
    values = []
    for node in collect_device_ui_nodes():
        values.extend((node.get("text", ""), node.get("content_desc", "")))
    return _normalized_play_store_texts(values)


def parse_max_debugger_ad_units(text: str) -> dict:
    """Extract ordered INTER/REWARDED IDs from MAX Debugger shared text."""
    interstitial: list[str] = []
    rewarded: list[str] = []
    current_identifier = ""
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        identifier_match = re.match(r"Identifier\s*-\s*(\S+)", line, re.I)
        if identifier_match:
            unit = identifier_match.group(1).strip()
            current_identifier = unit.lower() if re.fullmatch(r'[0-9a-fA-F]{16}', unit) else ''
            continue
        if line.startswith(('---', '===')):
            current_identifier = ''
        format_match = re.match(r"Format\s*-\s*(\S+)", line, re.I)
        if not format_match or not current_identifier:
            continue
        ad_format = format_match.group(1).strip().casefold()
        target = None
        if ad_format in {"inter", "interstitial"}:
            target = interstitial
        elif ad_format in {"reward", "rewarded", "rewarded_video"}:
            target = rewarded
        if target is not None and current_identifier not in target:
            target.append(current_identifier)
        current_identifier = ""
    if set(interstitial) & set(rewarded):
        interstitial, rewarded = [], []
    return {
        "ok": bool(interstitial or rewarded),
        "interstitial_ids": interstitial,
        "rewarded_ids": rewarded,
        "interstitial_id": interstitial[0] if interstitial else "",
        "rewarded_id": rewarded[0] if rewarded else "",
    }


def _share_receiver_capture_time() -> int:
    try:
        result = _run_adb(
            ["shell", "content", "query", "--uri", SHARE_RECEIVER_URI],
            timeout=8,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return 0
    match = re.search(r"captured_at=(\d+)", result.stdout or "")
    return int(match.group(1)) if match else 0


def _read_share_receiver_text() -> str:
    try:
        result = _run_adb(
            ["shell", "content", "read", "--uri", SHARE_RECEIVER_URI],
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def ensure_share_receiver_installed() -> tuple[bool, str]:
    """Install the bundled lightweight receiver when it is not on the phone."""
    if is_package_installed(SHARE_RECEIVER_PACKAGE):
        return True, "MAX 分享接收器已安装"
    roots = [os.path.dirname(os.path.abspath(__file__))]
    if getattr(sys, "_MEIPASS", ""):
        roots.append(str(sys._MEIPASS))
    candidates = [
        os.path.join(
            root,
            "android",
            "share-receiver",
            "build",
            "apk-tool-share-receiver.apk",
        )
        for root in roots
    ]
    apk_path = next((path for path in candidates if os.path.isfile(path)), "")
    if not apk_path:
        return False, "未找到内置 MAX 分享接收器 APK"
    try:
        result = _run_adb(["install", "-r", apk_path], timeout=90)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return False, f"安装 MAX 分享接收器失败: {exc}"
    if result.returncode != 0 or not is_package_installed(SHARE_RECEIVER_PACKAGE):
        detail = (result.stderr or result.stdout or "未知错误").strip()
        return False, f"安装 MAX 分享接收器失败: {detail}"
    return True, "MAX 分享接收器安装完成"


def capture_max_debugger_ad_units(
    *, timeout_seconds: float = 30,
    expected_package: str = '',
    stop_event=None,
    on_progress=None,
) -> dict:
    """Click MAX Debugger Share, choose our receiver and read captured IDs."""
    def foreground():
        from foreground_state import read_foreground_sample
        def run(args):
            response = _run_adb(args, timeout=2)
            return response.stdout if response.returncode == 0 else ''
        return read_foreground_sample(run, expected_package)

    def owns_debugger():
        focus = foreground()
        return (focus.get('status') == 'target_foreground'
                and focus.get('activity') == 'com.applovin.mediation.MaxDebuggerActivity')

    not_owned = {'ok': False, 'code': 'MAX_DEBUGGER_FOREGROUND_UNVERIFIED',
                 'message': '未确认目标包的 MAX Debugger 在前台'}
    cancelled = {'ok': False, 'code': 'MAX_DEBUGGER_CANCELLED', 'message': '已停止补查'}
    if stop_event is not None and stop_event.is_set():
        return cancelled
    if expected_package and (not active_adb_serial() or not owns_debugger()):
        return not_owned
    receiver_ok, receiver_message = ensure_share_receiver_installed()
    if not receiver_ok:
        return {"ok": False, "code": "SHARE_RECEIVER_UNAVAILABLE", "message": receiver_message}
    if on_progress:
        on_progress(receiver_message)

    before = _share_receiver_capture_time()
    try:
        nodes = collect_device_ui_nodes()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        message = f"MAX Debugger 界面读取超时，跳过辅助提取：{exc}"
        if on_progress:
            on_progress(message)
        return {
            "ok": False,
            "code": "MAX_DEBUGGER_UI_READ_TIMEOUT",
            "message": message,
        }
    share_node = next(
        (
            node
            for node in nodes
            if _node_label(node) in {"share", "分享"}
        ),
        None,
    )
    center = _node_center(share_node or {})
    if not center:
        return {
            "ok": False,
            "code": "MAX_DEBUGGER_SHARE_NOT_FOUND",
            "message": "未检测到 MAX Mediation Debugger 的 Share 按钮",
        }
    if stop_event is not None and stop_event.is_set():
        return cancelled
    if expected_package and not owns_debugger():
        return not_owned
    tap = _run_adb(["shell", "input", "tap", str(center[0]), str(center[1])], timeout=5)
    if tap.returncode != 0:
        return {'ok': False, 'code': 'MAX_DEBUGGER_SHARE_TAP_FAILED', 'message': '点击 Share 未完成'}
    if on_progress:
        on_progress("已点击 MAX Debugger Share，正在选择 APK Tool 接收器")

    deadline = time.monotonic() + max(5.0, float(timeout_seconds))
    receiver_clicked = False
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return cancelled
        try:
            nodes = collect_device_ui_nodes()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            message = f"MAX Debugger 分享界面读取超时，跳过辅助提取：{exc}"
            if on_progress:
                on_progress(message)
            return {
                "ok": False,
                "code": "MAX_DEBUGGER_UI_READ_TIMEOUT",
                "message": message,
            }
        receiver_node = next(
            (
                node
                for node in nodes
                if _node_label(node) in {'apk tool 接收器', 'apktool接收器'}
            ),
            None,
        )
        receiver_center = _node_center(receiver_node or {})
        if receiver_center and not receiver_clicked:
            if expected_package and foreground().get('package') not in {
                    'android', 'com.android.intentresolver', 'com.google.android.intentresolver'}:
                return {'ok': False, 'code': 'MAX_DEBUGGER_SHARE_CHOOSER_UNVERIFIED',
                        'message': '未确认系统分享选择器在前台'}
            tap = _run_adb(
                [
                    "shell", "input", "tap",
                    str(receiver_center[0]), str(receiver_center[1]),
                ],
                timeout=5,
            )
            if tap.returncode != 0:
                return {'ok': False, 'code': 'MAX_DEBUGGER_RECEIVER_TAP_FAILED', 'message': '选择分享接收器未完成'}
            receiver_clicked = True
            if on_progress:
                on_progress("已选择 APK Tool 接收器，等待分享文本")

        captured_at = _share_receiver_capture_time()
        if captured_at > before and (receiver_clicked or not expected_package
                                     or foreground().get('package') == SHARE_RECEIVER_PACKAGE):
            text = _read_share_receiver_text()
            parsed = parse_max_debugger_ad_units(text)
            if parsed.get("ok"):
                parsed.update(
                    {
                        "code": "MAX_DEBUGGER_IDS_CAPTURED",
                        "message": "已从 MAX Mediation Debugger 分享文本提取广告 ID",
                        "captured_at": captured_at,
                        "raw_text": text,
                    }
                )
                return parsed
            return {
                "ok": False,
                "code": "MAX_DEBUGGER_IDS_EMPTY",
                "message": "已收到 MAX Debugger 分享文本，但未解析到 INTER/REWARDED ID",
                "raw_text": text,
            }
        time.sleep(1)
    return {
        "ok": False,
        "code": "MAX_DEBUGGER_SHARE_TIMEOUT",
        "message": "等待 MAX Debugger 分享文本超时",
    }


def get_installed_version_code(package_name: str, serial: str) -> str:
    """Return a verified version for one package on the selected device."""
    if not serial or not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package_name):
        return ''
    try:
        if active_adb_serial() not in (None, serial):
            return ''
        with bound_adb_serial(serial):
            result = _run_adb(['shell', 'pm', 'list', 'packages', '--show-versioncode', package_name], timeout=3)
    except (ValueError, OSError, subprocess.SubprocessError):
        return ''
    if result.returncode:
        return ''
    matches = re.findall(r'^package:' + re.escape(package_name) + r'[ \t]+versionCode:(\d+)[ \t]*\r?$',
                         result.stdout, re.M)
    return matches[0] if len(matches) == 1 else ''


def is_package_installed(package_name: str) -> bool:
    """Return whether Android's package manager can resolve the package."""
    if not resolve_google_play_package(package_name):
        return False
    try:
        result = _run_adb(["shell", "pm", "path", package_name], timeout=8)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0 and "package:" in (result.stdout or "")


def wait_for_package_install_confirmation(
    package_name: str,
    *,
    timeout_seconds: float = INSTALL_RESULT_RECHECK_SECONDS,
    poll_interval_seconds: float = INSTALL_RESULT_RECHECK_INTERVAL_SECONDS,
    on_progress=None,
) -> bool:
    """Reconcile an ambiguous adb result with Android PackageManager.

    ``adb install`` and ``install-multiple`` can time out on the host after
    Android has already committed the PackageInstaller session. Split APKs and
    asset packs are especially prone to finishing a few seconds after adb
    exits, so PackageManager must be the final source of truth.
    """
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return False

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    if on_progress:
        on_progress("安装命令返回异常，正在等待手机确认最终安装状态...")
    while True:
        if is_package_installed(package_name):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        interval = max(0.0, float(poll_interval_seconds))
        time.sleep(min(interval, remaining) if interval else 0)


def parse_launcher_components_from_dumpsys(
    output: str,
    package_name: str,
) -> list[str]:
    """Extract exported launcher candidates from ``dumpsys package`` output.

    Some repackaged apps declare a launcher with an unusual intent filter (for
    example, an additional static MIME type). Android's ``resolve-activity``
    and ``monkey`` can then report no activity even though PackageManager's
    resolver table contains a component that can be started explicitly.
    """
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return []

    candidates: list[str] = []
    current = ""
    component_pattern = re.compile(
        rf"^\s*[0-9a-fA-F]+\s+({re.escape(package_name)}/[^\s]+)\s+filter\b"
    )
    for line in str(output or "").splitlines():
        match = component_pattern.search(line)
        if match:
            current = match.group(1).strip()
            continue
        if not line.strip():
            current = ""
            continue
        if current and 'Category: "android.intent.category.LAUNCHER"' in line:
            if current not in candidates:
                candidates.append(current)
    return candidates


def resolve_app_launcher_components(package_name: str) -> list[str]:
    """Resolve normal and non-standard launcher components for one package."""
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return []

    candidates: list[str] = []
    try:
        resolved = _run_adb(
            [
                "shell", "cmd", "package", "resolve-activity", "--brief",
                "-a", "android.intent.action.MAIN",
                "-c", "android.intent.category.LAUNCHER", package_name,
            ],
            timeout=10,
        )
        output = ((resolved.stdout or "") + (resolved.stderr or "")).strip()
        if resolved.returncode == 0 and "No activity found" not in output:
            for line in output.splitlines():
                component = line.strip()
                if component.startswith(f"{package_name}/") and component not in candidates:
                    candidates.append(component)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    # Do not stop at resolve-activity failure. It is exactly the failure mode
    # seen in MIME-typed/repackaged launchers such as the kickoff package.
    try:
        dumped = _run_adb(["shell", "dumpsys", "package", package_name], timeout=12)
        for component in parse_launcher_components_from_dumpsys(
            (dumped.stdout or "") + (dumped.stderr or ""), package_name
        ):
            if component not in candidates:
                candidates.append(component)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return candidates


def launch_app_with_fallback(package_name: str, *, timeout: float = 20, explicit_only: bool = False) -> dict:
    """Launch an app with monkey, then explicit launcher candidates if needed."""
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {
            "ok": False,
            "method": "",
            "component": "",
            "output": "无效的应用包名",
        }

    if explicit_only:
        # One fresh, package-owned launcher and one bounded start; never a
        # guessed Activity or a repeat of the successful-but-ineffective monkey.
        with operation_budget(timeout):
            state = _run_adb(['get-state'], timeout=2)
            if state.returncode or (state.stdout or '').strip() != 'device':
                status = (state.stdout or '').strip()
                raise RuntimeError('adb: ' + ('device ' + status if status in {'offline', 'unauthorized'} else
                                   (state.stderr or 'no devices/emulators found').strip()))
            if not is_package_installed(package_name):
                return {'ok': False, 'method': 'explicit_activity', 'component': '',
                        'output': '目标应用未安装，不能执行 Activity 启动'}
            components = resolve_app_launcher_components(package_name)
            components = [c for c in components if re.fullmatch(
                re.escape(package_name) + r'/[A-Za-z_$][\w.$]*|'
                + re.escape(package_name) + r'/\.[A-Za-z_$][\w.$]*', c)]
            if not components:
                return {'ok': False, 'method': 'explicit_activity', 'component': '',
                        'output': '未取得本包可解析的启动 Activity'}
            component = components[0]
            started = _run_adb(['shell', 'am', 'start', '-W', '-n', component], timeout=timeout)
            output = ((started.stdout or '') + (started.stderr or '')).strip()
            failed = started.returncode != 0 or bool(re.search(r'Error type|Error:|Exception occurred', output))
            return {'ok': not failed, 'method': 'explicit_activity', 'component': component, 'output': output}

    monkey = _run_adb(
        [
            "shell", "monkey", "-p", package_name,
            "-c", "android.intent.category.LAUNCHER", "1",
        ],
        timeout=timeout,
    )
    monkey_output = ((monkey.stdout or "") + (monkey.stderr or "")).strip()
    if monkey.returncode == 0 and "No activities found" not in monkey_output:
        return {
            "ok": True,
            "method": "monkey",
            "component": "",
            "output": monkey_output,
        }

    attempts = [monkey_output] if monkey_output else []
    for component in resolve_app_launcher_components(package_name):
        started = _run_adb(
            ["shell", "am", "start", "-W", "-n", component],
            timeout=timeout,
        )
        output = ((started.stdout or "") + (started.stderr or "")).strip()
        attempts.append(output)
        failed = (
            started.returncode != 0
            or "Error type" in output
            or "Error:" in output
            or "Exception occurred" in output
        )
        if not failed:
            return {
                "ok": True,
                "method": "explicit_activity",
                "component": component,
                "output": output,
            }
    return {
        "ok": False,
        "method": "",
        "component": "",
        "output": "\n".join(part for part in attempts if part)[-3000:],
    }


def verify_installed_app(package_name: str, *, require_launcher: bool = True) -> dict:
    """Verify PackageManager, UID and launcher state after an installation."""
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {"ok": False, "code": "INVALID_PACKAGE", "message": "无法验收：包名无效"}
    if not is_package_installed(package_name):
        return {
            "ok": False,
            "code": "PACKAGE_NOT_INSTALLED",
            "message": f"未检测到目标包名: {package_name}",
        }

    uid_ok, uid = get_app_uid(package_name)
    if not uid_ok:
        return {
            "ok": False,
            "code": "PACKAGE_UID_UNRESOLVED",
            "message": f"应用已安装，但 UID 验收失败: {uid}",
        }

    launchers = resolve_app_launcher_components(package_name)
    launcher = launchers[0] if launchers else ""

    if require_launcher and not launcher:
        return {
            "ok": False,
            "code": "PACKAGE_NOT_LAUNCHABLE",
            "message": "应用已安装并取得 UID，但没有可启动的桌面 Activity",
            "package_name": package_name,
            "uid": uid,
            "launcher": "",
        }
    return {
        "ok": True,
        "code": "INSTALL_ACCEPTED",
        "message": "安装验收通过",
        "package_name": package_name,
        "uid": uid,
        "launcher": launcher,
    }


def extract_package_name_from_artifact(artifact_path: str) -> str:
    """Best-effort package extraction for APK/XAPK acceptance checks."""
    import zipfile

    path = os.path.abspath(str(artifact_path or ""))
    if not os.path.isfile(path):
        return ""
    if path.casefold().endswith(".xapk") or _zip_contains_apks(path):
        try:
            with zipfile.ZipFile(path, "r") as archive:
                names = {name.casefold(): name for name in archive.namelist()}
                manifest_name = names.get("manifest.json")
                if manifest_name:
                    manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
                    candidate = str(
                        manifest.get("package_name")
                        or manifest.get("packageName")
                        or manifest.get("package")
                        or ""
                    ).strip()
                    if resolve_google_play_package(candidate):
                        return candidate
        except (OSError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeError):
            pass

    candidates = [shutil.which("aapt"), shutil.which("aapt2")]
    candidates.extend(
        sorted(
            glob.glob(os.path.expanduser("~/Library/Android/sdk/build-tools/*/aapt")),
            reverse=True,
        )
    )
    for aapt_path in candidates:
        if not aapt_path or not os.path.isfile(aapt_path):
            continue
        try:
            result = subprocess.run(
                [aapt_path, "dump", "badging", path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = re.search(r"^package:\s+name='([^']+)'", result.stdout, re.M)
        if match and resolve_google_play_package(match.group(1)):
            return match.group(1)
    return ""


_MANIFEST_ATTRIBUTION_SIGNATURES = (
    ("AppsFlyer", ("com.appsflyer", "appsflyer")),
    ("Adjust", ("com.adjust.sdk",)),
    ("AppMetrica", ("io.appmetrica", "com.yandex.metrica", "appmetrica")),
    ("SolarEngine", ("com.reyun.solar", "com.solarengine", "solarengine")),
    ("Singular", ("com.singular.sdk",)),
    ("Tenjin", ("com.tenjin.android",)),
    ("ThinkingData", ("cn.thinkingdata", "thinkingdata")),
    ("Airbridge", ("co.ab180.airbridge",)),
    ("Kochava", ("com.kochava",)),
    ("Branch", ("io.branch.referral",)),
)


def parse_pm_package_paths(output: str) -> list[str]:
    """Return package APK paths from ``pm path`` output in device order."""
    paths: list[str] = []
    for line in str(output or "").splitlines():
        line = line.strip()
        if not line.startswith("package:"):
            continue
        path = line[len("package:") :].strip()
        if path and path not in paths:
            paths.append(path)
    return paths


def select_base_apk_path(paths: list[str]) -> str:
    """Select the installed base APK and never mistake a split for the base."""
    for path in paths or []:
        normalized = str(path or "").strip()
        if normalized.endswith("/base.apk"):
            return normalized
    return ""


def _google_crash_apk_archive(package_name: str) -> Path:
    if not package_name or resolve_google_play_package(package_name) != package_name:
        raise ValueError("包名无效")
    return app_data_dir() / "downloads" / "google-crash-apks" / f"{package_name}.zip"


def has_google_crash_apks(package_name: str) -> bool:
    try:
        return _google_crash_apk_archive(package_name).is_file()
    except (OSError, ValueError):
        return False


def _validate_crash_apk_names(names: list[str]) -> None:
    if (
        "base.apk" not in names or len(set(names)) != len(names)
        or any(not re.fullmatch(r"[A-Za-z0-9_.-]+\.apk", name) for name in names)
    ):
        raise ValueError("APK 列表缺少主包、存在重复或包含无效文件名")


def save_google_crash_apks(package_name: str, serial: str) -> int:
    """Pull the installed APK set and atomically publish it for G99 reuse."""
    archive_path = _google_crash_apk_archive(package_name)
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    def installed_paths() -> list[str]:
        result = _run_adb(["shell", "pm", "path", package_name])
        if result.returncode:
            raise OSError(result.stderr.strip() or "无法读取设备上的 APK 路径")
        return parse_pm_package_paths(result.stdout)

    with bound_adb_serial(serial), tempfile.TemporaryDirectory(dir=archive_path.parent) as tmp:
        work = Path(tmp)
        paths = installed_paths()
        names = [os.path.basename(path) for path in paths]
        _validate_crash_apk_names(names)
        staged = work / "package.zip"
        with zipfile.ZipFile(staged, "w") as archive:
            for remote_path, name in zip(paths, names):
                local_path = work / name
                result = _run_adb(["pull", remote_path, str(local_path)], timeout=120)
                if result.returncode:
                    raise OSError(result.stderr.strip() or f"导出 {name} 失败")
                with zipfile.ZipFile(local_path) as apk:
                    if "AndroidManifest.xml" not in apk.namelist():
                        raise ValueError(f"{name} 缺少 AndroidManifest.xml")
                archive.write(local_path, name)
                local_path.unlink()
        if set(installed_paths()) != set(paths):
            raise OSError("导出期间设备安装包发生变化")
        os.replace(staged, archive_path)
    return len(paths)


def install_google_crash_apks(package_name: str, serial: str, *, cancelled=None) -> dict:
    """Install the complete locally saved APK set on the selected G99."""
    try:
        archive_path = _google_crash_apk_archive(package_name)
        with zipfile.ZipFile(archive_path) as archive, tempfile.TemporaryDirectory() as tmp:
            entries = archive.infolist()
            _validate_crash_apk_names([entry.filename for entry in entries])
            apks = []
            for entry in entries:
                if cancelled and cancelled():
                    return {"ok": False, "code": "DOWNLOAD_PAUSED", "message": "已取消电脑缓存安装"}
                path = Path(tmp) / entry.filename
                with archive.open(entry) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target)
                apks.append(str(path))
            if cancelled and cancelled():
                return {"ok": False, "code": "DOWNLOAD_PAUSED", "message": "已取消电脑缓存安装"}
            with bound_adb_serial(serial):
                ok, message = _install_apks(apks)
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
        ok, message = False, str(exc)
    return {
        "ok": ok,
        "code": "LOCAL_APK_INSTALLED" if ok else "LOCAL_APK_INSTALL_FAILED",
        "message": f"电脑缓存：{message}",
    }


def detect_manifest_attribution_platforms(manifest_text: str) -> dict:
    """Detect attribution SDKs from decoded AndroidManifest content.

    The match list intentionally uses SDK namespaces rather than generic words
    such as ``attribution``. Android itself exposes attribution permissions and
    APIs that do not prove an app uses an attribution platform.
    """
    compact = str(manifest_text or "").casefold()
    platforms: list[str] = []
    evidence: list[str] = []
    for platform, signatures in _MANIFEST_ATTRIBUTION_SIGNATURES:
        matched = next((item for item in signatures if item in compact), "")
        if not matched:
            continue
        platforms.append(platform)
        evidence.append(f"{platform}: {matched}")
    return {
        "platforms": platforms,
        "evidence": evidence,
    }


def _android_manifest_dump_candidates() -> list[tuple[str, str]]:
    """Return available Android build tools as ``(kind, path)`` pairs."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(kind: str, path: str | None) -> None:
        value = str(path or "").strip()
        if not value or value in seen or not os.path.isfile(value):
            return
        seen.add(value)
        candidates.append((kind, value))

    _add("aapt2", shutil.which("aapt2"))
    _add("aapt", shutil.which("aapt"))
    sdk_roots = [
        os.environ.get("ANDROID_SDK_ROOT"),
        os.environ.get("ANDROID_HOME"),
        os.path.expanduser("~/Library/Android/sdk"),
        os.path.expanduser("~/Android/Sdk"),
    ]
    for root in sdk_roots:
        if not root:
            continue
        build_tools = os.path.join(root, "build-tools", "*")
        for path in sorted(glob.glob(os.path.join(build_tools, "aapt2")), reverse=True):
            _add("aapt2", path)
        for path in sorted(glob.glob(os.path.join(build_tools, "aapt")), reverse=True):
            _add("aapt", path)
    return candidates


def dump_apk_android_manifest(apk_path: str, *, timeout_seconds: float = 30) -> dict:
    """Decode an APK's binary manifest with the locally installed SDK tools."""
    apk_path = os.path.abspath(str(apk_path or ""))
    if not os.path.isfile(apk_path):
        return {
            "ok": False,
            "code": "BASE_APK_NOT_FOUND",
            "message": "拉取后的 base.apk 不存在",
            "text": "",
        }
    candidates = _android_manifest_dump_candidates()
    if not candidates:
        return {
            "ok": False,
            "code": "ANDROID_BUILD_TOOL_NOT_FOUND",
            "message": "未找到 aapt/aapt2，无法读取 AndroidManifest.xml",
            "text": "",
        }
    last_error = ""
    deadline = time.monotonic() + timeout_seconds
    for kind, executable in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        command = (
            [executable, "dump", "xmltree", "--file", "AndroidManifest.xml", apk_path]
            if kind == "aapt2"
            else [executable, "dump", "xmltree", apk_path, "AndroidManifest.xml"]
        )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=remaining,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_error = str(exc)
            continue
        text = str(result.stdout or "").strip()
        if result.returncode == 0 and text:
            return {
                "ok": True,
                "code": "ANDROID_MANIFEST_DECODED",
                "message": "已读取 AndroidManifest.xml",
                "text": text,
                "tool": executable,
            }
        last_error = str(result.stderr or result.stdout or "").strip()
    return {
        "ok": False,
        "code": "ANDROID_MANIFEST_DECODE_FAILED",
        "message": f"AndroidManifest.xml 解析失败: {last_error or '未知错误'}",
        "text": "",
    }


def inspect_installed_package_attribution(
    package_name: str,
    *,
    adb_path: str | None = None,
    serial: str | None = None,
) -> dict:
    """Use the installed base.apk as a fallback attribution data source.

    Temporary APK and decoded data live only inside a temporary directory and
    are removed before this function returns.
    """
    package_name = str(package_name or "").strip()
    adb = str(adb_path or get_adb_path() or "").strip()
    if serial is not None and not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
        return {'ok': False, 'code': 'DEVICE_IDENTITY_INVALID', 'message': '归因补查设备身份无效'}
    prefix = [adb, '-s', serial] if serial else _adb_prefix(adb)
    if not package_name:
        return {
            "ok": False,
            "code": "PACKAGE_NAME_EMPTY",
            "message": "缺少包名，无法检查 AndroidManifest.xml",
        }
    if not adb:
        return {
            "ok": False,
            "code": "ADB_NOT_FOUND",
            "message": "未找到 ADB 工具",
        }
    try:
        path_result = subprocess.run(
            [*prefix, "shell", "pm", "path", package_name],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=operation_timeout(20),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "code": "PACKAGE_PATH_QUERY_FAILED",
            "message": f"读取应用安装路径失败: {exc}",
        }
    paths = parse_pm_package_paths(path_result.stdout)
    remote_base_apk = select_base_apk_path(paths)
    if path_result.returncode != 0 or not remote_base_apk:
        detail = str(path_result.stderr or path_result.stdout or "").strip()
        return {
            "ok": False,
            "code": "BASE_APK_PATH_NOT_FOUND",
            "message": f"未找到已安装应用的 base.apk 路径{f': {detail}' if detail else ''}",
            "paths": paths,
        }
    with tempfile.TemporaryDirectory(prefix="apk-tool-manifest-") as temp_dir:
        local_base_apk = os.path.join(temp_dir, "base.apk")
        try:
            pull_result = subprocess.run(
                [*prefix, "pull", remote_base_apk, local_base_apk],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=operation_timeout(120),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "ok": False,
                "code": "BASE_APK_PULL_FAILED",
                "message": f"拉取 base.apk 失败: {exc}",
                "remote_path": remote_base_apk,
            }
        if pull_result.returncode != 0 or not os.path.isfile(local_base_apk):
            detail = str(pull_result.stderr or pull_result.stdout or "").strip()
            return {
                "ok": False,
                "code": "BASE_APK_PULL_FAILED",
                "message": f"拉取 base.apk 失败{f': {detail}' if detail else ''}",
                "remote_path": remote_base_apk,
            }
        decoded = (dump_apk_android_manifest(local_base_apk, timeout_seconds=operation_timeout(30))
                   if serial else dump_apk_android_manifest(local_base_apk))
        if not decoded.get("ok"):
            decoded["remote_path"] = remote_base_apk
            return decoded
        detected = detect_manifest_attribution_platforms(decoded.get("text", ""))
        platforms = detected["platforms"]
        return {
            "ok": True,
            "code": (
                "MANIFEST_ATTRIBUTION_FOUND"
                if platforms
                else "MANIFEST_ATTRIBUTION_NOT_FOUND"
            ),
            "message": (
                f"AndroidManifest.xml 检测到归因平台: {', '.join(platforms)}"
                if platforms
                else "AndroidManifest.xml 未检测到已知归因平台"
            ),
            "package_name": package_name,
            "remote_path": remote_base_apk,
            "platforms": platforms,
            "evidence": detected["evidence"],
        }


def push_apk_with_acceptance(
    apk_path: str,
    *,
    expected_package: str = "",
    on_progress=None,
) -> tuple[bool, str]:
    """Install an artifact and reconcile the host result with the phone."""
    package_name = resolve_google_play_package(expected_package)
    if not package_name and os.path.isfile(apk_path):
        package_name = extract_package_name_from_artifact(apk_path)

    ok, message = push_apk(apk_path)
    if not package_name:
        return ok, message

    if not ok:
        if not wait_for_package_install_confirmation(
            package_name,
            on_progress=on_progress,
        ):
            return False, message
        message = "ADB 安装结果异常，但手机已确认安装完成"

    acceptance = verify_installed_app(package_name)
    if not acceptance.get("ok"):
        return False, f"安装验收失败: {acceptance.get('message', '未知原因')}"
    return True, (
        f"{message}；验收通过（包名 {package_name}，UID {acceptance['uid']}，"
        f"启动页 {acceptance['launcher']}）"
    )


def _node_label(node: dict) -> str:
    return re.sub(r"\s+", " ", str(node.get("text") or node.get("content_desc") or "")).strip().casefold()


def _node_center(node: dict) -> tuple[int, int] | None:
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if not match:
        return None
    left, top, right, bottom = (int(value) for value in match.groups())
    if right <= left or bottom <= top:
        return None
    return (left + right) // 2, (top + bottom) // 2


def _find_action_node(nodes: list[dict], labels: set[str]) -> dict | None:
    normalized_labels = {label.casefold() for label in labels}
    for node in nodes:
        if not node.get("enabled", True):
            continue
        if any(re.sub(r"\s+", " ", str(node.get(key) or "")).strip().casefold()
               in normalized_labels for key in ("text", "content_desc")) and _node_center(node) is not None:
            return node
    return None


def _tap_ui_node(node: dict) -> bool:
    center = _node_center(node)
    if center is None:
        return False
    try:
        result = _run_adb(
            ["shell", "input", "tap", str(center[0]), str(center[1])], timeout=5
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    return result.returncode == 0


NOTIFICATION_PERMISSION_PROMPT_PHRASES = (
    "send you notifications",
    "send notifications",
    "发送通知",
    "通知权限",
)
NOTIFICATION_PERMISSION_DENY_LABELS = {
    "don't allow",
    "don’t allow",
    "不允许",
    "拒绝",
}

SAFE_FIRST_RUN_BLOCKED_PHRASES = (
    "purchase",
    "subscribe",
    "subscription",
    "payment",
    "buy now",
    "delete account",
    "restore purchase",
    "购买",
    "订阅",
    "付款",
    "删除账号",
)
SAFE_FIRST_RUN_CONTEXT_PHRASES = (
    "privacy policy",
    "terms of service",
    "terms & conditions",
    "data collection",
    "consent",
    "welcome",
    "tutorial",
    "select language",
    "choose language",
    "sign in",
    "log in",
    "create account",
    "隐私政策",
    "服务条款",
    "用户协议",
    "欢迎",
    "教程",
    "选择语言",
    "登录",
    "注册",
)
GUEST_LOGIN_LABELS = {
    "continue as guest", "log in as guest", "login as guest", "sign in as guest",
    "play as guest", "continue without signing in", "continue without login",
    "use without an account", "guest", "游客继续", "游客登录", "游客模式", "无需登录",
}
SAFE_FIRST_RUN_ACTION_LABELS = GUEST_LOGIN_LABELS | {
    "continue",
    "continue as guest",
    "accept",
    "agree",
    "i agree",
    "next",
    "skip",
    "not now",
    "later",
    "got it",
    "get started",
    "start",
    "继续",
    "游客继续",
    "接受",
    "同意",
    "下一步",
    "跳过",
    "暂不",
    "稍后",
    "知道了",
    "开始",
}
GOOGLE_SIGN_IN_REQUIRED_PHRASES = (
    "sign in with google",
    "continue with google",
    "使用 google 登录",
    "使用google登录",
    "通过 google 登录",
    "通过google登录",
)
LOGIN_BYPASS_LABELS = GUEST_LOGIN_LABELS | {
    "continue as guest",
    "continue without signing in",
    "continue without login",
    "use without an account",
    "skip",
    "not now",
    "maybe later",
    "guest",
    "游客继续",
    "游客登录",
    "游客模式",
    "无需登录",
    "跳过",
    "暂不登录",
    "暂不",
    "稍后",
}
LANGUAGE_CONTEXT_PHRASES = (
    "select language",
    "choose language",
    "选择语言",
)
ENGLISH_LANGUAGE_LABELS = {"english", "english (us)", "英语"}

ANR_WAIT_LABELS = {"wait", "等待", "继续等待"}
ANR_REPEAT_THRESHOLD = 3
ANR_ACTION_COOLDOWN_SECONDS = 5


def parse_focused_anr_package(window_text: str) -> str:
    """Return the package owning the currently focused Android ANR dialog."""
    for line in (window_text or "").splitlines():
        if not any(
            marker in line
            for marker in ("mCurrentFocus", "mFocusedApp", "topFocusedDisplayId")
        ):
            continue
        match = re.search(
            r"Application Not Responding:\s*([A-Za-z0-9_.$-]+)", line
        )
        if match:
            return match.group(1)
    return ""


def get_focused_anr_package() -> str:
    """Read the package name from Android's currently focused ANR window."""
    try:
        result = _run_adb(["shell", "dumpsys", "window", "windows"], timeout=8)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return parse_focused_anr_package(
        (result.stdout or "") + (result.stderr or "")
    )


def dismiss_anr_wait_dialog(package_name: str) -> dict:
    """Choose Wait on the target app's focused ANR dialog when possible."""
    package_name = resolve_google_play_package(package_name)
    focused_package = get_focused_anr_package()
    if not package_name or focused_package != package_name:
        return {
            "dismissed": False,
            "code": "NO_TARGET_ANR_DIALOG",
            "message": "未发现当前应用的无响应弹窗",
        }
    try:
        nodes = collect_device_ui_nodes()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {
            "dismissed": False,
            "code": "ANR_UI_READ_FAILED",
            "message": str(exc) or "无法读取无响应弹窗",
        }
    wait_node = _find_action_node(nodes, ANR_WAIT_LABELS)
    if wait_node is None:
        wait_node = next(
            (
                node
                for node in nodes
                if node.get("enabled", True)
                and str(node.get("resource_id") or "").endswith("aerr_wait")
                and _node_center(node) is not None
            ),
            None,
        )
    if wait_node is None:
        return {
            "dismissed": False,
            "code": "ANR_WAIT_BUTTON_NOT_FOUND",
            "message": "发现应用无响应弹窗，但没有找到“等待”按钮",
        }
    if not _tap_ui_node(wait_node):
        return {
            "dismissed": False,
            "code": "ANR_WAIT_TAP_FAILED",
            "message": "点击无响应弹窗的“等待”按钮失败",
        }
    return {
        "dismissed": True,
        "code": "ANR_WAIT_SELECTED",
        "message": "检测到应用偶发无响应，已自动点击“等待”并继续适配",
    }


def dismiss_notification_permission_dialog(
    nodes: list[dict] | None = None,
) -> dict:
    """Dismiss only Android's notification permission prompt.

    Other permission prompts are intentionally left untouched because denying
    storage, camera or other capabilities can change the app's test behavior.
    """
    if nodes is None:
        try:
            nodes = collect_device_ui_nodes()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return {
                "dismissed": False,
                "code": "UI_READ_FAILED",
                "message": str(exc) or "无法读取设备界面",
            }
    visible = "\n".join(
        str(value or "").casefold()
        for node in nodes
        for value in (node.get("text"), node.get("content_desc"))
        if value
    )
    if not any(
        phrase.casefold() in visible
        for phrase in NOTIFICATION_PERMISSION_PROMPT_PHRASES
    ):
        return {
            "dismissed": False,
            "code": "NO_NOTIFICATION_PERMISSION_DIALOG",
            "message": "未发现通知权限弹窗",
        }

    deny_node = _find_action_node(nodes, NOTIFICATION_PERMISSION_DENY_LABELS)
    if deny_node is None:
        deny_node = next(
            (
                node
                for node in nodes
                if node.get("enabled", True)
                and str(node.get("resource_id") or "").endswith(
                    (
                        "permission_deny_button",
                        "permission_deny_and_dont_ask_again_button",
                    )
                )
                and _node_center(node) is not None
            ),
            None,
        )
    if deny_node is None:
        return {
            "dismissed": False,
            "code": "NOTIFICATION_DENY_BUTTON_NOT_FOUND",
            "message": "发现通知权限弹窗，但没有找到“不允许”按钮",
        }
    if not _tap_ui_node(deny_node):
        return {
            "dismissed": False,
            "code": "NOTIFICATION_DENY_TAP_FAILED",
            "message": "点击通知权限“不允许”按钮失败",
        }
    return {
        "dismissed": True,
        "code": "NOTIFICATION_PERMISSION_DISMISSED",
        "message": "已自动点击通知权限“不允许”，继续聚合适配",
    }


def dismiss_safe_first_run_dialog(nodes: list[dict] | None = None) -> dict:
    """Advance only low-risk first-run screens using exact UI evidence.

    Purchase, subscription and account-deletion screens are explicitly never
    touched. Generic action labels are clicked only when a known onboarding,
    privacy or language context is visible; this avoids blind coordinate taps.
    """
    if nodes is None:
        try:
            nodes = collect_device_ui_nodes()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return {
                "dismissed": False,
                "code": "UI_READ_FAILED",
                "message": str(exc) or "无法读取设备界面",
            }
    visible = "\n".join(
        str(value or "").casefold()
        for node in nodes
        for value in (node.get("text"), node.get("content_desc"))
        if value
    )
    if any(phrase.casefold() in visible for phrase in SAFE_FIRST_RUN_BLOCKED_PHRASES):
        return {
            "dismissed": False,
            "code": "SENSITIVE_DIALOG_SKIPPED",
            "message": "发现购买、订阅或账号敏感页面，自动化未点击",
        }

    if any(phrase.casefold() in visible for phrase in LANGUAGE_CONTEXT_PHRASES):
        language_node = _find_action_node(nodes, ENGLISH_LANGUAGE_LABELS)
        if language_node is not None and _tap_ui_node(language_node):
            return {
                "dismissed": True,
                "code": "FIRST_RUN_LANGUAGE_SELECTED",
                "message": "已在首启语言页选择 English",
            }

    # Prefer an explicit guest path even when a generic Continue is also visible.
    guest_node = _find_action_node(nodes, GUEST_LOGIN_LABELS)
    if guest_node is not None:
        action_node = guest_node
    elif not any(
        phrase.casefold() in visible for phrase in SAFE_FIRST_RUN_CONTEXT_PHRASES
    ):
        # Only explicit guest actions are safe without contextual evidence.
        # A generic "Skip" may belong to a rewarded ad and must not be tapped.
        guest_labels = GUEST_LOGIN_LABELS | {"游客"}
        action_node = _find_action_node(nodes, guest_labels)
    else:
        action_node = _find_action_node(nodes, SAFE_FIRST_RUN_ACTION_LABELS)
    if action_node is None:
        return {
            "dismissed": False,
            "code": "NO_SAFE_FIRST_RUN_DIALOG",
            "message": "未发现可安全自动处理的首启弹窗",
        }
    if not _tap_ui_node(action_node):
        return {
            "dismissed": False,
            "code": "FIRST_RUN_ACTION_TAP_FAILED",
            "message": "发现安全首启按钮，但点击失败",
        }
    label = str(action_node.get("text") or action_node.get("content_desc") or "")
    return {
        "dismissed": True,
        "code": "SAFE_FIRST_RUN_DIALOG_DISMISSED",
        "message": f"已自动处理首启弹窗：{label or '继续'}",
        "guest_entry": action_node is guest_node,
    }


def detect_mandatory_google_login_screen(package_name: str = "") -> dict:
    """Detect an app gate that cannot be passed without Google sign-in.

    A Google sign-in button alone is not sufficient: many apps also expose a
    guest/skip path.  Such a path keeps the app adaptable and is deliberately
    reported as non-terminal here so ``dismiss_safe_first_run_dialog`` can
    select it.
    """
    try:
        nodes = collect_device_ui_nodes()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {
            "required": False,
            "code": "UI_READ_FAILED",
            "message": str(exc) or "无法读取设备界面",
        }

    labels = [
        str(value or "").strip().casefold()
        for node in nodes
        for value in (node.get("text"), node.get("content_desc"))
        if str(value or "").strip()
    ]
    visible = "\n".join(labels)
    has_google_sign_in = google_login_screen(visible)
    if not has_google_sign_in:
        return {
            "required": False,
            "code": "NO_MANDATORY_GOOGLE_LOGIN",
            "message": "未发现强制 Google 登录页面",
        }

    # A disabled/unlocatable guest label still disproves "no bypass". Do not
    # blacklist merely because a button cannot currently be tapped.
    if any(re.sub(r"\s+", " ", label) in LOGIN_BYPASS_LABELS for label in labels):
        return {
            "required": False,
            "code": "GOOGLE_LOGIN_HAS_BYPASS",
            "message": "页面提供免登录入口，继续自动化适配",
        }
    # Flutter/custom UI can expose Google but omit the guest control in XML.
    # Confirm the visual screen before allowing a destructive terminal result.
    try:
        with operation_budget(8):
            if package_name:
                from foreground_state import read_foreground_sample
                def focused():
                    return read_foreground_sample(
                        lambda args: _run_adb(args, timeout=operation_timeout(2)).stdout,
                        package_name,
                    ).get("status") == "target_foreground"
                if not focused():
                    return {"required": False, "code": "GOOGLE_LOGIN_UNVERIFIED",
                            "message": "目标应用前台未确认，登录入口待复检"}
            visual_text = collect_device_ocr_text()
            if package_name and not focused():
                visual_text = ""
    except (OSError, subprocess.SubprocessError):
        visual_text = ""
    visual_labels = [re.sub(r"\s+", " ", line).strip().casefold()
                     for line in visual_text.splitlines() if line.strip()]
    visual = "\n".join(visual_labels)
    if any(re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", visual)
           for label in LOGIN_BYPASS_LABELS):
        return {"required": False, "code": "GOOGLE_LOGIN_HAS_BYPASS",
                "message": "截图发现免登录入口；界面节点未完整暴露，需进入后再检测聚合参数"}
    if not visual or not google_login_screen(visual):
        return {"required": False, "code": "GOOGLE_LOGIN_UNVERIFIED",
                "message": "登录页视觉确认不可用或界面已变化，不能判定无免登录入口，待复检"}
    return {
        "required": True,
        "code": "GOOGLE_LOGIN_REQUIRED",
        "message": "检测到 Google 登录页，当前未确认可用免登录入口，需要人工确认",
        "evidence": next(
            (
                label
                for label in labels
                if any(
                    phrase.casefold() in label
                    for phrase in GOOGLE_SIGN_IN_REQUIRED_PHRASES
                )
            ),
            "Sign in with Google",
        ),
    }


def dismiss_safe_interrupting_dialog() -> dict:
    """Handle safe interrupting UI from one shared, best-effort snapshot."""
    try:
        nodes = collect_device_ui_nodes()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {
            "dismissed": False,
            "code": "UI_READ_FAILED",
            "message": (
                "UI 层级读取超时，已跳过首启弹窗检查并继续自动化："
                f"{exc}"
            ),
        }
    notification = dismiss_notification_permission_dialog(nodes)
    if notification.get("dismissed"):
        return notification
    return dismiss_safe_first_run_dialog(nodes)


def retry_owned_notification_permission(package: str, uid: str, *, stop_event=None) -> dict:
    """Retry only the existing notification-deny action after proving its caller.

    No permission grants, settings changes or generic buttons are introduced.
    The selected device binding and outer operation budget are inherited.
    """
    from permission_recovery import permission_owner
    def cancelled():
        return stop_event is not None and stop_event.is_set()
    if cancelled():
        return {'dismissed':False,'code':'PERMISSION_RECOVERY_CANCELLED', 'stage':'before_owner_check'}
    if not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package) or not str(uid or '').isdigit():
        return {'dismissed':False,'code':'PERMISSION_OWNER_UNVERIFIED'}
    stage = 'owner_check'
    try:
        with operation_budget(8):
            def current():
                result = _run_adb(['shell','dumpsys','activity','activities'], timeout=2)
                if result.returncode:
                    return None
                value = result.stdout
                text = value.decode('utf-8',errors='replace') if isinstance(value,bytes) else value
                return permission_owner(text, package, uid)
            owner = current()
            if cancelled():
                return {'dismissed':False,'code':'PERMISSION_RECOVERY_CANCELLED'}
            if not owner:
                return {'dismissed':False,'code':'PERMISSION_OWNER_UNVERIFIED', 'stage':stage}
            stage = 'ui_snapshot'
            nodes = collect_device_ui_nodes()
            if cancelled():
                return {'dismissed':False,'code':'PERMISSION_RECOVERY_CANCELLED'}
            # UI collection can take time. Recheck the exact resumed record
            # before using any node from the snapshot.
            stage = 'owner_recheck'
            if current() != owner:
                return {'dismissed':False,'code':'PERMISSION_OWNER_CHANGED', 'stage':stage}
            if cancelled():
                return {'dismissed':False,'code':'PERMISSION_RECOVERY_CANCELLED'}
            stage = 'notification_action'
            result = dismiss_notification_permission_dialog(nodes)
            return {**result,'owner_verified':True,'target_package':package, 'stage':stage,
                    'notification_prompt_detected':result.get('code') != 'NO_NOTIFICATION_PERMISSION_DIALOG'}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        return {'dismissed':False,'code':'PERMISSION_RECOVERY_READ_FAILED',
                'stage':stage, 'error_type':type(exc).__name__}


REWARDED_AD_ACTION_LABELS = {
    "watch ad", "watch an ad", "watch video", "watch a video",
    "watch ad to get reward", "watch video to get reward",
    "观看广告", "看广告", "观看视频", "看视频", "广告领奖励",
}


def trigger_visible_rewarded_ad() -> dict:
    """Tap one explicit rewarded-ad control, never a generic game button."""
    try:
        nodes = collect_device_ui_nodes()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return {"triggered": False, "code": "UI_READ_FAILED", "message": str(exc)}
    visible = "\n".join(
        str(value or "").casefold()
        for node in nodes
        for value in (node.get("text"), node.get("content_desc"))
        if value
    )
    if any(phrase.casefold() in visible for phrase in SAFE_FIRST_RUN_BLOCKED_PHRASES):
        return {
            "triggered": False,
            "code": "SENSITIVE_SCREEN_SKIPPED",
            "message": "当前页面包含购买或订阅内容，跳过自动点击激励入口",
        }
    if "mediation debugger" in visible or "max debugger" in visible:
        return {
            "triggered": False,
            "code": "MEDIATION_DEBUGGER_SKIPPED",
            "message": "当前为聚合调试页，等待返回游戏后再查找激励入口",
        }
    node = _find_action_node(
        [item for item in nodes if item.get("clickable")],
        REWARDED_AD_ACTION_LABELS,
    )
    if node is None:
        return {
            "triggered": False,
            "code": "REWARDED_ENTRY_NOT_VISIBLE",
            "message": "页面未暴露明确的激励广告按钮；继续监听，必要时人工触发",
        }
    label = str(node.get("text") or node.get("content_desc") or "").strip()
    if not _tap_ui_node(node):
        return {
            "triggered": False,
            "code": "REWARDED_ENTRY_TAP_FAILED",
            "message": f"找到激励入口“{label}”，但点击失败",
        }
    return {
        "triggered": True,
        "code": "REWARDED_ENTRY_TAPPED",
        "message": f"已点击激励入口“{label}”，等待目标广告请求及展示",
    }


def install_google_play_app(
    package_name: str,
    timeout_seconds: float = 600,
    poll_interval_seconds: float = 3,
    on_progress=None,
    return_after_start: bool = False,
    cancelled=None,
) -> dict:
    """Click Play Store's Install button and optionally wait for installation."""
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {
            "ok": False,
            "code": "INVALID_PACKAGE",
            "message": "无效的应用包名",
        }
    def stopped():
        return cancelled is not None and cancelled()

    def stopped_result():
        return {"ok": False, "code": "DOWNLOAD_CANCELLED", "message": "用户已停止 Google Play 下载检查"}

    if stopped():
        return stopped_result()
    timer = ElapsedBudget(max(1, timeout_seconds), clock=time.monotonic, wall_clock=time.time)
    with operation_budget(min(30, timer.remaining)):
        installed = is_package_installed(package_name)
    if stopped():
        return stopped_result()
    if installed:
        return {
            "ok": True,
            "code": "ALREADY_INSTALLED",
            "message": "应用已经安装，无需重复下载",
        }

    install_labels = {"安装", "install"}
    confirmation_labels = {
        "安装", "install", "继续", "continue", "确定", "ok", "接受", "accept"
    }
    # Waiting for a missing control is different from downloading a real APK.
    # Slow downloads retain the caller's budget after a successful Install tap.
    button_wait_seconds = min(30, timer.limit)
    install_clicked = False
    last_texts: list[str] = []

    def phase_remaining():
        return timer.remaining if install_clicked else min(
            timer.remaining, max(0, button_wait_seconds - timer.elapsed))

    def pause():
        until = time.monotonic() + min(max(0, poll_interval_seconds), phase_remaining())
        while not stopped():
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(.2, remaining))

    while timer.remaining > 0:
        if stopped():
            return stopped_result()
        if phase_remaining() <= 0:
            break
        with operation_budget(phase_remaining()):
            installed = is_package_installed(package_name)
        if stopped():
            return stopped_result()
        if installed:
            return {
                "ok": True,
                "code": "INSTALLED",
                "message": "Google Play 下载并安装完成",
            }

        try:
            with operation_budget(phase_remaining()):
                nodes = collect_device_ui_nodes()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            nodes = []
        if stopped():
            return stopped_result()
        texts = _normalized_play_store_texts([
            value
            for node in nodes
            for value in (node.get("text", ""), node.get("content_desc", ""))
        ])
        if texts:
            last_texts = texts
        page_result = classify_google_play_page_texts(texts, package_name)
        if page_result["code"] in {
            "GOOGLE_NO_PACKAGE",
            "DEVICE_UNSUPPORTED",
            "COUNTRY_UNSUPPORTED",
        }:
            return {
                "ok": False,
                "code": page_result["code"],
                "message": page_result["detail"],
            }
        if _play_store_has_phrase(texts, PLAY_STORE_AUTH_REQUIRED_TEXTS):
            return {
                "ok": False,
                "code": "AUTH_REQUIRED",
                "message": "Google Play 要求登录或身份验证，已停止自动下载",
            }

        if timer.remaining <= 0 or (not install_clicked and timer.elapsed >= button_wait_seconds):
            break
        labels = confirmation_labels if install_clicked else install_labels
        action_node = _find_action_node(nodes, labels)
        if action_node is not None:
            with operation_budget(phase_remaining()):
                tapped = _tap_ui_node(action_node)
            if stopped():
                return stopped_result()
            if tapped:
                install_clicked = True
                if on_progress:
                    on_progress("已点击安装，Google Play 将在后台下载")
                if return_after_start:
                    return {
                        "ok": None,
                        "code": "DOWNLOAD_STARTED",
                        "message": "已发起 Google Play 下载，转入后台等待安装",
                    }
                pause()
                continue

        if not install_clicked and texts:
            # A conclusive page without an Install button should not be tapped by coordinates.
            if any(text.casefold() in {"play", "打开", "uninstall", "卸载"} for text in texts):
                return {
                    "ok": False,
                    "code": "INSTALL_BUTTON_NOT_FOUND",
                    "message": "页面没有找到“安装”按钮，且系统未检测到应用已安装",
                }

        if on_progress:
            on_progress(
                "正在等待安装完成..." if install_clicked else
                f"正在等待“安装”按钮出现（剩余 {max(0, int(button_wait_seconds - timer.elapsed))} 秒）..."
            )
        pause()

    if stopped():
        return stopped_result()
    if not install_clicked:
        message = "Google Play 未出现可用安装按钮，已结束等待"
    else:
        message = "Google Play 下载或安装超时"
    return {
        "ok": False,
        "code": "INSTALL_TIMEOUT" if install_clicked else "INSTALL_BUTTON_NOT_FOUND",
        "message": message,
        "visible_texts": last_texts,
    }


def extract_package_crash_evidence(log_text: str, package_name: str) -> dict:
    """Extract explicit crash evidence and its historical rule judgement."""
    return classify_crash_log(log_text, package_name)


def extract_package_runtime_failure_evidence(log_text: str, package_name: str) -> dict:
    """Detect a target-specific automation injection compatibility warning.

    Missing app/SDK classes from ZygoteHole's plugin class loader are not proof
    that ad replay is broken.  Apps protected by Pairip are a common example:
    the plugin loader reports ``LicenseClient`` missing, while the app loader
    starts it normally and the ad is displayed moments later.  Keep the
    evidence for timeout diagnostics, but let an authoritative ad callback win.
    """
    package_name = str(package_name or "").strip()
    if not package_name:
        return {"failed": False, "summary": ""}
    lines = [line.strip() for line in (log_text or "").splitlines() if line.strip()]
    package_marker = package_name.casefold()
    injection_markers = ("zygotehole", "[zg:w]", "appimpl", "pluginclassloader")
    failure_markers = (
        "classnotfoundexception",
        "noclassdeffounderror",
        "nosuchmethoderror",
    )
    matches = [
        line
        for line in lines
        if package_marker in line.casefold()
        and any(marker in line.casefold() for marker in injection_markers)
        and any(marker in line.casefold() for marker in failure_markers)
    ]
    if not matches:
        return {"failed": False, "summary": ""}
    summary = "\n".join(matches[-6:])
    return {
        "failed": False,
        "warning": True,
        "code": "APP_RUNTIME_INJECTION_WARNING",
        "message": "检测到注入兼容类缺失，继续监听真实广告回调",
        "summary": summary,
        "crashed": False,
        "crash_type": "",
    }


def _is_app_process_running(package_name: str) -> bool:
    try:
        result = _run_adb(["shell", "pidof", package_name], timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    if result.returncode == 0 and bool((result.stdout or "").strip()):
        return True

    # Some apps hand work to a package-prefixed secondary process before the
    # canonical process is visible to pidof.  Accept only exact package names
    # or package:name children so similarly named apps cannot create a match.
    try:
        processes = _run_adb(["shell", "ps", "-A"], timeout=8)
        for line in (processes.stdout or "").splitlines()[1:]:
            columns = line.split()
            process_name = columns[-1] if columns else ""
            if process_name == package_name or process_name.startswith(
                package_name + ":"
            ):
                return True
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    # A resumed Activity is also strong launch evidence during the short
    # interval in which process listings can lag behind ActivityManager.
    try:
        activities = _run_adb(
            ["shell", "dumpsys", "activity", "activities"], timeout=8
        )
        activity_text = (activities.stdout or "") + (activities.stderr or "")
        for line in activity_text.splitlines():
            if ("mResumedActivity" in line or "topResumedActivity" in line) and (
                package_name + "/" in line
            ):
                return True
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return False


def _read_crash_logcat() -> str:
    try:
        # Keep native dumps and system-owned lifecycle events independently of
        # the app UID, without rereading the game's noisy main buffer per poll.
        result = _run_adb(["logcat", "-v", "epoch", "-b", "crash",
                           "-b", "events", "-b", "system", "-d"], timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""
    return (result.stdout or "") + (result.stderr or "")


def _current_launch_crash_evidence(package_name: str, started_at: float) -> dict:
    """Accept only timestamped, target-owned crashes in this launch window.

    Read the device clock only on a crash check, not on every running-process
    poll. Host/device clock offsets and uncleared events buffers must not lend
    an earlier launch's crash to the current one. An unreadable clock leaves
    the exit unconfirmed; the caller still performs normal failure diagnosis.
    """
    from launch_diagnostics import scoped_crash_evidence
    empty = extract_package_crash_evidence('', package_name)
    logs = _read_crash_logcat()
    if not logs.strip():
        return empty
    before = time.time()
    try:
        clock = _run_adb(['shell', 'date', '+%s.%N'], timeout=2)
        raw_clock = (clock.stdout or '').strip()
        if clock.returncode or not re.fullmatch(r'\d{9,}(?:\.\d{1,9})?', raw_clock):
            return empty
        device_now = float(raw_clock)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError, ValueError):
        return empty
    age = before - started_at
    if not 0 <= age <= 1800:
        return empty
    # Integer-only devices have up to one second of clock quantization. Use
    # the conservative lower boundary rather than admitting a pre-launch row.
    lower = device_now - age + (1 if '.' not in raw_clock else 0)
    upper = device_now + max(0, time.time() - before) + 1
    return scoped_crash_evidence(logs, package_name, lower=lower, upper=upper)


class PackageRuntimeMonitor:
    """Detect a target app crashing or unexpectedly exiting after launch.

    The monitor intentionally requires two consecutive missing-process polls
    before reporting an exit.  This avoids treating a short process hand-off as
    a crash, while explicit Java/native crash evidence is reported immediately.
    """

    def __init__(
        self,
        package_name: str,
        missing_threshold: int = 2,
        startup_grace_seconds: float = 25,
        auto_recover_anr: bool = False,
        anr_repeat_threshold: int = ANR_REPEAT_THRESHOLD,
        on_event=None,
        launch_started_at: float | None = None,
    ):
        self.package_name = resolve_google_play_package(package_name)
        self.missing_threshold = max(1, int(missing_threshold))
        self.startup_grace_seconds = max(0.0, float(startup_grace_seconds))
        self.auto_recover_anr = bool(auto_recover_anr)
        self.anr_repeat_threshold = max(1, int(anr_repeat_threshold))
        self.on_event = on_event
        self.reset(launch_started_at=launch_started_at)

    def reset(self, *, launch_started_at: float | None = None) -> None:
        """Begin a fresh launch observation window after an app restart."""
        self.started_at = time.monotonic()
        self.launch_started_at = time.time() if launch_started_at is None else launch_started_at
        self.seen_running = False
        self.consecutive_missing = 0
        self.anr_occurrences = 0
        self.last_anr_action_at = 0.0
        self.injection_warnings: list[str] = []
        self.crash_result: dict | None = None

    def _emit_event(self, message: str) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(message)
        except Exception:
            pass

    def observe_log_line(self, line: str) -> dict | None:
        """Record injection warnings; return only genuinely terminal results."""
        evidence = extract_package_runtime_failure_evidence(line, self.package_name)
        if evidence.get("warning"):
            summary = str(evidence.get("summary") or "").strip()
            if summary and summary not in self.injection_warnings:
                self.injection_warnings.append(summary)
                self.injection_warnings = self.injection_warnings[-6:]
                self._emit_event(
                    evidence.get("message", "检测到注入兼容警告，继续监听")
                )
            return None
        if not evidence.get("failed"):
            return None
        self._emit_event(evidence.get("message", "应用自动化注入运行时失败"))
        return {
            "ok": False,
            "code": evidence.get("code", "APP_RUNTIME_INJECTION_FAILED"),
            "message": evidence.get("message", "应用自动化注入运行时失败"),
            "summary": evidence.get("summary", ""),
            "crashed": False,
            "crash_type": evidence.get("crash_type", "RUNTIME_INJECTION_FAILURE"),
        }

    def _poll_anr(self) -> dict | None:
        if get_focused_anr_package() != self.package_name:
            return None
        now = time.monotonic()
        if now - self.last_anr_action_at < ANR_ACTION_COOLDOWN_SECONDS:
            return {
                "ok": True,
                "code": "APP_ANR_RECOVERY_WAIT",
                "message": "应用无响应弹窗正在恢复，继续等待",
            }
        self.last_anr_action_at = now
        action = dismiss_anr_wait_dialog(self.package_name)
        self.anr_occurrences += 1
        self._emit_event(action.get("message", "检测到应用无响应"))

        # Automation intentionally keeps choosing Wait. Some games show a
        # short-lived system ANR while loading large resources or initializing
        # SDKs, but recover and remain adaptable afterwards. The caller's
        # normal detection/replay timeout remains the hard upper bound.
        if self.auto_recover_anr or self.anr_occurrences < self.anr_repeat_threshold:
            return {
                "ok": True,
                "code": "APP_ANR_RECOVERY_WAIT",
                "message": action.get("message", "检测到应用无响应，继续等待恢复"),
                "anr_occurrences": self.anr_occurrences,
            }
        return {
            "ok": False,
            "code": "APP_ANR_PERSISTENT",
            "message": "应用多次无响应，自动等待后仍未恢复，请人工确认",
            "anr_occurrences": self.anr_occurrences,
        }

    def poll(self) -> dict:
        if not self.package_name:
            return {
                "ok": False,
                "code": "INVALID_PACKAGE",
                "message": "无效的应用包名",
            }

        # A restarted main process, surviving worker or stale resumed Activity
        # can make the process probe succeed after a crash. Always inspect the
        # launch window first and retain confirmed evidence until reset().
        if self.crash_result is not None:
            return dict(self.crash_result)
        evidence = _current_launch_crash_evidence(self.package_name, self.launch_started_at)
        if evidence["crashed"]:
            self.crash_result = {
                "ok": False,
                "code": "INJECTION_NETWORK_REVIEW" if evidence.get('injected_network_failure') else "APP_CRASHED",
                "message": ("注入模块网络请求线程崩溃，需检查联网权限及注入兼容性，待复检"
                            if evidence.get('injected_network_failure') else "包体在自动化检测过程中闪退，暂不适配"),
                **evidence,
            }
            return dict(self.crash_result)

        anr_result = self._poll_anr()
        if anr_result is not None:
            return anr_result

        if _is_app_process_running(self.package_name):
            self.seen_running = True
            self.consecutive_missing = 0
            return {"ok": True, "code": "APP_RUNNING", "message": "应用运行中"}

        # ``monkey`` can return before Android has created the target process.
        # A missing PID during this startup window is not an app exit and must
        # never be labelled as a crash.  Only begin exit counting after the
        # target process has actually been observed once.
        if not self.seen_running:
            self.consecutive_missing = 0
            elapsed = time.monotonic() - self.started_at
            if elapsed < self.startup_grace_seconds:
                return {
                    "ok": True,
                    "code": "APP_STARTING",
                    "message": "应用进程尚在启动宽限期内",
                    **evidence,
                }
            return {
                "ok": False,
                "code": "APP_LAUNCH_NOT_CONFIRMED",
                "message": (
                    f"启动应用后 {int(self.startup_grace_seconds)} 秒内"
                    "未检测到目标进程，无法进行自动化检测"
                ),
                **evidence,
            }

        self.consecutive_missing += 1

        if self.consecutive_missing >= self.missing_threshold:
            message = (
                "应用任务被移除，未发现闪退"
                if evidence.get("exit_reason") == "TASK_REMOVED"
                else "目标应用进程已退出，未取得明确崩溃证据，需人工检查"
            )
            return {
                "ok": False,
                "code": "APP_EXITED_DURING_AUTOMATION",
                "message": message,
                **evidence,
            }

        return {
            "ok": True,
            "code": "APP_PROCESS_MISSING_ONCE",
            "message": "暂未检测到应用进程，等待再次确认",
        }


def run_app_launch_precheck(
    package_name: str,
    observation_seconds: float = 20,
    poll_interval_seconds: float = 2,
    on_progress=None,
    explicit_only: bool = False,
    cancelled=None,
) -> dict:
    """Launch an installed app and perform the install-time UI precheck.

    Besides explicit crashes, this is the only stage that classifies a
    mandatory Google sign-in gate.  Aggregation detection and replay run only
    after this precheck has passed, so backend parameters are never submitted
    before a login-only app is blacklisted.
    """
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {
            "ok": False,
            "code": "INVALID_PACKAGE",
            "message": "无效的应用包名",
        }
    if not is_package_installed(package_name):
        try:
            state = _run_adb(['get-state'], timeout=2)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            code = 'ADB_NOT_FOUND' if isinstance(exc, FileNotFoundError) else 'ADB_SERVER_TIMEOUT'
            return {'ok': False, 'code': code, 'message': '设备连接查询失败，无法确认应用安装状态',
                    'launch_diagnostics': {'status': 'device_unavailable', 'device_code': code}}
        if state.returncode or (state.stdout or '').strip() != 'device':
            from launch_recovery import device_error_code
            status = (state.stdout or '').strip()
            code = device_error_code('adb: ' + ('device ' + status if status in {'offline', 'unauthorized'} else
                (state.stderr or '').strip())) or 'ADB_NO_DEVICE'
            return {'ok': False, 'code': code, 'message': '设备连接不可用，无法确认应用安装状态',
                    'launch_diagnostics': {'status': 'device_unavailable', 'device_code': code}}
        return {
            "ok": False,
            "code": "NOT_INSTALLED",
            "message": "应用尚未安装，无法执行启动预检",
        }

    started_at = time.time()
    launch = {}
    device_unavailable = False

    def diagnose(result):
        nonlocal device_unavailable
        from launch_diagnostics import collect_launch_failure_diagnostics, format_launch_diagnostics
        from launch_recovery import apply_launch_diagnostics
        from types import SimpleNamespace
        from contextlib import nullcontext
        def diagnostic_run(args, **kwargs):
            serial = args[2] if args[1:2] == ['-s'] else active_adb_serial()
            with (bound_adb_serial(serial) if serial else nullcontext()):
                return _run_adb(args[3:] if args[1:2] == ['-s'] else args[1:], timeout=kwargs['timeout'])
        try:
            details = collect_launch_failure_diagnostics(get_adb_path(), package_name,
                started_at=started_at, device_serial=active_adb_serial() or None,
                stop_event=SimpleNamespace(is_set=cancelled) if cancelled else None,
                runner=diagnostic_run)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            details = {'status': 'unavailable', 'reason_code': 'UNKNOWN',
                       'reason': '启动诊断读取未完成，保留原结果', 'error_type': type(exc).__name__}
        if details.get('status') == 'cancelled':
            return {'ok': False, 'code': 'AUTOMATION_STOPPED', 'message': '用户已停止启动检查'}
        enriched = apply_launch_diagnostics(dict(result, fields={}), details)
        device_unavailable = bool(details.get('device_code'))
        evidence = dict(result)
        if enriched['code'] in {'APP_CRASHED', 'INJECTION_NETWORK_REVIEW'} and (details.get('crash_evidence') or {}).get('crashed'):
            evidence.update(details['crash_evidence'])
        return dict(evidence, ok=False, code=enriched['code'],
                    message=enriched.get('message', result['message']) + '\n启动诊断：' + format_launch_diagnostics(details),
                    launch_diagnostics=details, launch_attempt=launch)

    try:
        with operation_context('adb_pusher.run_app_launch_precheck', '启动预检前停止应用'):
            _run_adb(["shell", "am", "force-stop", package_name], timeout=8)
        _run_adb(["logcat", "-c"], timeout=8)
        if cancelled and cancelled():
            return {'ok': False, 'code': 'AUTOMATION_STOPPED', 'message': '用户已停止启动检查'}
        launch = launch_app_with_fallback(package_name, timeout=15, **({'explicit_only': True} if explicit_only else {}))
        launch_output = str(launch.get("output") or "").strip()
        if not launch.get("ok"):
            return diagnose({
                "ok": False,
                "code": "LAUNCH_FAILED",
                "message": "应用无法正常启动",
                "summary": launch_output[-1500:],
            })

        if on_progress and launch.get("method") == "explicit_activity":
            on_progress(
                "通用启动入口不可用，已通过真实 Activity 启动："
                f"{launch.get('component')}"
            )

        if on_progress:
            on_progress(f"应用已启动，观察 {int(observation_seconds)} 秒是否闪退...")

        deadline = time.monotonic() + max(1, observation_seconds)
        seen_running = False
        consecutive_missing = 0
        mandatory_google_login_hits = 0
        login_review = None
        ui_inspection_disabled = False
        while time.monotonic() < deadline:
            if cancelled and cancelled():
                return {'ok': False, 'code': 'AUTOMATION_STOPPED', 'message': '用户已停止启动检查'}
            running = _is_app_process_running(package_name)
            if running:
                seen_running = True
                consecutive_missing = 0
            elif seen_running:
                consecutive_missing += 1
                if consecutive_missing >= 2:
                    evidence = _current_launch_crash_evidence(package_name, started_at)
                    if evidence["crashed"]:
                        return {
                            "ok": False,
                            "code": "INJECTION_NETWORK_REVIEW" if evidence.get("injected_network_failure") else "APP_CRASHED",
                            "message": "注入模块网络请求线程崩溃，待复检" if evidence.get("injected_network_failure") else "包体闪退，暂不适配",
                            **evidence,
                        }
                    message = (
                        "应用任务被移除，未发现闪退"
                        if evidence.get("exit_reason") == "TASK_REMOVED"
                        else "应用启动后进程退出，但没有取得明确崩溃堆栈"
                    )
                    return diagnose({
                        "ok": False,
                        "code": "APP_EXITED",
                        "message": message,
                        **evidence,
                    })

            # Deal with notification/onboarding UI before evaluating the
            # login gate.  In particular, a visible guest/skip action is a
            # valid bypass and must never be classified as mandatory login.
            dialog_result = (
                {"dismissed": False, "code": "UI_INSPECTION_SKIPPED"}
                if ui_inspection_disabled
                else dismiss_safe_interrupting_dialog()
            )
            if dialog_result.get("dismissed"):
                mandatory_google_login_hits = 0
                login_review = None
                if on_progress:
                    on_progress(str(dialog_result.get("message") or "已处理首启弹窗"))
            elif dialog_result.get("code") == "UI_READ_FAILED":
                ui_inspection_disabled = True
                mandatory_google_login_hits = 0
                if on_progress:
                    on_progress(str(dialog_result.get("message") or "UI 层级读取失败，继续观察应用"))
            elif ui_inspection_disabled:
                mandatory_google_login_hits = 0
            else:
                login_gate = detect_mandatory_google_login_screen(package_name)
                if login_gate.get("required"):
                    mandatory_google_login_hits += 1
                    if mandatory_google_login_hits >= 2:
                        return {
                            "ok": False,
                            "code": "GOOGLE_LOGIN_REVIEW",
                            "message": str(
                                login_gate.get("message")
                                or "检测到 Google 登录页，需要人工确认免登录入口"
                            ),
                            "summary": str(
                                login_gate.get("evidence")
                                or "Sign in with Google"
                            ),
                        }
                else:
                    mandatory_google_login_hits = 0
                    login_review = (login_gate if login_gate.get("code") in {
                        "GOOGLE_LOGIN_UNVERIFIED", "GOOGLE_LOGIN_HAS_BYPASS"
                    } else None)

            if on_progress:
                remaining = max(0, int(deadline - time.monotonic()))
                on_progress(f"启动预检中，剩余约 {remaining} 秒...")
            if poll_interval_seconds > 0:
                time.sleep(poll_interval_seconds)

        evidence = _current_launch_crash_evidence(package_name, started_at)
        if evidence["crashed"]:
            return {
                "ok": False,
                "code": "INJECTION_NETWORK_REVIEW" if evidence.get("injected_network_failure") else "APP_CRASHED",
                "message": "注入模块网络请求线程崩溃，待复检" if evidence.get("injected_network_failure") else "包体闪退，暂不适配",
                **evidence,
            }
        if not seen_running:
            return diagnose({
                "ok": False,
                "code": "LAUNCH_FAILED",
                "message": "发送启动命令后未检测到应用进程",
                **evidence,
            })
        if login_review:
            return {"ok": False, "code": "LOGIN_ENTRY_REVIEW",
                    "message": "登录入口待复检：" + str(login_review.get("message") or "尚未进入应用"),
                    "summary": "未确认进入应用，不加黑，不以此判断白包或没有聚合"}
        return {
            "ok": True,
            "code": "LAUNCH_OK",
            "message": f"应用持续运行 {int(observation_seconds)} 秒，未发现闪退",
            "summary": "",
        }
    except FileNotFoundError:
        return {
            "ok": False,
            "code": "ADB_NOT_FOUND",
            "message": "未找到 ADB 工具",
        }
    except subprocess.TimeoutExpired:
        return diagnose({
            "ok": False,
            "code": "LAUNCH_CHECK_TIMEOUT",
            "message": "应用启动预检命令超时",
        })
    except RuntimeError as exc:
        from launch_recovery import device_error_code
        code = device_error_code(exc)
        if not code:
            raise
        device_unavailable = True
        return {'ok': False, 'code': code, 'message': '设备连接异常，启动检查已停止：' + str(exc),
                'launch_diagnostics': {'status': 'device_unavailable', 'device_code': code}}
    finally:
        try:
            if not device_unavailable:
                with operation_context('adb_pusher.run_app_launch_precheck', '启动预检结束清理'):
                    _run_adb(["shell", "am", "force-stop", package_name], timeout=8)
        except Exception:
            pass


def collect_device_ocr_text() -> str:
    """OCR the current device screen in memory when Tesseract is available."""
    adb = get_adb_path()
    tesseract = shutil.which("tesseract")
    if not adb or not tesseract:
        return ""
    try:
        screenshot = subprocess.run(
            _adb_prefix(adb) + ["exec-out", "screencap", "-p"],
            capture_output=True,
            timeout=operation_timeout(10),
        )
        if screenshot.returncode != 0 or not screenshot.stdout:
            return ""
        languages = subprocess.run(
            [tesseract, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=operation_timeout(5),
        ).stdout.splitlines()
        language = "eng+chi_sim" if "chi_sim" in languages else "eng"
        result = subprocess.run(
            [tesseract, "stdin", "stdout", "-l", language, "--psm", "6"],
            input=screenshot.stdout,
            capture_output=True,
            timeout=operation_timeout(20),
        )
        from foreground_state import command_text
        return command_text(result.stdout).strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ""


def run_google_play_precheck(
    value: str,
    attempts: int = 5,
    interval_seconds: float = 2.0,
    use_ocr: bool = True,
    verify_apkcombo: bool = False,
    timeout_seconds: float = 120,
) -> dict:
    """Share one total budget across page opening, UI retries, OCR and fallback."""
    with operation_budget(timeout_seconds) as timer:
        try:
            result = _run_google_play_precheck(value, attempts, interval_seconds, use_ocr, verify_apkcombo)
        except subprocess.TimeoutExpired:
            if timer.remaining > 0:
                raise
            return precheck_timeout_result(resolve_google_play_package(value), timer)
        if timer.remaining <= 0:
            return precheck_timeout_result(resolve_google_play_package(value), timer)
        result['stage_timing'] = timer.snapshot()
        return result


def _run_google_play_precheck(
    value: str,
    attempts: int = 5,
    interval_seconds: float = 2.0,
    use_ocr: bool = True,
    verify_apkcombo: bool = False,
) -> dict:
    """Open and inspect a Play Store page without downloading the app."""
    if not check_device():
        return {
            "code": "NO_DEVICE",
            "title": "没有已连接的设备",
            "detail": "请连接并授权 Android 设备后重试。",
            "continue_adaptation": None,
            "page_ready": False,
            "evidence": [],
            "visible_texts": [],
            "package_name": resolve_google_play_package(value),
            "source": "",
        }

    opened, message, package_name = open_google_play_page(value)
    if not opened:
        return {
            "code": "OPEN_FAILED",
            "title": "Google Play 页面打开失败",
            "detail": message,
            "continue_adaptation": None,
            "page_ready": False,
            "evidence": [],
            "visible_texts": [],
            "package_name": package_name,
            "source": "",
        }

    last_result = None
    stable_skip_code = None
    stable_skip_count = 0
    for _ in range(max(1, attempts)):
        operation_timeout(1)
        if interval_seconds > 0:
            time.sleep(operation_timeout(interval_seconds))
        try:
            texts = collect_device_ui_texts()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            texts = []
        result = classify_google_play_page_texts(texts, package_name)
        result["package_name"] = package_name
        result["source"] = "UI 控件"
        last_result = result

        if result["code"] in {
            "HAS_ADS",
            "GOOGLE_NO_PACKAGE",
            "DEVICE_UNSUPPORTED",
            "COUNTRY_UNSUPPORTED",
            "JAPANESE_PACKAGE",
        }:
            return (
                apply_apkcombo_check_to_precheck_result(result)
                if verify_apkcombo
                else result
            )
        if result["code"] in {
            "IAP_ONLY", "NO_ADS_OR_IAP", "JAPANESE_PACKAGE"
        }:
            if stable_skip_code == result["code"]:
                stable_skip_count += 1
            else:
                stable_skip_code = result["code"]
                stable_skip_count = 1
            if stable_skip_count >= 2:
                return result
        else:
            stable_skip_code = None
            stable_skip_count = 0

    if use_ocr:
        ocr_text = collect_device_ocr_text()
        if ocr_text:
            ui_texts = last_result.get("visible_texts", []) if last_result else []
            result = classify_google_play_page_texts(
                ui_texts + ocr_text.splitlines(), package_name
            )
            result["package_name"] = package_name
            result["source"] = "UI 控件 + OCR"
            if result["code"] in {
                "HAS_ADS",
                "GOOGLE_NO_PACKAGE",
                "IAP_ONLY",
                "NO_ADS_OR_IAP",
                "DEVICE_UNSUPPORTED",
                "COUNTRY_UNSUPPORTED",
                "JAPANESE_PACKAGE",
            }:
                return (
                    apply_apkcombo_check_to_precheck_result(result)
                    if verify_apkcombo
                    else result
                )
            last_result = result

    if last_result and last_result.get("code") == "IAP_ONLY":
        last_result = {
            **last_result,
            "code": "UNKNOWN",
            "title": "页面结果尚未稳定",
            "detail": "页面信息只成功读取到一次，为避免误加黑，请等待页面加载后重试。",
            "continue_adaptation": None,
        }

    if last_result is None:
        last_result = classify_google_play_page_texts([], package_name)
        last_result["package_name"] = package_name
        last_result["source"] = ""
    return last_result


def run_apkcombo_only_precheck(
    value: str,
    *,
    device_profile: dict | None = None,
) -> dict:
    """Precheck a package through the G99 APKCombo-only route."""
    package_name = resolve_google_play_package(value)
    profile = device_profile or get_connected_device_profile()
    if not profile.get("connected"):
        return {
            "code": "NO_DEVICE",
            "title": "没有已连接的设备",
            "detail": "请连接并授权 Android 设备后重试。",
            "continue_adaptation": None,
            "page_ready": False,
            "evidence": [],
            "visible_texts": [],
            "package_name": package_name,
            "source": "ADB 设备识别",
        }

    apkcombo = inspect_apkcombo_package(package_name)
    device_label = str(profile.get("model") or "G99")
    gms_note = (
        "G99 定制 ROM 按专属规则跳过手机 Google Play 页面"
        if profile.get("has_google_play_services")
        else "设备缺少 Google Play Services，已跳过手机 Google Play 页面"
    )
    evidence = [
        f"已识别设备：{device_label}",
        gms_note,
        str(apkcombo.get("message") or "已检查 APKCombo"),
    ]
    base = {
        "continue_adaptation": False,
        "page_ready": True,
        "evidence": evidence,
        "visible_texts": [],
        "package_name": package_name,
        "source": "G99 专属流程 + APKCombo",
        "apkcombo_result": apkcombo,
        "device_route": "g99_apkcombo",
    }
    if apkcombo.get("available") is True:
        return {
            **base,
            "code": "APKCOMBO_AVAILABLE",
            "title": "G99 专属流程：APKCombo 有包",
            "detail": (
                "当前 G99 无法使用 Google 服务，已直接找到完全一致包名的 "
                "APKCombo 下载版本；将由电脑下载、通过 ADB 安装并继续启动检查。"
            ),
        }
    if apkcombo.get("available") is False:
        return {
            **base,
            "code": "ALL_NETWORK_NO_PACKAGE",
            "title": "全网无包",
            "detail": (
                "当前 G99 无法使用 Google 服务，APKCombo 也未找到完全一致包名的"
                "可下载版本；按当前规则判定全网无包，暂不适配。"
            ),
        }
    return {
        **base,
        "code": "APKCOMBO_CHECK_FAILED",
        "title": "APKCombo 自动核验未完成",
        "detail": "G99 专属下载检查未取得明确结果，需要人工确认。",
        "continue_adaptation": None,
    }


def is_apk_download_url(url: str) -> bool:
    """Return whether a URL path points directly to an APK/XAPK artifact."""
    parsed = urllib.parse.urlparse(url.strip())
    return parsed.path.lower().endswith((".apk", ".xapk"))


def download_artifact_filename(url: str) -> str:
    """Infer a temporary APK/XAPK filename from a download URL path."""
    parsed = urllib.parse.urlparse(url.strip())
    filename = os.path.basename(urllib.parse.unquote(parsed.path))
    if filename and filename.lower().endswith((".apk", ".xapk")):
        return filename
    return "download.apk"


def normalize_action_delays(
    script: dict | list,
    min_delay_ms: int = DEFAULT_FOLLOWING_ACTION_MIN_DELAY_MS,
) -> tuple[dict | list, dict[str, int]]:
    """Return a copy of an automation script with conservative delay values.

    The first action that contains a numeric ``delay`` is always raised to at
    least ``FIRST_ACTION_MIN_DELAY_MS``. Every later action delay is raised to
    at least ``min_delay_ms``. Other fields are preserved.
    """
    normalized = copy.deepcopy(script)
    stats = {
        "delay_count": 0,
        "updated_count": 0,
        "first_delay_ms": FIRST_ACTION_MIN_DELAY_MS,
        "min_delay_ms": min_delay_ms,
    }

    def visit(node):
        if isinstance(node, dict):
            if "delay" in node and isinstance(node["delay"], (int, float)):
                stats["delay_count"] += 1
                minimum = (
                    FIRST_ACTION_MIN_DELAY_MS
                    if stats["delay_count"] == 1
                    else min_delay_ms
                )
                if node["delay"] < minimum:
                    node["delay"] = minimum
                    stats["updated_count"] += 1
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for item in node:
                visit(item)

    visit(normalized)
    return normalized, stats


def normalize_action_script_text(
    text: str,
    min_delay_ms: int = DEFAULT_FOLLOWING_ACTION_MIN_DELAY_MS,
) -> tuple[str, dict[str, int]]:
    """Parse pasted action JSON and normalize delay fields.

    Some pasted snippets omit the opening ``{`` while keeping the closing
    ``}``; this helper accepts that common fragment format as well.
    """
    raw = text.strip()
    if not raw:
        raise ValueError("脚本内容不能为空")

    parse_text = raw
    if not parse_text.startswith(("{", "[")) and parse_text.endswith("}"):
        parse_text = "{" + parse_text

    script = json.loads(parse_text)
    normalized, stats = normalize_action_delays(
        script,
        min_delay_ms=min_delay_ms,
    )
    return json.dumps(normalized, indent=2, ensure_ascii=False), stats


def parse_fill_url(url: str) -> dict:
    """Parse a web/backoffice URL into fields that can fill the GUI form."""
    text = url.strip()
    if not text:
        return {}

    parsed = urllib.parse.urlparse(text)
    query_parts = []
    if parsed.query:
        query_parts.append(parsed.query)
    if parsed.fragment and "?" in parsed.fragment:
        query_parts.append(parsed.fragment.split("?", 1)[1])
    if not query_parts and "=" in text and not parsed.scheme:
        query_parts.append(text.lstrip("?"))

    values: dict[str, str] = {}
    for query in query_parts:
        params = urllib.parse.parse_qs(query, keep_blank_values=False)
        for key, items in params.items():
            if items and key not in values:
                values[key] = items[0]

    package_name = (
        values.get("package_name")
        or values.get("packageName")
        or values.get("包名")
        or extract_google_play_package(text)
        or ""
    )
    app_id = (
        values.get("up2_appid")
        or values.get("appid")
        or values.get("appId")
        or values.get("UP2 appid")
        or ""
    )
    gp_url = (
        values.get("google_download_url")
        or values.get("gp_url")
        or values.get("gpUrl")
        or values.get("GP链接")
        or ""
    )

    if not gp_url and "play.google.com" in parsed.netloc and package_name:
        gp_url = text

    result = {}
    if package_name:
        result["package_name"] = package_name
    if app_id:
        result["appId"] = app_id
    if gp_url:
        result["gpUrl"] = gp_url
    return result


def extract_af_key_from_content(content: str) -> str:
    """Extract af_key from one normalized AutoDetector log content line."""
    patterns = [
        r"^af[_\s-]*key\s*[:：]\s*(.+)$",
        r"^Apps[Ff]lyer\s+(?:SDK\s+)?Key\s*[:：]\s*(.+)$",
        r"^Apps[Ff]lyer\s+Dev(?:eloper)?\s+Key\s*[:：]\s*(.+)$",
    ]
    for pattern in patterns:
        match = re.search(pattern, content, re.I)
        if match:
            value = match.group(1).strip().strip("[]")
            return af_value_check(value)[0]
    return ""


def _canonical_aggr_name(name: str) -> str:
    normalized = re.sub(r"[^a-z0-9]", "", name.lower())
    if normalized in {"max", "applovin", "applovinmax"}:
        return "max"
    if normalized in {"ironsource", "iron"}:
        return "ironsource"
    if normalized in {"levelplay", "level"}:
        return "levelplay"
    if normalized in {"admob", "googleadmob"}:
        return "admob"
    if normalized in {"topon", "anythink"}:
        return "topon"
    if normalized in {"fyber", "digitalturbine"}:
        return "fyber"
    if normalized in {"tradplus", "tradplusads"}:
        return "tradplus"
    return normalized


def _target_aggr_from_final(final: str) -> str:
    final_lower = final.lower()
    if "levelplay" in final_lower or "level_play" in final_lower:
        return "levelplay"
    if "ironsource" in final_lower or "iron_source" in final_lower:
        return "ironsource"
    if "applovin" in final_lower or "max" in final_lower:
        return "max"
    if "admob" in final_lower:
        return "admob"
    if "topon" in final_lower or "anythink" in final_lower:
        return "topon"
    if "fyber" in final_lower or "digital turbine" in final_lower or "digitalturbine" in final_lower:
        return "fyber"
    if "tradplus" in final_lower or "trad_plus" in final_lower:
        return "tradplus"
    platform_match = re.match(r"^([A-Za-z_]+)", final)
    if platform_match:
        return _canonical_aggr_name(platform_match.group(1))
    return ""


def prioritized_ad_unit_ids(value, aggregation_verdict: str, field_name: str) -> tuple[str, ...]:
    """Return concrete units only; fixed labels are not ad-unit identifiers."""
    placeholders = {"video", "reward", "rewarded", "rewarded_video", "inter", "interstitial"}
    tokens = []
    for item in re.split(r"[,，\s]+", str(value or "")):
        item = normalize_ad_unit_id(normalize_optional_parameter(item))
        if item and item not in tokens:
            tokens.append(item)
    concrete = tuple(item for item in tokens if item.casefold() not in placeholders)
    if concrete:
        return concrete
    return ()


def normalize_detected_ad_unit_ids(fields: dict) -> dict:
    verdict = normalize_optional_parameter(fields.get("最终判断"))
    for name in ("插屏聚合id", "激励视频聚合id"):
        if name in fields:
            raw = re.split(r"[,，\s]+", str(fields[name] or ""))
            if any(item.casefold() in {"video", "inter", "reward", "rewarded", "rewarded_video", "interstitial"} for item in raw):
                fields["_symbolic_ad_ids_rejected"] = True
            invalid = [item for item in raw if item and not normalize_ad_unit_id(item)]
            if invalid:
                fields.setdefault('_invalid_ad_ids_rejected', {})[name] = list(dict.fromkeys(invalid))[:16]
            fields[name] = ", ".join(prioritized_ad_unit_ids(fields[name], verdict, name))
    return fields


def _clean_detected_value(value: str) -> str:
    cleaned = value.strip().strip("[]").strip()
    if cleaned == "未找到":
        return ""
    return cleaned


def _admob_runtime_overrides_empty_max(
    lines: list[str], sdk_ids: dict[str, dict[str, str]]
) -> bool:
    """Prefer active AdMob units when MAX has no units or lifecycle evidence.

    An AppLovin SDK initialized with mediationProvider=max is not proof that
    the host loads its ads through MAX. Require a typed AdMob unit and a
    matching Google Ads runtime load before correcting the verdict.
    """
    max_ids = sdk_ids.get("max", {})
    admob_ids = sdk_ids.get("admob", {})
    if any(max_ids.get(kind) for kind in ("reward", "interstitial")):
        return False
    units = [
        unit for kind in ("reward", "interstitial")
        if (unit := admob_ids.get(kind, ""))
        and ADMOB_AD_UNIT_PATTERN.fullmatch(unit)
    ]
    if not units:
        return False
    if not any(
        "AppLovinPreferencesMaxRuntimeEvidence=false" in line
        or "hasMediatedAdLifecycle=false" in line
        for line in lines
    ):
        return False
    max_runtime_ids = extract_runtime_ad_unit_ids(lines, "max")
    if max_runtime_ids["rewarded_ids"] or max_runtime_ids["interstitial_ids"]:
        return False
    if any(
        "ZGSDK.mediationEvent" in line
        and re.search(r'"platform"\s*:\s*"MAX"', line, re.I)
        for line in lines
    ):
        return False
    return any(
        re.search(r"\bAds\s*:", line)
        and ("preloading:" in line or "Server parameters:" in line)
        and any(unit in line or unit.replace("/", r"\/") in line for unit in units)
        for line in lines
    )


ADMOB_AD_UNIT_PATTERN = re.compile(r"\bca-app-pub-\d+/\d+\b", re.IGNORECASE)
RUNTIME_AD_UNIT_PATTERNS = (
    re.compile(r'"adUnitId"\s*:\s*"([^"]+)"', re.I),
    re.compile(r"\badUnitId\s*[=:]\s*['\"]?([^,'\"}\s)]+)", re.I),
    re.compile(r'"ad_unit_id"\s*:\s*"([^"]+)"', re.I),
    re.compile(r"\bad_unit_id\s*[=:]\s*['\"]?([^,'\"}\s)]+)", re.I),
    re.compile(r'"placementId"\s*:\s*"([^"]+)"', re.I),
    re.compile(r"\bplacement(?:Id|_id)\s*[=:]\s*['\"]?([^,'\"}\s)]+)", re.I),
)
RUNTIME_PLATFORM_MARKERS = {
    "max": ("applovin", "maxad", "zgsdk.max", '"platform":"max"'),
    "ironsource": ("ironsource", '"platform":"ironsource"'),
    "levelplay": ("levelplay", "iron source", '"platform":"levelplay"'),
    "admob": ("admob", "google mobile ads", '"platform":"admob"'),
    "topon": ("topon", "anythink", '"platform":"topon"'),
    "fyber": ("fyber", "digital turbine", '"platform":"fyber"'),
    "tradplus": ("tradplus", '"platform":"tradplus"'),
}


def _logcat_seconds(line: str) -> float | None:
    match = re.search(
        r"\b\d{2}-\d{2}\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?",
        str(line or ""),
    )
    if not match:
        return None
    milliseconds = int((match.group(4) or "0").ljust(3, "0")[:3])
    return (
        int(match.group(1)) * 3600
        + int(match.group(2)) * 60
        + int(match.group(3))
        + milliseconds / 1000
    )


def _seconds_since(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    delta = current - previous
    return delta + 86400 if delta < 0 else delta


def extract_admob_runtime_ad_unit_ids(lines: list[str]) -> dict:
    """Recover typed AdMob IDs from conservative runtime-log correlation.

    Some hosts never print ad-unit IDs in AutoDetector's final summary, but
    Firebase Analytics logs the concrete ``ca-app-pub-.../...`` exposure.  We
    only type such an ID when the host exposes exactly one provider family
    (interstitial or rewarded) and an AdMob full-screen Activity was observed
    no more than 15 seconds before the ID.  Ambiguous IDs remain candidates.
    """
    normalized_lines = [str(line or "") for line in lines if str(line or "").strip()]
    lowered = "\n".join(normalized_lines).casefold()
    has_interstitial_provider = "admobinterstitialadprovider" in lowered
    has_rewarded_provider = any(
        marker in lowered
        for marker in (
            "admobrewardedadprovider",
            "admobrewardedvideoadprovider",
        )
    )
    provider_type = ""
    if has_interstitial_provider and not has_rewarded_provider:
        provider_type = "interstitial"
    elif has_rewarded_provider and not has_interstitial_provider:
        provider_type = "rewarded"

    typed = {"interstitial": [], "rewarded": []}
    candidates: list[str] = []
    evidence: list[str] = []
    match_details: dict[tuple[str, str], dict] = {}
    last_fullscreen_activity_at: float | None = None
    for line in normalized_lines:
        line_lower = line.casefold()
        line_seconds = _logcat_seconds(line)
        if (
            "adactivity" in line_lower
            and any(
                marker in line_lower
                for marker in (
                    "onactivitycreated:",
                    "onactivitystarted:",
                    "onactivityresumed:",
                    "activitytaskmanager: start",
                )
            )
            and (
                "google.android" in line_lower
                or "gms.ads" in line_lower
                or "mobile.sdk.common.adactivity" in line_lower
            )
        ):
            last_fullscreen_activity_at = line_seconds
            evidence.append(line.strip())

        ids = ADMOB_AD_UNIT_PATTERN.findall(line)
        if not ids:
            continue
        for ad_unit_id in ids:
            if ad_unit_id not in candidates:
                candidates.append(ad_unit_id)
            direct_type = ""
            if "interstitial" in line_lower:
                direct_type = "interstitial"
            elif "rewarded" in line_lower or "reward video" in line_lower:
                direct_type = "rewarded"
            elapsed = _seconds_since(line_seconds, last_fullscreen_activity_at)
            inferred_type = direct_type or (
                provider_type
                if elapsed is not None and 0 <= elapsed <= 15
                else ""
            )
            if inferred_type and ad_unit_id not in typed[inferred_type]:
                typed[inferred_type].append(ad_unit_id)
                evidence.append(line.strip())
            if inferred_type:
                confidence = "高" if direct_type else "中高"
                detail = {
                    "id": ad_unit_id,
                    "type": inferred_type,
                    "confidence": confidence,
                    "reason": (
                        "广告位 ID 与类型出现在同一日志行"
                        if direct_type
                        else "Provider 类型 + AdActivity + 15 秒内广告位曝光"
                    ),
                }
                key = (inferred_type, ad_unit_id)
                previous = match_details.get(key)
                if previous is None or confidence == "高":
                    match_details[key] = detail

    details = list(match_details.values())
    classified_ids = {detail["id"] for detail in details}
    details.extend(
        {
            "id": candidate,
            "type": "",
            "confidence": "待验证",
            "reason": "发现运行期广告位 ID，但类型关联证据不足",
        }
        for candidate in candidates
        if candidate not in classified_ids
    )
    return {
        "interstitial_ids": typed["interstitial"],
        "rewarded_ids": typed["rewarded"],
        "candidate_ids": candidates,
        "matches": details,
        "evidence": list(dict.fromkeys(evidence)),
        "source": "admob_runtime_log_correlation" if any(typed.values()) else "",
    }


def _runtime_ad_type(line: str) -> str:
    lowered = str(line or "").casefold()
    if re.search(r"(?:adtype|format)['\"]?\s*[=:]\s*['\"]?(?:interstitial|inter)(?:\b|['\"])", lowered):
        return "interstitial"
    if re.search(
        r"(?:adtype|format)['\"]?\s*[=:]\s*['\"]?(?:rewarded_video|reward_video|rewarded|reward)(?:\b|['\"])",
        lowered,
    ):
        return "rewarded"
    if "interstitial" in lowered:
        return "interstitial"
    if "rewarded" in lowered or "reward video" in lowered:
        return "rewarded"
    return ""


def extract_runtime_ad_unit_ids(lines: list[str], target_sdk: str) -> dict:
    """Extract platform-owned IDs from explicit runtime ad-unit events.

    AdMob keeps its stronger Activity/exposure correlation.  Other supported
    mediation platforms are accepted only when one line contains an explicit
    ad-unit/placement key, an ad type and a marker for the detected platform.
    IDs lacking that ownership/type evidence remain candidates and are never
    auto-filled.
    """
    if target_sdk == 'max':
        return extract_max_runtime_ad_unit_ids(lines)
    if target_sdk == "admob":
        result = extract_admob_runtime_ad_unit_ids(lines)
    else:
        result = {
            "interstitial_ids": [],
            "rewarded_ids": [],
            "candidate_ids": [],
            "matches": [],
            "evidence": [],
            "source": "",
        }

    markers = RUNTIME_PLATFORM_MARKERS.get(target_sdk, ())
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        if target_sdk in {"ironsource", "levelplay"} and re.search(
            r"(?:ADAPTER[_ :]|DAPTER_API|R_CALLBACK)", line, re.I
        ):
            continue
        ids: list[str] = []
        patterns = RUNTIME_AD_UNIT_PATTERNS[:4] if target_sdk in {"ironsource", "levelplay"} else RUNTIME_AD_UNIT_PATTERNS
        for pattern in patterns:
            match = pattern.search(line)
            if match:
                value = normalize_ad_unit_id(match.group(1))
                if target_sdk == 'admob' and not ADMOB_UNIT.fullmatch(value):
                    continue
                if value and value not in ids:
                    ids.append(value)
        if not ids:
            continue
        lowered = line.casefold().replace(" ", "")
        platform_owned = any(marker.replace(" ", "") in lowered for marker in markers)
        ad_type = _runtime_ad_type(line)
        for ad_unit_id in ids:
            if ad_unit_id not in result["candidate_ids"]:
                result["candidate_ids"].append(ad_unit_id)
            already_typed = any(
                detail.get("id") == ad_unit_id and detail.get("type")
                for detail in result["matches"]
            )
            if platform_owned and ad_type:
                target = result[f"{ad_type}_ids"]
                if ad_unit_id not in target:
                    target.append(ad_unit_id)
                if line not in result["evidence"]:
                    result["evidence"].append(line)
                if not already_typed:
                    result["matches"].append({
                        "id": ad_unit_id,
                        "type": ad_type,
                        "confidence": "高",
                        "reason": "聚合平台标记 + 广告类型 + 广告位字段位于同一日志行",
                    })
            elif not any(
                detail.get("id") == ad_unit_id for detail in result["matches"]
            ):
                result["matches"].append({
                    "id": ad_unit_id,
                    "type": "",
                    "confidence": "待验证",
                    "reason": "发现运行期广告位 ID，但聚合平台归属或类型证据不足",
                })
    if not result["source"] and (
        result["interstitial_ids"] or result["rewarded_ids"]
    ):
        result["source"] = f"{target_sdk}_runtime_log_explicit"
    return result


def _is_admob_runtime_evidence_line(line: str) -> bool:
    lowered = str(line or "").casefold()
    return bool(
        ADMOB_AD_UNIT_PATTERN.search(str(line or ""))
        or "admobinterstitialadprovider" in lowered
        or "admobrewardedadprovider" in lowered
        or (
            "adactivity" in lowered
            and (
                "google.android" in lowered
                or "gms.ads" in lowered
                or "mobile.sdk.common.adactivity" in lowered
            )
        )
    )


def _is_runtime_ad_id_evidence_line(line: str) -> bool:
    return _is_admob_runtime_evidence_line(line) or any(
        pattern.search(str(line or "")) for pattern in RUNTIME_AD_UNIT_PATTERNS
    )


def _should_scan_runtime_ad_ids(fields: dict, target_sdk: str) -> bool:
    """Only run the runtime fallback when ad IDs are the sole missing data.

    This intentionally mirrors the adaptation business gate without importing
    ``automation_adaptation`` (which imports this module).  A valid supported
    platform verdict and supported attribution must already exist; AppsFlyer
    also needs its key.  If either normal detector ID is present, the fallback is not
    needed and must not collect unrelated IDs from Logcat.
    """
    if (
        not fields.get("ok", True)
        or target_sdk not in RUNTIME_PLATFORM_MARKERS
    ):
        return False
    # Family SDKs expose concrete typed units on dedicated API lines. Extract
    # those independently of attribution; submission still checks attribution.
    if target_sdk in {"ironsource", "levelplay"}:
        return not fields.get("激励视频聚合id") or not fields.get("插屏聚合id")
    # The fallback is intentionally all-or-nothing: if either standard ID is
    # already present, do not mix a runtime guess into the detector result.
    if fields.get("激励视频聚合id") or fields.get("插屏聚合id"):
        return False
    attribution = _clean_detected_value(str(fields.get("归因平台") or ""))
    compact_attribution = attribution.casefold().replace(" ", "")
    if "adjust" in compact_attribution:
        return True
    if "appsflyer" in compact_attribution:
        return bool(_clean_detected_value(str(fields.get("af_key") or "")))
    return False


def parse_autodetector_fields(lines: list[str]) -> dict:
    """Parse ZGSDK.AutoDetector log lines into structured fields."""
    startup_lines = lines
    round_start = next((i for i in range(len(lines)-1, -1, -1)
                        if AUTODETECTOR_ROUND_START.search(lines[i])), 0)
    lines = lines[round_start:]
    tag_lines = [line for line in lines if "ZGSDK.AutoDetector" in line]
    fields = {
        "ok": True,
        "最终判断": "",
        "初始Activity": "",
        "应用类型": "",
        "激励视频聚合id": "",
        "插屏聚合id": "",
        "归因平台": "",
        "af_key": "",
        "SDK列表": [],  # [{"名称": "AppLovin", "key": "xxx"}, ...]
        "完整日志": "",
    }
    if tag_lines:
        fields['_autodetector_report_complete'] = False
        fields['_autodetector_result_seen'] = False

    sdk_ids: dict[str, dict[str, str]] = {}
    sdk_order: list[str] = []
    current_sdk = ""
    verdict_history = []

    def ensure_sdk(name: str) -> str:
        canonical = _canonical_aggr_name(name)
        if canonical and canonical not in sdk_order:
            sdk_order.append(canonical)
        sdk_ids.setdefault(canonical, {"reward": "", "interstitial": ""})
        return canonical

    def remember_sdk_display(name: str, key: str = ""):
        for sdk in fields["SDK列表"]:
            if sdk["名称"] == name:
                if key:
                    sdk["key"] = key
                return
        fields["SDK列表"].append({"名称": name, "key": key})

    for line in tag_lines:
        m = re.search(r"ZGSDK\.AutoDetector:\s+(.*)", line)
        if not m:
            continue
        content = m.group(1).strip().replace("：", ":")
        af_key = extract_af_key_from_content(content)
        if af_key:
            fields["af_key"] = af_key
            remember_sdk_display("Appsflyer", af_key)

        if content.startswith("最终判断:"):
            fields["_autodetector_result_seen"] = True
            fields["_autodetector_report_complete"] = False
            fields["_autodetector_final_verdict"] = content.replace("最终判断:", "").strip()
            fields["最终判断"] = content.replace("最终判断:", "").strip()
            platform = _target_aggr_from_final(fields["最终判断"])
            if platform and platform not in verdict_history:
                verdict_history.append(platform)

        elif content.startswith("日志分析:") and fields.get("_autodetector_result_seen"):
            # This footer follows the detailed SDK/attribution output. A verdict
            # alone can still be a progressive, truncated result.
            fields["_autodetector_report_complete"] = True

        elif content.startswith("包名:"):
            package = content.replace("包名:", "", 1).strip()
            if re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package):
                fields['_detector_package'] = package

        elif content.startswith("初始页面Activity:"):
            fields["初始Activity"] = content.replace("初始页面Activity:", "").strip()

        elif content.startswith("应用类型:"):
            fields["应用类型"] = content.replace("应用类型:", "").strip()

        elif content.startswith("归因平台:"):
            raw = content.replace("归因平台:", "").strip()
            fields["归因平台"] = raw.strip("[]")

        elif re.match(r"^[A-Za-z][A-Za-z0-9 ]*:$", content):
            current_sdk = content.rstrip(":").strip()
            ensure_sdk(current_sdk)
            remember_sdk_display(current_sdk)

        elif current_sdk and _canonical_aggr_name(current_sdk) == "tradplus" and re.match(
            r"^(?:TradPlus\s+)?APP\s*ID\s*:", content, re.I
        ):
            value = normalize_optional_parameter(content.split(":", 1)[1])
            if value:
                fields["TradPlus APP ID"] = value
                for sdk in fields["SDK列表"]:
                    if _canonical_aggr_name(sdk["名称"]) == "tradplus":
                        sdk["app_id"] = value

        elif current_sdk and _canonical_aggr_name(current_sdk) == "tradplus" and re.match(
            r"^(?:SDK版本|版本号)\s*:", content
        ):
            value = normalize_optional_parameter(content.split(":", 1)[1])
            if value:
                fields["TradPlus SDK版本"] = value
                for sdk in fields["SDK列表"]:
                    if _canonical_aggr_name(sdk["名称"]) == "tradplus":
                        sdk["version"] = value

        elif "SDK Key:" in content:
            key_val = content.split("SDK Key:", 1)[1].strip()
            prefix_m = re.match(r"^(\S+)\s+SDK\s+Key:", content)
            if prefix_m:
                sdk_name = prefix_m.group(1)
                if sdk_name.lower() == "appsflyer" and key_val and key_val != "未找到":
                    fields["af_key"] = key_val.strip("[]")
                remember_sdk_display(sdk_name, key_val)
                current_sdk = sdk_name
            elif current_sdk:
                remember_sdk_display(current_sdk, key_val)
            else:
                remember_sdk_display("未知", key_val)

        elif "激励视频聚合id:" in content:
            val = _clean_detected_value(content.split("激励视频聚合id:", 1)[1])
            if val:
                sdk_key = ensure_sdk(current_sdk) if current_sdk else ""
                if sdk_key:
                    sdk_ids[sdk_key]["reward"] = val

        elif "插屏聚合id:" in content:
            val = _clean_detected_value(content.split("插屏聚合id:", 1)[1])
            if val:
                sdk_key = ensure_sdk(current_sdk) if current_sdk else ""
                if sdk_key:
                    sdk_ids[sdk_key]["interstitial"] = val

        elif "激励视频广告单元ID列表:" in content:
            val = _clean_detected_value(content.split("激励视频广告单元ID列表:", 1)[1])
            if val:
                sdk_ids.setdefault("max", {"reward": "", "interstitial": ""})["reward"] = val
                if "max" not in sdk_order:
                    sdk_order.append("max")

        elif "插屏广告单元ID列表:" in content:
            val = _clean_detected_value(content.split("插屏广告单元ID列表:", 1)[1])
            if val:
                sdk_ids.setdefault("max", {"reward": "", "interstitial": ""})["interstitial"] = val
                if "max" not in sdk_order:
                    sdk_order.append("max")

    target_sdk = _target_aggr_from_final(fields["最终判断"])
    # SDK class names and adapter integration checks are not ownership proof.
    # Keep conflicts pending until the latest verdict agrees with dedicated
    # LevelPlay runtime API evidence. Demand-only/external adapters cannot win.
    level_runtime = [line for line in lines if re.search(
        r"LevelPlaySDK:\s*API.*(?:\binit\s*\(appKey:|LevelPlay\.init\s*\(|LevelPlay(?:Rewarded|Interstitial)Ad(?:\.(?:loadAd|showAd)\s*\(|\s+<init>.*adUnitId\s*:))",
        line, re.I)]
    external_iron = any(re.search(r'"isDemandOnly"\s*:\s*1|IronSourceMediationAdapter.*initializ', line, re.I) for line in lines)
    if len(verdict_history) > 1:
        fields["聚合判定历史"] = verdict_history
        if not (set(verdict_history) <= {"ironsource", "levelplay"}
                and target_sdk == "levelplay" and level_runtime and not external_iron):
            fields["_aggregation_evidence_conflict"] = "同一轮检测输出了不同聚合平台，需复检确认"
    if target_sdk == "ironsource" and level_runtime and not external_iron:
        fields["_aggregation_evidence_conflict"] = "最终判断为 IronSource，但存在 LevelPlay 专属运行接口证据"
    if target_sdk in {"ironsource", "levelplay"} and external_iron:
        fields["_aggregation_evidence_conflict"] = "发现 Demand Only 或外部聚合初始化关系，需确认 IronSource/LevelPlay 是否仅为广告源"
    if level_runtime:
        fields["聚合运行证据"] = level_runtime[-4:]
    if target_sdk == "max" and _admob_runtime_overrides_empty_max(lines, sdk_ids):
        fields["_raw_aggregation_verdict"] = fields["最终判断"]
        fields["最终判断"] = "AdMob聚合（运行期广告请求确认）"
        fields["_aggregation_platform_corrected"] = "max_to_admob_runtime"
        target_sdk = "admob"
    selected_ids = sdk_ids.get(target_sdk, {}) if target_sdk else {}
    if not selected_ids and not target_sdk:
        for sdk_key in sdk_order:
            candidate = sdk_ids.get(sdk_key, {})
            if candidate.get("reward") or candidate.get("interstitial"):
                selected_ids = candidate
                break

    fields["激励视频聚合id"] = selected_ids.get("reward", "")
    fields["插屏聚合id"] = selected_ids.get("interstitial", "")
    normalize_detected_ad_unit_ids(fields)
    runtime_ids = {
        "interstitial_ids": [],
        "rewarded_ids": [],
        "candidate_ids": [],
        "matches": [],
        "evidence": [],
        "source": "",
    }
    if _should_scan_runtime_ad_ids(fields, target_sdk):
        fields["_runtime_ad_id_scan_applied"] = True
        fields["_runtime_ad_id_scan_platform"] = target_sdk
        runtime_lines = lines
        if target_sdk == 'tradplus' and tag_lines:
            owner = re.search(r"\s(\d+)\s+\d+\s+[VDIWEF]\s", tag_lines[-1])
            if owner:
                runtime_lines = [line for line in lines if (pid := re.search(
                    r"\s(\d+)\s+\d+\s+[VDIWEF]\s", line)) and pid[1] == owner[1]]
        runtime_ids = extract_runtime_ad_unit_ids(runtime_lines, target_sdk)
        if runtime_ids.get('conflicting_ids'):
            fields['_aggregation_evidence_conflict'] = '同一 MAX 广告位出现类型冲突，已拒绝自动补充'
        if not fields["激励视频聚合id"] and runtime_ids["rewarded_ids"]:
            fields["激励视频聚合id"] = ", ".join(runtime_ids["rewarded_ids"])
        if not fields["插屏聚合id"] and runtime_ids["interstitial_ids"]:
            fields["插屏聚合id"] = ", ".join(runtime_ids["interstitial_ids"])
        if runtime_ids["source"] and (
            runtime_ids["rewarded_ids"] or runtime_ids["interstitial_ids"]
        ):
            fields["广告ID识别来源"] = runtime_ids["source"]
            fields["广告ID识别置信度"] = (
                "高"
                if any(
                    match.get("confidence") == "高"
                    for match in runtime_ids["matches"]
                )
                else "中高"
            )
    if runtime_ids["candidate_ids"]:
        fields["运行时候选广告ID"] = runtime_ids["candidate_ids"]
        fields["运行时候选广告ID详情"] = runtime_ids["matches"]
        if target_sdk == "admob":
            fields["AdMob运行时候选ID"] = runtime_ids["candidate_ids"]
            fields["AdMob运行时候选ID详情"] = runtime_ids["matches"]
    retained_logs = list(
        dict.fromkeys(tag_lines[-50:] + runtime_ids["evidence"][-20:] + level_runtime[-4:])
    )
    # A detector-confirmed config hint may start a scoped read even when its
    # platform score is zero. SDK names alone never establish this hint.
    start = next((index for index in range(len(lines) - 1, -1, -1)
                  if AUTODETECTOR_ROUND_START.search(lines[index])), 0)
    config_hints = [line for line in lines[start:] if re.search(
        r"ZGSDK\.mDetector:\s*TopOn:\s*\d+\s*[（(]有TopOn配置:\s*(?:true|false)", line, re.I)]
    if config_hints:
        fields["_topon_config_candidate"] = bool(re.search(
            r"有TopOn配置:\s*true\b", config_hints[-1], re.I))
        retained_logs.append(config_hints[-1])
    for line in lines[start:]:
        if "ZGSDK.AutoDetector:" not in line and "ZGSDK.AutoMediaDetect:" not in line:
            continue
        app_match = re.search(r"AdMob应用ID=(ca-app-pub-\d{16}~\d{10})", line)
        if app_match:
            fields["_admob_config_app_id"] = app_match[1]
        if re.search(r"AppLovin聚合平台=admob(?:[,}\s]|$)", line, re.I):
            fields["_admob_provider_hint"] = True
    target_pid_match = re.search(r"\s(\d+)\s+\d+\s+[VDIWEF]\s", tag_lines[-1]) if tag_lines else None
    def same_detector_process(line):
        match = re.search(r"\s(\d+)\s+\d+\s+[VDIWEF]\s", line)
        return not target_pid_match or (match and match[1] == target_pid_match[1])
    if (target_pid_match and tag_lines and AUTODETECTOR_ROUND_START.search(tag_lines[0])
            and same_detector_process(tag_lines[0])):
        fields['_detector_round_started_at'] = ' '.join(tag_lines[0].split()[:2])
        if not fields.get('_autodetector_report_complete'):
            from detection_review_notes import detector_progress
            progress = detector_progress(lines, target_pid_match[1])
            if progress:
                fields['_detector_progress'] = progress
    init_calls = [line for line in lines[start:] if same_detector_process(line) and re.search(
        r"\bTUFlutterBridge:\s*initThinkUpSDK:\s*[A-Za-z0-9_-]{6,128}\s*,\s*[A-Za-z0-9_-]{16,128}(?:\s|$)",
        line)]
    if init_calls:
        fields["_topon_init_call_detected"] = True
        # Retain the invocation identity, never copy its SDK key to reports.
        fields["_topon_init_evidence"] = "TUFlutterBridge: initThinkUpSDK（初始化调用，App ID/Key已省略；成功状态未确认）"
        retained_logs.append(fields["_topon_init_evidence"])
    fields["完整日志"] = "\n".join(retained_logs)
    if (target_pid_match and not fields.get('_autodetector_result_seen')
            and any(same_detector_process(s) and 'LicenseClient:' in s and 'Local install check failed due to wrong installer' in s for s in startup_lines)
            and any(same_detector_process(s) and 'LicenseClient:' in s and 'Error while checking license:' in s and 'Could not bind with the licensing service' in s for s in lines)):
        fields.update(ok=False, _runtime_code='APP_LICENSE_CHECK_FAILED',
                      error='安装来源或 Play 授权服务检查失败，检测未完成，需复检启动环境',
                      _detection_environment_review=True)
    # Only scope lines that can contain these new features; avoid an extra PID
    # regex and TradPlus regex pass across all SDK traffic on ordinary packages.
    scoped_lines = [line for line in lines[start:]
                    if ('tpBountySlotId' in line or 'tpInterludeSlotId' in line
                        or 'TradPlusLog:' in line
                        or 'ZGSDK.mediationEvent:' in line
                        or 'AdmobInterstitial:' in line or 'AdmobRewarded:' in line
                        or 'AdmobRewardVideo:' in line or 'AdmobSplash:' in line
                        or 'AdmobAppOpen:' in line
                        or ('BaseAd' in line and 'OpenAd_onAdDisplayed' in line)
                        or ('AppLovinSdk:' in line and any(token in line.casefold() for token in (
                            'mediation provider', 'mediationprovider', 'non-max', 'non max'))))
                    and target_pid_match and same_detector_process(line)]
    fields['_max_non_max_evidence'] = any(
        'AppLovinSdk:' in line and not any(tag in line for tag in ('ZGSDK.AutoMediaDetect', 'ZGSDK.mDetector'))
        and (re.search(r'non.max mediation detected|initializing sdk in non.max environment', line, re.I)
             or (provider := re.search(r'(?:Mediation Provider:\s*|mediationProvider\s*=\s*)([A-Za-z0-9_-]+)', line, re.I))
             and provider[1].casefold() not in {'max', 'null', 'unknown', 'none'})
        for line in scoped_lines)
    if (target_sdk in {'ironsource', 'levelplay'}
            and not fields.get('_aggregation_evidence_conflict')
            and not fields['_max_non_max_evidence']):
        replacement = unity_max_replaces_failed_levelplay(
            startup_lines, target_pid_match[1] if target_pid_match else None,
            {'interstitial': re.split(r'[,，\s]+', fields['插屏聚合id']),
             'reward': re.split(r'[,，\s]+', fields['激励视频聚合id'])},
            tag_lines[-1] if tag_lines else '')
        if replacement:
            fields.update(
                _raw_aggregation_verdict=fields['最终判断'],
                最终判断='MAX聚合（Unity原生初始化及两类加载确认）',
                插屏聚合id=', '.join(replacement['interstitial_ids']),
                激励视频聚合id=', '.join(replacement['rewarded_ids']),
                _aggregation_platform_corrected='levelplay_to_max_unity_runtime',
                广告ID识别来源='max_runtime_log_explicit', 广告ID识别置信度='高',
                运行时候选广告ID=replacement['candidate_ids'],
                运行时候选广告ID详情=replacement['matches'],
                _runtime_ad_id_scan_platform='max',
            )
            fields['完整日志'] += '\n' + '\n'.join(replacement['evidence'][-4:])
    fields = supplement_tradplus_fields(fields, scoped_lines)
    fields = reconcile_admob_parent(fields, lines, target_pid_match[1] if target_pid_match else None)
    fields = supplement_host_admob_callbacks(fields, lines, target_pid_match[1] if target_pid_match else None)
    if (target_pid_match and not verdict_history and fields.get('_autodetector_report_complete')
            and fields['最终判断'] == '未检测到主要聚合平台'
            and AUTODETECTOR_ROUND_START.search(lines[0])
            and same_detector_process(lines[0])
            and not any(fields.get(flag) for flag in (
                '_runtime_code', '_aggregation_evidence_conflict', '_max_non_max_evidence',
                '_admob_provider_hint', '_topon_config_candidate', '_topon_init_call_detected'))):
        confirmed_max = corroborate_max_external_config(lines, target_pid_match[1])
        if confirmed_max:
            fields.update(
                _raw_aggregation_verdict=fields['最终判断'],
                最终判断='MAX聚合（配置及原生广告请求确认）',
                插屏聚合id=', '.join(confirmed_max['interstitial']),
                激励视频聚合id=', '.join(confirmed_max['rewarded']),
                _aggregation_platform_corrected='unknown_to_max_external_config',
                广告ID识别来源='max_external_config_native_request',
                广告ID识别置信度='高',
            )
            fields['完整日志'] += '\n' + '\n'.join(confirmed_max['evidence'][-6:])
    if target_pid_match:
        fields['_detector_pid'] = target_pid_match[1]
        if (target_sdk == 'max' and _target_aggr_from_final(fields['最终判断']) == 'max'
                and fields.get('_autodetector_final_verdict') == fields['最终判断']
                and AUTODETECTOR_ROUND_START.search(lines[start])
                and same_detector_process(lines[start])
                and all(same_detector_process(line) for line in tag_lines)):
            from max_log_events import correct_max_report_unit_types, max_debugger_inventory
            fields = correct_max_report_unit_types(fields, lines[start:], target_pid_match[1])
            if (fields.get('_autodetector_report_complete') and fields.get('_detector_package')
                    and not fields.get('_runtime_code') and not fields.get('_aggregation_evidence_conflict')
                    and not fields.get('插屏聚合id') and not fields.get('激励视频聚合id')):
                footer = next((line for line in reversed(tag_lines)
                               if re.search(r'ZGSDK\.AutoDetector:\s*日志分析[:：]', line)), '')
                inventory = max_debugger_inventory(lines[start:], target_pid_match[1], footer)
                if inventory:
                    fields.update(插屏聚合id=', '.join(inventory['interstitial_ids']),
                                  激励视频聚合id=', '.join(inventory['rewarded_ids']),
                                  广告ID识别来源='max_native_debugger_inventory')
        from levelplay_config import supplement_runtime_key
        fields = supplement_runtime_key(fields, lines)
        from sdk_runtime_guard import annotate_topon_load_mode
        fields = annotate_topon_load_mode(fields, lines[start:], target_pid_match[1])
    if (target_pid_match and (not fields.get('_autodetector_report_complete')
            or fields.get('_autodetector_final_verdict') == '未检测到主要聚合平台')):
        from sdk_runtime_guard import detector_mediation_setup_failed, empty_detection_evidence
        evidence = empty_detection_evidence(lines, target_pid_match[1],
                                             allow_incomplete=not fields.get('_autodetector_report_complete'))
        if evidence:
            fields['_sdk_detection_evidence'] = evidence
        if (fields.get('_autodetector_report_complete')
                and detector_mediation_setup_failed(lines, target_pid_match[1])):
            fields['_detector_mediation_setup_failure_pid'] = target_pid_match[1]
    from max_restart_evidence import recover_incomplete_max
    fields = recover_incomplete_max(lines, fields)
    fields['_recognition_rules'] = dict(rule_identity())
    serial = active_adb_serial()
    fields = sanitize_detector_key(fields, device_serial=serial)
    if (target_pid_match and fields.get('_autodetector_report_complete')
            and AUTODETECTOR_ROUND_START.search(lines[0])
            and all(same_detector_process(line) for line in tag_lines)):
        footer = next((i for i in range(len(lines) - 1, 0, -1)
                       if re.search(r'ZGSDK\.AutoDetector:\s*日志分析[:：]', lines[i])), None)
        if footer is not None:
            round_lines = lines[:footer]
            fields = apply_sdk_runtime_key(fields, round_lines, device_serial=serial)
            fields = apply_unity_runtime_init(fields, round_lines, device_serial=serial)
    return normalize_detected_ad_unit_ids(fields)


def set_adb_path(path: str):
    global _adb_path
    _adb_path = path


def get_adb_path() -> str | None:
    """查找 adb 路径：优先使用手动设置的，再查 PATH，最后查常见位置"""
    global _adb_path
    if _adb_path and os.path.isfile(_adb_path):
        return _adb_path
    which = shutil.which("adb")
    if which:
        return which
    for p in _COMMON_ADB_PATHS:
        if os.path.isfile(p):
            return p
    return None


def _run_adb(args: list[str], timeout: float = 8) -> subprocess.CompletedProcess:
    adb = get_adb_path()
    if not adb:
        raise FileNotFoundError("adb")
    return run_audited(
        bind_command([adb, *args], active_adb_serial()),
        runner=subprocess.run,
        serial=active_adb_serial() or '',
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=operation_timeout(timeout),
    )


def check_device() -> bool:
    try:
        result = _run_adb(["devices"], timeout=3)
        lines = result.stdout.strip().split("\n")[1:]
        serial = active_adb_serial()
        if serial:
            return any(line.split()[:2] == [serial, 'device'] for line in lines)
        return any("\tdevice" in line for line in lines)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def connected_vpn_owner_uids(connectivity_text: str) -> set[int]:
    """Read only current NetworkAgentInfo records, not requests or history."""
    section = re.search(
        r"(?ms)^\s*Current Networks:[ \t]*\r?\n(.*?)(?=^\S|\Z)",
        connectivity_text or "",
    )
    if not section:
        return set()
    owners = set()
    for record in re.split(r"(?=NetworkAgentInfo\b)", section.group(1)):
        if not record.startswith("NetworkAgentInfo"):
            continue
        if not re.search(r"\bVPN\b", record) or not re.search(r"\bCONNECTED\b", record):
            continue
        owner = re.search(r"\bOwnerUid\s*[:=]\s*(\d+)", record)
        if owner:
            owners.add(int(owner.group(1)))
    return owners


def ensure_clash_vpn_connected(*, stop_event=None, on_progress=None, timeout_seconds=30) -> dict:
    """Start installed Android Clash and require its actual VPN network."""
    def emit(message):
        if on_progress:
            on_progress(message)

    def fail(code, message):
        return {"ok": False, "code": code, "message": message}

    try:
        if stop_event is not None and stop_event.is_set():
            return fail("AUTOMATION_STOPPED", "用户已停止自动化")
        profile = get_connected_device_profile()
        if not profile.get('connected') and profile.get('connection_state') in {'missing', 'offline', 'timeout', 'error'}:
            emit('ADB 暂时不可用，等待 1 秒后复查原设备')
            if stop_event is not None:
                if stop_event.wait(1):
                    return fail('AUTOMATION_STOPPED', '用户已停止自动化')
            else:
                time.sleep(1)
            profile = get_connected_device_profile()
        if not profile.get("connected"):
            state = profile.get('connection_state', 'unavailable')
            reasons = {'missing': '未发现原 ADB 设备', 'offline': '原 ADB 设备离线',
                       'unauthorized': '设备尚未授权 USB 调试', 'multiple': '存在多台已授权设备',
                       'timeout': 'ADB 设备查询超时', 'error': 'ADB 设备查询失败',
                       'changed': '当前设备与本轮绑定设备不一致'}
            return fail("CLASH_VPN_DEVICE_UNAVAILABLE", 'Clash 检查失败：' +
                        reasons.get(state, '请连接且仅连接一台已授权的 ADB 设备'))
        bound_serial = active_adb_serial()
        if bound_serial and profile.get('serial') != bound_serial:
            return fail('CLASH_VPN_DEVICE_UNAVAILABLE', 'Clash 检查失败：当前设备与本轮绑定设备不一致')
        package = ""
        uid = None
        for candidate in ("com.github.kr328.clash", "com.github.metacubex.clash.meta"):
            ok, value = get_app_uid(candidate)
            if ok and str(value).isdigit():
                package, uid = candidate, int(value)
                break
        if not package:
            return fail("CLASH_NOT_INSTALLED", "手机未安装 Clash，请先安装并配置可用节点")

        def owners():
            result = _run_adb(["shell", "dumpsys", "connectivity"], timeout=5)
            if result.returncode != 0:
                raise RuntimeError("无法读取手机 VPN 连接状态")
            return connected_vpn_owner_uids(result.stdout)

        active = owners()
        if uid in active:
            emit("Clash VPN 已连接，继续自动适配")
            return {"ok": True, "code": "CLASH_VPN_READY", "message": "Clash VPN 已连接"}
        if active:
            return fail("OTHER_VPN_CONNECTED", "手机正在使用其他 VPN，请手动切换到 Clash 后重试")
        emit("Clash VPN 未连接，正在自动启动")
        action = f"{package}.action.START_CLASH"
        resolved = _run_adb([
            "shell", "cmd", "package", "resolve-activity", "--brief",
            "-a", action, "-p", package,
        ], timeout=5)
        component = next((line.strip() for line in resolved.stdout.splitlines()
                          if line.strip().startswith(package + "/")), "")
        started = None
        if component:
            started = _run_adb(["shell", "am", "start", "-W", "-n", component, "-a", action], timeout=8)
        if started is None or started.returncode != 0 or "Error:" in started.stdout:
            started = _run_adb([
                "shell", "monkey", "-p", package,
                "-c", "android.intent.category.LAUNCHER", "1",
            ], timeout=8)
        if started.returncode != 0:
            return fail("CLASH_START_FAILED", "无法打开手机 Clash，请手动打开后重试")
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        tapped_start = False
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return fail("AUTOMATION_STOPPED", "用户已停止自动化")
            if uid in owners():
                emit("Clash VPN 连接成功，继续自动适配")
                _run_adb(["shell", "input", "keyevent", "KEYCODE_HOME"], timeout=5)
                return {"ok": True, "code": "CLASH_VPN_READY", "message": "Clash VPN 连接成功"}
            focus = _run_adb(["shell", "dumpsys", "window"], timeout=5).stdout
            focus_line = next((line for line in focus.splitlines() if "mCurrentFocus=" in line), "")
            if "com.android.vpndialogs/" in focus_line:
                return fail("CLASH_VPN_PERMISSION_REQUIRED", "请在手机确认 Clash 首次 VPN 连接授权，然后重新执行自动适配")
            if not tapped_start and package + "/" in focus_line:
                node = _find_action_node(collect_device_ui_nodes(), {
                    "stopped", "not running", "已停止", "未运行", "启动", "start", "tap to start",
                })
                if node and _tap_ui_node(node):
                    tapped_start = True
                    emit("已点击 Clash 启动，等待 VPN 连接")
            if stop_event is not None:
                stop_event.wait(1)
            else:
                time.sleep(1)
        return fail("CLASH_VPN_TIMEOUT", "Clash VPN 启动超时，请检查配置、节点及 VPN 模式后重试")
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return fail("CLASH_VPN_CHECK_FAILED", f"Clash VPN 检查失败：{exc}")


def get_connected_device_profile() -> dict:
    """Return the one connected Android device's routing capabilities.

    G99 test ROMs cannot reliably use Google services even when a GMS package
    is present. The precheck workflow uses this profile to avoid opening an
    unusable Play Store page and to route the package through APKCombo.
    """
    profile = {
        "connected": False,
        "connection_state": "missing",
        "serial": "",
        "model": "",
        "product": "",
        "device": "",
        "has_play_store": False,
        "has_google_play_services": False,
        "is_g99": False,
        "use_apkcombo_only": False,
    }
    try:
        devices = _run_adb(["devices", "-l"], timeout=3)
        if devices.returncode:
            profile['connection_state'] = 'error'
            return profile
        active = []
        states = {}
        for raw_line in devices.stdout.splitlines()[1:]:
            parts = raw_line.strip().split()
            if len(parts) >= 2:
                states[parts[0]] = parts[1]
            if len(parts) < 2 or parts[1] != "device":
                continue
            properties = {}
            for value in parts[2:]:
                if ":" in value:
                    key, item = value.split(":", 1)
                    properties[key] = item
            active.append((parts[0], properties))
        bound = active_adb_serial()
        if bound:
            active = [row for row in active if row[0] == bound]
        if len(active) != 1:
            if len(active) > 1:
                profile['connection_state'] = 'multiple'
            elif bound:
                profile['connection_state'] = states.get(bound, 'missing')
            elif 'unauthorized' in states.values():
                profile['connection_state'] = 'unauthorized'
            elif 'offline' in states.values():
                profile['connection_state'] = 'offline'
            return profile

        serial, properties = active[0]
        if bound and serial != bound:
            profile['connection_state'] = 'changed'
            return profile
        profile.update({
            "connected": True,
            "connection_state": "device",
            "serial": serial,
            "model": properties.get("model", ""),
            "product": properties.get("product", ""),
            "device": properties.get("device", ""),
        })

        def _has_package(package_name: str) -> bool:
            result = _run_adb(
                ["-s", serial, "shell", "pm", "path", package_name],
                timeout=5,
            )
            return result.returncode == 0 and "package:" in result.stdout

        profile["has_play_store"] = _has_package("com.android.vending")
        profile["has_google_play_services"] = _has_package(
            "com.google.android.gms"
        )
        identity = {
            str(profile.get(key) or "").strip().casefold()
            for key in ("model", "product", "device")
        }
        profile["is_g99"] = "g99" in identity
        # G99 is a customized test ROM. Some builds expose the GMS package
        # but still cannot complete Play certification/login/network calls.
        # Package presence is diagnostic only and must not disable routing.
        profile["use_apkcombo_only"] = bool(profile["is_g99"])
        return profile
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        profile['connected'] = False
        profile['connection_state'] = 'timeout' if isinstance(exc, subprocess.TimeoutExpired) else 'error'
        return profile


def get_adb_connection_state() -> str:
    """Return a stable ADB connection state for user-facing diagnostics."""
    if not get_adb_path():
        return "missing"
    try:
        result = _run_adb(["devices"], timeout=3)
    except FileNotFoundError:
        return "missing"
    except subprocess.TimeoutExpired:
        return "server_timeout"

    states = []
    serial = active_adb_serial()
    for line in result.stdout.splitlines()[1:]:
        parts = line.strip().split()
        if len(parts) >= 2 and (not serial or parts[0] == serial):
            states.append(parts[1].casefold())
    if "device" in states:
        return "device"
    if "unauthorized" in states:
        return "unauthorized"
    if "offline" in states:
        return "offline"
    return "no_device"


def _logcat_connection_error(state: str) -> tuple[str, str, bool]:
    """Map an ADB state to code, message and whether retrying is safe."""
    mapping = {
        "missing": ("ADB_NOT_FOUND", "未找到 ADB 工具", False),
        "unauthorized": (
            "ADB_UNAUTHORIZED",
            "设备未授权 ADB，请在手机上确认 USB 调试授权",
            False,
        ),
        "offline": ("ADB_OFFLINE", "ADB 设备处于 offline 状态", True),
        "no_device": ("ADB_NO_DEVICE", "未检测到 ADB 设备", True),
        "server_timeout": ("ADB_SERVER_TIMEOUT", "ADB 服务响应超时", True),
    }
    return mapping.get(
        state,
        ("LOGCAT_READ_TIMEOUT", "设备在线，但 Logcat 读取超时", True),
    )


def get_device_list() -> list[str]:
    try:
        result = _run_adb(["devices"], timeout=3)
        lines = result.stdout.strip().split("\n")[1:]
        return [line.split("\t")[0] for line in lines if "\tdevice" in line]
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []


def list_third_party_packages() -> list[str]:
    """列出设备上的第三方包名。"""
    result = _run_adb(["shell", "pm", "list", "packages", "-3"], timeout=15)
    packages = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            pkg = line.removeprefix("package:").strip()
            if pkg:
                packages.append(pkg)
    return sorted(set(packages))


def packages_to_uninstall(
    installed_packages: list[str],
    keep_packages: list[str] | set[str],
) -> list[str]:
    """根据保留白名单计算需要卸载的第三方包。"""
    keep = {pkg.strip() for pkg in keep_packages if pkg and pkg.strip()}
    return sorted(pkg for pkg in set(installed_packages) if pkg not in keep)


PACKAGE_MANAGER_FATAL_ERRORS = (
    "broken pipe",
    "can't find service: package",
    "cannot find service: package",
    "failure calling service package",
    "service package: not found",
    "device offline",
    "no devices/emulators found",
    "device unauthorized",
    "transport error",
    "connection reset",
    "closed",
    "卸载超时",
)


def is_package_manager_fatal_error(message: str) -> bool:
    """Return whether cleanup must stop to protect Android system_server."""
    normalized = str(message or "").casefold()
    return any(marker in normalized for marker in PACKAGE_MANAGER_FATAL_ERRORS)


def check_package_manager_ready() -> tuple[bool, str]:
    """Lightweight Package Manager health check used between cleanup batches."""
    try:
        result = _run_adb(
            ["shell", "service", "check", "package"],
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return False, "Package Manager 健康检查超时"
    except (FileNotFoundError, OSError) as exc:
        return False, f"Package Manager 健康检查失败: {exc}"

    output = "\n".join(
        part.strip() for part in (result.stdout, result.stderr) if part.strip()
    )
    if result.returncode == 0 and "found" in output.casefold() \
            and "not found" not in output.casefold():
        return True, "Package Manager 正常"
    return False, output or f"Package Manager 不可用 (exit={result.returncode})"


def uninstall_third_party_package(package_name: str) -> tuple[bool, str]:
    """卸载单个第三方包，返回可用于逐包进度展示的结果。"""
    package_name = package_name.strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.]*", package_name):
        return False, "无效的应用包名"

    try:
        result = _run_adb(
            ["shell", "pm", "uninstall", package_name],
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return False, "卸载超时"
    except (FileNotFoundError, OSError) as exc:
        return False, f"执行失败: {exc}"

    output = "\n".join(
        part.strip() for part in (result.stdout, result.stderr) if part.strip()
    )
    if result.returncode == 0 and any(
        line.strip() == "Success" for line in output.splitlines()
    ):
        return True, "卸载成功"

    detail = next(
        (line.strip() for line in reversed(output.splitlines()) if line.strip()),
        f"卸载失败 (exit={result.returncode})",
    )
    return False, detail


def push_apk(apk_path: str) -> tuple[bool, str]:
    """安装 APK。支持单文件、目录（多 APK）、.xapk 文件"""
    try:
        # .xapk 文件 → 先解压
        if apk_path.lower().endswith(".xapk"):
            return _install_xapk(apk_path)

        # 目录 → 安装目录下所有 APK
        if os.path.isdir(apk_path):
            apks = _collect_apks(apk_path)
            if not apks:
                return False, f"目录中没有 APK 文件: {apk_path}"
            return _install_apks(apks)

        # 单文件 → 先尝试直接安装，失败则检查同目录是否有拆分 APK
        # Installing a real game APK routinely takes longer than the generic
        # eight-second ADB command timeout.  Use the dedicated installation
        # timeout here just like the split-APK path below.
        result = _run_adb(
            ["install", "-r", apk_path],
            timeout=APK_INSTALL_TIMEOUT_SECONDS,
        )
        if result.returncode == 0:
            return True, "安装成功"

        stderr = result.stderr.strip()
        stdout = result.stdout.strip()
        combined = stderr + stdout

        if "no devices" in combined.lower():
            return False, "没有已连接的设备"

        # 下载链接有时不带 .xapk 后缀，临时文件会按 .apk 保存。
        # 若实际是包含 APK 的 XAPK/ZIP，则改走 XAPK 安装。
        if _zip_contains_apks(apk_path):
            return _install_xapk(apk_path)

        # 拆分 APK 相关错误 → 尝试安装同目录所有 APK
        if any(kw in combined for kw in [
            "INSTALL_FAILED", "split", "config", "Missing"
        ]):
            parent = os.path.dirname(apk_path)
            siblings = _collect_apks(parent, recursive=False)
            if len(siblings) > 1:
                # 确保主 APK 排第一
                siblings.remove(apk_path)
                siblings.insert(0, apk_path)
                return _install_apks(siblings)
            return False, f"安装失败: {stderr}"

        return False, f"安装失败: {stderr or stdout}"

    except subprocess.TimeoutExpired:
        return False, f"安装超时：已等待 {APK_INSTALL_TIMEOUT_SECONDS} 秒"
    except FileNotFoundError:
        return False, "未找到 ADB 工具，请确认已安装 Android SDK"


def _sort_apks_for_install(apk_list: list[str]) -> list[str]:
    """Sort split APKs with base APK first for install-multiple."""
    def key(path: str):
        name = os.path.basename(path).lower()
        is_base = name == "base.apk" or name.startswith("base-")
        return (0 if is_base else 1, name)

    return sorted(apk_list, key=key)


def zip_contains_apks(zip_path: str) -> bool:
    """Return True when a zip/XAPK file contains at least one APK entry.

    Public so adb_proxy and the desktop app can share one implementation.
    """
    import zipfile

    try:
        with zipfile.ZipFile(zip_path, "r") as z:
            return any(name.lower().endswith(".apk") for name in z.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


# 旧内部名保留兼容
_zip_contains_apks = zip_contains_apks


def _collect_apks(root_dir: str, recursive: bool = True) -> list[str]:
    """Collect APK files from a directory, optionally recursively."""
    apks: list[str] = []
    if recursive:
        for root, _, files in os.walk(root_dir):
            for filename in files:
                if filename.lower().endswith(".apk"):
                    apks.append(os.path.join(root, filename))
    else:
        apks = [
            os.path.join(root_dir, filename)
            for filename in os.listdir(root_dir)
            if filename.lower().endswith(".apk")
        ]
    return _sort_apks_for_install(apks)


def _install_apks(apk_list: list[str]) -> tuple[bool, str]:
    """安装多个 APK（拆分 APK）"""
    try:
        if len(apk_list) == 1:
            result = _run_adb(
                ["install", "-r", apk_list[0]],
                timeout=APK_INSTALL_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                return True, "安装成功"
            return False, f"安装失败: {result.stderr.strip() or result.stdout.strip()}"

        timeout = max(
            APK_INSTALL_TIMEOUT_SECONDS,
            len(apk_list) * SPLIT_APK_INSTALL_TIMEOUT_SECONDS_PER_APK,
        )
        result = _run_adb(
            ["install-multiple", "-r"] + _sort_apks_for_install(apk_list),
            timeout=timeout,
        )
        if result.returncode == 0:
            return True, f"安装成功 ({len(apk_list)} 个 APK)"
        return False, f"安装失败: {result.stderr.strip() or result.stdout.strip()}"
    except subprocess.TimeoutExpired:
        if len(apk_list) == 1:
            return False, f"安装超时：已等待 {APK_INSTALL_TIMEOUT_SECONDS} 秒"
        return False, f"拆分 APK 安装超时：共 {len(apk_list)} 个 APK，请检查设备连接或稍后重试"


def _install_xapk(xapk_path: str) -> tuple[bool, str]:
    """解压 .xapk 并安装"""
    import zipfile
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="xapk_") as tmp:
            with zipfile.ZipFile(xapk_path, "r") as z:
                z.extractall(tmp)

            # 收集所有 APK
            apks = []
            for root, _, files in os.walk(tmp):
                for f in files:
                    if f.lower().endswith(".apk"):
                        apks.append(os.path.join(root, f))

            apks = _sort_apks_for_install(apks)

            if not apks:
                return False, "xapk 中没有找到 APK 文件"

            # 装 APK
            ok, msg = _install_apks(apks)

            # 推送 OBB（如果有）
            for root, _, files in os.walk(tmp):
                for f in files:
                    if f.endswith(".obb"):
                        obb_dir = os.path.relpath(root, tmp)
                        obb_path = os.path.join(root, f)
                        device_obb = f"/sdcard/{obb_dir}"
                        _run_adb(["shell", "mkdir", "-p", device_obb])
                        _run_adb(["push", obb_path, device_obb + "/"])

            return ok, msg

    except zipfile.BadZipFile:
        return False, "文件不是有效的 xapk/zip 包"
    except Exception as e:
        return False, f"xapk 处理失败: {e}"


def download_and_install(
    url: str,
    on_progress=None,
    *,
    referer: str = "",
) -> tuple[bool, str]:
    """从 URL 下载 APK/XAPK 并安装到手机。

    on_progress(percent, status_text) — 可选进度回调
    """
    import tempfile

    url = url.strip()
    if not url:
        return False, "请输入下载链接"

    filename = download_artifact_filename(url)

    tmp_path = os.path.join(tempfile.gettempdir(), filename)

    try:
        if on_progress:
            on_progress(0, f"正在下载: {filename}")

        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0.0.0 Safari/537.36"
        }
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(url, headers=headers)

        with urllib.request.urlopen(req, timeout=300) as resp:
            total = resp.headers.get("Content-Length")
            total = int(total) if total else 0
            downloaded = 0

            with open(tmp_path, "wb") as f:
                first_chunk = resp.read(8192)
                if not first_chunk.startswith(b"PK"):
                    content_type = str(resp.headers.get("Content-Type") or "")
                    return False, (
                        "下载内容不是有效的 APK/XAPK"
                        + (f"（Content-Type: {content_type}）" if content_type else "")
                    )
                f.write(first_chunk)
                downloaded += len(first_chunk)
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if on_progress and total > 0:
                        pct = int(downloaded * 100 / total)
                        size_mb = total / (1024 * 1024)
                        dl_mb = downloaded / (1024 * 1024)
                        on_progress(pct, f"下载中 {dl_mb:.1f}/{size_mb:.1f} MB")

        if on_progress:
            on_progress(100, "下载完成，正在安装...")

        return push_apk(tmp_path)

    except urllib.error.URLError as e:
        return False, f"下载失败（网络错误）: {e.reason}"
    except Exception as e:
        return False, f"下载失败: {e}"
    finally:
        # 清理临时文件
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def _download_apkcombo_via_browser(
    artifact_url: str,
    package_name: str,
    on_progress=None,
    *,
    timeout_seconds: int = 600,
    downloads_dir: str = "",
) -> tuple[bool, str]:
    """Use the signed-in desktop browser when a download host blocks scripts."""
    downloads_dir = downloads_dir or os.path.expanduser("~/Downloads")
    if not os.path.isdir(downloads_dir):
        return False, f"浏览器下载目录不存在: {downloads_dir}"

    def _snapshot() -> dict[str, tuple[int, int]]:
        snapshot = {}
        try:
            names = os.listdir(downloads_dir)
        except OSError:
            return snapshot
        for name in names:
            path = os.path.join(downloads_dir, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            snapshot[path] = (stat.st_mtime_ns, stat.st_size)
        return snapshot

    before = _snapshot()
    started_at = time.monotonic()
    if on_progress:
        on_progress("APKCombo 下载被第三方风控拦截，正在改用 Chrome 下载...")
    try:
        if sys.platform == "darwin" and os.path.isdir(
            "/Applications/Google Chrome.app"
        ):
            subprocess.Popen(
                ["open", "-a", "Google Chrome", artifact_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            import webbrowser

            if not webbrowser.open(artifact_url):
                return False, "无法打开浏览器下载地址"
    except (OSError, ValueError) as exc:
        return False, f"无法启动浏览器下载: {exc}"

    last_progress_at = 0
    while time.monotonic() - started_at < max(30, timeout_seconds):
        current = _snapshot()
        partial_download = False
        candidates = []
        for path, state in current.items():
            previous = before.get(path)
            changed = previous is None or state != previous
            if not changed:
                continue
            lowered = path.casefold()
            if lowered.endswith((".crdownload", ".part", ".download")):
                partial_download = True
                continue
            if lowered.endswith((".apk", ".xapk")):
                candidates.append((state[0], path))

        if candidates:
            _mtime, downloaded_path = max(candidates)
            try:
                with open(downloaded_path, "rb") as downloaded_file:
                    if downloaded_file.read(2) != b"PK":
                        return False, "浏览器下载完成，但文件不是有效的 APK/XAPK"
            except OSError as exc:
                return False, f"无法读取浏览器下载文件: {exc}"

            temp_dir = tempfile.mkdtemp(prefix="apkcombo_browser_")
            temp_path = os.path.join(temp_dir, os.path.basename(downloaded_path))
            try:
                shutil.move(downloaded_path, temp_path)
                if on_progress:
                    on_progress("浏览器下载完成，正在通过 ADB 安装...")
                ok, message = push_apk_with_acceptance(
                    temp_path,
                    expected_package=package_name,
                    on_progress=on_progress,
                )
                if not ok:
                    return False, message
                if not is_package_installed(package_name):
                    return False, "浏览器包体已安装，但未检测到目标包名"
                return True, "Chrome 下载并安装完成"
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

        elapsed = int(time.monotonic() - started_at)
        if on_progress and elapsed - last_progress_at >= 5:
            state_text = "浏览器正在下载" if partial_download else "等待浏览器开始下载"
            on_progress(f"{state_text}（已等待 {elapsed} 秒）")
            last_progress_at = elapsed
        time.sleep(1)

    return False, (
        "浏览器下载等待超时；请检查 Chrome 是否出现 Cloudflare 验证、"
        "下载确认窗口，或是否启用了“下载前询问保存位置”"
    )


def download_and_install_apkcombo(
    package_name: str,
    on_progress=None,
    *,
    force_reinstall: bool = False,
    allow_browser_fallback: bool = True,
) -> dict:
    """Resolve, immediately download and install an exact APKCombo package.

    ``force_reinstall`` is used by recovery workflows that must replace a
    previously installed, but known-bad, package before starting detection.
    The actual installer uses ``adb install -r`` so ordinary app data remains
    intact unless the caller explicitly clears it elsewhere.
    """
    package_name = resolve_google_play_package(package_name)
    if not package_name:
        return {
            "ok": False,
            "code": "APKCOMBO_INSTALL_FAILED",
            "message": "无效包名，无法从 APKCombo 自动安装",
        }
    if is_package_installed(package_name) and not force_reinstall:
        return {
            "ok": True,
            "code": "ALREADY_INSTALLED",
            "message": "目标包已安装",
        }

    if on_progress:
        on_progress("正在解析 APKCombo 真实下载地址...")
    inspected = inspect_apkcombo_package(package_name)
    if inspected.get("available") is not True:
        return {
            "ok": False,
            "code": inspected.get("code", "APKCOMBO_CHECK_FAILED"),
            "message": inspected.get("message", "APKCombo 没有可用下载包"),
            "apkcombo_result": inspected,
        }
    artifact_url = str(inspected.get("artifact_url") or "").strip()
    if not artifact_url:
        return {
            "ok": False,
            "code": "APKCOMBO_LINK_UNRESOLVED",
            "message": "APKCombo 有包，但未解析到真实文件链接，请使用原人工下载按钮",
            "apkcombo_result": inspected,
        }

    def _download_progress(percent: int, message: str):
        if on_progress:
            on_progress(f"APKCombo {message}")

    ok, message = download_and_install(
        artifact_url,
        on_progress=_download_progress,
        referer=str(inspected.get("download_url") or ""),
    )
    package_confirmed = False
    if not ok and allow_browser_fallback and (
        "403" in message
        or "forbidden" in message.casefold()
        or "不是有效的 APK/XAPK" in message
    ):
        ok, message = _download_apkcombo_via_browser(
            artifact_url,
            package_name,
            on_progress=on_progress,
        )
    install_may_have_been_committed = any(
        marker in str(message or "")
        for marker in ("安装失败", "安装超时", "xapk 处理失败")
    )
    if not ok and install_may_have_been_committed:
        if wait_for_package_install_confirmation(
            package_name,
            on_progress=on_progress,
        ):
            ok = True
            package_confirmed = True
            message = "ADB 安装结果异常，但手机已确认安装完成"
    if not ok:
        return {
            "ok": False,
            "code": "APKCOMBO_INSTALL_FAILED",
            "message": message,
            "apkcombo_result": inspected,
        }
    if not package_confirmed and not is_package_installed(package_name):
        return {
            "ok": False,
            "code": "APKCOMBO_PACKAGE_MISMATCH",
            "message": "安装命令已结束，但手机中未检测到目标包名；已停止后续自动化",
            "apkcombo_result": inspected,
        }
    return {
        "ok": True,
        "code": "APKCOMBO_INSTALLED",
        "message": (
            "APKCombo 包体下载并安装完成"
            if "手机已确认" not in message
            else message
        ),
        "apkcombo_result": inspected,
    }


def push_config(local_path: str) -> tuple[bool, str]:
    """推送 config.json 到设备的 /data/local/tmp/zygotehole/"""
    if not os.path.isfile(local_path):
        return False, f"文件不存在: {local_path}"
    try:
        result = _run_adb(["push", local_path, "/data/local/tmp/zygotehole/"])
        if result.returncode == 0:
            return True, f"推送成功\n{result.stdout.strip()}"
        return False, f"推送失败: {result.stderr.strip()}"
    except FileNotFoundError:
        return False, "未找到 ADB 工具"


def run_zygote_build(script_dir: str) -> tuple[bool, str]:
    """在指定目录执行 zygote_build.sh"""
    script_path = os.path.join(script_dir, "zygote_build.sh")
    if not os.path.isfile(script_path):
        return False, f"脚本不存在: {script_path}"
    try:
        result = subprocess.run(
            ["sh", script_path],
            cwd=script_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        output = result.stdout.strip() or result.stderr.strip()
        if result.returncode == 0:
            return True, f"执行成功\n{output}"
        return False, f"执行失败 (exit={result.returncode})\n{output}"
    except subprocess.TimeoutExpired:
        return False, "执行超时 (60s)"
    except FileNotFoundError:
        return False, "未找到 sh 命令"


def get_app_uid(package_name: str) -> tuple[bool, str]:
    """查询应用 UID"""
    if not package_name.strip():
        return False, "请输入包名"
    try:
        result = _run_adb(
            ["shell", "dumpsys", "package", package_name.strip()],
            timeout=10,
        )
        output = result.stdout
        uid = extract_uid_from_dumpsys(output, package_name.strip())
        if uid:
            return True, uid
        return False, f"未找到包名 {package_name} 的 UID，请确认应用已安装"
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "查询 UID 超时，请检查设备连接或 ADB 状态"


_ABI_64_BIT = frozenset({"arm64-v8a", "x86_64", "mips64"})
_ABI_32_BIT = frozenset({"armeabi-v7a", "armeabi", "x86", "mips"})


def get_app_bitness(package_name: str) -> tuple[bool, str]:
    """Describe an installed package's native ABI and current process bitness.

    The running process is authoritative. Package ABI remains useful before
    launch and distinguishes 32-only, 64-only and multi-ABI installations.
    """
    package_name = str(package_name or "").strip()
    if not package_name:
        return False, "请输入包名"
    try:
        package = _run_adb(
            ["shell", "dumpsys", "package", package_name],
            timeout=10,
        )
        output = (package.stdout or "") + (package.stderr or "")
        if package.returncode != 0 or re.search(
            r"unable to find package|unknown package|not found",
            output,
            re.I,
        ):
            return False, f"未找到包名 {package_name}，请确认应用已安装"

        abi_values: list[str] = []
        for field in ("primaryCpuAbi", "secondaryCpuAbi", "cpuAbiOverride"):
            match = re.search(rf"\b{field}=([^\s]+)", output)
            value = (match.group(1) if match else "").strip().casefold()
            if value and value not in {"null", "none", "-"} and value not in abi_values:
                abi_values.append(value)

        pid_result = _run_adb(
            ["shell", "pidof", package_name],
            timeout=5,
        )
        pid = ((pid_result.stdout or "").strip().split() or [""])[0]
        runtime_bits = ""
        runtime_source = ""
        if pid.isdigit():
            executable = _run_adb(
                ["shell", "readlink", f"/proc/{pid}/exe"],
                timeout=5,
            )
            executable_text = (
                (executable.stdout or "") + (executable.stderr or "")
            ).strip()
            if "app_process64" in executable_text:
                runtime_bits = "64"
                runtime_source = "app_process64"
            elif "app_process32" in executable_text:
                runtime_bits = "32"
                runtime_source = "app_process32"
            else:
                maps = _run_adb(
                    ["shell", "cat", f"/proc/{pid}/maps"],
                    timeout=8,
                )
                maps_text = maps.stdout or ""
                if re.search(r"/(?:system/)?lib64/(?:libc|libart)\.so", maps_text):
                    runtime_bits = "64"
                    runtime_source = "进程内存映射"
                elif re.search(r"/(?:system/)?lib/(?:libc|libart)\.so", maps_text):
                    runtime_bits = "32"
                    runtime_source = "进程内存映射"

        has_64 = any(value in _ABI_64_BIT for value in abi_values)
        has_32 = any(value in _ABI_32_BIT for value in abi_values)
        abi_text = ", ".join(abi_values) if abi_values else "无专用原生 ABI"
        if runtime_bits:
            return True, (
                f"{runtime_bits} 位运行（{runtime_source}；安装 ABI: {abi_text}）"
            )
        if has_64 and has_32:
            return True, f"同时支持 32/64 位（ABI: {abi_text}；应用未运行）"
        if has_64:
            return True, f"64 位（ABI: {abi_text}；应用未运行）"
        if has_32:
            return True, f"32 位（ABI: {abi_text}；应用未运行）"
        if abi_values:
            return True, f"ABI: {abi_text}（位数未知；应用未运行）"
        return True, "无专用原生 ABI，应用未运行；需启动后确认实际位数"
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "检测应用位数超时，请检查设备连接"


def clear_app_cache(package_name: str) -> tuple[bool, str]:
    """Legacy API: stops the app and clears all data, not just cache."""
    package_name = package_name.strip()
    if not package_name:
        return False, "请输入包名"
    try:
        _run_adb(["shell", "am", "force-stop", package_name], timeout=5)
        result = _run_adb(
            ["shell", "pm", "clear", package_name],
            timeout=8,
        )
        output = (result.stdout + result.stderr).strip()
        if result.returncode == 0 and "Success" in output:
            return True, "应用数据清除成功（含缓存，应用已停止）"
        return False, f"清除失败\n{output}"
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "清除应用数据超时，请检查设备连接或应用状态"


def force_stop_app(package_name: str) -> tuple[bool, str]:
    """强制停止应用"""
    if not package_name.strip():
        return False, "请输入包名"
    try:
        result = _run_adb(["shell", "am", "force-stop", package_name.strip()], timeout=15)
        if result.returncode == 0:
            return True, f"已强制停止 {package_name}"
        return False, f"停止失败: {result.stderr.strip()}"
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "强制停止超时，请检查设备连接"


def cancel_zygotehole_injection(package_name: str) -> tuple[bool, str]:
    """Remove one package from the active device config and stop its process."""
    package_name = package_name.strip()
    if not package_name:
        return False, "请输入包名"

    local_temp_path = ""
    try:
        read_result = _run_adb(
            ["shell", "cat", ZYGOTEHOLE_CONFIG_PATH],
            timeout=8,
        )
        if read_result.returncode != 0:
            detail = (read_result.stderr or read_result.stdout).strip()
            return False, f"读取设备注入配置失败: {detail or '未知错误'}"

        try:
            current_config = json.loads(read_result.stdout)
            updated_config, removed_count = remove_package_from_zygotehole_config(
                current_config,
                package_name,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            return False, str(exc)

        if removed_count == 0:
            return False, f"设备注入配置中没有找到 {package_name}"

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".json",
            delete=False,
        ) as temp_file:
            json.dump(updated_config, temp_file, indent=2, ensure_ascii=False)
            temp_file.write("\n")
            local_temp_path = temp_file.name

        push_result = _run_adb(
            ["push", local_temp_path, ZYGOTEHOLE_CONFIG_TEMP_PATH],
            timeout=10,
        )
        if push_result.returncode != 0:
            detail = (push_result.stderr or push_result.stdout).strip()
            return False, f"上传新注入配置失败: {detail or '未知错误'}"

        replace_result = _run_adb(
            [
                "shell",
                (
                    f"chmod 777 {ZYGOTEHOLE_CONFIG_TEMP_PATH} && "
                    f"mv {ZYGOTEHOLE_CONFIG_TEMP_PATH} {ZYGOTEHOLE_CONFIG_PATH} && "
                    f"chmod 777 {ZYGOTEHOLE_CONFIG_PATH}"
                ),
            ],
            timeout=8,
        )
        if replace_result.returncode != 0:
            detail = (replace_result.stderr or replace_result.stdout).strip()
            return False, f"替换设备注入配置失败: {detail or '未知错误'}"

        stop_result = _run_adb(
            ["shell", "am", "force-stop", package_name],
            timeout=8,
        )
        remaining_count = len(updated_config["data"])
        if stop_result.returncode != 0:
            detail = (stop_result.stderr or stop_result.stdout).strip()
            return True, (
                f"已取消 {package_name} 的注入，保留其他配置 {remaining_count} 条；"
                f"但强制停止失败，请手动结束游戏: {detail or '未知错误'}"
            )
        return True, (
            f"已取消 {package_name} 的注入并强制停止游戏，"
            f"保留其他配置 {remaining_count} 条"
        )
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "取消注入超时，请检查设备连接"
    finally:
        if local_temp_path:
            try:
                os.remove(local_temp_path)
            except OSError:
                pass


def logcat_dump(filter_pattern: str, uid: str | None = None) -> tuple[bool, str]:
    """获取 logcat 日志快照 (dump 模式，非阻塞)"""
    try:
        cmd = ["logcat", "-d"]
        if uid:
            cmd.extend(["--uid", uid])
        result = _run_adb(cmd)
        output = result.stdout

        lines = output.split("\n")
        matched = [line for line in lines if filter_pattern in line]

        if not matched:
            return True, f"(无匹配 {filter_pattern} 的日志)"

        return True, "\n".join(matched)
    except FileNotFoundError:
        return False, "未找到 ADB 工具"


def start_logcat_stream(pattern: str, uid: str | None = None):
    """启动持续 logcat 流，返回 Popen 进程对象。调用方负责读取和终止。"""
    adb = get_adb_path()
    if not adb:
        raise FileNotFoundError("adb")

    # 先清除旧日志缓冲，只获取启动后的新日志
    subprocess.run(_adb_prefix(adb) + ["logcat", "-c"], capture_output=True, timeout=5)

    # Stable framing and replacement decoding match the independent archive.
    # Arbitrary SDK bytes must not silently kill the live reader thread.
    cmd = _adb_prefix(adb) + ["logcat", "-v", "threadtime"]
    if uid:
        cmd.extend(["--uid", uid])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    return proc


def stop_logcat_stream(proc: subprocess.Popen, timeout: float = 3) -> None:
    """终止 logcat 流进程"""
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, ProcessLookupError):
        proc.kill()


def run_stream(cmd: list[str], on_line, on_done, cwd=None, timeout=None, on_proc=None):
    """后台线程逐行执行命令。timeout 覆盖整个执行周期（含 stdout 读取）"""
    serial = active_adb_serial()
    cmd = bind_command(cmd, serial)
    process_options = {}
    if serial:
        process_options['env'] = dict(os.environ, ANDROID_SERIAL=serial)
    audit = CommandAudit(cmd, serial=serial,
                         resolver=lambda command: resolve_command_serial(command, subprocess.run))
    cmd = audit.command

    def _run():
        returncode = -1
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                cwd=cwd,
                **process_options,
            )
            if on_proc:
                on_proc(proc)

            if timeout:
                # 看门狗：超时后强制杀进程（杀进程必须先于日志回调，
                # 且回调抛异常也不能阻止 kill）
                def _kill():
                    if proc and proc.poll() is None:
                        try:
                            on_line(f"[超时] 命令超过 {timeout} 秒未结束，已终止")
                        except Exception:
                            pass
                        try:
                            proc.kill()
                        except OSError:
                            pass
                timer = threading.Timer(timeout, _kill)
                timer.start()

            for line in proc.stdout:
                on_line(line.rstrip())

            if timeout:
                timer.cancel()

            # 进程可能已被看门狗杀掉，再 wait 一次收尸
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

            returncode = proc.returncode
            if returncode != 0 and returncode != -9:
                pass  # 非零退出码，由调用方处理

        except FileNotFoundError:
            try:
                on_line(f"[错误] 命令未找到: {cmd[0]}")
            except Exception:
                pass
        except Exception as e:
            try:
                on_line(f"[错误] {e}")
            except Exception:
                pass
        finally:
            # 确保看门狗被取消
            if timeout:
                try:
                    timer.cancel()
                except (NameError, AttributeError):
                    pass
            # on_line 回调抛异常时进程可能仍在运行，
            # 必须收尾，否则会留下孤儿 adb 进程占住 stdout 管道
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        audit.finish(returncode, host_command_pid=getattr(proc, 'pid', None))
        on_done(returncode)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def cmd_to_str(cmd: list[str]) -> str:
    """将命令列表转成可显示的字符串，含空格转义"""
    return " ".join(cmd)


def build_push_config_cmd(local_path: str) -> list[str]:
    adb = get_adb_path()
    return [adb, "push", local_path, "/data/local/tmp/zygotehole/"]


def build_fix_zygotehole_permissions_cmd() -> list[str]:
    adb = get_adb_path()
    return [
        adb,
        "shell",
        ZYGOTEHOLE_PERMISSION_FIX_SCRIPT,
    ]


def build_zygote_build_cmd(script_dir: str, *, fail_fast: bool = False) -> list[str]:
    adb = get_adb_path() or "adb"
    script_path = os.path.join(script_dir, "zygote_build.sh")
    shell_script = (
        f"sh{' -e' if fail_fast else ''} {shlex.quote(script_path)} && "
        f"{shlex.quote(adb)} shell {shlex.quote(ZYGOTEHOLE_PERMISSION_FIX_SCRIPT)}"
    )
    return ["sh", "-c", shell_script]


def build_get_uid_cmd(package_name: str) -> list[str]:
    adb = get_adb_path()
    return [adb, "shell", "dumpsys", "package", package_name]


def build_clear_cache_cmd(package_name: str) -> list[str]:
    adb = get_adb_path()
    adb_cmd = shlex.quote(adb)
    pkg = shlex.quote(package_name)
    return [
        "sh",
        "-c",
        f"{adb_cmd} shell am force-stop {pkg} && "
        f"{adb_cmd} shell pm clear {pkg}",
    ]


def build_force_stop_cmd(package_name: str) -> list[str]:
    adb = get_adb_path()
    return [adb, "shell", "am", "force-stop", package_name]


def build_open_app_cmd(package_name: str) -> list[str]:
    adb = get_adb_path()
    return _adb_prefix(adb) + ["shell", "monkey", "-p", package_name,
            "-c", "android.intent.category.LAUNCHER", "1"]


def build_logcat_cmd(uid: str | None = None) -> list[str]:
    adb = get_adb_path()
    cmd = [adb, "logcat"]
    if uid:
        cmd.extend(["--uid", uid])
    return cmd


def build_bulk_uninstall_cmd(packages: list[str]) -> list[str]:
    adb = get_adb_path()
    safe_packages = [
        pkg.strip()
        for pkg in packages
        if pkg and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.]*", pkg.strip())
    ]
    if not safe_packages:
        return [adb, "shell", "true"]
    body = "; ".join(
        f"echo '[卸载] {pkg}'; pm uninstall {shlex.quote(pkg)}"
        for pkg in safe_packages
    )
    return [adb, "shell", "sh", "-c", body]


def build_backend_url(fields: dict, package_name: str) -> str:
    """根据提取的字段构造适配后台 URL（同事文档: CpAdaptEditFieldMapping.md）"""
    import urllib.parse

    params = {"change": "1", "package_name": package_name}

    # 最终判断 → 聚合平台（映射到下拉框合法值）
    platform_map = {
        "max": "max",
        "admob": "admob",
        "ironsource": "iron_source",
        "topon": "topon",
        "fyber": "fyber",
        "levelplay": "level_play",
        "tradplus": "tradplus",
    }
    final = normalize_optional_parameter(fields.get("最终判断", ""))
    canonical_platform = _target_aggr_from_final(final)
    if canonical_platform in platform_map and not fields.get("_aggregation_evidence_conflict"):
        params["aggr_platform"] = platform_map[canonical_platform]

    # 其他直接映射字段
    field_map = {
        "归因平台": "attribution_platform",
        "初始Activity": "activity_main_page",
    }
    for src, dst in field_map.items():
        val = normalize_optional_parameter(fields.get(src, ""))
        if val:
            params[dst] = val

    single_value_field_map = {
        "插屏聚合id": "aggr_chaping_id",
        "激励视频聚合id": "aggr_jilishipin_id",
    }
    for src, dst in single_value_field_map.items():
        # Manual navigation prefills a reviewable form. Static LevelPlay units
        # remain blocked by validate_backend_fields for automatic submission.
        if fields.get("_aggregation_evidence_conflict"):
            continue
        val = normalize_optional_parameter(fields.get(src, ""))
        if val:
            candidates = prioritized_ad_unit_ids(val, final, src)
            first_value = candidates[0] if candidates else ""
            if first_value:
                params[dst] = first_value

    applovin_key = get_applovin_sdk_key(fields)
    if applovin_key:
        params["manual_applovin_sdk_key"] = applovin_key

    af_key = usable_af_key(fields, package_name=package_name.strip())
    if af_key:
        params["af_key"] = af_key

    return (
        backend_web_origin() +
        "/#/CpAdaptManage/CpAdapt?"
        + urllib.parse.urlencode(params)
    )


def clear_logcat_buffer() -> None:
    """Clear all log buffers so old lifecycle events cannot taint a new run."""
    adb = get_adb_path()
    if adb:
        subprocess.run(
            [adb, "logcat", "-b", "all", "-c"], capture_output=True, timeout=5
        )


def _complete_runtime_mediation(fields: dict) -> bool:
    """Complete original runtime fields do not need slow device supplements."""
    verdict = str(fields.get('最终判断') or '').strip()
    if (not re.match(r'^(?:admob|max|applovin|ironsource|levelplay|topon|anythink|tradplus)\s*聚合', verdict, re.I)
            or any(word in verdict for word in ('推断', '候选', '待验证', '待确认'))
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or fields.get('_levelplay_unity_pending_validation')
            or fields.get('_invalid_ad_ids_rejected') or overlapping_max_units(fields)):
        return False
    max_unit_pattern = (r'[A-Za-z0-9]{16}' if fields.get('广告ID识别来源') == 'max_external_config_native_request'
                        else r'[a-fA-F0-9]{16}')
    for key in ('插屏聚合id', '激励视频聚合id'):
        values = re.split(r'[,，\s]+', normalize_optional_parameter(fields.get(key)))
        if 'admob' in verdict.casefold() and not any(ADMOB_UNIT.fullmatch(value) for value in values):
            return False
        if re.match(r'^(?:max|applovin)', verdict, re.I) and not any(re.fullmatch(max_unit_pattern, value) for value in values):
            return False
        if not any(value and value.casefold() not in {'video', 'inter', 'reward', 'rewarded', 'interstitial', 'external'}
                   for value in values):
            return False
    return True


def extract_logcat_fields(
    uid: str | None = None,
    on_line=None,
    *,
    attempts: int = LOGCAT_READ_ATTEMPTS,
    timeout_seconds: float = LOGCAT_READ_TIMEOUT_SECONDS,
    retry_delay_seconds: float = 0.5,
    captured_lines=None,
    include_device_supplements: bool = True,
    on_progress=None,
    supplement_session=None,
    supplement_gate=None,
    optional_af_budget_seconds=None,
) -> dict:
    """Read AutoDetector fields with bounded output and ADB-aware retries."""
    adb = get_adb_path()
    if not adb:
        return {
            "ok": False,
            "error": "未找到 ADB 工具",
            "_runtime_code": "ADB_NOT_FOUND",
            "_adb_state": "missing",
            "_transient": False,
        }

    attempts = max(1, int(attempts))
    timeout_seconds = max(1.0, float(timeout_seconds))
    last_error = ""
    last_state = "device"
    def progress(message):
        if on_progress:
            on_progress(message)
    command_count = 0
    def bounded_run(*args, **kwargs):
        nonlocal command_count
        command_count += 1
        kwargs['timeout'] = operation_timeout(kwargs.get('timeout', 30))
        if args and active_adb_serial():
            command = list(args[0])
            if command and command[0] == adb and '-s' not in command:
                args = (_adb_prefix(adb) + command[1:], *args[1:])
        return subprocess.run(*args, **kwargs)
    def bounded_manifest(path, *, timeout_seconds=30):
        return dump_apk_android_manifest(path, timeout_seconds=operation_timeout(timeout_seconds))
    for attempt in range(1, attempts + 1):
        fields = None
        active_stage = 'logcat'
        logcat_cmd = [*_adb_prefix(adb), "logcat"]
        if uid:
            logcat_cmd.extend(["--uid", str(uid)])
        # Limit the dump so a noisy game cannot make ``logcat -d`` block while
        # returning the whole enlarged buffer.  The buffer is cleared before
        # each automation run, so 20k recent lines comfortably cover detection.
        logcat_cmd.extend(["-d", "-t", str(LOGCAT_READ_MAX_LINES)])
        try:
            progress("正在读取设备日志...")
            result = subprocess.run(
                logcat_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=operation_timeout(timeout_seconds),
            )
            if result.returncode != 0:
                last_error = (result.stderr or result.stdout or "").strip()
                last_state = get_adb_connection_state()
                if attempt < attempts and last_state != "unauthorized":
                    time.sleep(max(0.0, retry_delay_seconds))
                    continue
                code, message, transient = _logcat_connection_error(last_state)
                if last_state == "device":
                    code = "LOGCAT_READ_FAILED"
                    message = f"设备在线，但 Logcat 读取失败：{last_error or '未知错误'}"
                return {
                    "ok": False,
                    "error": message,
                    "_runtime_code": code,
                    "_adb_state": last_state,
                    "_transient": transient,
                    "_logcat_attempts": attempt,
                }
            lines = result.stdout.split("\n")
            if captured_lines:
                # Both inputs are already scoped to the same UID. Preserve
                # chronological ordering so a new round never inherits old IDs.
                lines = sorted(dict.fromkeys([*captured_lines, *lines]), key=lambda line: line[:18])
            progress("正在解析聚合参数...")
            fields = parse_autodetector_fields(lines)
            runtime_keys = {fact['value'] for fact in fields.get('_af_key_evidence', [])
                            if fact.get('source') in RUNTIME_KEY_SOURCES}
            if not active_adb_serial() and (fields.get('_af_key_status') == 'candidate' or runtime_keys):
                # Manual reads lack the automation archive's device binding.
                # Only resolve identity when there is a value to screen.
                try:
                    serial = resolve_command_serial([adb], bounded_run)
                except (OSError, subprocess.SubprocessError):
                    serial = ''
                if serial and serial in runtime_keys:
                    with bound_adb_serial(serial):
                        fields = parse_autodetector_fields(lines)
                elif serial and not runtime_keys:
                    fields = sanitize_detector_key(fields, device_serial=serial)
            if uid and fields.get('_autodetector_final_verdict') == '未检测到主要聚合平台':
                from max_restart_evidence import propose_current_max
                proposal = propose_current_max(lines, fields)
                if proposal:
                    package, pid = proposal['_detector_package'], proposal['_detector_pid']
                    try:
                        owners = bounded_run([adb, 'shell', 'pm', 'list', 'packages',
                            '--uid', str(uid)], capture_output=True, text=True, timeout=1.5)
                        processes = bounded_run([adb, 'shell', 'pidof', package],
                            capture_output=True, text=True, timeout=1.5)
                        if (owners.returncode == processes.returncode == 0
                                and owners.stdout.strip() in {f'package:{package}', f'package:{package} uid:{uid}'}
                                and processes.stdout.split() == [pid]):
                            fields = proposal
                    except (OSError, subprocess.SubprocessError):
                        pass
            read_supplements = include_device_supplements
            if read_supplements and supplement_gate is not None:
                read_supplements = bool(supplement_gate(fields, lines))
                fields['_supplement_cadence_deferred'] = not read_supplements
            needs_supplements = bool(uid and not _complete_runtime_mediation(fields))
            # A log-only complete mediation result still needs independent
            # AF-source and launch-component validation before submission.
            needs_source_checks = bool(uid and fields.get('_autodetector_report_complete'))
            fields['_device_supplements_deferred'] = bool(
                (needs_supplements or needs_source_checks) and not read_supplements)
            if needs_supplements and read_supplements:
                timings = []
                def measured(stage, fn):
                    nonlocal active_stage
                    active_stage = stage
                    started = time.monotonic()
                    before = command_count
                    hits = supplement_session.hits if supplement_session is not None else 0
                    try:
                        return fn()
                    finally:
                        timings.append({'stage': stage,
                            'elapsed_seconds': round(time.monotonic() - started, 4),
                            'device_commands': command_count - before,
                            'apk_cache_hits': (supplement_session.hits - hits) if supplement_session is not None else 0})
                static_options = {'session': supplement_session} if supplement_session is not None else {}
                progress("正在核对 APK 聚合特征...")
                fields = measured('apk_features', lambda: probe_installed_apk(fields, adb, uid, manifest_reader=bounded_manifest, runner=bounded_run, **static_options))
                progress("正在补查 AdMob 配置...")
                fields = measured('admob_preferences', lambda: supplement_admob_preferences(fields, adb, uid, runner=bounded_run))
                progress("正在补查聚合配置...")
                fields = measured('family_config', lambda: supplement_family_config(fields, adb, uid, runner=bounded_run))
                from levelplay_config import supplement_levelplay_apk
                fields = measured('levelplay_unity', lambda: supplement_levelplay_apk(
                    fields, adb, uid, manifest_reader=bounded_manifest,
                    runner=bounded_run, **static_options))
                fields = measured('tradplus_config', lambda: supplement_tradplus_config(fields, adb, uid, runner=bounded_run))
                fields = measured('topon_apk', lambda: supplement_topon_apk(fields, adb, uid, manifest_reader=bounded_manifest, runner=bounded_run, **static_options))
                fields = measured('max_preferences', lambda: supplement_max_preferences(fields, adb, uid, runner=bounded_run))
                from max_bucket_config import supplement_max_bucket_config
                fields = measured('max_bucket_config', lambda: supplement_max_bucket_config(
                    fields, adb, uid, manifest_reader=bounded_manifest, runner=bounded_run, lines=lines, **static_options))
                fields = measured('topon_candidates', lambda: apply_topon_preset_candidates(fields))
                progress("正在核对 APK 广告配置...")
                fields = measured('admob_assets', lambda: supplement_admob_assets(fields, adb, uid, manifest_reader=bounded_manifest, runner=bounded_run, **static_options))
                fields = measured('firebase_ad_config', lambda: supplement_firebase_ad_config(
                    fields, adb, uid, serial=active_adb_serial(), runner=bounded_run, lines=lines))
                progress("正在补查 TradPlus 包体广告位...")
                fields = measured('tradplus_apk', lambda: supplement_tradplus_apk(
                    fields, adb, uid, manifest_reader=bounded_manifest,
                    runner=bounded_run, **static_options))
                fields['_device_supplement_timings'] = timings
            if read_supplements and uid:
                active_stage = 'applovin_key_static'
                # MAX+Adjust 闸门缺 key 时（即使 ID 已齐、补查链被跳过）的静态兕底。
                before = command_count
                hits = supplement_session.hits if supplement_session is not None else 0
                started = time.monotonic()
                progress("正在核对 MAX SDK Key 静态兕底...")
                fields = supplement_applovin_sdk_key_static(fields, adb, uid, runner=bounded_run)
                if fields.get('_applovin_key_static_read'):
                    fields.setdefault('_device_supplement_timings', []).append({
                        'stage': 'applovin_key_static', 'elapsed_seconds': round(time.monotonic() - started, 4),
                        'device_commands': command_count - before,
                        'apk_cache_hits': (supplement_session.hits - hits) if supplement_session is not None else 0})
            if read_supplements and uid and fields.get('_autodetector_report_complete'):
                # A missing launch component is required by every submission;
                # check it before an optional attribution-key lookup can spend
                # the final-read allowance.
                active_stage = 'initial_activity'
                before = command_count
                started = time.monotonic()
                fields = supplement_initial_activity(fields, adb, uid,
                    serial=active_adb_serial(), runner=bounded_run)
                if fields.get('_initial_activity_lookup'):
                    fields.setdefault('_device_supplement_timings', []).append({
                        'stage': 'initial_activity', 'elapsed_seconds': round(time.monotonic() - started, 4),
                        'device_commands': command_count - before, 'apk_cache_hits': 0})
                progress("正在核对 AppsFlyer Key 来源...")
                if not needs_supplements:
                    active_stage = 'levelplay_unity'
                    before = command_count
                    started = time.monotonic()
                    hits = supplement_session.hits if supplement_session is not None else 0
                    from levelplay_config import supplement_levelplay_apk
                    fields = supplement_levelplay_apk(fields, adb, uid,
                        manifest_reader=bounded_manifest, runner=bounded_run,
                        **({'session': supplement_session} if supplement_session is not None else {}))
                    if fields.get('_levelplay_unity_read'):
                        fields.setdefault('_device_supplement_timings', []).append({
                            'stage': 'levelplay_unity', 'elapsed_seconds': round(time.monotonic()-started, 4),
                            'device_commands': command_count-before,
                            'apk_cache_hits': supplement_session.hits-hits if supplement_session is not None else 0})
                active_stage = 'appsflyer_key'
                before = command_count
                hits = supplement_session.hits if supplement_session is not None else 0
                started = time.monotonic()
                # Adjust already satisfies the attribution gate. A bounded
                # optional lookup still withholds unverified AF candidates;
                # it never changes the AF-only path or the business whitelist.
                optional_af = (optional_af_budget_seconds is not None
                    and 'adjust' in str(fields.get('归因平台') or '').casefold())
                with operation_budget(optional_af_budget_seconds if optional_af else 25):
                    fields = supplement_af_key(fields, adb, uid, manifest_reader=bounded_manifest,
                        runner=bounded_run, session=supplement_session)
                if fields.get('_af_key_lookup'):
                    fields.setdefault('_device_supplement_timings', []).append({
                        'stage':'appsflyer_key','elapsed_seconds':round(time.monotonic()-started,4),
                        'device_commands':command_count-before,'apk_cache_hits':(supplement_session.hits-hits) if supplement_session is not None else 0})
            if fields.get('_detector_pid'):
                active_stage = 'topon_load_mode'
                from sdk_runtime_guard import annotate_topon_load_mode, verify_topon_load_mode_owner
                round_start = next((i for i in range(len(lines)-1, -1, -1)
                                    if AUTODETECTOR_ROUND_START.search(lines[i])), 0)
                fields = annotate_topon_load_mode(fields, lines[round_start:], fields['_detector_pid'])
                if fields.get('_topon_load_mode'):
                    fields = verify_topon_load_mode_owner(fields, uid, lambda args: bounded_run(
                        [adb, *args], capture_output=True, timeout=1.5))
            if on_line:
                for line in lines:
                    if (
                        "ZGSDK.AutoDetector" in line
                        or (
                            fields.get("_runtime_ad_id_scan_applied")
                            and _is_runtime_ad_id_evidence_line(line)
                        )
                    ):
                        on_line(line.rstrip())
            fields["_logcat_attempts"] = attempt
            return fields
        except subprocess.TimeoutExpired as exc:
            if fields is not None:
                # The log was already read/parsed. Do not discard its fields,
                # classify a supplement deadline as Logcat transport failure,
                # or repeat a whole dump inside the caller's final-read timer.
                return dict(fields, ok=False, _transient=True,
                    _device_supplements_deferred=True,
                    _supplement_timeout_stage=active_stage,
                    error=f'设备参数补查步骤 {active_stage} 超时，已读取的本轮参数保留')
            last_error = str(exc)
            last_state = get_adb_connection_state()
            if attempt < attempts and last_state != "unauthorized":
                time.sleep(max(0.0, retry_delay_seconds))
                continue
            code, message, transient = _logcat_connection_error(last_state)
            return {
                "ok": False,
                "error": message,
                "_runtime_code": code,
                "_adb_state": last_state,
                "_transient": transient,
                "_logcat_attempts": attempt,
            }
        except (FileNotFoundError, OSError) as exc:
            return {
                "ok": False,
                "error": f"无法启动 Logcat：{exc}",
                "_runtime_code": "LOGCAT_READ_FAILED",
                "_adb_state": "missing" if isinstance(exc, FileNotFoundError) else "unknown",
                "_transient": False,
                "_logcat_attempts": attempt,
            }

    return {
        "ok": False,
        "error": last_error or "Logcat 读取失败",
        "_runtime_code": "LOGCAT_READ_FAILED",
        "_adb_state": last_state,
        "_transient": True,
        "_logcat_attempts": attempts,
    }
