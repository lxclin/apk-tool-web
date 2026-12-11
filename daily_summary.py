"""Generate one daily Asana adaptation summary from task comments."""

from __future__ import annotations

from automation_errors import (PARAMETER_REVIEW_CODES, SPECIFIC_REVIEW_CODES, specific_review_status,
    BACKEND_PACKAGE_NOT_FOUND, PACKAGE_DELISTED_STATUS, is_backend_package_missing)

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from auto_asana.main import generate_target_dates, parse_asana_precheck_task
from replay_reporting import FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
AGGREGATION_SUCCESS_RE = re.compile(
    r"聚合(?:适配|测试|回放)?(?:验证)?(?:已)?(?:成功|通过|完成)|聚合(?:适配)?已完成",
    re.I,
)
ACTION_SUCCESS_RE = re.compile(
    r"动作适配(?:验证)?(?:已)?(?:成功|通过|完成)|动作适配脚本.{0,12}(?:完成|上线)",
    re.I,
)
ACTION_ISSUE_RE = re.compile(
    r"动作适配.{0,80}(?:异常|失败|不成功|未成功|无反应|无法|不能|未通过|不通过|"
    r"暂不适配|不做适配|停止适配|疑似)|"
    r"(?:异常|失败|不成功|未成功|无反应|无法|不能|未通过|不通过|暂不适配).{0,80}动作适配",
    re.I | re.S,
)
ACTION_PACKAGE_PREFIX_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+(?:\\?\.[A-Za-z0-9_]+)+)(?=动作适配)",
    re.I,
)
BLACKLIST_RE = re.compile(r"加黑|黑名单")
BLACKLIST_NEGATION_RE = re.compile(
    r"不加黑|未加黑|无需加黑|不要加黑|避免加黑|不能据此加黑|"
    r"不应加黑|禁止加黑|不做加黑"
)
NOT_ADAPTED_RE = re.compile(r"暂不适配|不适配|跳过适配|暂不自动适配")
AGGREGATION_CONTEXT_RE = re.compile(
    r"聚合|归因|广告|包体|闪退|设备|下载|安装|应用内购|无广告|"
    r"Google|谷歌|预检|白包|登录|注册|网络|版本|黑屏|卡死",
    re.I,
)
AUTOMATION_MARKER_RE = re.compile(r"^【APK Tool[^】]*】\s*")
AUTOMATION_CODE_RE = re.compile(
    r"^【APK Tool\s*自动化适配：([A-Z0-9_]+)】", re.I
)
FOREGROUND_PRECHECK_RE = re.compile(r"^【APK Tool\s*页面预检：APP_FOREGROUND_NOT_CONFIRMED】")
REVIEW_AUTOMATION_CODES = frozenset({
    "MANUAL_CHECK_REQUIRED",
    "AGGREGATION_TYPE_EMPTY",
    "AD_IDS_EMPTY",
    "REPLAY_NOT_TRIGGERED",
    "REPLAY_UNVERIFIED",
    "INFERRED_REPLAY_UNVERIFIED",
    "MAX_INFERRED_REPLAY_UNVERIFIED",
    "REPLAY_ENVIRONMENT_REVIEW",
    "DETECTION_SDK_ENVIRONMENT_REVIEW",
    "DETECTION_LOG_INCOMPLETE", "DETECTION_SUPPLEMENT_FAILED", "DETECTION_REPORT_INCOMPLETE",
    "PRECHECK_TASK_EXCEPTION", "TOOL_EXECUTION_ERROR", "AUTOMATION_FAILED",
})
URL_RE = re.compile(r"https?://\S+")
BACKEND_DETAIL_RE = re.compile(
    r"^(?:后台(?:回读|原因|同步|状态)|包缓存|识别说明|证据指纹|关键崩溃日志|崩溃摘要)[：:]"
)


def _business_comment_text(text: str) -> str:
    """Exclude diagnostic appendices from daily business decisions."""
    lines = []
    for line in str(text or "").splitlines():
        if BACKEND_DETAIL_RE.match(line.strip()):
            break
        lines.append(line)
    return "\n".join(lines)

