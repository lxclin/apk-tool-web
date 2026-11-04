"""Shared helpers for the new aggregation automation flow.

These helpers are intentionally separate from the existing manual button
callbacks.  The automation tab can reuse the same extracted field format and
backend URL without changing the established manual workflow.
"""

from __future__ import annotations

from review_notes import format_manual_review_note
from af_key_validation import usable_af_key, submission_error as af_submission_error, key_assessment
from foreground_state import foreground_review_message
from detection_history import preserve_detection_history, evidence_lines as detection_history_lines, review_message as detection_history_message

import json
import html
import os
import re
import ssl
import subprocess
import time
import urllib.parse
from typing import Any

import requests

from backend_write_guard import BackendWriteJournal, merge_backend_payload
from automation_timing import ElapsedBudget, DETECTION_REVIEW_CODES, detection_review

from adb_pusher import (
    build_backend_url,
    get_adb_path,
    launch_app_with_fallback,
    normalize_optional_parameter,
    prioritized_ad_unit_ids, normalize_detected_ad_unit_ids,
)


AUTOMATION_COMMENT_PREFIX = "【APK Tool 自动化适配："
AGGREGATION_RETRY_WAIT_SECONDS = 60
AGGREGATION_RETRY_GRACE_SECONDS = 30
AGGREGATION_RETRY_POLL_SECONDS = 5
INVALID_AD_ID_VALUES = frozenset(
    {"video", "reward", "rewarded", "rewarded_video", "inter", "interstitial"}
)
SYMBOLIC_AD_IDS_BY_FIELD = {
    "激励视频聚合id": frozenset({"video"}),
    "插屏聚合id": frozenset({"inter"}),
}
INFERRED_IRONSOURCE_VERDICT = "IronSource聚合（根据 video/inter 自动推断）"
GOOGLE_PLAY_LOW_INSTALL_THRESHOLD = 180_000


def is_negative_aggregation_verdict(value: Any) -> bool:
    """Return whether *value* explicitly says that no mediation was found.

    AutoDetector sometimes writes a human-readable negative conclusion into
    ``最终判断`` instead of leaving it empty.  Such text is not a real
    aggregation type and must not block the exact ``video``/``inter``
    IronSource fallback.
    """
    compact = re.sub(r"\s+", "", normalize_optional_parameter(value)).casefold()
    if not compact:
        return False
    negative_markers = (
        "未检测到主要聚合平台",
        "未检测到聚合平台",
        "未发现主要聚合平台",
        "未发现聚合平台",
        "未识别出聚合类型",
        "未识别聚合类型",
        "无聚合平台",
    )
    return any(marker.casefold() in compact for marker in negative_markers)
INFERRED_AGGREGATION_FAILURE_NOTE = "未识别出聚合类型，暂不适配"
INFERRED_MAX_VERDICT = "MAX聚合（根据 AppLovin SDK Key 与广告 ID 自动推断）"
INFERRED_MAX_FAILURE_NOTE = "聚合类型为空，但存在广告id"
BACKEND_CACHE_CLEAR_URL = (
    "https://a2-2.hilong.vip/a2/delete_a2_package_cache"
)
BACKEND_READBACK_ATTEMPTS = 3
BACKEND_READBACK_DELAY_SECONDS = 1.0
BACKEND_READBACK_PAGE_SIZE = 999
BACKEND_READBACK_MAX_PAGES = 100
PRECHECK_BLACKLIST_REASONS = {
    "IAP_ONLY": "应用内购，无广告，加黑",
    "JAPANESE_PACKAGE": "日本包体，加黑",
}


def _system_ca_bundle_candidates() -> list[str]:
    """Return existing OS/Python CA bundles suitable for a safe TLS retry."""
    candidates = [
        "/etc/ssl/cert.pem",
        "/private/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        ssl.get_default_verify_paths().cafile or "",
    ]
    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate = os.path.realpath(str(candidate or "").strip())
        if candidate and candidate not in seen and os.path.isfile(candidate):
            seen.add(candidate)
            result.append(candidate)
    return result


def _get_with_system_ca_retry(http: Any, url: str, **kwargs):
    """GET normally, retrying SSL failures only with trusted system CAs.

    PyInstaller/Python distributions can carry a CA bundle that differs from
    the macOS system bundle. A failed TLS handshake has not sent the HTTP
    request, so retrying this package-scoped, idempotent cache clear is safe.
    Certificate verification is never disabled.
    """
    try:
        return http.get(url, **kwargs)
    except requests.exceptions.SSLError as original_error:
        last_error = original_error
        for ca_bundle in _system_ca_bundle_candidates():
            try:
                return http.get(url, verify=ca_bundle, **kwargs)
            except requests.exceptions.SSLError as exc:
                last_error = exc
        raise last_error


def apply_aggregation_type_fallback(
    fields: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Reject legacy symbolic IronSource inference; retain guarded MAX fallback."""
    if not isinstance(fields, dict):
        return fields
    verdict = normalize_optional_parameter(fields.get("最终判断"))
    if verdict == INFERRED_IRONSOURCE_VERDICT:
        fields.setdefault("_raw_aggregation_verdict", verdict)
        fields["最终判断"] = ""
        fields.pop("_aggregation_type_inferred", None)
        verdict = ""
    if is_negative_aggregation_verdict(verdict):
        fields.setdefault("_raw_aggregation_verdict", verdict)
        fields["最终判断"] = ""
        fields.pop("_aggregation_type_inferred", None)
        fields.pop("_max_aggregation_type_inferred", None)
        verdict = ""
    if verdict:
        # A later AutoDetector pass can replace an earlier provisional
        # video/inter inference with an explicit verdict. Do not leave the
        # stale inference marker attached to that authoritative result.
        if verdict != INFERRED_IRONSOURCE_VERDICT:
            fields.pop("_aggregation_type_inferred", None)
        if verdict != INFERRED_MAX_VERDICT:
            fields.pop("_max_aggregation_type_inferred", None)
        return normalize_detected_ad_unit_ids(fields)
    if fields.get('_firebase_config_pending_validation') or fields.get('_host_admob_pending_validation'):
        return normalize_detected_ad_unit_ids(fields)
    rewarded = normalize_optional_parameter(fields.get("激励视频聚合id")).casefold()
    interstitial = normalize_optional_parameter(fields.get("插屏聚合id")).casefold()
    if rewarded == "video" and interstitial == "inter":
        fields["_symbolic_ad_ids_rejected"] = True
        normalize_detected_ad_unit_ids(fields)
        return fields
    app_lovin_key = get_applovin_sdk_key(fields)
    activity = normalize_optional_parameter(fields.get("初始Activity"))
    attribution = normalize_optional_parameter(fields.get("归因平台"))
    compact_attribution = attribution.casefold().replace(" ", "")
    supported_attribution = (
        "adjust" in compact_attribution or "appsflyer" in compact_attribution
    )
    attribution_complete = supported_attribution and (
        not requires_af_key(fields) or bool(get_af_key(fields))
    )
    usable_ids = [
        value
        for value in (rewarded, interstitial)
        if value and value not in INVALID_AD_ID_VALUES
    ]
    if app_lovin_key and activity and attribution_complete and usable_ids:
        fields["最终判断"] = INFERRED_MAX_VERDICT
        fields["_max_aggregation_type_inferred"] = True
    return fields


def is_inferred_aggregation_result(fields: dict[str, Any] | None) -> bool:
    """Return whether the current verdict is specifically our provisional one."""
    fields = fields or {}
    return bool(fields.get("_aggregation_type_inferred")) and (
        normalize_optional_parameter(fields.get("最终判断"))
        == INFERRED_IRONSOURCE_VERDICT
    )


def is_inferred_max_aggregation_result(fields: dict[str, Any] | None) -> bool:
    """Return whether MAX was provisionally inferred from key plus ad IDs."""
    fields = fields or {}
    return bool(fields.get("_max_aggregation_type_inferred")) and (
        normalize_optional_parameter(fields.get("最终判断")) == INFERRED_MAX_VERDICT
    )


def get_applovin_sdk_key(fields: dict[str, Any] | None) -> str:
    """Return an AppLovin SDK key from direct or structured detector output."""
    fields = fields or {}
    for field_name in ("AppLovin SDK Key", "AppLovin SDK key", "applovin_sdk_key"):
        key = normalize_optional_parameter(fields.get(field_name))
        if key:
            return key
    for sdk in fields.get("SDK列表", []) or []:
        name = str(sdk.get("名称") or "").strip().casefold().replace(" ", "")
        if name in {"applovin", "applovinmax", "max"}:
            key = normalize_optional_parameter(sdk.get("key"))
            if key:
                return key
    return ""


def applovin_key_gate_issue(fields: dict[str, Any] | None) -> tuple[str, str] | None:
    """Adjust + MAX requires a real SDK key before submitting or replaying."""
    fields = fields or {}
    verdict = normalize_optional_parameter(fields.get("最终判断"))
    attribution = normalize_optional_parameter(fields.get("归因平台"))
    if (
        "adjust" in attribution.casefold()
        and re.match(r"^(?:max|applovin)(?:\b|聚合)", verdict, re.I)
        and not get_applovin_sdk_key(fields)
    ):
        return "APPLOVIN_SDK_KEY_EMPTY", "AppLovin SDK Key为空，暂不适配"
    return None


def has_aggregation_type(fields: dict[str, Any] | None) -> bool:
    """Return whether AutoDetector produced or safely inferred a verdict."""
    apply_aggregation_type_fallback(fields)
    return bool(normalize_optional_parameter((fields or {}).get("最终判断")))


def get_af_key(fields: dict[str, Any] | None) -> str:
    """Return the normalized AppsFlyer key from either supported field shape."""
    return usable_af_key(fields or {})


def _strong_max_mixed_attribution_without_af_key(
    fields: dict[str, Any] | None,
) -> bool:
    """Allow the observed MAX + AppsFlyer/ThinkingData/AppMetrica case to replay.

    Keep this exception tied to complete MAX evidence. Other AppsFlyer
    combinations still need their developer key unless Adjust is available.
    """
    fields = fields or {}
    attribution = normalize_optional_parameter(fields.get("归因平台"))
    platforms = {
        re.sub(r"\s+", "", part).casefold()
        for part in re.split(r"[,，、;/]+", attribution)
    }
    verdict = normalize_optional_parameter(fields.get("最终判断"))
    return bool(
        {"appsflyer", "thinkingdata", "appmetrica"} <= platforms
        and "max" in verdict.casefold()
        and "强关系证据确认" in verdict
        and get_applovin_sdk_key(fields)
        and normalize_optional_parameter(fields.get("初始Activity"))
        and (
            get_ad_unit_id(fields, "激励视频聚合id")
            or get_ad_unit_id(fields, "插屏聚合id")
        )
    )


def requires_af_key(fields: dict[str, Any] | None) -> bool:
    """Require af_key except for Adjust and the evidenced mixed MAX case."""
    attribution = normalize_optional_parameter((fields or {}).get("归因平台"))
    compact = attribution.casefold().replace(" ", "")
    return (
        "appsflyer" in compact
        and "adjust" not in compact
        and not _strong_max_mixed_attribution_without_af_key(fields)
    )


def has_explicit_attribution(fields: dict[str, Any] | None) -> bool:
    """Return whether AutoDetector has actually emitted attribution data."""
    return bool(normalize_optional_parameter((fields or {}).get("归因平台")))


def attribution_gate_issue(fields: dict[str, Any] | None) -> tuple[str, str] | None:
    """Allow adaptation only when attribution contains Adjust or AppsFlyer."""
    attribution = normalize_optional_parameter((fields or {}).get("归因平台"))
    compact = attribution.casefold().replace(" ", "")
    if "adjust" in compact or "appsflyer" in compact:
        return None
    message = f"{attribution or '未知'}归因"
    if not has_aggregation_type(fields):
        message += "，且聚合类型识别为空"
    return "UNSUPPORTED_ATTRIBUTION", f"{message}，暂不适配"


def aggregation_gate_issue(fields: dict[str, Any] | None) -> tuple[str, str] | None:
    """All currently recognized mediation platforms use the normal field gate."""
    return None


def get_ad_unit_id(fields: dict[str, Any] | None, field_name: str) -> str:
    """Return a concrete unit; fixed placement labels never qualify."""
    fields = fields or {}
    apply_aggregation_type_fallback(fields)
    candidates = prioritized_ad_unit_ids(fields.get(field_name), fields.get("最终判断", ""), field_name)
    return candidates[0] if candidates else ""


def is_authoritative_aggregation_upgrade(current: dict, detected: dict) -> bool:
    """Promote IronSource placeholders to a complete MAX/LevelPlay result."""
    old = str(current.get("最终判断") or "").casefold().replace("_", "")
    new = str(detected.get("最终判断") or "").casefold().replace("_", "")
    if not any(token in old for token in ("ironsource", "levelplay")):
        return False
    new_max = "max" in new or "applovin" in new
    new_level = "levelplay" in new
    if not (new_max or new_level):
        return False
    assessment = build_aggregation_assessment(detected)
    if assessment["confidence"] != "高" or not assessment["auto_submit"]:
        return False
    if new_max:
        return True
    concrete = any(get_ad_unit_id(detected, name).casefold() not in INVALID_AD_ID_VALUES
                   and get_ad_unit_id(detected, name) for name in ("插屏聚合id", "激励视频聚合id"))
    if not concrete:
        return False
    if "ironsource" in old:
        return True
    # Same-platform late results only supersede an all-placeholder configuration.
    return not any(get_ad_unit_id(current, name).casefold() not in INVALID_AD_ID_VALUES
                   and get_ad_unit_id(current, name) for name in ("插屏聚合id", "激励视频聚合id"))


def has_any_ad_unit_id(fields: dict[str, Any] | None) -> bool:
    return bool(
        get_ad_unit_id(fields, "插屏聚合id")
        or get_ad_unit_id(fields, "激励视频聚合id")
    )


def format_detection_review_evidence(fields: dict[str, Any] | None) -> str:
    """Summarize missing fields and safe clues for an Asana manual review."""
    snapshot = dict(fields or {})
    if not snapshot:
        return ""
    missing = []
    if not has_aggregation_type(snapshot):
        missing.append("聚合类型")
    ad_ids = {
        "插屏": get_ad_unit_id(snapshot, "插屏聚合id"),
        "激励视频": get_ad_unit_id(snapshot, "激励视频聚合id"),
    }
    if not any(ad_ids.values()):
        missing.append("广告 ID")
    if requires_af_key(snapshot) and not get_af_key(snapshot):
        missing.append("af_key")
    lines = ["复核缺失项：" + ("、".join(missing) if missing else "无；请核对证据冲突")]
    lines.extend(detection_history_lines(snapshot))
    if snapshot.get("_aggregation_evidence_conflict"):
        lines.append("聚合证据冲突：" + str(snapshot["_aggregation_evidence_conflict"]))
    if snapshot.get('_network_blocking_dialog'):
        lines.append('网络阻断弹窗证据：' + str(snapshot['_network_blocking_dialog'].get('evidence_path') or '连续两次界面确认'))
    if snapshot.get("_symbolic_ad_ids_rejected"):
        lines.append("video/inter 为固定文本，已拒绝作为广告位 ID 提交")
    if snapshot.get('_invalid_ad_ids_rejected'):
        lines.append('残缺或无效广告位已剔除，需补查完整 ID')
    if snapshot.get("广告ID来源详情"):
        label = {"topon_config_strategy": "TopOn 策略缓存", "admob_apk_assets": "APK 内置广告配置候选", "topon_apk_presets": "APK TopOn预置策略候选", "admob_preferences": "AdMob广告位级聚合配置候选", "max_preferences": "MAX 最新配置候选", "tradplus_explicit_fields": "TradPlus 专属字段候选"}.get(snapshot.get("广告ID识别来源"), "providerOrder 配置")
        lines.append(f"广告 ID 来源：目标包 {label}；需回放验证")
    if snapshot.get("_admob_assets_read"):
        lines.append("AdMob 包内配置补查：" + str(snapshot["_admob_assets_read"]))
    if snapshot.get('_firebase_config_pending_validation'):
        for platform, rows in (snapshot.get('_firebase_ad_config') or {}).get('groups', {}).items():
            for kind, label in (('interstitial', '插屏'), ('rewarded', '激励')):
                ids = [r['id'] for r in rows if r['type'] == kind]
                if ids:
                    lines.append(f'Firebase {platform} {label}配置候选（未验证）：'+', '.join(ids))
    if snapshot.get('_host_admob_callbacks'):
        lines.append('应用广告回调线索：已关联同轮同进程加载开始/成功，不代表主聚合或真实展示确认')
    if snapshot.get("_admob_prefs_read"):
        lines.append("AdMob 广告位聚合配置补查：" + str(snapshot["_admob_prefs_read"]))
    if snapshot.get("_max_prefs_read"):
        lines.append("MAX 配置补查：" + str(snapshot["_max_prefs_read"]))
    if snapshot.get("_tradplus_explicit_evidence"):
        lines.append("TradPlus 字段线索：" + str(snapshot["_tradplus_explicit_evidence"]))
    if snapshot.get("_topon_config_read"):
        lines.append("TopOn 配置补查：" + str(snapshot["_topon_config_read"]))
    if snapshot.get("_topon_config_candidate"):
        lines.append("TopOn 配置线索：本轮检测日志明确提示存在配置；不以 SDK 名称单独确认聚合")
    if snapshot.get("_topon_init_call_detected"):
        lines.append("聚合初始化线索：检测到 ThinkUp/TopOn 初始化调用，参数待验证；不代表初始化成功")
    if snapshot.get("_topon_sdk_candidate"):
        lines.append("SDK集成线索：目标APK含 TopOn/ThinkUp Provider 与 SDK 组件；不代表主要平台已确认")
    if snapshot.get("_tradplus_config_candidate"):
        lines.append("TradPlus配置线索：目标APK组件与 tradplus_sdk.xml 状态记录匹配，广告位及主要平台待验证")
    if snapshot.get("_apk_mediation_probe"):
        lines.append("APK特征补查：" + str(snapshot["_apk_mediation_probe"]))
    raw_verdict = normalize_optional_parameter(
        snapshot.get("_raw_aggregation_verdict") or snapshot.get("最终判断")
    )
    if raw_verdict:
        lines.append("检测判断：" + raw_verdict[:160])
    sdk_names = []
    for sdk in snapshot.get("SDK列表") or []:
        if not isinstance(sdk, dict):
            continue
        name = normalize_optional_parameter(sdk.get("名称"))
        if name and name not in sdk_names:
            sdk_names.append(name[:60])
    if sdk_names:
        lines.append("SDK 线索：" + "、".join(sdk_names[:6]))
    lines.append(
        "广告 ID 线索："
        + "、".join(f"{kind}{'已识别' if value else '未识别'}" for kind, value in ad_ids.items())
    )
    attribution = normalize_optional_parameter(snapshot.get("归因平台"))
    if attribution:
        lines.append("归因线索：" + attribution[:100])
    return "\n".join(lines)


NON_GAME_APPLICATION_TYPES = {
    "native",
    "flutter",
    "reactnative",
    "react native",
    "capacitor",
}


def non_game_empty_backend_note(fields: dict[str, Any] | None) -> str:
    """Return a terminal note for verified high installs or legacy non-games."""
    if any((fields or {}).get(key) for key in (
        "_symbolic_ad_ids_rejected", "_aggregation_evidence_conflict",
        "_topon_init_call_detected", "_topon_config_candidate",
        "_topon_sdk_candidate", "_tradplus_config_candidate", "_admob_prefs_candidate", "_network_blocking_dialog",
        "_tradplus_explicit_pending_validation", "_tradplus_apk_incomplete", "_tradplus_config_incomplete", "_max_prefs_pending_validation",
        "_invalid_ad_ids_rejected", "_foreground_review_required", "_detection_environment_review", "_sdk_detection_evidence",
        "_firebase_config_pending_validation", "_host_admob_callbacks",
    )):
        return ""
    download_note = empty_aggregation_download_note(fields)
    if download_note:
        return download_note
    app_type = re.sub(
        r"\s+", " ", str((fields or {}).get("应用类型") or "").strip().casefold()
    )
    if app_type not in NON_GAME_APPLICATION_TYPES:
        return ""
    if not has_aggregation_type(fields):
        return "聚合类型识别为空，暂不适配"
    if not has_any_ad_unit_id(fields):
        return "聚合id识别为空"
    return ""


def parse_google_play_install_count(page_text: str) -> tuple[int, str] | None:
    """Extract the official Play Store install bucket from an English page."""
    # Play currently renders the count and the "Downloads" label in adjacent
    # divs (for example ``1K+</div><div>Downloads``).  Convert markup to visible
    # text first so both that layout and plain-text fixtures share one parser.
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(page_text or "")))
    match = re.search(
        r"(?<![\d,])([0-9][0-9,]*(?:\.[0-9]+)?\s*[KMB]?)\+\s+"
        r"(?:downloads|installs)\b",
        text,
        re.I,
    )
    if not match:
        return None
    raw_value = re.sub(r"\s+", "", match.group(1)).upper()
    display = f"{raw_value}+"
    try:
        suffix = raw_value[-1:] if raw_value[-1:] in {"K", "M", "B"} else ""
        number_text = raw_value[:-1] if suffix else raw_value
        multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
        count = int(float(number_text.replace(",", "")) * multiplier)
    except ValueError:
        return None
    return count, display


def fetch_google_play_install_count(
    package_name: str,
    *,
    session: Any = None,
    timeout: int = 20,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Read one app's public install bucket from its official Play page."""
    package_name = str(package_name or "").strip()
    if not package_name:
        return {
            "ok": False,
            "code": "GOOGLE_PLAY_PACKAGE_EMPTY",
            "message": "缺少包名，无法读取 Google Play 下载量",
        }
    url = (
        "https://play.google.com/store/apps/details?id="
        + urllib.parse.quote(package_name, safe=".")
        + "&hl=en&gl=US"
    )
    http = session or requests
    proxy_url = str(proxy_url or "").strip()
    try:
        response = http.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 Chrome/126 Safari/537.36"
                )
            },
            timeout=max(1, int(timeout)),
            proxies={"http": proxy_url, "https": proxy_url} if proxy_url else None,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        return {
            "ok": False,
            "code": "GOOGLE_PLAY_INSTALLS_QUERY_FAILED",
            "message": f"Google Play 下载量读取失败: {exc}",
            "url": url,
        }
    parsed = parse_google_play_install_count(response.text)
    if parsed is None:
        return {
            "ok": False,
            "code": "GOOGLE_PLAY_INSTALLS_NOT_FOUND",
            "message": "Google Play 页面未解析到下载量，不执行白包判定",
            "url": url,
        }
    installs, display = parsed
    return {
        "ok": True,
        "code": "GOOGLE_PLAY_INSTALLS_FOUND",
        "message": f"Google Play 下载量: {display}",
        "installs": installs,
        "display": display,
        "url": url,
    }


