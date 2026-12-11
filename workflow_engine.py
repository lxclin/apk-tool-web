"""Shared decision engine used by both desktop and Web workflows.

This module intentionally contains no Tk, FastAPI, WebSocket, or Asana client
code.  Both front ends can therefore render the same result without copying
business rules.
"""

from __future__ import annotations
import re
from automation_errors import specific_review_status


def google_login_screen(text: str) -> bool:
    visible = re.sub(r"\s+", " ", str(text or "")).casefold()
    explicit = any(phrase in visible for phrase in (
        "sign in with google", "continue with google", "log in with google", "login with google",
        "使用 google 登录", "使用google登录", "通过 google 登录", "通过google登录",
    ))
    # Some layouts put the provider and login heading in separate controls.
    return explicit or bool(re.search(r"(?<![a-z0-9_])google(?![a-z0-9_])", visible)
                            and any(label in visible for label in ("log in", "login", "sign in", "登录")))


BACKEND_TERMINAL_PRECHECK_CODES = frozenset(
    {
        "IAP_ONLY",
        "JAPANESE_PACKAGE",
    }
)
INSTALLABLE_PRECHECK_CODES = frozenset(
    {"HAS_ADS", "NO_ADS_OR_IAP", "APKCOMBO_AVAILABLE", "APKPURE_AVAILABLE", "THIRD_PARTY_DOWNLOAD"}
)
BACKGROUND_DOWNLOAD_STATUSES = frozenset({
    "准备下载", "下载中", "后台下载中", "补下载中", "待补下载", "下载已暂停",
})


DEFERRED_INSTALL_CODES = frozenset(
    {"DOWNLOAD_LIMIT_REACHED", "DOWNLOAD_DEFERRED", "DOWNLOAD_PAUSED", "DOWNLOAD_STARTED"}
)


def resolve_download_outcome(result: dict, *, play_unavailable=False) -> dict:
    """Apply the business outcome when every usable download route is exhausted."""
    install = result.get('install_result') or {}
    unavailable = play_unavailable or result.get('play_download_unavailable') is True
    code = install.get('code')
    if not unavailable or install.get('ok') or code != 'THIRD_PARTY_NOT_FOUND':
        return result
    checked = install.get('providers_checked') or ['aptoide', 'apkpure', 'apkcombo']
    labels = {'aptoide': 'Aptoide', 'apkpure': 'APKPure', 'apkcombo': 'APKCombo'}
    scope = '、'.join(labels.get(p, p) for p in checked)
    disabled = install.get('providers_disabled') or {}
    excluded = ('；未检查渠道：' + '、'.join(labels.get(p, p) for p in disabled)
                + '（自动兜底暂时停用）') if disabled else ''
    detail = f'本机无法下载，当前可用渠道 {scope} 均确认无包{excluded}；全网无包，暂不适配'
    return {**result, 'code':'ALL_NETWORK_NO_PACKAGE', 'title':'全网无包',
            'detail':detail,
            'continue_adaptation':False, 'play_download_unavailable':True}


def normalize_login_review_result(result: dict) -> dict:
    """Treat legacy Google-login detections as manual review, never a blacklist."""
    launch = result.get("launch_result") or {}
    if result.get("code") not in {"GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW"} and launch.get("code") not in {
        "GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW"
    }:
        return result
    normalized = {**result, "code": "GOOGLE_LOGIN_REVIEW",
                  "title": "Google 登录待人工确认", "continue_adaptation": False,
                  "detail": "检测到 Google 登录页，请人工确认游客、跳过或其他免登录入口后再继续适配。"}
    normalized.pop("backend_blacklist", None)
    if launch:
        normalized["launch_result"] = {**launch, "ok": False, "code": "GOOGLE_LOGIN_REVIEW",
                                      "message": normalized["detail"]}
    return normalized


def is_blacklisted_task(task, status="") -> bool:
    """Business blacklist is independent of backend submission success."""
    return any(
        str(value or "").startswith("已加黑")
        for value in (
            status, getattr(task, "workflow_status", ""),
            getattr(task, "precheck_status", ""),
            getattr(task, "final_business_status", ""),
        )
    )


def needs_precheck_backend_submission(result: dict) -> bool:
    if (result.get("launch_result") or {}).get("code") in {
        "GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW", "LOGIN_ENTRY_REVIEW"
    }:
        return False
    return str(result.get("code") or "") in BACKEND_TERMINAL_PRECHECK_CODES


def should_install_after_precheck(result: dict) -> bool:
    return result.get("continue_adaptation") is True or str(
        result.get("code") or ""
    ) in INSTALLABLE_PRECHECK_CODES