# These codes are already terminal after the automation retry policy has been
# exhausted.  They must appear in the daily issue total even when an older
# comment did not explicitly include the words "暂不适配".
STRUCTURED_AUTOMATION_ISSUES = {
    BACKEND_PACKAGE_NOT_FOUND: PACKAGE_DELISTED_STATUS,
    "AF_KEY_EMPTY": "af_key为空，暂不适配",
    "APPLOVIN_SDK_KEY_EMPTY": "AppLovin SDK Key为空，暂不适配",
    "SUSPECTED_WHITE_PACKAGE": "疑似白包，暂不适配",
    "SUSPECTED_WHITE_PACKAGE_REVIEW": "疑似白包，暂不适配",
    "LOGCAT_ENDED": "聚合回放失败（Logcat监听提前结束），暂不适配",
}

# Ordered from the most specific outcome to broader symptoms so every task is
# counted once even when a comment contains several related phrases.
ISSUE_REASON_RULES = (
    ('package_delisted', PACKAGE_DELISTED_STATUS, re.compile(r'包体已下架')),
    (
        "applovin_sdk_key_missing",
        "AppLovin SDK Key为空",
        re.compile(
            r"AppLovin\s*SDK\s*Key.{0,12}(?:为空|未找到|未提取到|缺失)",
            re.I,
        ),
    ),
    (
        "no_package",
        "全网无包",
        re.compile(r"全网无包|google\s*无包|item\s+not\s+found|Google\s*Play.{0,24}无包", re.I),
    ),
    (
        "replay_failed",
        "聚合回放失败",
        re.compile(r"(?:聚合|广告).{0,10}回放.{0,8}(?:失败|未成功|超时)|未播放广告", re.I),
    ),
    (
        "resource_download_slow",
        "前置资源下载耗时过长",
        re.compile(
            r"(?:下载)?前置资源包?.{0,12}(?:时间太长|耗时.{0,4}(?:过长|太长)|需要\s*\d+\s*分钟)|"
            r"资源包.{0,12}(?:下载太久|下载过久)",
            re.I,
        ),
    ),
    (
        "attribution",
        "归因问题",
        re.compile(r"归因|Singular|ThinkingData|Tenjin|Airbridge|Kochava|Branch", re.I),
    ),
    (
        "tradplus",
        "TradPlus聚合",
        re.compile(r"TradPlus\s*聚合", re.I),
    ),
    (
        "white_package",
        "疑似白包",
        re.compile(r"白包", re.I),
    ),
    (
        "both_ad_ids_empty",
        "插屏聚合id和激励视频聚合id均为空",
        re.compile(
            r"(?:插屏(?:广告)?(?:聚合)?\s*(?:id|ID).{0,16}激励(?:视频)?(?:广告)?(?:聚合)?\s*(?:id|ID)|"
            r"激励(?:视频)?(?:广告)?(?:聚合)?\s*(?:id|ID).{0,16}插屏(?:广告)?(?:聚合)?\s*(?:id|ID))"
            r".{0,12}(?:均为空|都为空|全部为空|同时为空|均未找到|都未找到)",
            re.I,
        ),
    ),
    (
        "aggregation_missing",
        "未识别聚合类型或广告ID",
        re.compile(
            r"未(?:识别|检测|检出)(?:出|到)?聚合(?:了)?类型|聚合类型识别为空|"
            r"未发现聚合平台|(?:聚合|广告).{0,12}(?:id|ID).{0,10}"
            r"(?:未识别|未找到|为空|没有|缺失)|"
            r"(?:没有|缺少|未找到|未识别到?).{0,8}(?:聚合|广告).{0,6}(?:id|ID)",
            re.I,
        ),
    ),
    (
        "crash",
        "包体闪退或运行异常",
        re.compile(r"闪退|崩溃|黑屏|卡死|不断重新加载|反复重新加载", re.I),
    ),
    (
        "google_login",
        "需Google登录",
        re.compile(r"(?:Google|谷歌).{0,8}(?:登录|登陆|账号)|(?:登录|登陆).{0,8}(?:Google|谷歌)", re.I),
    ),
    (
        "email_login",
        "需要邮箱登录",
        re.compile(r"(?:邮箱|电子邮件|email).{0,8}(?:登录|登陆|注册)", re.I),
    ),
    (
        "account_login",
        "需账号登录",
        re.compile(
            r"(?:需要|要求|必须|需).{0,6}(?:账号|账户).{0,4}(?:登录|登陆|注册)|"
            r"(?:登录|登陆|注册).{0,4}(?:账号|账户)|"
            r"(?:账号|账户).{0,4}(?:登录|登陆|注册)",
            re.I,
        ),
    ),
    (
        "iap_only",
        "应用内购无广告",
        re.compile(r"应用内购|In[- ]app purchases", re.I),
    ),
    (
        "download_restricted",
        "设备、地区或下载限制",
        re.compile(r"设备.{0,8}不支持|国家|地区|无法下载|不支持下载|下载.{0,8}(?:失败|受限)", re.I),
    ),
    (
        "japanese_package",
        "日本包体",
        re.compile(r"日本包体|日文包体", re.I),
    ),
    (
        "af_key_missing",
        "af_key为空缺失",
        re.compile(
            r"(?:af_key|AppsFlyer SDK Key).{0,8}(?:为空|未找到|缺失|暂未找到)",
            re.I,
        ),
    ),
    (
        "missing_parameter",
        "关键参数缺失",
        re.compile(r"关键参数.{0,8}(?:为空|未找到|缺失)", re.I),
    ),
    (
        "monetization_unmarked",
        "未标注广告或应用内购",
        re.compile(r"未标注广告或应用内购|未发现广告或应用内购", re.I),
    ),
)
ISSUE_REASON_LABELS = {key: label for key, label, _pattern in ISSUE_REASON_RULES}