def format_google_play_install_count_cn(value: Any) -> str:
    """Format a Play install bucket with the locally familiar ``w`` unit."""
    try:
        installs = int(value)
    except (TypeError, ValueError):
        return ""
    if installs < 0:
        return ""
    if installs < 10_000:
        return f"{installs}+"
    wan = installs / 10_000
    display = f"{wan:.1f}".rstrip("0").rstrip(".")
    return f"{display}w+"


def is_suspected_white_package(fields: dict[str, Any] | None) -> bool:
    """Low installs are only a white-package clue when mediation evidence is absent."""
    fields = fields or {}
    if fields.get('_runtime_code') or fields.get('_detection_environment_review') or fields.get('_network_blocking_dialog') or fields.get('_sdk_detection_evidence'):
        return False
    try:
        installs = int(fields.get("_google_play_installs"))
    except (TypeError, ValueError):
        return False
    if installs >= GOOGLE_PLAY_LOW_INSTALL_THRESHOLD:
        return False
    if (
        fields.get("_inferred_ironsource_failed_replay_code") in {
            "REPLAY_NOT_TRIGGERED", "REPLAY_TIMEOUT",
            "REPLAY_ID_CANDIDATES_EXHAUSTED", "REPLAY_UNVERIFIED",
        }
        and not has_aggregation_type(fields)
        and not has_any_ad_unit_id(fields)
    ):
        # SDK keys remain evidence in the description, but cannot veto the
        # white-package check after video/inter failed a real replay attempt.
        return True
    return not has_aggregation_type(fields) and not has_partial_aggregation_evidence(fields)


def has_completed_empty_detection(fields: dict[str, Any] | None) -> bool:
    """A finished negative report can outrank elapsed time and static SDK keys."""
    fields = fields or {}
    return bool(fields.get('ok', True)
        and fields.get('_autodetector_report_complete')
        and fields.get('_autodetector_final_verdict') == '未检测到主要聚合平台'
        and not fields.get('_device_supplements_deferred')
        and not fields.get('_runtime_code')
        and not fields.get('_detection_environment_review')
        and not fields.get('_foreground_review_required')
        and not fields.get('_network_blocking_dialog')
        and not fields.get('_sdk_detection_evidence')
        and not fields.get('_symbolic_ad_ids_rejected')
        and not has_aggregation_type(fields)
        and not has_partial_aggregation_evidence(fields, include_sdk_keys=False))


def has_completed_detection_outcome(fields: dict[str, Any] | None) -> bool:
    """Accept a complete usable result from a slow read, never a partial guess."""
    fields = fields or {}
    if has_completed_empty_detection(fields):
        return True
    return bool(fields.get('ok', True)
        and fields.get('_autodetector_report_complete')
        and not fields.get('_device_supplements_deferred')
        and not fields.get('_runtime_code')
        and not fields.get('_detection_environment_review')
        and not fields.get('_foreground_review_required')
        and not fields.get('_network_blocking_dialog')
        and not is_inferred_aggregation_result(fields)
        and has_aggregation_type(fields)
        and detection_field_issue(fields) is None)


def has_finished_detection_snapshot(fields: dict[str, Any] | None) -> bool:
    """A complete AF-only decision must not become an unrelated timeout.

    This only selects the next field-gate branch. It never marks detection
    ready for submission or changes an AF candidate into a verified key.
    """
    if has_completed_detection_outcome(fields):
        return True
    data = fields or {}
    issue = detection_field_issue(data)
    return bool(data.get('ok', True) and data.get('_autodetector_report_complete')
        and not data.get('_device_supplements_deferred')
        and not data.get('_runtime_code') and not data.get('_detection_environment_review')
        and not data.get('_foreground_review_required') and not data.get('_network_blocking_dialog')
        and not is_inferred_aggregation_result(data)
        and has_aggregation_type(data) and has_any_ad_unit_id(data)
        and normalize_optional_parameter(data.get('初始Activity'))
        and not applovin_key_gate_issue(data)
        and not (re.match(r'^(?:max|applovin)(?:\b|聚合)',
                         normalize_optional_parameter(data.get('最终判断')), re.I)
                 and not get_applovin_sdk_key(data))
        and issue is not None and issue[0] == 'AF_KEY_EMPTY')


def has_partial_aggregation_evidence(fields: dict[str, Any] | None, *, include_sdk_keys=True) -> bool:
    """Return whether progressive logs already contain mediation evidence."""
    fields = fields or {}
    # Rejected video/inter placeholders are diagnostics, not evidence of a
    # mediation platform. Real IDs/keys and conflicting platform evidence
    # still prevent a low-install package from being labeled white.
    if (fields.get('_firebase_config_pending_validation') or fields.get('_host_admob_callbacks')
            or fields.get('_tradplus_config_incomplete') or fields.get('_sdk_detection_evidence') or fields.get("_aggregation_evidence_conflict") or fields.get("_topon_config_candidate")
            or fields.get("_topon_init_call_detected") or fields.get("_topon_sdk_candidate")
            or fields.get("_tradplus_config_candidate") or fields.get("_admob_prefs_candidate")
            or fields.get("_tradplus_explicit_pending_validation") or fields.get("_max_prefs_pending_validation")
            or fields.get('_invalid_ad_ids_rejected')
            or fields.get('_admob_assets_pending_validation') or fields.get('_topon_presets_pending_validation')
            or fields.get('聚合运行证据')):
        return True
    if has_any_ad_unit_id(fields):
        return True
    if normalize_optional_parameter(fields.get("TradPlus APP ID")):
        return True
    if not include_sdk_keys or has_completed_empty_detection(fields):
        return False
    if get_applovin_sdk_key(fields):
        return True
    if any(
        normalize_optional_parameter(fields.get(name))
        for name in ("IronSource SDK Key", "LevelPlay SDK Key")
    ):
        return True
    aggregation_sdks = {
        "applovin", "max", "ironsource", "levelplay", "admob", "unityads",
        "topon", "anythink", "fyber", "digitalturbine", "tradplus",
    }
    for sdk in fields.get("SDK列表", []) or []:
        name = str(sdk.get("名称") or "").casefold().replace(" ", "")
        key = normalize_optional_parameter(sdk.get("key"))
        if key and any(token in name for token in aggregation_sdks):
            return True
    return False


def empty_aggregation_download_note(fields: dict[str, Any] | None) -> str:
    """A verified high-install empty result is not a suspected white package."""
    fields = fields or {}
    if fields.get("_runtime_code") or fields.get('_detection_environment_review') or fields.get('_network_blocking_dialog') or has_aggregation_type(fields) or has_partial_aggregation_evidence(fields):
        return ""
    try:
        installs = int(fields.get("_google_play_installs"))
    except (TypeError, ValueError):
        return ""
    if installs < GOOGLE_PLAY_LOW_INSTALL_THRESHOLD:
        return ""
    count = format_google_play_install_count_cn(installs).removesuffix("+")
    return f"聚合类型识别为空（下载量已经超过{count}），暂不适配"


TRADPLUS_AD_IDS_EMPTY_CODE = "TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED"
TRADPLUS_AD_IDS_EMPTY_NOTE = "TradPlus聚合未识别出聚合广告id，暂不适配"