def precheck_comment_result(result: dict) -> dict:
    """Convert nested install/launch output into a stable terminal result."""
    result = normalize_login_review_result(result)
    launch_result = result.get("launch_result") or {}
    if launch_result and not launch_result.get("ok"):
        summary = str(launch_result.get("summary") or "").strip()
        detail = str(launch_result.get("message") or "应用启动预检失败")
        if launch_result.get("code") == "APP_FOREGROUND_NOT_CONFIRMED":
            detail = precheck_task_status(result) + "\n" + detail
        reason = str(launch_result.get("reason") or "").strip()
        rule_id = str(launch_result.get("rule_id") or "").strip()
        if reason:
            detail += f"\n规则判定：{reason}"
        if rule_id:
            detail += f"（{rule_id}）"
        if summary:
            label = "登录检查说明" if launch_result.get("code") in {"LOGIN_ENTRY_REVIEW", "GOOGLE_LOGIN_REVIEW"} else "崩溃摘要"
            detail += f"\n{label}：\n" + summary[-1800:]
        return {
            "code": launch_result.get("code", "LAUNCH_FAILED"),
            "package_name": result.get("package_name", ""),
            "detail": detail,
            "rule_id": rule_id,
            "reason_code": str(launch_result.get("reason_code") or "").strip(),
            "evidence_fingerprint": str(
                launch_result.get("evidence_fingerprint") or ""
            ).strip(),
            "unknown_signature": str(
                launch_result.get("unknown_signature") or ""
            ).strip(),
        }

    if result.get('code') == 'ALL_NETWORK_NO_PACKAGE':
        return result
    install_result = result.get("install_result") or {}
    if (
        install_result
        and install_result.get("code") not in DEFERRED_INSTALL_CODES
        and not install_result.get("ok")
    ):
        return {
            "code": (
                "THIRD_PARTY_CHECK_FAILED"
                if install_result.get("code") == "THIRD_PARTY_CHECK_FAILED"
                or result.get("code") == "THIRD_PARTY_DOWNLOAD"
                else "APKPURE_CHECK_FAILED"
                if result.get("code") == "APKPURE_AVAILABLE"
                else "INSTALL_FAILED"
            ),
            "package_name": result.get("package_name", ""),
            "detail": install_result.get("message", "自动下载安装失败"),
        }
    return result


def precheck_task_status(result: dict) -> str:
    """Return the canonical Chinese status shown by every front end."""
    result = normalize_login_review_result(result)
    code = str(result.get("code") or "")
    backend = result.get("backend_blacklist") or {}
    if code == 'ALL_NETWORK_NO_PACKAGE':
        return '全网无包'
    if code in {"IAP_ONLY", "JAPANESE_PACKAGE"} and backend:
        return "已加黑(后台)" if backend.get("ok") else "加黑提交失败"

    launch_result = result.get("launch_result") or {}
    if launch_result:
        if launch_result.get('code') == 'APP_FOREGROUND_NOT_CONFIRMED':
            return specific_review_status('APP_FOREGROUND_NOT_CONFIRMED',
                launch_result.get('message') or launch_result.get('detail'), launch_result.get('fields'))
        status = {
            "LAUNCH_OK": "启动正常",
            "APP_CRASHED": "包体闪退",
            "INJECTION_NETWORK_REVIEW": "注入网络异常待复检",
            # A process can exit cleanly after a Play/PAIRIP licence Activity
            # or a first-run hand-off.  With no Java/native crash evidence this
            # is reviewable by the longer automation pipeline, not a terminal
            # package failure.
            "APP_EXITED": "启动待复检",
            "LAUNCH_FAILED": "启动失败",
            "LOGIN_ENTRY_REVIEW": "登录入口待复检",
            "GOOGLE_LOGIN_REVIEW": "Google登录待人工确认",
        }.get(launch_result.get("code"), "启动异常")
        return status

    install_result = result.get("install_result") or {}
    if install_result:
        install_code = install_result.get("code")
        if install_code in {"DOWNLOAD_LIMIT_REACHED", "DOWNLOAD_DEFERRED"}:
            return "待补下载"
        if install_code == "DOWNLOAD_PAUSED":
            return "下载已暂停"
        if install_code == "DOWNLOAD_STARTED":
            return "后台下载中"
        if install_result.get("ok"):
            return "已安装" if install_code == "ALREADY_INSTALLED" else "安装完成"
        if install_code == "THIRD_PARTY_CHECK_FAILED" or code == "THIRD_PARTY_DOWNLOAD":
            return "第三方下载待确认"
        if code == "APKPURE_AVAILABLE":
            return "APKPure待确认"
        return "安装失败"

    return {
        "HAS_ADS": "有广告", "GOOGLE_NO_PACKAGE": "google无包",
        "ALL_NETWORK_NO_PACKAGE": "全网无包", "APKCOMBO_AVAILABLE": "APKCombo有包",
        "APKCOMBO_CHECK_FAILED": "APKCombo待确认", "IAP_ONLY": "已加黑",
        "APKPURE_AVAILABLE": "APKPure待确认", "APKPURE_CHECK_FAILED": "APKPure待确认",
        "THIRD_PARTY_DOWNLOAD": "第三方下载待确认", "THIRD_PARTY_CHECK_FAILED": "第三方下载待确认",
        "JAPANESE_PACKAGE": "已加黑", "NO_ADS_OR_IAP": "待处理",
        "GOOGLE_LOGIN_REVIEW": "Google登录待人工确认",
        "LOGIN_ENTRY_REVIEW": "登录入口待复检",
        "DEVICE_UNSUPPORTED": "设备不支持", "COUNTRY_UNSUPPORTED": "地区不支持",
        "UNKNOWN": "待人工", "NO_DEVICE": "未执行",
    }.get(code, "失败")