@dataclass(frozen=True)
class DailyComment:
    text: str
    created_at: str = ""


def _comment_local_date(created_at: str) -> date | None:
    value = str(created_at or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ).date()


def comments_for_date(stories: list[dict[str, Any]], target_date: date) -> list[DailyComment]:
    comments: list[DailyComment] = []
    for story in stories:
        subtype = str(story.get("resource_subtype") or "")
        story_type = str(story.get("type") or "")
        if subtype and subtype != "comment_added":
            continue
        if story_type and story_type not in {"comment", "system"}:
            continue
        text = str(story.get("text") or "").strip()
        if not text:
            continue
        created_at = str(story.get("created_at") or "")
        local_date = _comment_local_date(created_at)
        if local_date is not None and local_date != target_date:
            continue
        comments.append(DailyComment(text=text, created_at=created_at))
    comments.sort(key=lambda item: item.created_at)
    return comments


def _is_aggregation_issue(text: str) -> bool:
    if _has_explicit_blacklist_marker(text):
        return True
    if not NOT_ADAPTED_RE.search(text):
        return False
    # Do not count a comment that is explicitly and exclusively about action adaptation.
    if "动作适配" in text and not AGGREGATION_CONTEXT_RE.search(
        text.replace("动作适配", "")
    ):
        return False
    return True


def _has_explicit_blacklist_marker(text: str) -> bool:
    """Detect an actual blacklist decision, ignoring negated wording."""
    value = str(text or "")
    if "黑名单" in value:
        return True
    remaining = BLACKLIST_NEGATION_RE.sub("", value)
    return bool(BLACKLIST_RE.search(remaining))


def concise_issue_reason(text: str, package_name: str = "") -> str:
    """Extract the user-facing terminal reason from a possibly structured comment."""
    text = URL_RE.sub("", _business_comment_text(text)).strip()
    if "全网无包" in text:
        return "全网无包，暂不适配"
    text = AUTOMATION_MARKER_RE.sub("", text)
    candidates = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip(" -")
        if not line or line.startswith(("包名：", "包名:")):
            continue
        if line.startswith(("识别说明：", "识别说明:")) and candidates:
            continue
        candidates.append(line)
    reason = next(
        (
            line
            for line in candidates
            if _has_explicit_blacklist_marker(line) or NOT_ADAPTED_RE.search(line)
        ),
        candidates[0] if candidates else "需要人工确认",
    )
    package_name = str(package_name or "").strip()
    if package_name and reason.startswith(package_name):
        reason = reason[len(package_name):].lstrip(" ：:")
    reason = reason.replace("跳过适配", "暂不适配")
    mediation_match = re.match(
        r"^\s*([A-Za-z][A-Za-z0-9+._ -]{1,30})\s*聚合([，,].*)?$",
        reason,
        re.I,
    )
    if mediation_match and not reason.lower().startswith("检测出"):
        platform = mediation_match.group(1).strip()
        suffix = mediation_match.group(2) or ""
        reason = f"检测出{platform}聚合{suffix}"
    return reason.rstrip("。 ")