def detection_field_issue(fields: dict[str, Any] | None) -> tuple[str, str] | None:
    """Return the terminal field issue that needs one detection retry."""
    interruption = (fields or {}).get('_final_supplement_interruption')
    if interruption:
        return interruption['code'], interruption['message']
    if (fields or {}).get('_runtime_code') == 'INJECTION_NETWORK_REVIEW':
        return 'INJECTION_NETWORK_REVIEW', '注入模块联网条件或网络请求异常，待复检'
    if (fields or {}).get('_foreground_review_required'):
        return 'APP_FOREGROUND_NOT_CONFIRMED', foreground_review_message(
            fields.get('_foreground_review_required') if isinstance(fields.get('_foreground_review_required'), dict) else {})
    if (fields or {}).get('_detection_retry_regression'):
        return 'DETECTION_RETRY_CHANGED', detection_history_message(fields)
    if (fields or {}).get('_detection_environment_code') in DETECTION_REVIEW_CODES:
        return fields['_detection_environment_code'], fields.get('_detection_environment_message') or '检测环境异常，待复检'
    if (fields or {}).get('_supplement_cadence_deferred'):
        return 'AGGREGATION_RESULT_INCOMPLETE', '本轮设备补查尚未完成，继续检测后再判定'
    if ((fields or {}).get('_network_blocking_dialog') or {}).get('confirmed'):
        return 'NETWORK_BLOCKING_DIALOG', '网络异常，暂不适配'
    if (fields or {}).get("_aggregation_evidence_conflict"):
        return "AGGREGATION_RESULT_INCOMPLETE", "聚合平台证据冲突，暂缓提交并复检：" + str(fields["_aggregation_evidence_conflict"])
    # A positively identified attribution platform is authoritative even when
    # AutoDetector did not find a mediation platform.  Unsupported attribution
    # is a terminal business outcome, so do not hide Singular/Tenjin/etc.
    # behind the less specific "aggregation type empty" result.  Keep empty
    # attribution on the normal detection path so it can still be recovered by
    # later Logcat or Manifest evidence.
    if has_explicit_attribution(fields):
        unsupported = attribution_gate_issue(fields)
        if unsupported:
            return unsupported
    if (fields or {}).get('_firebase_config_pending_validation'):
        return 'AGGREGATION_RESULT_INCOMPLETE', '已提取 Firebase 广告配置候选；需确认主平台、广告类型和当前生效配置后验证回放'
    if (fields or {}).get('_host_admob_pending_validation'):
        return 'AGGREGATION_RESULT_INCOMPLETE', '应用日志已确认 AdMob 广告加载；主要平台及真实展示仍需验证'
    from sdk_runtime_guard import has_verified_topon_mode_failure
    if has_verified_topon_mode_failure(fields or {}):
        return 'DETECTION_SDK_ENVIRONMENT_REVIEW', 'TopOn广告位为Auto-load，当前插件手动load已被SDK拒绝且同会话失败，需人工检查插件加载接口；保留参数'
    if ((fields or {}).get('_sdk_detection_evidence') and not has_aggregation_type(fields)
            and not has_any_ad_unit_id(fields)):
        from sdk_runtime_guard import DETECTION_CODE, DETECTION_MESSAGE
        evidence = fields['_sdk_detection_evidence']
        clues = []
        if evidence.get('admob_module_load_failed'):
            clues.append('AdMob动态广告模块加载失败（尚未确认是否由隔离引起）')
        if evidence.get('max_initialization_not_ready'):
            clues.append('MAX Unity接口持续提示未初始化')
        return DETECTION_CODE, DETECTION_MESSAGE + ('\n线索：' + '；'.join(clues) if clues else '')
    if (fields or {}).get('_invalid_ad_ids_rejected') and not has_any_ad_unit_id(fields):
        return 'AGGREGATION_RESULT_INCOMPLETE', '残缺或无效广告位已剔除，需补查完整 ID 后复检'
    if (fields or {}).get("_admob_prefs_pending_validation"):
        return "AGGREGATION_RESULT_INCOMPLETE", "检测到 AdMob 广告位级聚合配置，需确认当前主要平台及生效策略并验证回放"
    if (fields or {}).get("_max_prefs_pending_validation"):
        return "AGGREGATION_RESULT_INCOMPLETE", "已提取 MAX 最新配置广告位候选，需确认本轮生效策略并验证回放"
    if (fields or {}).get('_tradplus_config_pending_validation'):
        return 'AGGREGATION_RESULT_INCOMPLETE', '已提取TradPlus带类型缓存广告位，主平台仍需当前初始化或广告回调确认，需人工检查'
    if (fields or {}).get('_tradplus_config_incomplete') and not has_any_ad_unit_id(fields):
        return 'AGGREGATION_RESULT_INCOMPLETE', 'TradPlus本地配置补查未完成，不能据此判定无广告ID，需人工检查'
    if (fields or {}).get('_tradplus_apk_incomplete') and not has_any_ad_unit_id(fields):
        return 'AGGREGATION_RESULT_INCOMPLETE', 'TradPlus聚合已识别，包体广告位解析未完成，需人工检查'
    if (fields or {}).get("_tradplus_explicit_pending_validation"):
        data = fields or {}
        # Unknown format is different from unknown mediation ownership.
        # Preserve untyped native candidates without promoting any to an ID.
        verdict = normalize_optional_parameter(data.get('最终判断'))
        native_verdict = normalize_optional_parameter(data.get('_autodetector_final_verdict'))
        if (data.get('_autodetector_report_complete')
                and re.match(r'^TradPlus(?:聚合|$)', verdict, re.I)
                and verdict == native_verdict
                and not any(word in verdict for word in ('待确认','疑似','推断','候选','待验证'))
                and not data.get('_runtime_code') and not data.get('_device_supplements_deferred')
                and data.get('_tradplus_untyped_candidates')
                and not data.get('_tradplus_explicit_candidates')
                and str(data.get('_tradplus_explicit_evidence') or '').startswith('TradPlus 原生日志 unitId 候选')
                and not has_any_ad_unit_id(data)):
            return TRADPLUS_AD_IDS_EMPTY_CODE, TRADPLUS_AD_IDS_EMPTY_NOTE
        return "AGGREGATION_RESULT_INCOMPLETE", "检测到 TradPlus 专属广告位字段，需确认主要平台及实际生效配置并验证回放"
    if (fields or {}).get("_admob_assets_pending_validation"):
        return "AGGREGATION_RESULT_INCOMPLETE", "已提取 AdMob 包内广告配置候选，需确认实际生效配置并验证回放"
    if (fields or {}).get('_topon_apk_pending_validation'):
        return ('AGGREGATION_NOT_CONFIRMED', 'TopOn APK初始化及类型映射已提取候选，缺少活跃策略或真实广告回调确认，需人工检查')
    if (fields or {}).get("_topon_presets_pending_validation"):
        return "AGGREGATION_RESULT_INCOMPLETE", "已提取 TopOn APK预置广告位候选，需核对当前策略并验证回放"
    unsupported_aggregation = aggregation_gate_issue(fields)
    if unsupported_aggregation:
        return unsupported_aggregation
    if is_suspected_white_package(fields):
        display = str((fields or {}).get("_google_play_installs_text") or "").strip()
        return (
            "SUSPECTED_WHITE_PACKAGE",
            f"疑似白包，暂不适配\nGoogle Play 下载量{display or '少于18万'}，且未发现可用聚合线索",
        )
    if not has_aggregation_type(fields):
        if (fields or {}).get("_tradplus_config_candidate"):
            return "AGGREGATION_RESULT_INCOMPLETE", "检测到 TradPlus 集成与配置状态，主要聚合和广告位待验证"
        if (fields or {}).get("_topon_sdk_candidate") and not (fields or {}).get("_topon_init_call_detected"):
            return "AGGREGATION_RESULT_INCOMPLETE", "检测到 TopOn/ThinkUp 集成，配置与广告位待验证"
        if has_partial_aggregation_evidence(fields):
            return (
                "AGGREGATION_RESULT_INCOMPLETE",
                "检测到 ThinkUp/TopOn 初始化调用，参数待验证"
                if (fields or {}).get("_topon_init_call_detected")
                else "本轮日志提示存在 TopOn 配置，但有效策略补查未完成，需要复检"
                if (fields or {}).get("_topon_config_candidate")
                else "已检测到聚合参数，但综合检测结果未完整输出，需要人工确认",
            )
        download_note = empty_aggregation_download_note(fields)
        if download_note:
            return "AGGREGATION_TYPE_EMPTY", download_note
        installs_text = format_google_play_install_count_cn(
            (fields or {}).get("_google_play_installs")
        )
        message = "聚合类型识别为空"
        if installs_text:
            message += f"\nGoogle Play下载量：{installs_text}"
        return "AGGREGATION_TYPE_EMPTY", message
    unsupported = attribution_gate_issue(fields)
    if unsupported:
        return unsupported
    verdict = normalize_optional_parameter((fields or {}).get("最终判断"))
    if (re.match(r"^TradPlus(?:聚合|$)", verdict, re.I)
            and not any(word in verdict for word in ("待确认", "疑似", "推断", "未识别", "候选", "待验证"))
            and not has_any_ad_unit_id(fields)):
        return TRADPLUS_AD_IDS_EMPTY_CODE, TRADPLUS_AD_IDS_EMPTY_NOTE
    if requires_af_key(fields) and not get_af_key(fields):
        return "AF_KEY_EMPTY", "af_key为空，再次确认"
    key_error = af_submission_error(fields)
    if key_error:
        return 'AF_KEY_EMPTY', key_error
    missing_applovin_key = applovin_key_gate_issue(fields)
    if missing_applovin_key:
        return missing_applovin_key
    if not has_any_ad_unit_id(fields):
        return "AD_IDS_EMPTY", "插屏聚合id和激励视频聚合id均为空，再次确认"
    return None


def reconcile_detection_result(result: dict[str, Any] | None) -> dict[str, Any]:
    """Re-evaluate a stale terminal result against its final field snapshot.

    Logcat is progressive.  A caller can receive an ``incomplete`` code from
    an earlier snapshot while the returned field dictionary already contains
    the exact IronSource ``video``/``inter`` pair.  Always let the final
    structured fields win so this race cannot bypass the fallback rule.
    """
    normalized = dict(result or {})
    code = str(normalized.get('code') or '')
    if code.startswith(('APP_', 'LOGCAT_', 'ADB_', 'DEVICE_')) or code in {'AUTOMATION_STOPPED', 'AGGREGATION_RESTART_FAILED', *DETECTION_REVIEW_CODES}:
        fields = dict(normalized.get('fields') or {})
        fields['_runtime_code'] = code
        normalized['fields'] = fields
        return normalized
    if normalized.get("ok"):
        fields = normalized.get("fields")
        if isinstance(fields, dict):
            issue = detection_field_issue(fields)
            if issue:
                normalized.update(ok=False, code=issue[0], message=issue[1])
        return normalized
    if normalized.get("code") not in {
        "UNSUPPORTED_AGGREGATION",
        "AGGREGATION_TYPE_EMPTY",
        "AGGREGATION_RESULT_INCOMPLETE",
        "AF_KEY_EMPTY",
        "APPLOVIN_SDK_KEY_EMPTY",
        "AD_IDS_EMPTY",
        TRADPLUS_AD_IDS_EMPTY_CODE,
    }:
        return normalized

    fields = normalized.get("fields")
    if not isinstance(fields, dict):
        return normalized
    issue = detection_field_issue(fields)
    if issue is None and has_aggregation_type(fields):
        normalized.update(
            {
                "ok": True,
                "code": "AGGREGATION_FIELDS_RECONCILED",
                "message": (
                    "最终字段已按 video/inter 规则推断为 IronSource，"
                    "已纠正较早的不完整结论"
                    if is_inferred_aggregation_result(fields)
                    else "最终字段已完整，已纠正较早的不完整结论"
                ),
            }
        )
        return normalized
    if issue is not None:
        normalized["code"], normalized["message"] = issue
    return normalized


def build_aggregation_assessment(fields: dict[str, Any] | None) -> dict[str, Any]:
    """Explain the aggregation verdict and whether it is safe to auto-submit."""
    fields = fields or {}
    apply_aggregation_type_fallback(fields)
    verdict = normalize_optional_parameter(fields.get("最终判断"))
    inferred = is_inferred_aggregation_result(fields)
    inferred_max = is_inferred_max_aggregation_result(fields)
    evidence: list[str] = []
    if inferred:
        method = "业务规则推断"
        confidence = "中"
        evidence.extend(
            [
                "AutoDetector 原始最终判断为空",
                "激励视频聚合id精确为 video",
                "插屏聚合id精确为 inter",
            ]
        )
    elif inferred_max:
        method = "业务规则推断"
        confidence = "中"
        evidence.extend(
            [
                "AutoDetector 原始最终判断为空",
                "检测到 AppLovin SDK Key",
                "检测到至少一个有效广告 ID，临时按 MAX 提交并要求回放验证",
            ]
        )
    elif fields.get('_firebase_config_pending_validation') or fields.get('_host_admob_pending_validation'):
        method = '应用广告回调与本地配置补查（待验证）'
        confidence = '中'
        if fields.get('_host_admob_callbacks'):
            evidence.append('同轮同进程广告位加载开始/成功回调；加载不等于展示或主聚合确认')
        if fields.get('_firebase_config_pending_validation'):
            evidence.append('目标包 Firebase activate/defaults 广告位及开关；配置候选禁止自动提交')
    elif verdict and fields.get('_max_restart_revalidated'):
        method = '重启后MAX原生配置与广告位重新核验'
        confidence = '高'
        evidence.append('同一任务历史完整结果仅作对照；当前进程MAX提供商、SDK Key与两类原生加载回调重新一致，设备/UID/PID及启动入口已核验；加载不等于展示')
    elif verdict and fields.get("_aggregation_platform_corrected") == "family_to_admob_parent":
        method = "应用初始化与广告源归属核对"
        confidence = "高"
        evidence.extend([
            "同轮同进程 LevelPlay 标记由 AdMob 接入，应用收到 GoogleMobileAds 初始化及 IronSource 广告源就绪回调",
            "已纠正插件主聚合判断；广告位仅取该进程完整报告的 AdMob 分组，尚不代表真实展示",
        ])
    elif verdict and fields.get("_aggregation_platform_corrected") == "unknown_to_topon_config":
        method = "目标包TopOn配置补查"
        confidence = "高"
        evidence.extend([
            "AutoDetector 未确认主要聚合平台，本轮存在 TopOn 配置、ThinkUp 初始化调用或目标 APK 集成线索",
            "UID 唯一目标包、唯一 AP_SY App ID 与有效 PL_SY 策略广告类型均已校验",
            "配置证据确认 TopOn；仍需目标广告位真实回放验证",
        ])
    elif verdict and fields.get('_topon_apk_pending_validation'):
        method = 'TopOn APK初始化与类型映射候选'
        confidence = '中；展示未验证'
        evidence.append('目标包唯一AP_SY App ID与Application启动实参一致，广告位与明确类型映射对应；候选禁止自动提交')
    elif verdict and fields.get('_tradplus_config_evidence'):
        method = '目标包TradPlus广告位策略补查'
        confidence = '配置类型确认；主平台及展示待验证' if fields.get('_tradplus_config_pending_validation') else '配置类型确认；展示未验证'
        evidence.append('UID唯一目标包、稳定的数据库及WAL快照，AdUnitConfig聚合位主键与根adType/interstitial/2及非空瀑布配置对应；排除开屏与原生')
    elif verdict and fields.get("_topon_presets_pending_validation"):
        method = "TopOn APK预置策略候选（待验证）"
        confidence = "中"
        evidence.append("目标包包含新版TopOn组件及格式匹配的预置策略；静态候选禁止自动提交")
    elif fields.get("_max_prefs_pending_validation"):
        method = "MAX最新配置候选（待验证）"
        confidence = "中"
        evidence.append("UID 唯一目标包最新配置含聚合策略及带类型广告位；候选禁止自动提交")
    elif fields.get("_tradplus_explicit_pending_validation"):
        method = "TradPlus专属字段候选（待验证）"
        confidence = "中"
        evidence.append(str(fields.get("_tradplus_explicit_evidence") or "主聚合与广告位待验证"))
    elif fields.get("_admob_prefs_pending_validation"):
        method = "AdMob广告位聚合配置候选（待验证）"
        confidence = "中"
        evidence.append("目标包广告位 is_mediation=true 且聚合策略非空；配置不代表本轮实际加载或展示，禁止自动提交")
    elif verdict and fields.get("_admob_assets_pending_validation"):
        method = "AdMob包内配置候选（待验证）"
        confidence = "中"
        evidence.append("目标包 Manifest、本轮日志与启用配置 App ID 匹配；静态广告位仍需确认，禁止自动提交")
    elif verdict and fields.get('_tradplus_apk_evidence'):
        method = "AutoDetector聚合确认 + APK广告位类型补查"
        confidence = "高（聚合类型）；广告位静态类型确认，展示待验证"
        evidence.append("目标安装包初始化实参关联TradPlus插屏/激励构造调用；静态类型不代表回放成功")
    elif verdict:
        method = "AutoDetector明确判断"
        confidence = "高"
        evidence.append(f"AutoDetector 输出最终判断：{verdict}")
    elif fields.get("_topon_init_call_detected"):
        method = "ThinkUp/TopOn初始化调用（待验证）"
        confidence = "低"
        evidence.append("TUFlutterBridge 已调用 initThinkUpSDK；初始化成功、聚合归属及广告位尚未确认")
    else:
        method = "证据不足"
        confidence = "低"
        evidence.append("AutoDetector 未输出可用的最终判断")

    tradplus_app_id = normalize_optional_parameter(fields.get("TradPlus APP ID"))
    if tradplus_app_id:
        evidence.append(f"检测到 TradPlus APP ID：{tradplus_app_id}")
    interstitial = get_ad_unit_id(fields, "插屏聚合id")
    rewarded = get_ad_unit_id(fields, "激励视频聚合id")
    if interstitial:
        evidence.append(f"检测到插屏聚合id：{interstitial}")
    if rewarded:
        evidence.append(f"检测到激励视频聚合id：{rewarded}")
    if fields.get("_inferred_ironsource_failed_replay_code"):
        evidence.append(
            "video/inter 临时按 IronSource 回放未成功，已清空临时聚合参数；"
            "残留 SDK Key 不阻止按下载量重新判定疑似白包"
        )
    attribution = normalize_optional_parameter(fields.get("归因平台"))
    if attribution:
        attribution_source = str(fields.get("_attribution_source") or "").strip()
        if attribution_source:
            evidence.append(f"{attribution_source}检测到归因平台：{attribution}")
            method = f"{method} + Manifest归因兜底"
        else:
            evidence.append(f"检测到归因平台：{attribution}")
    if _strong_max_mixed_attribution_without_af_key(fields) and not get_af_key(fields):
        evidence.append(
            "混合归因特例：MAX 强关系证据及广告 ID 完整，"
            "AppsFlyer Key 未找到，允许提交后以真实广告回放验证"
        )
    for item in fields.get("_attribution_evidence", []) or []:
        detail = str(item or "").strip()
        if detail:
            evidence.append(f"Manifest证据：{detail}")

    log_text = str(fields.get("完整日志") or "")
    platform_token = ""
    verdict_compact = verdict.casefold().replace(" ", "")
    if "ironsource" in verdict_compact:
        platform_token = "IronSource"
    elif "levelplay" in verdict_compact:
        platform_token = "LevelPlay"
    elif "max" in verdict_compact or "applovin" in verdict_compact:
        platform_token = "AppLovin MAX"
    elif "admob" in verdict_compact:
        platform_token = "AdMob"
    elif "topon" in verdict_compact or "anythink" in verdict_compact:
        platform_token = "TopOn"
    elif "fyber" in verdict_compact or "digitalturbine" in verdict_compact:
        platform_token = "Fyber"
    elif "tradplus" in verdict_compact:
        platform_token = "TradPlus"
    if platform_token:
        match = re.search(
            rf"{re.escape(platform_token)}\s*:\s*(\d+)\s*次匹配",
            log_text,
            re.I,
        )
        if match:
            evidence.append(f"日志分析中 {platform_token} 匹配 {match.group(1)} 次")

    issue = detection_field_issue(fields)
    activity = normalize_optional_parameter(fields.get("初始Activity"))
    unsupported_attribution = bool(
        issue and issue[0] == "UNSUPPORTED_ATTRIBUTION"
    )
    unsupported_aggregation = bool(
        issue and issue[0] == "UNSUPPORTED_AGGREGATION"
    )
    suspected_white_package = bool(
        issue and issue[0] == "SUSPECTED_WHITE_PACKAGE"
    )
    tradplus_empty = bool(issue and issue[0] == TRADPLUS_AD_IDS_EMPTY_CODE)
    terminal_note_only = (
        tradplus_empty
        or unsupported_attribution
        or unsupported_aggregation
        or suspected_white_package
    )
    if tradplus_empty:
        method = "TradPlus广告位为空终态规则"
        auto_submit = True
    elif suspected_white_package:
        method = "低下载量疑似白包规则"
        confidence = "不评级"
        auto_submit = True
    elif unsupported_attribution:
        # A clear mediation verdict does not make a non-whitelisted
        # attribution an adaptable/high-confidence task. This is a terminal
        # business outcome whose only backend write is a note-only payload.
        method = "其他归因终态规则"
        confidence = "不评级"
        auto_submit = True
    elif unsupported_aggregation:
        method = "非支持聚合终态规则"
        confidence = "不评级"
        auto_submit = True
    else:
        auto_submit = issue is None and bool(activity)
    replay_verified_without_af = bool(
        fields.get('_af_key_missing_replay_verified') is True
        and issue and issue[0] == 'AF_KEY_EMPTY' and activity
        and not fields.get('_runtime_code') and not fields.get('_detection_environment_review')
        and has_any_ad_unit_id(fields) and not applovin_key_gate_issue(fields))
    if not activity and not terminal_note_only:
        evidence.append("缺少初始 Activity，禁止自动提交")
    if replay_verified_without_af:
        evidence.append('af_key仍为空；本轮至少一类目标广告真实展示已验证，适配通过；不代表归因有效或AF Key已验证')
    elif issue and not terminal_note_only:
        evidence.append(f"阻断原因：{issue[1]}")
        if fields.get("_aggregation_evidence_conflict"):
            confidence = "待确认"
    if fields.get("广告ID来源详情"):
        label = {'topon_config_strategy': 'TopOn 策略缓存',
                 'tradplus_config_strategy': 'TradPlus数据库带类型广告位策略',
                 'topon_apk_initializers': 'TopOn APK初始化与类型映射候选',
                 'firebase_ad_config': 'Firebase 配置候选',
                 'tradplus_apk_typed_calls': 'TradPlus包体初始化与广告类型调用关联',
                 'admob_host_callbacks': '应用广告加载回调'}.get(fields.get('广告ID识别来源'), 'providerOrder 配置')
        evidence.append(f"广告 ID 补充来源：目标包 {label}；需真实广告回放验证")
    elif terminal_note_only:
        evidence.append(f"终态规则：{issue[1]}，仅提交备注字段并跳过回放")
    return {
        "method": method,
        "field_checks": {"af_key": key_assessment(fields)},
        "confidence": confidence,
        "evidence": evidence,
        "auto_submit": auto_submit,
        "replay_verified_without_af_key": replay_verified_without_af,
        "policy": (
            "本轮回放已通过；af_key仍为空，再次提交需校验空AF试播条件"
            if replay_verified_without_af else "仅提交备注并跳过回放"
            if auto_submit and terminal_note_only
            else ("允许自动提交" if auto_submit else "禁止自动提交")
        ),
        "terminal_outcome": (
            "not_adapted"
            if tradplus_empty
            else "suspected_white_package"
            if suspected_white_package
            else "unsupported_aggregation"
            if unsupported_aggregation
            else "unsupported_attribution"
            if unsupported_attribution
            else ""
        ),
        "submit_mode": "note_only" if terminal_note_only else "full",
    }