def concise_action_issue_reason(text: str, package_name: str = "") -> str:
    """Keep the operator's action-adaptation diagnosis for the daily report."""
    value = URL_RE.sub("", str(text or "")).strip()
    value = AUTOMATION_MARKER_RE.sub("", value)
    candidates: list[str] = []
    for raw_line in value.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip(" -")
        if not line or line.startswith(("包名：", "包名:")):
            continue
        candidates.append(line)
    reason = next(
        (line for line in candidates if ACTION_ISSUE_RE.search(line)),
        candidates[0] if candidates else "动作适配异常，需要人工确认",
    )
    package_name = str(package_name or "").strip()
    if package_name and reason.startswith(package_name):
        reason = reason[len(package_name):].lstrip(" ：:")
    else:
        # Operators occasionally write a shorter/legacy package identifier in
        # the action comment. Keep it as the display package, but do not repeat
        # it inside the reason text.
        reason = ACTION_PACKAGE_PREFIX_RE.sub("", reason, count=1)
    return reason.replace("跳过适配", "暂不适配").rstrip("。 ")


def action_issue_package_name(text: str, fallback: str) -> str:
    """Prefer an explicit package prefix from the action issue comment."""
    value = AUTOMATION_MARKER_RE.sub("", str(text or "").strip())
    for raw_line in value.splitlines():
        match = ACTION_PACKAGE_PREFIX_RE.match(raw_line.strip())
        if match:
            return match.group(1)
    return str(fallback or "").strip()


def classify_issue_reason(reason: str) -> str:
    """Return one exclusive reason category for a terminal issue comment."""
    value = str(reason or "")
    for key, _label, pattern in ISSUE_REASON_RULES:
        if pattern.search(value):
            return key
    return "other"