def restart_app_for_aggregation_detection(package_name: str) -> tuple[bool, str]:
    """Restart one app with an empty log buffer before the retry detection."""
    package_name = str(package_name or "").strip()
    if not package_name:
        return False, "缺少包名，无法重启应用"
    adb = get_adb_path()
    try:
        from device_operation_audit import run_audited
        stopped = run_audited(
            [adb, "shell", "am", "force-stop", package_name],
            runner=subprocess.run, source='automation_adaptation.restart_detection',
            reason='重新检测聚合参数前停止应用',
            capture_output=True,
            text=True,
            timeout=15,
        )
        if stopped.returncode != 0:
            detail = (stopped.stderr or stopped.stdout or "").strip()
            return False, f"强制停止应用失败：{detail or '未知错误'}"
        # The second pass must not read the first pass from logcat again.
        subprocess.run(
            [adb, "logcat", "-b", "all", "-c"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        launched = launch_app_with_fallback(package_name, timeout=20)
        output = str(launched.get("output") or "").strip()
        if not launched.get("ok"):
            return False, f"重新启动应用失败：{output or '未知错误'}"
        if launched.get("method") == "explicit_activity":
            return True, (
                "应用已通过真实 Activity 重新启动（"
                f"{launched.get('component')}）"
            )
        launch_summary = ""
        for line in reversed(output.splitlines()):
            clean = line.strip()
            if clean and (
                "Events injected" in clean
                or "Monkey finished" in clean
                or "cmp=" in clean
            ):
                launch_summary = clean
                break
        return True, (
            f"应用已重新启动（{launch_summary}）"
            if launch_summary
            else "应用已重新启动"
        )
    except FileNotFoundError:
        return False, "未找到 ADB 工具"
    except subprocess.TimeoutExpired:
        return False, "重新启动应用超时"


@preserve_detection_history
def detect_aggregation_with_one_retry(
    package_name: str,
    extract_fields,
    *,
    first_fields: dict[str, Any] | None = None,
    restart_app=restart_app_for_aggregation_detection,
    initial_wait_seconds: int = AGGREGATION_RETRY_WAIT_SECONDS,
    initial_poll_seconds: int = AGGREGATION_RETRY_POLL_SECONDS,
    wait_seconds: int = AGGREGATION_RETRY_WAIT_SECONDS,
    grace_seconds: int = AGGREGATION_RETRY_GRACE_SECONDS,
    poll_seconds: int = AGGREGATION_RETRY_POLL_SECONDS,
    sleep=time.sleep,
    stop_event=None,
    on_progress=None,
    runtime_check=None,
    runtime_reset=None,
    before_restart=None,
    retry_inferred: bool = False,
    clock=None,
    wall_clock=None,
    final_extract_fields=None,
    final_supplement_fields=None,
) -> dict[str, Any]:
    """Extract aggregation fields and retry once after restarting the app."""
    progress = on_progress or (lambda _text: None)
    clock_options = {}
    if clock is not None:
        clock_options['clock'] = clock
    if wall_clock is not None:
        clock_options['wall_clock'] = wall_clock
    initial_budget = ElapsedBudget(initial_wait_seconds, **clock_options)
    def finish_supplements(snapshot):
        if not snapshot.get('_device_supplements_deferred') or final_supplement_fields is None:
            return snapshot
        def interruption():
            if stop_event is not None and stop_event.is_set():
                return {'code': 'AUTOMATION_STOPPED', 'message': '用户已停止自动化检测'}
            if runtime_check is not None:
                runtime = dict(runtime_check() or {})
                if runtime and not runtime.get('ok', True):
                    return {'code': runtime.get('code', 'APP_EXITED_DURING_AUTOMATION'),
                            'message': runtime.get('message', '应用在补查过程中异常退出')}
            return None
        blocked = interruption()
        if blocked:
            return dict(snapshot, _final_supplement_interruption=blocked)
        progress('判定前核对本轮设备配置与参数来源')
        from automation_timing import operation_budget
        from detection_review_notes import SUPPLEMENT_CODE, supplement_failure
        with operation_budget(12) as budget:
            for attempt in (1, 2):
                if attempt > 1:
                    blocked = interruption()
                    if blocked:
                        return dict(snapshot, _final_supplement_interruption=blocked)
                try:
                    latest = dict(final_supplement_fields())
                except (OSError, subprocess.SubprocessError) as exc:
                    latest = {'ok': False, 'error': type(exc).__name__ + ': ' + str(exc),
                              '_transient': isinstance(exc, subprocess.TimeoutExpired)}
                blocked = interruption()
                if blocked:
                    return dict(snapshot, _final_supplement_interruption=blocked)
                failed = not latest.get('ok', True) or latest.get('_device_supplements_deferred')
                if budget.remaining <= 0:
                    latest = dict(latest, ok=False, error='设备补查总时间预算已用尽')
                    break
                if not failed or not (latest.get('_transient') or latest.get('_device_supplements_deferred')) or attempt == 2:
                    break
                progress('设备补查尚未完成，短复读一次（两次共用12秒预算）')
        if not latest.get('ok', True) or latest.get('_device_supplements_deferred'):
            if latest.get('_runtime_code'):
                return dict(snapshot, _final_supplement_interruption={
                    'code': latest['_runtime_code'], 'message': latest.get('error') or '设备参数读取失败'})
            note = supplement_failure(latest, attempt, budget.limit)
            result = detection_review(snapshot, SUPPLEMENT_CODE, note)['fields']
            result['_supplement_failure'] = {'attempts': attempt, 'budget_seconds': budget.limit,
                                             'error': note, 'elapsed_seconds': round(budget.elapsed, 3)}
            return result
        return latest

    def recover_late_result(snapshot, attempts):
        # Only an unfinished report gets a bounded, log-only settling window.
        # The caller scopes this reader to the current UID and restart window.
        issue = detection_field_issue(snapshot)
        if (final_extract_fields is None or snapshot.get('_autodetector_report_complete') or not issue
                or issue[0] != 'AGGREGATION_RESULT_INCOMPLETE'):
            return None
        tail_budget = ElapsedBudget(20, **clock_options)
        progress('综合检测结果尚未完整输出，最后复读本轮日志（最多 20 秒）')
        while tail_budget.elapsed < tail_budget.limit:
            for after_read in (False, True):
                if stop_event is not None and stop_event.is_set():
                    return dict(ok=False, code='AUTOMATION_STOPPED', message='用户已停止自动化检测',
                                fields=snapshot, attempts=attempts)
                if runtime_check is not None:
                    runtime = dict(runtime_check() or {})
                    if runtime and not runtime.get('ok', True):
                        return dict(ok=False, code=runtime.get('code', 'APP_EXITED_DURING_AUTOMATION'),
                                    message=runtime.get('message', '应用在检测过程中异常退出'),
                                    fields=snapshot, runtime=runtime, attempts=attempts)
                if not after_read:
                    latest = dict(final_extract_fields())
            if not latest.get('ok', True):
                if not latest.get('_transient'):
                    return dict(ok=False, code=latest.get('_runtime_code', 'AGGREGATION_DETECTION_FAILED'),
                                message=latest.get('error', '最终日志读取失败'), fields=latest, attempts=attempts)
            elif (tail_budget.elapsed <= tail_budget.limit
                  and latest.get('_autodetector_report_complete')):
                latest = finish_supplements(latest)
                late_issue = detection_field_issue(latest)
                latest['_aggregation_detection_attempts'] = attempts
                latest['_late_detection_recovered'] = True
                return dict(ok=late_issue is None,
                            code=late_issue[0] if late_issue else 'AGGREGATION_TYPE_DETECTED_AFTER_FINAL_READ',
                            message=late_issue[1] if late_issue else '最终日志复读取得完整聚合参数',
                            fields=latest, attempts=attempts)
            delay = min(2, tail_budget.remaining)
            if delay <= 0:
                break
            tail_budget.slept(delay)
            sleep(delay)
        return None

    def timed_out(snapshot, budget, attempts):
        issue = detection_field_issue(snapshot)
        if issue and issue[0] == 'DETECTION_SDK_ENVIRONMENT_REVIEW':
            return dict(ok=False, code=issue[0], message=issue[1], fields=snapshot, attempts=attempts)
        recovered = recover_late_result(snapshot, attempts)
        if recovered is not None:
            return recovered
        result = detection_review(snapshot, 'DETECTION_STAGE_TIMEOUT',
            '检测阶段实际耗时超过预算，保留已识别参数，待复检', timing=budget.snapshot())
        result['attempts'] = attempts
        return result
    if stop_event is not None and stop_event.is_set():
        return dict(ok=False, code='AUTOMATION_STOPPED', message='用户已停止自动化检测',
                    fields=dict(first_fields or {}), attempts=1)
    fields = dict(first_fields) if first_fields is not None else dict(extract_fields())
    if first_fields is not None:
        fields = finish_supplements(fields)
    if first_fields is None and initial_budget.limit > 0 and initial_budget.elapsed > initial_budget.limit + 5 and not has_finished_detection_snapshot(fields):
        return timed_out(fields, initial_budget, 1)
    if not fields.get("ok", True):
        if first_fields is None and fields.get("_transient"):
            progress(
                f"{fields.get('error', 'Logcat 暂时无法读取')}，继续等待检测日志"
            )
            fields = {"ok": True, "最终判断": ""}
        else:
            return {
                "ok": False,
                "code": fields.get("_runtime_code", "AGGREGATION_DETECTION_FAILED"),
                "message": fields.get("error", "聚合参数提取失败"),
                "fields": fields,
                "attempts": 1,
            }
    first_issue = detection_field_issue(fields)
    if first_issue and (first_issue[0] in DETECTION_REVIEW_CODES or fields.get('_final_supplement_interruption')):
        return {'ok': False, 'code': first_issue[0], 'message': first_issue[1], 'fields': fields, 'attempts': 1}
    first_was_inferred = is_inferred_aggregation_result(fields)
    if first_was_inferred and retry_inferred:
        first_issue = (
            "AGGREGATION_TYPE_INFERRED",
            "聚合类型暂按 IronSource 推断，需要重启游戏复检明确结果",
        )
    # When the caller did not provide a first snapshot, the app may have just
    # been opened and AutoDetector may still be writing its result.  Do not
    # treat that initial empty snapshot as a failed detection.  Poll the
    # current logcat first so a normal 40-50 second detector run is captured.
    if first_fields is None and first_issue is not None:
        initial_wait_seconds = max(0, int(initial_wait_seconds))
        initial_poll_seconds = max(1, int(initial_poll_seconds))
        initial_elapsed = 0
        while initial_elapsed < initial_wait_seconds:
            initial_elapsed = max(initial_elapsed, int(initial_budget.elapsed))
            if initial_elapsed >= initial_wait_seconds:
                if initial_budget.elapsed > initial_budget.limit + 5 and not has_finished_detection_snapshot(fields):
                    return timed_out(fields, initial_budget, 1)
                break
            if first_issue[0] == "UNSUPPORTED_AGGREGATION" or (
                first_issue[0] == "UNSUPPORTED_ATTRIBUTION"
                and has_explicit_attribution(fields)
            ):
                break
            if stop_event is not None and stop_event.is_set():
                return {
                    "ok": False,
                    "code": "AUTOMATION_STOPPED",
                    "message": "用户已停止自动化检测",
                    "fields": fields,
                    "attempts": 1,
                }
            if runtime_check is not None:
                runtime = dict(runtime_check() or {})
                if runtime and not runtime.get("ok", True):
                    return {
                        "ok": False,
                        "code": runtime.get("code", "APP_EXITED_DURING_AUTOMATION"),
                        "message": runtime.get("message", "应用在检测过程中异常退出"),
                        "fields": fields,
                        "runtime": runtime,
                        "attempts": 1,
                    }
            sleep_for = min(
                initial_poll_seconds,
                initial_wait_seconds - initial_elapsed,
            )
            if initial_elapsed == 0 or initial_elapsed % 10 == 0:
                progress(
                    f"首次聚合检测尚未完成，等待日志生成（剩余约 "
                    f"{initial_wait_seconds - initial_elapsed} 秒）"
                )
            initial_budget.slept(sleep_for)
            sleep(sleep_for)
            initial_elapsed += sleep_for
            snapshot = dict(extract_fields())
            if initial_budget.elapsed > initial_budget.limit + 5 and not has_finished_detection_snapshot(snapshot):
                return timed_out(snapshot if snapshot.get('ok', True) else fields, initial_budget, 1)
            if not snapshot.get("ok", True):
                if snapshot.get("_transient"):
                    progress(
                        f"{snapshot.get('error', 'Logcat 暂时无法读取')}，继续等待检测日志"
                    )
                    continue
                return {
                    "ok": False,
                    "code": snapshot.get(
                        "_runtime_code", "AGGREGATION_DETECTION_FAILED"
                    ),
                    "message": snapshot.get("error", "聚合参数提取失败"),
                    "fields": snapshot,
                    "attempts": 1,
                }
            fields = snapshot
            first_issue = detection_field_issue(fields)
            first_was_inferred = is_inferred_aggregation_result(fields)
            if first_was_inferred and retry_inferred:
                first_issue = (
                    "AGGREGATION_TYPE_INFERRED",
                    "聚合类型暂按 IronSource 推断，需要重启游戏复检明确结果",
                )
            if first_issue is None:
                fields["_aggregation_detection_attempts"] = 1
                return {
                    "ok": True,
                    "code": "AGGREGATION_TYPE_DETECTED",
                    "message": "已识别聚合类型",
                    "fields": fields,
                    "attempts": 1,
                }
    fields = finish_supplements(fields)
    first_issue = detection_field_issue(fields)
    if first_issue and (first_issue[0] in DETECTION_REVIEW_CODES or fields.get('_final_supplement_interruption')):
        return dict(ok=False, code=first_issue[0], message=first_issue[1], fields=fields, attempts=1)
    if first_was_inferred and retry_inferred and first_issue is None:
        first_issue = ('AGGREGATION_TYPE_INFERRED', '聚合类型暂按 IronSource 推断，需要重启游戏复检明确结果')
    if first_issue is None:
        fields["_aggregation_detection_attempts"] = 1
        return {
            "ok": True,
            "code": "AGGREGATION_TYPE_DETECTED",
            "message": "已识别聚合类型",
            "fields": fields,
            "attempts": 1,
        }
    if first_issue[0] in {
        "UNSUPPORTED_ATTRIBUTION",
        "UNSUPPORTED_AGGREGATION",
        "APPLOVIN_SDK_KEY_EMPTY",
        TRADPLUS_AD_IDS_EMPTY_CODE,
    }:
        fields["_adaptation_terminal"] = True
        return {
            "ok": False,
            "code": first_issue[0],
            "message": first_issue[1],
            "fields": fields,
            "attempts": 1,
        }

    if first_issue[0] == "AF_KEY_EMPTY":
        progress("首次 af_key 识别为空，正在重启游戏后重新检测")
    elif first_issue[0] == "AD_IDS_EMPTY":
        progress("首次插屏和激励视频聚合 ID 均为空，正在重启游戏后重新检测")
    elif first_issue[0] == "AGGREGATION_RESULT_INCOMPLETE":
        progress("首次检测已发现聚合参数，但综合结果未完整输出，正在重启游戏后重新检测")
    elif first_issue[0] == "AGGREGATION_TYPE_INFERRED":
        progress("首次仅能根据 video/inter 临时推断 IronSource，正在重启游戏确认真实聚合类型")
    else:
        progress("首次聚合类型识别为空，正在重启游戏后重新检测")
    if before_restart is not None:
        before_restart()
    restarted, restart_message = restart_app(package_name)
    if not restarted:
        return {
            "ok": False,
            "code": "AGGREGATION_RESTART_FAILED",
            "message": restart_message,
            "fields": fields,
            "attempts": 1,
        }
    if runtime_reset is not None:
        runtime_reset()
    progress(restart_message)

    wait_seconds = max(0, int(wait_seconds))
    grace_seconds = max(0, int(grace_seconds)) if wait_seconds > 0 else 0
    poll_seconds = max(1, int(poll_seconds))
    hard_timeout = wait_seconds + grace_seconds
    retry_budget = ElapsedBudget(hard_timeout, **clock_options)
    elapsed = 0
    last_log_signature = ""
    last_log_change = 0
    second_fields: dict[str, Any] = {}
    second_issue = first_issue
    last_transient_error: dict[str, Any] = {}

    # Poll throughout the retry instead of sleeping for a fixed period and
    # taking one snapshot at its boundary.  The device detector commonly emits
    # its final verdict at about 45 seconds, and a snapshot taken just before
    # that line used to restart/fail an otherwise valid detection.
    while elapsed <= hard_timeout:
        elapsed = max(elapsed, int(retry_budget.elapsed))
        if hard_timeout > 0 and elapsed > hard_timeout:
            if retry_budget.elapsed > hard_timeout + 5 and not has_finished_detection_snapshot(second_fields):
                return timed_out(second_fields or fields, retry_budget, 2)
            break
        if stop_event is not None and stop_event.is_set():
            return {
                "ok": False,
                "code": "AUTOMATION_STOPPED",
                "message": "用户已停止自动化检测",
                "fields": fields,
                "attempts": 1,
            }
        if runtime_check is not None:
            runtime = dict(runtime_check() or {})
            if runtime and not runtime.get("ok", True):
                return {
                    "ok": False,
                    "code": runtime.get("code", "APP_EXITED_DURING_AUTOMATION"),
                    "message": runtime.get("message", "应用在检测过程中异常退出"),
                    "fields": fields,
                    "runtime": runtime,
                    "attempts": 2,
                }
        if elapsed == 0 or elapsed % 10 == 0:
            progress(
                f"游戏已重启，等待最终判断（最长剩余约 "
                f"{max(0, hard_timeout - elapsed)} 秒）"
            )
        snapshot = dict(extract_fields())
        if hard_timeout > 0 and retry_budget.elapsed > hard_timeout + 5 and not has_finished_detection_snapshot(snapshot):
            return timed_out(snapshot if snapshot.get('ok', True) else (second_fields or fields), retry_budget, 2)
        if not snapshot.get("ok", True):
            if snapshot.get("_transient"):
                last_transient_error = snapshot
                progress(
                    f"{snapshot.get('error', 'Logcat 暂时无法读取')}，继续等待第二次检测日志"
                )
                if elapsed >= hard_timeout:
                    break
                sleep_for = min(poll_seconds, hard_timeout - elapsed)
                retry_budget.slept(sleep_for)
                sleep(sleep_for)
                elapsed += sleep_for
                continue
            return {
                "ok": False,
                "code": snapshot.get(
                    "_runtime_code", "AGGREGATION_DETECTION_FAILED"
                ),
                "message": snapshot.get("error", "第二次聚合参数提取失败"),
                "fields": snapshot,
                "attempts": 2,
            }
        second_fields = snapshot
        second_fields["_aggregation_detection_attempts"] = 2
        second_issue = detection_field_issue(second_fields)
        if second_issue and second_issue[0] in DETECTION_REVIEW_CODES:
            return {'ok': False, 'code': second_issue[0], 'message': second_issue[1], 'fields': second_fields, 'attempts': 2}
        second_is_inferred = is_inferred_aggregation_result(second_fields)
        # The provisional IronSource verdict must never hide a real blocking
        # field issue.  In particular, AppsFlyer with a missing af_key still
        # has to stop after the retry instead of being submitted merely because
        # video/inter allow the aggregation type itself to be inferred.
        if second_is_inferred and second_issue is None:
            second_issue = (
                "AGGREGATION_TYPE_INFERRED",
                "第二次仍只能根据 video/inter 推断 IronSource",
            )
        if second_issue is None:
            if first_was_inferred:
                second_fields["_aggregation_type_changed_after_retry"] = True
                return {
                    "ok": True,
                    "code": "AGGREGATION_TYPE_CHANGED_AFTER_RETRY",
                    "message": (
                        "复检取得 AutoDetector 明确判断，已放弃首次临时 "
                        "IronSource 推断，将按第二次聚合类型和参数提交"
                    ),
                    "fields": second_fields,
                    "attempts": 2,
                }
            return {
                "ok": True,
                "code": "AGGREGATION_TYPE_DETECTED_AFTER_RETRY",
                "message": {
                    "AF_KEY_EMPTY": "重启游戏后已提取 af_key",
                    "AD_IDS_EMPTY": "重启游戏后已提取聚合 ID",
                }.get(first_issue[0], "重启游戏后已识别聚合类型"),
                "fields": second_fields,
                "attempts": 2,
            }
        if second_issue[0] in {"UNSUPPORTED_AGGREGATION", "APPLOVIN_SDK_KEY_EMPTY"} or (
            second_issue[0] == "UNSUPPORTED_ATTRIBUTION"
            and has_explicit_attribution(second_fields)
        ):
            second_fields["_adaptation_terminal"] = True
            return {
                "ok": False,
                "code": second_issue[0],
                "message": second_issue[1],
                "fields": second_fields,
                "attempts": 2,
            }

        signature = str(second_fields.get("完整日志") or "")
        if signature and signature != last_log_signature:
            last_log_signature = signature
            last_log_change = elapsed

        # Sixty seconds is the normal completion allowance.  After that, only
        # stop early when no new AutoDetector evidence has appeared for the
        # whole grace window; otherwise continue to the 90-second hard limit.
        if elapsed >= wait_seconds and elapsed - last_log_change >= grace_seconds:
            break
        if elapsed >= hard_timeout:
            break
        sleep_for = min(poll_seconds, hard_timeout - elapsed)
        retry_budget.slept(sleep_for)
        sleep(sleep_for)
        elapsed += sleep_for

    if not second_fields and last_transient_error:
        return {
            "ok": False,
            "code": last_transient_error.get(
                "_runtime_code", "LOGCAT_READ_TIMEOUT"
            ),
            "message": last_transient_error.get(
                "error", "Logcat 持续无法读取，自动化检测已停止"
            ),
            "fields": last_transient_error,
            "attempts": 2,
        }
    second_fields = finish_supplements(second_fields)
    second_issue = detection_field_issue(second_fields)
    if second_fields.get('_final_supplement_interruption'):
        return dict(ok=False, code=second_issue[0], message=second_issue[1], fields=second_fields, attempts=2)
    if is_inferred_aggregation_result(second_fields) and second_issue is None:
        second_issue = ('AGGREGATION_TYPE_INFERRED', '第二次仍只能根据 video/inter 推断 IronSource')
    if second_issue is None:
        second_fields['_aggregation_detection_attempts'] = 2
        return dict(ok=True, code='AGGREGATION_TYPE_DETECTED_AFTER_RETRY',
                    message='最终设备补查取得聚合参数', fields=second_fields, attempts=2)
    recovered = recover_late_result(second_fields, 2)
    if recovered is not None:
        return recovered
    second_fields["_aggregation_retry_exhausted"] = True
    second_fields["_detection_retry_exhausted"] = True
    if (
        is_inferred_aggregation_result(second_fields)
        and second_issue
        and second_issue[0] == "AGGREGATION_TYPE_INFERRED"
    ):
        return {
            "ok": True,
            "code": "AGGREGATION_TYPE_INFERRED_AFTER_RETRY",
            "message": (
                "两次均未得到明确最终判断，仍按 video/inter 规则临时推断 "
                "IronSource，后续必须通过广告回放验证"
            ),
            "fields": second_fields,
            "attempts": 2,
        }
    return {
        "ok": False,
        "code": second_issue[0],
        "message": second_issue[1],
        "fields": second_fields,
        "attempts": 2,
    }


def aggregation_verdict_display(data: dict[str, Any]) -> str:
    """Describe a pending invocation without turning it into a platform value."""
    if data.get("_topon_init_call_detected") and not has_aggregation_type(dict(data)):
        return "待确认（检测到 ThinkUp/TopOn 初始化调用，参数待验证）"
    if not has_aggregation_type(dict(data)):
        if data.get('_firebase_config_pending_validation'):
            return '待确认（本地广告配置包含候选参数，主平台待验证）'
        if data.get("_tradplus_explicit_pending_validation"):
            return "待确认（检测到 TradPlus 专属广告位字段，主要平台待验证）"
        if data.get("_admob_prefs_pending_validation"):
            return "待确认（检测到 AdMob 聚合配置，存在其他平台线索需复检）"
        if data.get("_tradplus_config_candidate"):
            return "待确认（检测到 TradPlus 集成与配置，广告位待验证）"
        if data.get("_topon_sdk_candidate"):
            return "待确认（检测到 TopOn/ThinkUp 集成，配置待验证）"
    return str(data.get("最终判断") or "")


def format_aggregation_fields(data: dict[str, Any]) -> str:
    """Format extracted fields exactly like the manual one-click copy action."""
    apply_aggregation_type_fallback(data)
    assessment = build_aggregation_assessment(data)
    lines = [
        f"最终判断:{aggregation_verdict_display(data)}",
        f"识别方式:{assessment['method']}",
        f"识别置信度:{assessment['confidence']}",
        f"识别依据:{'；'.join(assessment['evidence'])}",
        f"自动提交策略:{assessment['policy']}",
        f"初始Activity:{data.get('初始Activity', '')}",
    ]
    from firebase_ad_config import parameter_evidence_rows
    lines.extend(label+':'+value for label, value in parameter_evidence_rows(data))
    if 'appsflyer' in str(data.get('归因平台','')).casefold() or data.get('_af_key_candidates'):
        status = key_assessment(data)
        labels = {'verified':'已核实初始化或明确配置来源', 'candidate':'仅候选，禁止作为 Key 回填',
                  'invalid':'无效值已剔除', 'conflict':'来源冲突，禁止回填',
                  'missing':'未找到', 'format_only':'仅格式通过，来源未独立核实'}
        lines.append('af_key校验:'+labels[status['status']])
    if data.get('_tradplus_splash_ids'):
        lines.append('TradPlus开屏广告ID（不回填插屏/激励）:' + ', '.join(data['_tradplus_splash_ids']))
    if data.get('_tradplus_untyped_candidates'):
        lines.append('TradPlus候选ID（类型待确认）:' + ', '.join(data['_tradplus_untyped_candidates']))
    if data.get("_topon_init_call_detected"):
        lines.append("聚合初始化线索:检测到 ThinkUp/TopOn 初始化调用，参数待验证；不代表初始化成功")
    for sdk in data.get("SDK列表", []) or []:
        name = str(sdk.get("名称") or "未知")
        key = str(sdk.get("key") or "")
        lines.append(f"{name} SDK Key:{key}")
    lines.extend(
        [
            f"应用类型:{data.get('应用类型', '')}",
            f"激励视频聚合id:{data.get('激励视频聚合id', '')}",
            f"插屏聚合id:{data.get('插屏聚合id', '')}",
            f"归因平台:{data.get('归因平台', '')}",
        ]
    )
    for field in ("TradPlus APP ID", "TradPlus SDK版本"):
        value = normalize_optional_parameter(data.get(field))
        if value:
            lines.append(f"{field}:{value}")
    install_count_text = str(data.get("_google_play_installs_text") or "").strip()
    if install_count_text:
        lines.append(f"Google Play下载量:{install_count_text}")
    attribution_source = str(data.get("_attribution_source") or "").strip()
    if attribution_source:
        lines.append(f"归因识别方式:{attribution_source}")
        attribution_evidence = "；".join(
            str(item or "").strip()
            for item in data.get("_attribution_evidence", []) or []
            if str(item or "").strip()
        )
        if attribution_evidence:
            lines.append(f"归因识别依据:{attribution_evidence}")
    ad_id_source = str(data.get("广告ID识别来源") or "").strip()
    if ad_id_source:
        source_label = {
            "admob_runtime_log_correlation": "AdMob运行期日志关联",
            "admob_parent_owned_detector_report": "AdMob主聚合归属核对及本进程完整报告",
            "max_runtime_log_explicit": "MAX运行期日志明确字段",
            "ironsource_runtime_log_explicit": "IronSource运行期日志明确字段",
            "levelplay_runtime_log_explicit": "LevelPlay运行期日志明确字段",
            "topon_runtime_log_explicit": "TopOn运行期日志明确字段",
            "topon_config_strategy": "TopOn数据库与有效策略缓存",
            "tradplus_config_strategy": "TradPlus数据库带类型广告位策略",
            "topon_apk_initializers": "TopOn APK初始化与类型映射候选（待验证）",
            "fyber_runtime_log_explicit": "Fyber运行期日志明确字段",
            "admob_apk_assets": "AdMob包内广告配置候选（待验证）",
            "admob_preferences": "AdMob广告位级聚合配置（待验证）",
            "max_preferences": "MAX最新配置候选（待验证）",
            "tradplus_explicit_fields": "TradPlus专属字段候选（待验证）",
            "tradplus_apk_typed_calls": "TradPlus包体初始化与广告类型调用关联",
            "topon_apk_presets": "TopOn APK预置策略候选（待验证）",
        }.get(ad_id_source, ad_id_source)
        lines.append(f"广告ID识别方式:{source_label}")
        ad_id_confidence = str(data.get("广告ID识别置信度") or "").strip()
        if ad_id_confidence:
            lines.append(f"广告ID识别置信度:{ad_id_confidence}")
    runtime_candidates = [
        str(value or "").strip()
        for value in (
            data.get("运行时候选广告ID")
            or data.get("AdMob运行时候选ID")
            or []
        )
        if str(value or "").strip()
    ]
    if runtime_candidates:
        lines.append("运行时候选广告ID:" + ", ".join(runtime_candidates))
    if data.get("_max_prefs_read"):
        lines.append("MAX配置补查:" + str(data["_max_prefs_read"]))
    if data.get('_tradplus_config_read'):
        lines.append('TradPlus配置补查:' + str(data['_tradplus_config_read']))
    if data.get('_topon_apk_probe'):
        lines.append('TopOn包体补查:' + str(data['_topon_apk_probe']))
    if data.get("_tradplus_apk_probe"):
        lines.append("TradPlus包体补查:" + str(data["_tradplus_apk_probe"]))
    if data.get('TopOn加载方式'):
        lines.append('TopOn加载方式:' + str(data['TopOn加载方式']))
    if data.get("_tradplus_explicit_evidence"):
        lines.append("TradPlus字段线索:" + str(data["_tradplus_explicit_evidence"]))
        for field, ids in data.get("_tradplus_explicit_candidates", {}).items():
            if ids:
                lines.append("TradPlus候选" + field + ":" + ", ".join(ids))
    lines.extend(detection_history_lines(data))
    return "\n".join(lines)


def merge_aggregation_fields_into_notes(existing_notes: str, fields_text: str) -> str:
    """Keep the package/AppId/GP header and put the new result below GP link.

    Existing aggregation results are replaced rather than appended.  This
    matches the current Asana record layout where the managed result occupies
    the part of the description below the GP link.
    """
    existing_notes = str(existing_notes or "").replace("\r\n", "\n").strip()
    fields_text = str(fields_text or "").replace("\r\n", "\n").strip()
    if not fields_text:
        raise ValueError("没有可回填的聚合参数")

    lines = existing_notes.splitlines()
    gp_index = next(
        (
            index
            for index, line in enumerate(lines)
            if line.strip().lower().startswith(("gp链接:", "gp链接："))
        ),
        -1,
    )
    if gp_index >= 0:
        header = "\n".join(lines[: gp_index + 1]).rstrip()
        return f"{header}\n\n{fields_text}\n"
    if existing_notes:
        return f"{existing_notes}\n\n{fields_text}\n"
    return fields_text + "\n"


def update_asana_aggregation_notes(
    client,
    task_gid: str,
    existing_notes: str,
    fields: dict[str, Any],
    *,
    allow_unsupported_attribution: bool = False,
    allow_missing_aggregation: bool = False,
    terminal_note: str = "",
) -> str:
    """Write the formatted aggregation block to one known Asana task."""
    task_gid = str(task_gid or "").strip()
    if not task_gid:
        raise ValueError("当前自动化任务缺少 Asana task GID")
    if not has_aggregation_type(fields) and not allow_missing_aggregation:
        raise ValueError("聚合类型识别为空，不能回填 Asana 描述")
    unsupported = attribution_gate_issue(fields)
    if unsupported and not allow_unsupported_attribution:
        raise ValueError(f"{unsupported[1]}，不能回填 Asana 描述")
    fields_text = format_aggregation_fields(fields)
    terminal_note = str(terminal_note or "").strip()
    if terminal_note:
        fields_text += f"\n适配结论:{terminal_note}"
    merged = merge_aggregation_fields_into_notes(existing_notes, fields_text)
    client.tasks.update_task(task_gid, {"notes": merged})
    return merged


def add_automation_comment_once(
    client,
    task_gid: str,
    code: str,
    text: str,
) -> bool:
    """Add one idempotent terminal automation comment."""
    task_gid = str(task_gid or "").strip()
    code = str(code or "UNKNOWN").strip().upper()
    marker = f"{AUTOMATION_COMMENT_PREFIX}{code}】"
    stories = client.stories.get_stories_for_task(
        task_gid,
        opt_fields=["text", "resource_subtype", "type", "created_at"],
    )
    ordered = sorted(
        enumerate(stories or []),
        key=lambda item: (str(item[1].get("created_at") or ""), item[0]),
    )
    current_run = []
    for _index, story in ordered:
        if "【APK Tool 自动化适配：RECHECK_REQUESTED】" in str(story.get("text") or ""):
            current_run.clear()
        else:
            current_run.append(story)
    if any(marker in str(story.get("text") or "") for story in current_run):
        # A success before a later failed/reviewed run must not suppress the
        # new verified success. Keep history, deduplicate consecutive outcomes.
        latest = next((str(s.get('text') or '') for s in reversed(current_run)
                       if str(s.get('text') or '').startswith(AUTOMATION_COMMENT_PREFIX)), '')
        if code not in {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'} or latest.startswith(marker):
            return False
    body = format_manual_review_note(code, text)
    client.stories.create_comment(task_gid, marker + ("\n" + body if body else ""))
    return True


def validate_backend_fields(
    fields: dict[str, Any],
    package_name: str,
    *,
    allow_unsupported_attribution: bool = False,
    allow_missing_af_key: bool = False,
) -> list[str]:
    """Return validation errors before opening the automation browser step."""
    errors: list[str] = []
    key_error = af_submission_error(fields, allow_empty=allow_missing_af_key)
    if key_error:
        errors.append(key_error)
    if allow_missing_af_key and any(fields.get(k) for k in (
        '_runtime_code', '_detection_environment_review', '_foreground_review_required',
        '_network_blocking_dialog')):
        errors.append('运行环境未确认，禁止缺少af_key试播提交')
    if not str(package_name or "").strip():
        errors.append("缺少包名")
    if not normalize_optional_parameter(fields.get("最终判断")):
        errors.append("缺少最终判断")
    unsupported_aggregation = aggregation_gate_issue(fields)
    if unsupported_aggregation:
        errors.append(unsupported_aggregation[1] + "，禁止提交聚合参数")
    unsupported = attribution_gate_issue(fields)
    if unsupported and not allow_unsupported_attribution:
        errors.append(unsupported[1])
    if not normalize_optional_parameter(fields.get("初始Activity")):
        errors.append("缺少初始 Activity")
    if not has_any_ad_unit_id(fields):
        errors.append("插屏和激励视频聚合 ID 均为空")
    if requires_af_key(fields) and not get_af_key(fields) and not allow_missing_af_key:
        errors.append("缺少 af_key（归因平台包含 AppsFlyer）")
    missing_applovin_key = applovin_key_gate_issue(fields)
    if missing_applovin_key:
        errors.append(missing_applovin_key[1])
    assessment = build_aggregation_assessment(fields)
    af_only = allow_missing_af_key and (detection_field_issue(fields) or ('',))[0] == 'AF_KEY_EMPTY'
    if not assessment["auto_submit"] and not errors and not af_only:
        errors.append("聚合识别证据不足，禁止自动提交")
    return errors


def derive_backend_submit_url(list_or_submit_url: str) -> str:
    """Derive the S10 write endpoint from the existing data-sync list URL."""
    value = str(list_or_submit_url or "").strip()
    if not value:
        raise ValueError("缺少后台接口地址")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("后台接口地址格式无效")
    path = parsed.path.rstrip("/")
    if path.endswith("/s10_package_info"):
        submit_path = path
    elif path.endswith("/cp_adapt/list"):
        submit_path = path[: -len("/cp_adapt/list")] + "/s10_package_info"
    else:
        submit_path = path + "/s10_package_info"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, submit_path, "", "")
    )


def derive_backend_list_url(list_or_submit_url: str) -> str:
    """Derive the CP read endpoint from either configured backend endpoint."""
    value = str(list_or_submit_url or "").strip()
    if not value:
        raise ValueError("缺少后台接口地址")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("后台接口地址格式无效")
    path = parsed.path.rstrip("/")
    if path.endswith("/cp_adapt/list"):
        list_path = path
    elif path.endswith("/s10_package_info"):
        list_path = path[: -len("/s10_package_info")] + "/cp_adapt/list"
    else:
        list_path = path + "/cp_adapt/list"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, list_path, "", ""))