def summarize_issue_reasons(
    issues: list[dict[str, str]], state: str
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    labels = dict(ISSUE_REASON_LABELS)
    for item in issues:
        if item.get("state") != state:
            continue
        reason = item.get("reason", "")
        key = classify_issue_reason(reason)
        if key == "other":
            # Unknown wording should still be visible in the summary instead
            # of disappearing into an unhelpful "其他原因" bucket.
            label = re.sub(
                r"[，,。;；]?\s*(?:暂不适配|不适配|加黑)\s*$",
                "",
                str(reason or "").strip(),
            ).strip(" ，,。;；") or "需人工确认"
            key = f"other:{label}"
            labels[key] = label
        counts[key] = counts.get(key, 0) + 1
    ordered_keys = [key for key, _label, _pattern in ISSUE_REASON_RULES]
    ordered_keys.extend(key for key in counts if key.startswith("other:"))
    # Largest categories first; preserve the existing order for equal counts.
    ordered_keys.sort(key=lambda key: -counts.get(key, 0))
    return [
        {"key": key, "label": labels[key], "count": counts[key]}
        for key in ordered_keys
        if counts.get(key)
    ]


def _format_issue_state_summary(
    issues: list[dict[str, str]], state: str, state_label: str
) -> str:
    count = sum(item.get("state") == state for item in issues)
    text = f"{count}个{state_label}"
    categories = summarize_issue_reasons(issues, state)
    if categories:
        text += "，其中" + "、".join(
            f"{item['count']}个{item['label']}" for item in categories
        )
    return text


def classify_task_comments(
    package_name: str,
    comments: list[DailyComment],
) -> dict[str, str]:
    """Use the last relevant comment as the task's terminal daily state."""
    aggregation_state = ""
    aggregation_reason = ""
    action_state = ""
    action_reason = ""
    action_package_name = ""
    for comment in comments:
        raw_text = comment.text
        marker = AUTOMATION_CODE_RE.match(raw_text.strip())
        if (marker and marker.group(1).upper().startswith("PRECHECK_BLACKLIST_")) or re.match(
            r"^(?:加黑部分生效|加黑同步待确认|后台同步待确认)[，：:]", raw_text.strip()
        ):
            # A backend verification update cannot replace the business reason.
            continue
        text = _business_comment_text(raw_text)
        # The last action-specific conclusion of the day wins. This lets a
        # later successful manual retry supersede an earlier automation error,
        # and vice versa.
        if ACTION_ISSUE_RE.search(text):
            action_state = "issue"
            action_reason = concise_action_issue_reason(text, package_name)
            action_package_name = action_issue_package_name(text, package_name)
        elif ACTION_SUCCESS_RE.search(text):
            action_state = "success"
            action_reason = ""
            action_package_name = ""
        if (
            "NO_ADS_OR_IAP" in text
            and ("不加黑" in text or "不能据此加黑" in text)
        ):
            # A correction comment supersedes an earlier legacy blacklist.
            aggregation_state = ""
            aggregation_reason = ""
            continue
        automation_match = AUTOMATION_CODE_RE.match(text.strip())
        code = automation_match.group(1).upper() if automation_match else ''
        if aggregation_state in {'success', 'partial_success'}:
            if code in PARAMETER_REVIEW_CODES:
                continue
            if code == 'RECHECK_REQUESTED':
                aggregation_state = aggregation_reason = ''
                continue
        if aggregation_reason == PACKAGE_DELISTED_STATUS:
            if code == 'RECHECK_REQUESTED':
                aggregation_state = aggregation_reason = ''
                continue
            if code not in {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'} and (
                automation_match or not (AGGREGATION_SUCCESS_RE.search(text) or _has_explicit_blacklist_marker(text))
            ):
                continue
        if FOREGROUND_PRECHECK_RE.match(text):
            reason = specific_review_status('APP_FOREGROUND_NOT_CONFIRMED', text)
            if reason != '页面检查已取消' and aggregation_state in {'', 'review'}:
                aggregation_state = 'review'
                aggregation_reason = reason + '，需人工检查'
            continue
        if automation_match:
            if code == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS':
                aggregation_state = 'partial_success'
                aggregation_reason = '；'.join(line.strip() for line in text.splitlines()
                    if line.strip().startswith(('插屏广告：', '激励视频：')))
                continue
            if code == 'AGGREGATION_REPLAY_SUCCESS':
                aggregation_state = 'success'
                aggregation_reason = ''
                continue
            if is_backend_package_missing(code, text):
                code = BACKEND_PACKAGE_NOT_FOUND
            if code in SPECIFIC_REVIEW_CODES:
                aggregation_state = 'review'
                aggregation_reason = specific_review_status(code, text) + '，需人工检查'
                continue
            if code == "AGGREGATION_RESULT_INCOMPLETE" and re.search(r"聚合(?:平台)?(?:证据|结果|判断)?冲突", AUTOMATION_MARKER_RE.sub("", text).strip().splitlines()[0]):
                aggregation_state = "review"
                aggregation_reason = "聚合平台证据冲突，待复检确认"
                continue
            if code in {"AD_IDS_EMPTY", "AGGREGATION_RESULT_INCOMPLETE"} and "video/inter" in text:
                aggregation_state = "review"
                aggregation_reason = "未提取到真实聚合广告位，待确认"
                continue
            if code == "AGGREGATION_RESULT_INCOMPLETE":
                aggregation_state = "review"
                aggregation_reason = "聚合参数识别不完整，待人工检查"
                continue
            if (code in REVIEW_AUTOMATION_CODES and not (code in {"AGGREGATION_TYPE_EMPTY", "AD_IDS_EMPTY"}
                    and _is_aggregation_issue(text))):
                aggregation_state = "review"
                aggregation_reason = {
                    "MANUAL_CHECK_REQUIRED": "检测现象已备注，待人工检查",
                    "AGGREGATION_TYPE_EMPTY": "聚合类型未识别，待人工检查",
                    "AD_IDS_EMPTY": "广告ID未识别，待人工检查",
                    "REPLAY_NOT_TRIGGERED": "广告未触发，待人工验证",
                    "REPLAY_UNVERIFIED": "广告展示未验证，待复测",
                    "INFERRED_REPLAY_UNVERIFIED": "聚合推断未验证，待人工复检",
                    "MAX_INFERRED_REPLAY_UNVERIFIED": "MAX推断未验证，待人工复检",
                    "REPLAY_ENVIRONMENT_REVIEW": "回放环境异常，待复检",
                    "DETECTION_SDK_ENVIRONMENT_REVIEW": "广告SDK环境异常，待人工检查",
                    "DETECTION_LOG_INCOMPLETE": "日志未采集完整，需重新检测",
                    "DETECTION_SUPPLEMENT_FAILED": "设备参数补查失败，需重新检测",
                    "DETECTION_REPORT_INCOMPLETE": "检测器未输出完整报告，需重新检测",
                    "PRECHECK_TASK_EXCEPTION": "预检程序异常，待人工检查",
                    "TOOL_EXECUTION_ERROR": "工具执行异常，需检查日志后重试",
                    "AUTOMATION_FAILED": "工具执行异常，需检查日志后重试",
                }[code]
                continue
            structured_reason = STRUCTURED_AUTOMATION_ISSUES.get(code)
            if structured_reason:
                aggregation_state = "not_adapted"
                aggregation_reason = structured_reason
        if (not automation_match and AGGREGATION_CONTEXT_RE.search(text)
                and re.search(r'待人工(?:验证|检查|确认)|需要人工(?:检查|确认|验证)', text)
                and not _is_aggregation_issue(text) and not AGGREGATION_SUCCESS_RE.search(text)
                and not ("动作适配" in text and "聚合" not in text)):
            aggregation_state = "review"
            aggregation_reason = "检测现象待人工检查"
            continue
        if AGGREGATION_SUCCESS_RE.search(text):
            aggregation_state = "success"
            aggregation_reason = ""
        if _is_aggregation_issue(text):
            aggregation_state = (
                "blacklist"
                if _has_explicit_blacklist_marker(text) and "全网无包" not in text
                else "not_adapted"
            )
            aggregation_reason = concise_issue_reason(text, package_name)
    return {
        "aggregation_state": aggregation_state,
        "aggregation_reason": aggregation_reason,
        "action_success": "1" if action_state == "success" else "",
        "action_issue": action_reason if action_state == "issue" else "",
        "action_package_name": (
            action_package_name if action_state == "issue" else ""
        ),
    }


def render_daily_summary(
    target_date: date,
    aggregation_success: list[str],
    issues: list[dict[str, str]],
    action_success: list[str],
    action_issues: list[dict[str, str]] | None = None,
    *,
    reviews: list[dict[str, str]] | None = None,
    partial_successes: list[dict[str, str]] | None = None,
) -> str:
    action_issues = action_issues or []
    aggregation_success = list(dict.fromkeys(p.strip() for p in aggregation_success if p and p.strip()))
    action_success = list(dict.fromkeys(p.strip() for p in action_success if p and p.strip()))
    latest = {item['package_name']: item for item in issues if item.get('package_name')}
    issues = [item for item in latest.values() if item.get('state') in {'not_adapted', 'blacklist'}]
    not_adapted_summary = _format_issue_state_summary(
        issues, "not_adapted", "暂不适配"
    )
    blacklist_summary = _format_issue_state_summary(issues, "blacklist", "加黑")
    lines = [
        f"【{target_date.month}.{target_date.day}】",
        (f"{len(aggregation_success)}个{FULL_REPLAY_LABEL}" if partial_successes
         else f"完成{len(aggregation_success)}个聚合适配"),
        *aggregation_success,
    ]
    if partial_successes:
        lines.extend(["", f"{len(partial_successes)}个{PARTIAL_REPLAY_LABEL}"])
        lines.extend(f"{item['package_name']}：{item['reason']}" if item['reason'] else item['package_name']
                     for item in partial_successes)
    lines.extend([
        "",
        (
            f"{len(issues)}个聚合适配问题:"
            f"{not_adapted_summary}；{blacklist_summary}"
        ),
        "",
    ])
    lines.extend(
        f"{item['package_name']}：{item['reason']}" for item in issues
    )
    if reviews:
        lines.extend(["", f"{len(reviews)}个待人工检查"])
        lines.extend(f"{item['package_name']}：{item['reason']}" for item in reviews)
    lines.extend(
        [
            "",
            "",
            f"完成{len(action_success)}个动作适配",
            *action_success,
        ]
    )
    if action_issues:
        lines.extend(
            [
                "",
                "",
                f"{len(action_issues)}个动作适配问题",
                *(
                    f"{item['package_name']}{item['reason']}"
                    for item in action_issues
                ),
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def _daily_asana_section(client, project_gid: str, target_date: date) -> tuple[str, str]:
    _, section_name = generate_target_dates(target_date)
    sections = client.sections.get_sections_for_project(str(project_gid or "").strip())
    section = next(
        (
            item
            for item in sections
            if str(item.get("name") or "").strip() == section_name
        ),
        None,
    )
    if section is None:
        raise ValueError(f"Asana 中没有找到 {section_name} 分组")
    return section_name, str(section.get("gid") or "")


def generate_daily_asana_summary(client, project_gid: str, target_date: date) -> dict:
    """Read one date section and produce the configured text summary."""
    section_name, section_gid = _daily_asana_section(client, project_gid, target_date)
    tasks = client.tasks.get_tasks_for_section(
        section_gid,
        opt_fields=["gid", "name", "notes", "completed", "permalink_url"],
    )
    aggregation_success: list[str] = []
    partial_successes = []
    action_success: list[str] = []
    action_issues: list[dict[str, str]] = []
    issues: list[dict[str, str]] = []
    scanned_comments = 0
    package_comments = {}
    skipped_task_gids = []
    reviews = []
    for raw_task in tasks:
        task = parse_asana_precheck_task(raw_task)
        stories = client.stories.get_stories_for_task(
            task.gid, opt_fields=["text", "resource_subtype", "type", "created_at"])
        comments = comments_for_date(stories, target_date)
        scanned_comments += len(comments)
        if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', task.package_name or ''):
            skipped_task_gids.append(task.gid)
            continue
        package_comments.setdefault(task.package_name, []).extend(comments)
    for package_name, comments in package_comments.items():
        comments.sort(key=lambda item: item.created_at)
        result = classify_task_comments(package_name, comments)
        if result["aggregation_state"] == "success":
            aggregation_success.append(package_name)
        elif result["aggregation_state"] == "partial_success":
            partial_successes.append({"package_name": package_name, "reason": result["aggregation_reason"]})
        elif result["aggregation_state"] in {"not_adapted", "blacklist"}:
            issues.append(
                {
                    "package_name": package_name,
                    "state": result["aggregation_state"],
                    "reason": result["aggregation_reason"],
                }
            )
        elif result["aggregation_state"] == "review":
            reviews.append({"package_name": package_name, "reason": result["aggregation_reason"]})
        if result["action_success"]:
            action_success.append(package_name)
        elif result["action_issue"]:
            action_issues.append(
                {
                    "package_name": (
                        result["action_package_name"] or package_name
                    ),
                    "reason": result["action_issue"],
                }
            )

    return {
        "ok": True,
        "section_name": section_name,
        "task_count": len(tasks),
        "comment_count": scanned_comments,
        "aggregation_success_count": len(aggregation_success),
        "aggregation_partial_success_count": len(partial_successes),
        "issue_count": len(issues),
        "not_adapted_count": sum(item["state"] == "not_adapted" for item in issues),
        "blacklist_count": sum(item["state"] == "blacklist" for item in issues),
        "review_count": len(reviews),
        "review_tasks": reviews,
        "skipped_task_gids": skipped_task_gids,
        "not_adapted_categories": summarize_issue_reasons(
            issues, "not_adapted"
        ),
        "blacklist_categories": summarize_issue_reasons(issues, "blacklist"),
        "action_success_count": len(action_success),
        "action_issue_count": len(action_issues),
        "text": render_daily_summary(
            target_date,
            aggregation_success,
            issues,
            action_success,
            action_issues,
            reviews=reviews,
            partial_successes=partial_successes,
        ),
    }


PANDA_MENTION_RE = re.compile(r"(?<![\w.@-])@panda(?![A-Za-z0-9_.-])", re.I | re.ASCII)
PANDA_ISSUE_RE = re.compile(
    r"失败|异常|报错|闪退|卡死|黑屏|无法|不能|未成功|未通过|不通过|无反应|"
    r"未触发|未展示|未找到|缺失|待(?:排查|复检|复测|确认)|需(?:要)?(?:排查|人工检查)",
)
RESOLVED_ISSUE_RE = re.compile(r"已(?:解决|修复|恢复正常)(?!吗)|(?:问题|故障|异常)(?:解决|修复)(?=[，。,.\s]|$)")
PANDA_REQUEST_RE = re.compile(
    r"(?:(?:请|麻烦|辛苦)?(?:帮忙|帮我)?(?:看(?:下|一下|看)|"
    r"(?:确认|排查|复查|跟进|处理)(?:下|一下)?)(?:这个问题|这个|问题)?[吧哈哦]?)?"
)
PANDA_LOOKBACK_COMMENTS = 3
PANDA_RETEST_PASSED_RE = re.compile(r"(?:复测|复检|重测)(?:已)?(?:通过|成功|正常)")
NEGATED_ISSUE_RE = re.compile(r"(?:没有|未发现|无)(?:问题|故障|异常|报错|闪退|失败)")


def _panda_mention(story: dict) -> tuple[bool, str]:
    """Return the Panda tag status and the displayed text."""
    html_text = story.get("html_text")
    if html_text:
        try:
            body = ElementTree.fromstring(html_text)
        except ElementTree.ParseError:
            pass
        else:
            tagged = any(
                "".join(link.itertext()).strip().lower() in {"@panda", "panda"}
                for link in body.iterfind('.//a[@data-asana-type="user"]')
            )
            display_text = "".join(body.itertext()).strip(" \t\n\r，,。:：")
            return tagged, display_text
    text = str(story.get("text") or "").strip(" \t\n\r，,。:：")
    return bool(PANDA_MENTION_RE.search(text)), text


def _panda_issue_reason(text: str, package_name: str) -> str:
    text = PANDA_MENTION_RE.sub("", text)
    text = URL_RE.sub("", text).strip(" \t\n\r，,。:：")
    if not text or RESOLVED_ISSUE_RE.search(text):
        return ""
    outcome = classify_task_comments(package_name, [DailyComment(text)])
    passed = outcome["aggregation_state"] in {"success", "partial_success"}
    reason = outcome["action_issue"] or ("" if passed else outcome["aggregation_reason"])
    if not reason and not (passed or outcome["action_success"]):
        issue_line = next((line for line in _business_comment_text(text).splitlines()
                           if PANDA_ISSUE_RE.search(NEGATED_ISSUE_RE.sub("", line))), "")
        if issue_line:
            reason = concise_issue_reason(issue_line, package_name)
    return re.sub(r"(?<=暂不适配)[，,。 ]+(?:还)?(?:需|需要)(?:进一步)?排查$", "", reason).rstrip("，,。 ")


def _panda_issue_entry(stories, task, raw_task, project_gid, target_date):
    comments = sorted(
        (story for story in stories
         if (story.get("resource_subtype") or story.get("type")) in {"comment_added", "comment"}
         and _comment_local_date(story.get("created_at")) == target_date),
        key=lambda story: story["created_at"],
    )
    request_index = None
    for index in range(len(comments) - 1, -1, -1):
        issue = comments[index]
        tagged, display_text = _panda_mention(issue)
        if RESOLVED_ISSUE_RE.search(display_text) or PANDA_RETEST_PASSED_RE.search(display_text):
            break
        reason = _panda_issue_reason(display_text, task.package_name)
        if not reason:
            if AGGREGATION_SUCCESS_RE.search(display_text) or ACTION_SUCCESS_RE.search(display_text):
                break
            if tagged:
                request = re.sub(r"[\s，,。:：!！?？]", "", PANDA_MENTION_RE.sub("", display_text))
                if request.lower() == "panda" or PANDA_REQUEST_RE.fullmatch(request):
                    request_index = index
            continue
        near_request = request_index is not None and request_index - index <= PANDA_LOOKBACK_COMMENTS
        if not tagged and not near_request:
            continue
        owner = (raw_task.get("assignee") or issue.get("created_by") or {}).get("name")
        owner = " ".join((owner or "未分配").lower().split())
        title = " ".join((raw_task.get("name") or "").split())
        task_url = f"https://app.asana.com/0/{project_gid}/{task.gid}"
        story_gid = issue.get("gid")
        url = f"{task_url}/{story_gid}/f" if story_gid else raw_task.get("permalink_url") or task_url
        return f"{target_date.month}.{target_date.day} {owner} {task.package_name}{title} {reason}\n\n{url}"
    return ""


def generate_daily_asana_panda_issues(client, project_gid: str, target_date: date, *, previous: dict | None = None) -> dict:
    """Read Panda-tagged issues, retrying only failed task reads when given the previous result."""
    project_gid = project_gid.strip()
    if previous is not None:
        if (previous["project_gid"], previous["target_date"]) != (project_gid, target_date):
            raise ValueError("重试日期和项目须与上次读取一致")
        section_name = previous["section_name"]
        task_count = previous["task_count"]
        tasks = previous["failed_tasks"]
        task_entries = previous["task_entries"].copy()
    else:
        section_name, section_gid = _daily_asana_section(client, project_gid, target_date)
        tasks = list(client.tasks.get_tasks_for_section(
            section_gid, opt_fields=["gid", "name", "notes", "assignee.name", "permalink_url"],
        ))
        task_count = len(tasks)
        task_entries = {}

    failed_tasks = []
    for raw_task in tasks:
        task = parse_asana_precheck_task(raw_task)
        if not task.gid or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", task.package_name):
            continue
        task_entries[task.gid] = ""
        try:
            stories = list(client.stories.get_stories_for_task(
                task.gid, opt_fields=["gid", "text", "html_text", "resource_subtype", "type",
                                      "created_at", "created_by.name"],
            ))
        except Exception:
            failed_tasks.append(raw_task)
            continue
        task_entries[task.gid] = _panda_issue_entry(stories, task, raw_task, project_gid, target_date)

    entries = [entry for entry in task_entries.values() if entry]
    return {
        "project_gid": project_gid,
        "target_date": target_date,
        "section_name": section_name,
        "task_count": task_count,
        "read_count": len(task_entries) - len(failed_tasks),
        "failed_tasks": failed_tasks,
        "task_entries": task_entries,
        "issue_count": len(entries),
        "text": "\n\n".join(entries),
    }