def build_backend_submission_payload(
    fields: dict[str, Any],
    package_name: str,
    user_name: str = "rain",
) -> dict[str, Any]:
    """Build the API payload using the established manual URL field mapping."""
    apply_aggregation_type_fallback(fields)
    backend_url = build_backend_url(fields, package_name.strip())
    query = backend_url.split("?", 1)[1] if "?" in backend_url else ""
    mapped = {
        key: values[0]
        for key, values in urllib.parse.parse_qs(
            query, keep_blank_values=True
        ).items()
        if key != "change"
    }
    payload = {
        "package_name": mapped.get("package_name") or package_name.strip(),
        "aggr_platform": mapped.get("aggr_platform"),
        "attribution_platform": mapped.get("attribution_platform"),
        "aggr_chaping_id": mapped.get("aggr_chaping_id"),
        "aggr_jilishipin_id": mapped.get("aggr_jilishipin_id"),
        "ps": None,
        "block_ps": None,
        "af_key": mapped.get("af_key"),
        "manual_applovin_sdk_key": mapped.get("manual_applovin_sdk_key"),
        "activity_main_page": mapped.get("activity_main_page"),
        "activity_guide_page": None,
        "user_name": str(user_name or "rain").strip() or "rain",
    }
    return payload


def _verify_backend_response_record(
    payload: dict[str, Any], response_record: dict[str, Any]
) -> list[str]:
    """Return field mismatches between submitted and persisted response data."""
    checked_fields = (
        "package_name",
        "aggr_platform",
        "attribution_platform",
        "aggr_chaping_id",
        "aggr_jilishipin_id",
        "ps",
        "block_ps",
        "af_key",
        "manual_applovin_sdk_key",
        "activity_main_page",
        "activity_guide_page",
    )
    mismatches = []
    for key in checked_fields:
        expected = "" if payload.get(key) is None else str(payload.get(key)).strip()
        actual = (
            ""
            if response_record.get(key) is None
            else str(response_record.get(key)).strip()
        )
        if expected != actual:
            mismatches.append(key)
    return mismatches


def _extract_backend_list_records(body: Any) -> list[dict[str, Any]]:
    """Extract CP records from the list endpoint's nested response envelope."""
    if not isinstance(body, dict) or body.get("code") != 200:
        return []
    data = body.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    if data.get("code") not in (None, 200):
        return []
    records = data.get("data")
    if isinstance(records, list):
        return [item for item in records if isinstance(item, dict)]
    if isinstance(records, dict):
        return [records]
    return []


def _backend_list_total(body: Any) -> int | None:
    """Return the list endpoint's total, if it supplied a usable value."""
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    source = data if isinstance(data, dict) else body
    try:
        total = int(source.get("total"))
    except (TypeError, ValueError):
        return None
    return total if total >= 0 else None


def _find_backend_package_record(http, *, list_url, headers, query, timeout_seconds):
    """The list API may ignore package_name; inspect all pages before absence."""
    seen_pages = set()
    scanned = 0
    page_size = int(query.get("limit") or BACKEND_READBACK_PAGE_SIZE)
    for page in range(1, BACKEND_READBACK_MAX_PAGES + 1):
        response = http.post(
            list_url, headers=headers, json={**query, "page": page},
            timeout=max(10, min(int(timeout_seconds), 120)),
        )
        response.raise_for_status()
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if (
            not isinstance(body, dict) or body.get("code") != 200
            or (isinstance(data, dict) and data.get("code") not in (None, 200))
        ):
            raise ValueError("后台列表接口返回异常，无法确认包体是否存在")
        records = _extract_backend_list_records(body)
        record = next((item for item in records if
                       str(item.get("package_name") or "").strip() == query["package_name"]), None)
        if record is not None:
            return record
        total = _backend_list_total(body)
        if not records:
            if total is not None and scanned < total:
                raise ValueError(f"后台列表第 {page} 页为空，但仍有未读取记录")
            return None
        fingerprint = tuple((str(item.get("id") or ""), str(item.get("package_name") or ""))
                            for item in records)
        if fingerprint in seen_pages:
            raise ValueError("后台列表分页重复，无法确认已读完全部记录")
        seen_pages.add(fingerprint)
        scanned += len(records)
        if ((total is not None and scanned >= total)
                or (total is None and len(records) < page_size)):
            return None
    raise ValueError("后台列表分页超过安全上限，无法确认目标包")


def verify_backend_persisted_record(
    http: Any,
    *,
    api_url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: int = 60,
    attempts: int = BACKEND_READBACK_ATTEMPTS,
    delay_seconds: float = BACKEND_READBACK_DELAY_SECONDS,
    sleep=time.sleep,
) -> dict[str, Any]:
    """Search every list page, then strictly compare submitted key fields."""
    list_url = derive_backend_list_url(api_url)
    package_name = str(payload.get("package_name") or "").strip()
    query = {
        "is_adapted": "all",
        "hide_remarked": False,
        "hide_no_up2_appid": False,
        "assign": "",
        "package_name": package_name,
        "limit": BACKEND_READBACK_PAGE_SIZE,
    }
    attempts = max(1, int(attempts))
    last_result: dict[str, Any] = {
        "ok": False,
        "code": "BACKEND_READBACK_NOT_FOUND",
        "message": f"后台提交后回读不到包名 {package_name}",
        "url": list_url,
    }
    for attempt in range(1, attempts + 1):
        seen_pages: set[tuple[tuple[str, str], ...]] = set()
        scanned = 0
        for page in range(1, BACKEND_READBACK_MAX_PAGES + 1):
            try:
                response = http.post(
                    list_url,
                    headers=headers,
                    json={**query, "page": page},
                    timeout=max(10, min(int(timeout_seconds), 120)),
                )
                response.raise_for_status()
                body = response.json()
            except requests.Timeout:
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_TIMEOUT",
                    "message": "后台参数已提交并清除缓存，但回读校验超时；不会进入聚合回放",
                    "url": list_url,
                }
                break
            except (requests.RequestException, ValueError) as exc:
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_FAILED",
                    "message": f"后台参数已提交并清除缓存，但回读校验失败：{exc}",
                    "url": list_url,
                }
                break
            data = body.get("data") if isinstance(body, dict) else None
            if (
                not isinstance(body, dict)
                or body.get("code") != 200
                or (isinstance(data, dict) and data.get("code") not in (None, 200))
            ):
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_REJECTED",
                    "message": "后台参数已提交并清除缓存，但回读接口返回异常",
                    "url": list_url,
                }
                break

            records = _extract_backend_list_records(body)
            record = next(
                (
                    item for item in records
                    if str(item.get("package_name") or "").strip() == package_name
                ),
                None,
            )
            if record is not None:
                mismatches = _verify_backend_response_record(payload, record)
                if not mismatches:
                    return {
                        "ok": True,
                        "code": "BACKEND_READBACK_VERIFIED",
                        "message": "CP 后台回读字段一致",
                        "url": list_url,
                        "record": record,
                        "attempt": attempt,
                        "page": page,
                    }
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_MISMATCH",
                    "message": "后台提交后回读字段不一致：" + ", ".join(mismatches),
                    "url": list_url,
                    "record": record,
                    "mismatches": mismatches,
                    "page": page,
                }
                break

            total = _backend_list_total(body)
            if not records:
                if total is not None and scanned < total:
                    last_result = {
                        "ok": False,
                        "code": "BACKEND_READBACK_PAGINATION_FAILED",
                        "message": f"后台列表第 {page} 页为空，但仍有未读取记录；不会进入聚合回放",
                        "url": list_url,
                    }
                else:
                    last_result = {
                        "ok": False,
                        "code": "BACKEND_READBACK_NOT_FOUND",
                        "message": f"后台提交后回读不到包名 {package_name}（已检查 {page} 页）",
                        "url": list_url,
                    }
                break
            fingerprint = tuple(
                (str(item.get("id") or ""), str(item.get("package_name") or ""))
                for item in records
            )
            if fingerprint in seen_pages:
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_PAGINATION_FAILED",
                    "message": "后台列表分页重复，无法确认已读完全部记录；不会进入聚合回放",
                    "url": list_url,
                }
                break
            seen_pages.add(fingerprint)
            scanned += len(records)
            if (
                (total is not None and scanned >= total)
                or (total is None and len(records) < BACKEND_READBACK_PAGE_SIZE)
            ):
                last_result = {
                    "ok": False,
                    "code": "BACKEND_READBACK_NOT_FOUND",
                    "message": f"后台提交后回读不到包名 {package_name}（已检查 {page} 页）",
                    "url": list_url,
                }
                break
        else:
            last_result = {
                "ok": False,
                "code": "BACKEND_READBACK_PAGINATION_FAILED",
                "message": "后台列表分页超过安全上限，无法确认目标包；不会进入聚合回放",
                "url": list_url,
            }
        if attempt < attempts and delay_seconds > 0:
            sleep(delay_seconds)
    return last_result


def verify_backend_for_replay_via_api(fields, package_name, *, api_url, x_token, token, session=None):
    """Read only: a replay-only retry must match the persisted mediation fields."""
    errors = validate_backend_fields(fields, package_name)
    if errors or not api_url or not x_token or not token:
        return {"ok": False, "code": "BACKEND_REPLAY_VALIDATION_FAILED",
                "message": "；".join(errors) or "缺少后台地址或认证信息"}
    payload = build_backend_submission_payload(fields, package_name)
    headers = {"X-Token": x_token, "token": token, "Content-Type": "application/json;charset=UTF-8"}
    try:
        record = _find_backend_package_record(
            session or requests.Session(), list_url=derive_backend_list_url(api_url), headers=headers,
            query={"is_adapted": "all", "hide_remarked": False, "hide_no_up2_appid": False,
                   "assign": "", "package_name": package_name, "limit": BACKEND_READBACK_PAGE_SIZE},
            timeout_seconds=30)
        if record is None or str(record.get("block_ps") or "").strip():
            raise ValueError("后台未找到包名或已有 Block 原因，未执行回放")
        keys = ("aggr_platform", "attribution_platform", "aggr_chaping_id", "aggr_jilishipin_id",
                "af_key", "manual_applovin_sdk_key", "activity_main_page")
        mismatch = [k for k in keys if normalize_optional_parameter(record.get(k)) != normalize_optional_parameter(payload.get(k))]
        if mismatch:
            raise ValueError("后台参数与保存的检测结果不一致：" + ", ".join(mismatch))
    except (requests.RequestException, ValueError) as exc:
        return {"ok": False, "code": "BACKEND_REPLAY_VERIFY_FAILED", "message": str(exc)}
    return {"ok": True, "code": "BACKEND_REPLAY_VERIFIED", "message": "后台参数回读一致，仅执行回放"}


def prepare_protected_backend_write(http, *, api_url, headers, payload, timeout_seconds,
                                    journal, terminal_note=None, preserve_parameters=False):
    endpoint = derive_backend_submit_url(api_url)
    before = _find_backend_package_record(
        http, list_url=derive_backend_list_url(api_url), headers=headers,
        query={"is_adapted": "all", "hide_remarked": False, "hide_no_up2_appid": False,
               "assign": "", "package_name": payload["package_name"], "limit": BACKEND_READBACK_PAGE_SIZE},
        timeout_seconds=timeout_seconds,
    )
    if before is None:
        raise ValueError("后台未找到精确包名，未执行写入")
    if preserve_parameters:
        payload = dict(payload)
        for key in payload:
            if key not in {'ps', 'block_ps', 'user_name', 'package_name'}:
                payload[key] = before.get(key)
    owned = journal.owned_note(endpoint, payload["package_name"])
    protected = merge_backend_payload(before, payload, owned, terminal_note=terminal_note)
    new_owned = terminal_note or ""
    if terminal_note and ("\n" + terminal_note + "\n") in ("\n" + str(before.get("ps") or "").strip() + "\n") and owned != terminal_note:
        new_owned = ""  # Existing manual text cannot become tool-owned retroactively.
    receipt = journal.prepare(endpoint, before, protected, owned_note=new_owned)
    return protected, receipt


def submit_backend_via_api(
    fields: dict[str, Any],
    package_name: str,
    *,
    api_url: str,
    x_token: str,
    token: str,
    user_name: str = "rain",
    timeout_seconds: int = 60,
    readback_attempts: int = BACKEND_READBACK_ATTEMPTS,
    readback_delay_seconds: float = BACKEND_READBACK_DELAY_SECONDS,
    sleep=time.sleep,
    stop_event=None,
    session: Any = None,
    allow_unsupported_attribution: bool = False,
    allow_missing_af_key: bool = False,
    journal=None,
) -> dict:
    """Submit aggregation parameters through the CP backend API and verify them."""
    errors = validate_backend_fields(
        fields,
        package_name,
        allow_unsupported_attribution=allow_unsupported_attribution,
        allow_missing_af_key=allow_missing_af_key,
    )
    if not str(api_url or "").strip():
        errors.append("缺少后台接口地址")
    if not str(x_token or "").strip():
        errors.append("缺少后台 X-Token")
    if not str(token or "").strip():
        errors.append("缺少后台固定 token")
    if errors:
        return {
            "ok": False,
            "code": "BACKEND_VALIDATION_FAILED",
            "message": "；".join(errors),
        }
    if stop_event is not None and stop_event.is_set():
        return {
            "ok": False,
            "code": "USER_STOPPED",
            "message": "用户已停止自动化，未提交后台参数",
        }

    submit_url = derive_backend_submit_url(api_url)
    payload = build_backend_submission_payload(fields, package_name, user_name)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "http://data_center_web_internet.hongdinghe.cn",
        "Referer": "http://data_center_web_internet.hongdinghe.cn/",
        "X-Token": str(x_token).strip(),
        "token": str(token).strip(),
    }
    http = session or requests.Session()
    journal = journal or BackendWriteJournal()
    try:
        payload, receipt = prepare_protected_backend_write(
            http, api_url=api_url, headers=headers, payload=payload,
            timeout_seconds=timeout_seconds, journal=journal,
        )
    except (requests.RequestException, ValueError, OSError) as exc:
        return {"ok": False, "code": "BACKEND_PROTECTION_FAILED",
                "message": f"后台数据保护检查未通过，未写入：{exc}"}
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "code": "USER_STOPPED", "message": "用户已停止，未写入后台"}
    try:
        response = http.post(
            submit_url,
            headers=headers,
            json=payload,
            timeout=max(10, min(int(timeout_seconds), 120)),
        )
        response.raise_for_status()
        body = response.json()
    except requests.Timeout:
        return {
            "ok": False,
            "code": "BACKEND_SUBMIT_TIMEOUT",
            "message": "后台接口提交超时",
            "url": submit_url,
        }
    except (requests.RequestException, ValueError) as exc:
        return {
            "ok": False,
            "code": "BACKEND_SUBMIT_FAILED",
            "message": f"后台接口提交失败：{exc}",
            "url": submit_url,
        }

    if not isinstance(body, dict) or body.get("code") != 200:
        return {
            "ok": False,
            "code": "BACKEND_SUBMIT_REJECTED",
            "message": f"后台接口返回异常：code={body.get('code') if isinstance(body, dict) else 'invalid'}",
            "url": submit_url,
        }
    record = body.get("data") or {}
    if not isinstance(record, dict):
        record = {}
    mismatches = _verify_backend_response_record(payload, record)
    if mismatches:
        return {
            "ok": False,
            "code": "BACKEND_VERIFY_FAILED",
            "message": "后台已响应，但返回字段校验不一致：" + ", ".join(mismatches),
            "url": submit_url,
        }

    # The S10 write endpoint persists fields, while A2 serves package config
    # through a cache.  The new values do not take effect on device until this
    # package-scoped cache is cleared, so treat both calls as one commit step.
    try:
        cache_response = _get_with_system_ca_retry(
            http,
            BACKEND_CACHE_CLEAR_URL,
            headers=headers,
            params={"package_name": package_name.strip()},
            timeout=max(10, min(int(timeout_seconds), 120)),
        )
        cache_response.raise_for_status()
        cache_body = cache_response.json()
    except requests.Timeout:
        return {
            "ok": False,
            "code": "BACKEND_CACHE_CLEAR_TIMEOUT",
            "message": "聚合参数已提交，但清除 A2 包缓存超时；不会进入聚合回放",
            "url": BACKEND_CACHE_CLEAR_URL,
        }
    except (requests.RequestException, ValueError) as exc:
        return {
            "ok": False,
            "code": "BACKEND_CACHE_CLEAR_FAILED",
            "message": f"聚合参数已提交，但清除 A2 包缓存失败：{exc}",
            "url": BACKEND_CACHE_CLEAR_URL,
        }
    if (
        not isinstance(cache_body, dict)
        or cache_body.get("code") != 200
        or str(cache_body.get("message") or "").casefold() != "success"
    ):
        return {
            "ok": False,
            "code": "BACKEND_CACHE_CLEAR_REJECTED",
            "message": (
                "聚合参数已提交，但清缓存接口返回异常："
                f"code={cache_body.get('code') if isinstance(cache_body, dict) else 'invalid'}"
            ),
            "url": BACKEND_CACHE_CLEAR_URL,
        }
    readback = verify_backend_persisted_record(
        http,
        api_url=api_url,
        headers=headers,
        payload=payload,
        timeout_seconds=timeout_seconds,
        attempts=readback_attempts,
        delay_seconds=readback_delay_seconds,
        sleep=sleep,
    )
    if not readback.get("ok"):
        return readback
    try:
        journal.confirm(receipt, readback.get("record") or {})
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "BACKEND_SNAPSHOT_CONFIRM_FAILED",
                "message": f"参数已生效，但本地快照确认失败，不进入回放：{exc}"}
    if stop_event is not None and stop_event.is_set():
        return {
            "ok": False,
            "code": "USER_STOPPED_AFTER_SUBMIT",
            "message": (
                "聚合参数已提交、清除缓存并通过后台回读校验，但用户已停止；"
                "不会进入聚合回放"
            ),
            "url": submit_url,
            "backend_readback_verified": True,
        }
    return {
        "ok": True,
        "code": "BACKEND_SUBMITTED",
        "message": (
            "聚合参数已通过接口提交、清除 A2 包缓存，并经 CP 后台回读确认字段已生效；"
            "设备侧生效由接下来的真实广告回放验证"
        ),
        "url": submit_url,
        "backend_readback_verified": True,
        "backend_record": readback.get("record"),
        "device_verification": "pending_replay",
        "snapshot_path": str(receipt),
    }


def build_backend_clear_payload(
    package_name: str,
    user_name: str = "rain",
    note: str = INFERRED_AGGREGATION_FAILURE_NOTE,
) -> dict[str, Any]:
    """Build a terminal payload that removes every adaptation parameter."""
    return {
        "package_name": str(package_name or "").strip(),
        "aggr_platform": None,
        "attribution_platform": None,
        "aggr_chaping_id": None,
        "aggr_jilishipin_id": None,
        "ps": str(note or INFERRED_AGGREGATION_FAILURE_NOTE).strip(),
        "block_ps": None,
        "af_key": None,
        "manual_applovin_sdk_key": None,
        "activity_main_page": None,
        "activity_guide_page": None,
        "user_name": str(user_name or "rain").strip() or "rain",
    }


def clear_backend_adaptation_via_api(
    package_name: str,
    *,
    api_url: str,
    x_token: str,
    token: str,
    user_name: str = "rain",
    note: str = INFERRED_AGGREGATION_FAILURE_NOTE,
    timeout_seconds: int = 60,
    readback_attempts: int = BACKEND_READBACK_ATTEMPTS,
    readback_delay_seconds: float = BACKEND_READBACK_DELAY_SECONDS,
    sleep=time.sleep,
    session: Any = None,
    journal=None,
    preserve_parameters: bool = False,
    stop_event=None,
    on_progress=None,
    cache_context=None,
) -> dict[str, Any]:
    """Clear an inferred aggregation submission after replay cannot verify it."""
    missing = []
    package_name = str(package_name or "").strip()
    if not package_name:
        missing.append("缺少包名")
    if not str(api_url or "").strip():
        missing.append("缺少后台接口地址")
    if not str(x_token or "").strip():
        missing.append("缺少后台 X-Token")
    if not str(token or "").strip():
        missing.append("缺少后台固定 token")
    if missing:
        return {
            "ok": False,
            "code": "BACKEND_CLEAR_VALIDATION_FAILED",
            "message": "；".join(missing),
        }

    try:
        submit_url = derive_backend_submit_url(api_url)
    except ValueError as exc:
        return {
            "ok": False,
            "code": "BACKEND_CLEAR_VALIDATION_FAILED",
            "message": str(exc),
        }
    payload = build_backend_clear_payload(package_name, user_name, note)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "http://data_center_web_internet.hongdinghe.cn",
        "Referer": "http://data_center_web_internet.hongdinghe.cn/",
        "X-Token": str(x_token).strip(),
        "token": str(token).strip(),
    }
    http = session or requests.Session()
    journal = journal or BackendWriteJournal()
    intent = {'note': str(note).strip(), 'preserve_parameters': bool(preserve_parameters),
              'user_name': str(user_name).strip() or 'rain'}
    if stop_event is not None and stop_event.is_set():
        return {'ok':False, 'code':'AUTOMATION_CANCELLED', 'message':'用户已停止自动化'}
    try:
        pending = journal.pending_cache(submit_url, package_name, intent=intent)
        resumed = pending is not None
        if pending:
            receipt, saved = pending
            payload = saved['submitted']
            if payload.get('package_name') != package_name:
                raise ValueError('待补缓存记录包名不一致')
            current = verify_backend_persisted_record(http, api_url=api_url, headers=headers,
                payload=payload, timeout_seconds=timeout_seconds, attempts=1,
                delay_seconds=0, sleep=sleep)
            if not current.get('ok'):
                return {'ok':False, 'code':'BACKEND_CLEAR_PENDING_CHANGED',
                        'message':'后台当前状态与待补记录不一致或无法确认；未重新提交或清空参数',
                        'resumed_cache_only':True}
            if on_progress:
                on_progress('后台回读与待补记录一致，仅补做缓存刷新，不重复提交参数')
        else:
            payload, receipt = prepare_protected_backend_write(
                http, api_url=api_url, headers=headers, payload=payload,
                timeout_seconds=timeout_seconds, journal=journal, terminal_note=note,
                preserve_parameters=preserve_parameters,
            )
    except (requests.RequestException, ValueError, OSError, KeyError) as exc:
        return {'ok':False, 'code':'BACKEND_PROTECTION_FAILED',
                'message':f'后台数据保护检查未通过，未清空参数：{exc}'}
    if not resumed:
        try:
            response = http.post(submit_url, headers=headers, json=payload,
                                 timeout=max(10, min(int(timeout_seconds), 120)))
            response.raise_for_status()
            body = response.json()
        except requests.Timeout:
            return {'ok':False, 'code':'BACKEND_CLEAR_TIMEOUT', 'message':'清空后台适配参数超时'}
        except (requests.RequestException, ValueError) as exc:
            return {'ok':False, 'code':'BACKEND_CLEAR_FAILED', 'message':f'清空后台适配参数失败：{exc}'}
        record = body.get('data') if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get('code') != 200 or not isinstance(record, dict):
            return {'ok':False, 'code':'BACKEND_CLEAR_REJECTED', 'message':'后台未接受适配参数清空请求'}
        mismatches = _verify_backend_response_record(payload, record)
        if mismatches:
            return {'ok':False, 'code':'BACKEND_CLEAR_VERIFY_FAILED',
                    'message':'后台清空响应字段不一致：' + ', '.join(mismatches)}
        try:
            journal.mark_cache_pending(receipt, intent=intent, context=cache_context)
        except (OSError, ValueError) as exc:
            return {'ok':False, 'code':'BACKEND_CACHE_STATE_FAILED',
                    'message':f'后台已接受提交，但缓存恢复记录保存失败：{exc}'}

    from backend_cache import refresh_cache
    cache = refresh_cache(lambda url, **kwargs: _get_with_system_ca_retry(http, url, **kwargs),
        url=BACKEND_CACHE_CLEAR_URL, headers=headers, package=package_name,
        timeout=max(1, min(int(timeout_seconds), 10)), sleep=sleep,
        stop_event=stop_event, on_progress=on_progress)
    if cache.get('cancelled'):
        return {'ok':False, 'code':'AUTOMATION_CANCELLED', 'message':'用户已停止自动化，已保存缓存待补步骤',
                'cache_refresh':cache, 'snapshot_path':str(receipt)}

    readback = verify_backend_persisted_record(
        http,
        api_url=api_url,
        headers=headers,
        payload=payload,
        timeout_seconds=timeout_seconds,
        attempts=readback_attempts,
        delay_seconds=readback_delay_seconds,
        sleep=sleep,
    )
    if not readback.get("ok"):
        return {
            **readback,
            "code": "BACKEND_CLEAR_READBACK_FAILED",
            "cache_refresh": cache,
            "snapshot_path": str(receipt),
            "message": "后台终态提交后回读未确认："
            + str(readback.get("message") or ""),
        }
    try:
        journal.confirm(receipt, readback.get("record") or {})
        if cache["ok"]:
            journal.complete_cache(receipt)
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "BACKEND_SNAPSHOT_CONFIRM_FAILED",
                "message": f"后台终态已生效，但本地快照确认失败：{exc}"}
    if not cache['ok']:
        return {'ok':False, 'code':'BACKEND_CLEAR_CACHE_PENDING',
                'message':'后台参数和备注已回读确认；A2包缓存刷新未完成，已保存待补步骤：'+cache['message'],
                'backend_readback_verified':True, 'cache_pending':True,
                'cache_refresh':cache, 'snapshot_path':str(receipt),
                'resumed_cache_only':resumed, 'backend_record':readback.get('record')}
    return {
        "ok": True,
        "cache_refresh": cache,
        "backend_readback_verified": True,
        "snapshot_path": str(receipt),
        "resumed_cache_only": resumed,
        "code": "BACKEND_NOTE_UPDATED" if preserve_parameters else "BACKEND_ADAPTATION_CLEARED",
        "message": "后台备注已更新，已有适配参数已保留，并刷新缓存及回读确认" if preserve_parameters else "后台适配参数已全部清空、备注已保留，并刷新缓存及回读确认",
        "backend_record": readback.get("record"),
    }


def submit_precheck_blacklist_via_api(
    result: dict[str, Any],
    *,
    api_url: str,
    x_token: str,
    token: str,
    user_name: str = "rain",
    timeout_seconds: int = 60,
    readback_attempts: int = BACKEND_READBACK_ATTEMPTS,
    readback_delay_seconds: float = BACKEND_READBACK_DELAY_SECONDS,
    sleep=time.sleep,
    session: Any = None,
) -> dict[str, Any]:
    """Persist a Block decision, disable A2, refresh cache, and verify both fields."""
    code = str((result or {}).get("code") or "").strip().upper()
    if code == "ALL_NETWORK_NO_PACKAGE":
        return {"ok": True, "code": "NO_PACKAGE_ASANA_ONLY",
                "message": "全网无包，暂不适配；不执行加黑、修改 A2 或刷新包缓存"}
    login_codes = {"GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW", "LOGIN_ENTRY_REVIEW"}
    if code in login_codes or ((result or {}).get("launch_result") or {}).get("code") in login_codes:
        return {"ok": False, "code": "LOGIN_REVIEW_ASANA_ONLY",
                "message": "登录入口需要人工确认，仅回填 Asana，禁止提交后台或刷新 A2 缓存"}
    package_name = str((result or {}).get("package_name") or "").strip()
    reason = PRECHECK_BLACKLIST_REASONS.get(code, "")
    missing = []
    if not reason:
        missing.append("当前预检结果不是可自动提交的终止类型")
    if not package_name:
        missing.append("缺少包名")
    if not str(api_url or "").strip():
        missing.append("缺少后台接口地址")
    if not str(x_token or "").strip():
        missing.append("缺少后台 X-Token")
    if not str(token or "").strip():
        missing.append("缺少后台固定 token")
    if missing:
        return {
            "ok": False,
            "code": "PRECHECK_BLACKLIST_VALIDATION_FAILED",
            "message": "；".join(missing),
        }

    try:
        list_url = derive_backend_list_url(api_url)
        submit_url = derive_backend_submit_url(api_url)
    except ValueError as exc:
        return {
            "ok": False,
            "code": "PRECHECK_BLACKLIST_VALIDATION_FAILED",
            "message": str(exc),
        }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "http://data_center_web_internet.hongdinghe.cn",
        "Referer": "http://data_center_web_internet.hongdinghe.cn/",
        "X-Token": str(x_token).strip(),
        "token": str(token).strip(),
    }
    query = {
        "is_adapted": "all",
        "hide_remarked": False,
        "hide_no_up2_appid": False,
        "assign": "",
        "package_name": package_name,
        "limit": 999,
        "page": 1,
    }
    http = session or requests.Session()
    try:
        record = _find_backend_package_record(
            http, list_url=list_url, headers=headers, query=query,
            timeout_seconds=timeout_seconds,
        )
    except requests.Timeout:
        return {
            "ok": False,
            "code": "PRECHECK_BLACKLIST_LOOKUP_TIMEOUT",
            "message": "查询待加黑包体的后台记录超时",
        }
    except (requests.RequestException, ValueError) as exc:
        return {
            "ok": False,
            "code": "PRECHECK_BLACKLIST_LOOKUP_FAILED",
            "message": f"查询待加黑包体的后台记录失败：{exc}",
        }
    if record is None:
        return {
            "ok": False,
            "code": "PRECHECK_BLACKLIST_RECORD_NOT_FOUND",
            "message": f"后台未找到包名 {package_name}，未执行预检结论提交",
        }

    preserved_fields = (
        "aggr_platform",
        "attribution_platform",
        "aggr_chaping_id",
        "aggr_jilishipin_id",
        "ps",
        "af_key",
        "manual_applovin_sdk_key",
        "activity_main_page",
        "activity_guide_page",
    )
    payload = {key: record.get(key) for key in preserved_fields}
    payload.update(
        {
            "package_name": package_name,
            "block_ps": reason,
            "a2_open": False,
            "user_name": str(user_name or "rain").strip() or "rain",
        }
    )
    submit_status = 'accepted'
    submit_error_code = ''
    try:
        submit_response = http.post(
            submit_url, headers=headers, json=payload,
            timeout=max(10, min(int(timeout_seconds), 120)),
        )
        submit_response.raise_for_status()
        submit_body = submit_response.json()
        if not isinstance(submit_body, dict) or submit_body.get('code') != 200:
            submit_status = 'rejected'
            submit_error_code = 'PRECHECK_BLACKLIST_SUBMIT_REJECTED'
    except requests.Timeout:
        submit_status = 'timeout'
        submit_error_code = 'PRECHECK_BLACKLIST_SUBMIT_TIMEOUT'
    except (requests.RequestException, ValueError):
        submit_status = 'unconfirmed'
        submit_error_code = 'PRECHECK_BLACKLIST_SUBMIT_FAILED'

    # A submit echo is not persistence evidence. Missing block_ps in an HTTP
    # 200 response must not prevent cache refresh and authoritative readback.
    cache_verified = False
    cache_error_code = ''
    cache_attempted = False

    def refresh_cache():
        nonlocal cache_verified, cache_error_code, cache_attempted
        cache_attempted = True
        try:
            response = _get_with_system_ca_retry(
                http, BACKEND_CACHE_CLEAR_URL, headers=headers,
                params={'package_name': package_name},
                timeout=max(10, min(int(timeout_seconds), 120)),
            )
            response.raise_for_status()
            body = response.json()
            cache_verified = (isinstance(body, dict) and body.get('code') == 200
                              and str(body.get('message') or '').casefold() == 'success')
            if not cache_verified:
                cache_error_code = 'PRECHECK_BLACKLIST_CACHE_REJECTED'
        except requests.Timeout:
            cache_error_code = 'PRECHECK_BLACKLIST_CACHE_TIMEOUT'
        except (requests.RequestException, ValueError):
            cache_error_code = 'PRECHECK_BLACKLIST_CACHE_FAILED'

    if submit_status == 'accepted':
        refresh_cache()

    persisted = None
    readback_status = 'unavailable'
    attempts = max(1, int(readback_attempts))
    for attempt in range(1, attempts + 1):
        try:
            current = _find_backend_package_record(
                http, list_url=list_url, headers=headers, query=query,
                timeout_seconds=timeout_seconds,
            )
            # Keep the latest successful observation if a later read fails.
            # Record that final uncertainty separately; don't claim completion.
            readback_status = 'verified' if current is not None else 'not_found'
            if current is not None:
                persisted = current
        except (requests.RequestException, ValueError):
            readback_status = 'unavailable'
        if (readback_status == 'verified' and persisted.get('a2_open') is False
                and str(persisted.get('block_ps') or '').strip() == reason):
            break
        if attempt < attempts and readback_delay_seconds > 0:
            sleep(readback_delay_seconds)

    reason_submit_status = 'not_needed'
    # The S10 endpoint selects a switch-only branch when a2_open is present.
    # A confirmed switch write with a still-empty reason needs one *separate*
    # edit-form submission (the same fields used by the backend page).
    # Never repeat an ambiguous write or overwrite a concurrent/nonempty reason.
    if (submit_status == 'accepted' and readback_status == 'verified'
            and persisted and persisted.get('a2_open') is False
            and not str(persisted.get('block_ps') or '').strip()):
        if any(record.get(key) != persisted.get(key) for key in preserved_fields):
            reason_submit_status = 'skipped_record_changed'
        else:
            reason_payload = {key: persisted.get(key) for key in preserved_fields}
            reason_payload.update(package_name=package_name, block_ps=reason,
                                  user_name=str(user_name or 'rain').strip() or 'rain')
            try:
                response = http.post(submit_url, headers=headers, json=reason_payload,
                                     timeout=max(10, min(int(timeout_seconds), 120)))
                response.raise_for_status()
                body = response.json()
                reason_submit_status = ('accepted' if isinstance(body, dict)
                                        and body.get('code') == 200 else 'rejected')
            except requests.Timeout:
                reason_submit_status = 'timeout'
            except (requests.RequestException, ValueError):
                reason_submit_status = 'unconfirmed'
            # A cache success predating this edit cannot confirm the new reason.
            cache_verified = False
            cache_error_code = ''
            cache_attempted = False
            if reason_submit_status == 'accepted':
                refresh_cache()
            for attempt in range(1, attempts + 1):
                try:
                    current = _find_backend_package_record(
                        http, list_url=list_url, headers=headers, query=query,
                        timeout_seconds=timeout_seconds)
                    readback_status = 'verified' if current is not None else 'not_found'
                    if current is not None:
                        persisted = current
                except (requests.RequestException, ValueError):
                    readback_status = 'unavailable'
                if (readback_status == 'verified' and persisted.get('a2_open') is False
                        and str(persisted.get('block_ps') or '').strip() == reason):
                    break
                if attempt < attempts and readback_delay_seconds > 0:
                    sleep(readback_delay_seconds)

    a2_verified = bool(persisted and persisted.get('a2_open') is False)
    reason_verified = bool(persisted and str(persisted.get('block_ps') or '').strip() == reason)
    if not cache_attempted and (a2_verified or reason_verified):
        # A timeout or rejected echo can still have applied changes. Flush only
        # after a readback proves relevant state, without another POST write.
        refresh_cache()
    final_read_verified = readback_status == 'verified'
    pending = []
    if not a2_verified:
        pending.append('a2_disable')
    if not reason_verified:
        pending.append('block_reason')
    if not cache_verified:
        pending.append('cache_refresh')
    if not final_read_verified:
        pending.append('readback')
    changed_parameters = [key for key in preserved_fields
                          if persisted is not None and record.get(key) != persisted.get(key)]
    if changed_parameters:
        pending.append('parameter_state')
    progress = {
        'reason': reason, 'submit_status': submit_status,
        'reason_submit_status': reason_submit_status,
        'a2_disable_verified': a2_verified, 'reason_verified': reason_verified,
        'cache_refresh_verified': cache_verified, 'cache_attempted': cache_attempted,
        'readback_status': readback_status, 'pending_steps': pending,
        'partial_applied': a2_verified or reason_verified,
        'changed_preserved_fields': changed_parameters,
    }
    if persisted and 'is_adapted' in record and 'is_adapted' in persisted:
        progress['backend_completion_marker_changed'] = record['is_adapted'] != persisted['is_adapted']
        progress['backend_completion_marker'] = persisted['is_adapted']
    message = '；'.join([
        'A2 已关闭（a2_open=false，回读确认）' if a2_verified else 'A2 关闭未确认',
        'Block 原因已回读确认' if reason_verified else 'Block 原因未保存或未回读确认',
        '包缓存刷新成功' if cache_verified else '包缓存刷新未确认',
    ])
    if not final_read_verified:
        message += '；最终回读未完成，已有确认来自最近一次成功读取'
    if changed_parameters:
        message += '；原有参数发生变化，需检查：' + '、'.join(changed_parameters)
    if progress.get('backend_completion_marker_changed'):
        message += '；后台保存理由同时更新了适配完成标记，此标记不代表广告回放通过'
    if not pending:
        return {**progress, 'ok': True, 'code': 'PRECHECK_BLACKLIST_SUBMITTED',
                'partial_applied': False, 'message': message, 'backend_record': persisted}
    if progress['partial_applied']:
        return {**progress, 'ok': False, 'code': 'PRECHECK_BLACKLIST_PARTIAL',
                'message': '加黑部分生效，待补确认：' + message,
                'cache_error_code': cache_error_code, 'submit_error_code': submit_error_code}
    return {**progress, 'ok': False,
            'code': cache_error_code or submit_error_code or 'PRECHECK_BLACKLIST_READBACK_FAILED',
            'message': '加黑未确认完成：' + message}


def _applescript_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def build_chrome_submit_script(
    backend_url: str,
    wait_seconds: int = 45,
    expected_package: str = "",
) -> str:
    """Build a Chrome AppleScript that submits in a dedicated new tab.

    Chrome requires “Allow JavaScript from Apple Events”.  Runtime failures are
    returned to the automation flow and can be written to Asana.
    """
    wait_seconds = max(10, min(int(wait_seconds), 120))
    click_js = r"""(() => {
 const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length))
   && getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none';
 if (document.readyState !== 'complete') return 'page_loading';
 const expectedPackage = __EXPECTED_PACKAGE__;
 const roots = [document];
 for (const frame of document.querySelectorAll('iframe')) {
   try { if (frame.contentDocument) roots.push(frame.contentDocument); } catch (_) {}
 }
 const candidates = roots.flatMap(root => Array.from(root.querySelectorAll(
   'button,[role="button"],input[type="submit"],.el-button,.ant-btn'
 ))).filter(visible).filter(e => {
   const label = String(e.innerText || e.textContent || e.value || '')
     .replace(/\s+/g, ' ').trim();
   return label === '提交' && !e.disabled && e.getAttribute('aria-disabled') !== 'true';
 });
 if (!candidates.length) return 'submit_waiting';
 const packageMatches = scope => {
   if (!expectedPackage) return true;
   const expected = expectedPackage.toLowerCase();
   const values = Array.from(scope.querySelectorAll('input,textarea'))
     .map(e => String(e.value || '').trim().toLowerCase());
   return values.includes(expected)
     || String(scope.textContent || '').toLowerCase().includes(expected);
 };
 let submit = null;
 for (const candidate of candidates) {
   const scope = candidate.closest(
     '[role="dialog"],[aria-modal="true"],.el-dialog,.el-dialog__wrapper,' +
     '.ant-modal,.ant-modal-wrap,.vxe-modal--box,.modal,.modal-dialog,form'
   ) || candidate.ownerDocument.body;
   if (packageMatches(scope)) { submit = candidate; break; }
 }
 if (!submit) return 'package_waiting';
 submit.scrollIntoView({block: 'center', inline: 'center'});
 for (const type of ['mousedown', 'mouseup', 'click']) {
   submit.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
 }
 if (submit.tagName === 'INPUT') submit.click();
 return 'clicked';
})()""".replace(
        "__EXPECTED_PACKAGE__", _applescript_string(expected_package.strip())
    )
    verify_js = r"""(() => {
 const visible = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
 const success = Array.from(document.querySelectorAll(
   '.el-message--success,.ant-message-success,.ant-notification-notice-success,[role="alert"]'
 ))
   .filter(visible).some(e => /成功|success/i.test(e.textContent || ''));
 if (success) return 'submitted';
 const dialogs = Array.from(document.querySelectorAll(
   '[role="dialog"],[aria-modal="true"],.el-dialog__wrapper,.el-dialog,' +
   '.ant-modal-wrap,.ant-modal,.vxe-modal--box,.modal-dialog'
 )).filter(visible);
 const scope = dialogs.find(d => /修改适配信息/.test(d.textContent || ''))
   || dialogs.find(d => Array.from(d.querySelectorAll('button')).some(
     b => (b.textContent || '').trim() === '提交'));
 if (!scope) return 'submitted';
 return 'waiting';
})()"""
    return f"""on run
    tell application "Google Chrome"
        activate
        if (count of windows) is 0 then make new window
        set targetWindow to front window
        tell targetWindow
            set targetTab to make new tab at end of tabs with properties {{URL:{_applescript_string(backend_url)}}}
            set active tab index to (count of tabs)
        end tell
    end tell
    set clickedSubmit to false
    set lastClickResult to "page_loading"
    set lastScriptError to ""
    repeat {wait_seconds * 2} times
        delay 0.5
        try
            tell application "Google Chrome"
                set clickResult to execute targetTab javascript {_applescript_string(click_js)}
            end tell
            set lastClickResult to clickResult
            if clickResult is "clicked" then
                set clickedSubmit to true
                exit repeat
            end if
        on error errMsg number errNum
            set lastScriptError to errMsg & " (" & errNum & ")"
        end try
    end repeat
    if clickedSubmit is false then
        if lastScriptError is not "" then error "Chrome JavaScript 执行失败：" & lastScriptError & "；请确认 Chrome 已开启‘允许来自 Apple 事件的 JavaScript’"
        if lastClickResult is "package_waiting" then error "后台表单包名与当前任务不一致，已停止自动提交"
        if lastClickResult is "dialog_waiting" then error "未打开修改适配信息弹窗；请检查登录状态和页面加载情况"
        if lastClickResult is "page_loading" then error "后台页面在等待时间内未加载完成"
        error "后台弹窗中未找到可点击的提交按钮；请检查页面是否完整加载"
    end if
    repeat 20 times
        delay 0.5
        try
            tell application "Google Chrome"
                set verifyResult to execute targetTab javascript {_applescript_string(verify_js)}
            end tell
            if verifyResult is "submitted" then return "submitted"
        end try
    end repeat
    error "已点击提交，但未确认后台提交成功"
end run"""


def auto_submit_backend_url(
    fields: dict[str, Any],
    package_name: str,
    wait_seconds: int = 45,
    stop_event=None,
) -> dict:
    """Open the parameter URL in signed-in Chrome and click the visible submit."""
    errors = validate_backend_fields(fields, package_name)
    if errors:
        return {
            "ok": False,
            "code": "BACKEND_VALIDATION_FAILED",
            "message": "；".join(errors),
        }
    if os.name != "posix" or subprocess.run(
        ["uname", "-s"], capture_output=True, text=True, timeout=3
    ).stdout.strip() != "Darwin":
        return {
            "ok": False,
            "code": "BACKEND_BROWSER_UNSUPPORTED",
            "message": "当前自动提交仅支持 macOS Google Chrome",
        }

    url = build_backend_url(fields, package_name.strip())
    script = build_chrome_submit_script(
        url,
        wait_seconds=wait_seconds,
        expected_package=package_name.strip(),
    )
    process = subprocess.Popen(
        ["osascript", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + max(30, int(wait_seconds) + 20)
    while process.poll() is None:
        if stop_event is not None and stop_event.is_set():
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            return {
                "ok": False,
                "code": "USER_STOPPED",
                "message": "用户已停止自动化，后台提交已取消",
                "url": url,
            }
        if time.monotonic() >= deadline:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            return {
                "ok": False,
                "code": "BACKEND_SUBMIT_TIMEOUT",
                "message": "后台页面自动提交超时",
                "url": url,
            }
        time.sleep(0.2)
    stdout, stderr = process.communicate()
    result = subprocess.CompletedProcess(
        process.args, process.returncode, stdout=stdout, stderr=stderr
    )
    if result.returncode == 0 and "submitted" in (result.stdout or ""):
        return {
            "ok": True,
            "code": "BACKEND_SUBMITTED",
            "message": "已在 Chrome 新标签页打开后台并自动提交参数",
            "url": url,
        }
    detail = (result.stderr or result.stdout or "").strip()
    if "Apple Events" in detail or "JavaScript" in detail or "Apple 事件" in detail:
        detail += "；请在 Chrome 菜单“查看→开发者”中允许来自 Apple 事件的 JavaScript"
    return {
        "ok": False,
        "code": "BACKEND_SUBMIT_FAILED",
        "message": detail or "后台页面自动提交失败",
        "url": url,
    }
