"""
main.py — Google Sheets → Asana 幂等同步

将 Google Sheets 中满足条件的数据（聚合适配=rain，完成时间=当天）
同步到 Asana 项目任务中，具备幂等性。

架构分层：
  1. 纯逻辑层（无 IO）：generate_target_dates / filter_packages / compute_diff
  2. API 交互层（有 IO）：get_sheet_data / find_or_create_section /
     find_matching_adaptation_parent_task / create_tasks_for_packages
  3. 编排层：sync_packages（依赖注入，便于测试）

运行方式：
  python3 main.py
"""

import os
import sys
import json
import time
import re
import urllib.parse
import calendar
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Optional

# Keep ``python3 main.py`` from auto_asana/ working with shared tool helpers.
if not __package__:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from automation_errors import (PARAMETER_REVIEW_CODES, TOOL_ERROR_CODES, execution_error_status, is_execution_error_status,
    SPECIFIC_REVIEW_CODES, SPECIFIC_REVIEW_STATUSES, specific_review_status, is_specific_review_status,
    BACKEND_PACKAGE_NOT_FOUND, PACKAGE_DELISTED_STATUS, is_backend_package_missing)
from replay_reporting import PARTIAL_REPLAY_LABEL
from backend_origin import backend_origin_headers

import requests as http_requests

# ═══════════════════════════════════════════════════════════════
# 默认配置（敏感凭证仅从环境变量读取）
# ═══════════════════════════════════════════════════════════════

SHEET_ID = os.getenv("APK_TOOL_SHEET_ID", "")
SHEET_NAME = os.getenv("APK_TOOL_SHEET_NAME", "")                    # 目标工作表名称
PROJECT_GID = os.getenv("APK_TOOL_PROJECT_GID", "")            # Asana 项目 GID
WORKSPACE_GID = os.getenv("APK_TOOL_WORKSPACE_GID", "")          # Asana 工作区 GID
SA_FILE = os.getenv("APK_TOOL_SA_FILE", "")
ASANA_PAT = os.getenv("ASANA_PAT", "")
PROXY_URL = "http://127.0.0.1:7897"         # Clash 代理地址
PARENT_TASK_GID = os.getenv("APK_TOOL_PARENT_TASK_GID", "")         # 父任务 GID（新建任务将作为其子任务）
GS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
CP_ADAPT_LIST_URL = os.getenv("CP_ADAPT_LIST_URL", "")
CP_ADAPT_TOKEN = os.getenv("CP_ADAPT_TOKEN", "")


# ═══════════════════════════════════════════════════════════════
# 数据结构
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class PackageRow:
    """Google Sheets 中符合筛选条件的一行包名数据。"""

    package_name: str
    row_number: int
    task_link: str
    up2_appid: str = ""
    gp_link: str = ""


@dataclass(frozen=True)
class AsanaTaskInfo:
    """Asana 任务名称、GID 与可访问链接。"""

    name: str
    gid: str
    link: str
    notes: str = ""


@dataclass(frozen=True)
class AsanaDateParent:
    """A dated CP adaptation parent task verified against Asana."""

    gid: str
    name: str
    start_date: date
    end_date: date


@dataclass(frozen=True)
class SheetCellUpdate:
    """Google Sheets 单个单元格更新计划。"""

    row_number: int
    column_index: int
    range_name: str
    value: str


@dataclass(frozen=True)
class SheetRowUpdate:
    """Google Sheets 单行更新计划。"""

    row_number: int
    range_name: str
    values: list[str]
    is_new: bool = False


@dataclass(frozen=True)
class AsanaPrecheckTask:
    """A task from today's Asana section prepared for Play Store precheck."""

    gid: str
    name: str
    package_name: str
    up2_appid: str
    gp_link: str
    notes: str = ""
    completed: bool = False
    permalink_url: str = ""
    workflow_status: str = ""
    workflow_terminal: bool = False
    precheck_status: str = ""
    aggregation_detection_status: str = ""
    backend_submission_status: str = ""
    interstitial_replay_status: str = ""
    rewarded_replay_status: str = ""
    action_adaptation_status: str = ""
    final_business_status: str = ""


@dataclass(frozen=True)
class WorkflowStageStatuses:
    """Independent workflow stages reconstructed from Asana comments."""

    workflow_status: str = ""
    terminal: bool = False
    precheck_status: str = ""
    aggregation_detection_status: str = ""
    backend_submission_status: str = ""
    interstitial_replay_status: str = ""
    rewarded_replay_status: str = ""
    action_adaptation_status: str = ""
    final_business_status: str = ""


_PRECHECK_COMMENT_CODE_RE = re.compile(
    r"【APK Tool 页面预检：([A-Z0-9_]+)】", re.I
)
_AUTOMATION_COMMENT_CODE_RE = re.compile(
    r"【APK Tool 自动化适配：([A-Z0-9_]+)】", re.I
)

_PRECHECK_CODE_STATUSES = {
    "GOOGLE_NO_PACKAGE": "google无包",
    "ALL_NETWORK_NO_PACKAGE": "全网无包",
    "APKCOMBO_AVAILABLE": "APKCombo有包",
    "APKCOMBO_CHECK_FAILED": "APKCombo待确认",
    "APKPURE_AVAILABLE": "APKPure待确认",
    "APKPURE_CHECK_FAILED": "APKPure待确认",
    "THIRD_PARTY_DOWNLOAD": "第三方下载待确认",
    "THIRD_PARTY_CHECK_FAILED": "第三方下载待确认",
    "IAP_ONLY": "已加黑",
    "JAPANESE_PACKAGE": "已加黑",
    "GOOGLE_LOGIN_REQUIRED": "已加黑",
    "GOOGLE_LOGIN_REVIEW": "Google登录待人工确认",
    "LOGIN_ENTRY_REVIEW": "登录入口待复检",
    "NO_ADS_OR_IAP": "待处理",
    "DEVICE_UNSUPPORTED": "设备不支持",
    "COUNTRY_UNSUPPORTED": "地区不支持",
    # Historical automatic install failures should be retried through the new
    # APKCombo browser-download path instead of becoming permanent terminal rows.
    "INSTALL_FAILED": "APKCombo有包",
    "APP_CRASHED": "包体闪退",
    "G99_APP_CRASHED": "包体闪退",
    "APP_EXITED": "启动待复检",
    "LAUNCH_FAILED": "启动失败",
    "APP_FOREGROUND_NOT_CONFIRMED": "页面检查原因未记录",
    "UNKNOWN": "待人工检查",
}

_AUTOMATION_CODE_STATUSES = {
    "ALL_NETWORK_NO_PACKAGE": "全网无包",
    "GOOGLE_LOGIN_REVIEW": "Google登录待人工确认",
    "ASANA_BLACKLIST_CHECK_FAILED": "加黑状态待核验",
    "THIRD_PARTY_CHECK_FAILED": "第三方下载待确认",
    "APKPURE_CHECK_FAILED": "APKPure待确认",
    "RECHECK_REQUESTED": "待处理",
    "MANUAL_CHECK_REQUIRED": "参数待确认",
    "AGGREGATION_REPLAY_SUCCESS": "聚合适配成功",
    "AGGREGATION_REPLAY_PARTIAL_SUCCESS": "聚合适配成功",
    "NON_GAME_AGGREGATION_EMPTY": "非游戏参数为空",
    "AGGREGATION_TYPE_EMPTY_NOT_ADAPTED": "聚合类型识别为空，暂不适配",
    "UNSUPPORTED_ATTRIBUTION": "其他归因",
    "UNSUPPORTED_AGGREGATION": "TradPlus暂不适配",
    "TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED": "TradPlus聚合未识别出聚合广告id，暂不适配",
    "SUSPECTED_WHITE_PACKAGE": "疑似白包，暂不适配",
    "SUSPECTED_WHITE_PACKAGE_REVIEW": "疑似白包，暂不适配",
    "INFERRED_REPLAY_UNVERIFIED": "聚合推断待复检",
    "MAX_INFERRED_REPLAY_UNVERIFIED": "MAX推断待复检",
    "REPLAY_ENVIRONMENT_REVIEW": "回放环境待复检",
    "LOGCAT_ENDED": "回放环境待复检",
    "APP_RUNTIME_INJECTION_FAILED": "回放环境待复检",
    "SDK_INITIALIZATION_NOT_READY": "初始化待复检",
    "DETECTION_SDK_ENVIRONMENT_REVIEW": "SDK环境待复检",
    "ADMOB_MODULE_ISOLATION": "回放环境待复检",
    "ADMOB_MODULE_LOAD_FAILED": "回放环境待复检",
    "ADMOB_COMPAT_RESTORE_FAILED": "回放环境待复检",
    "ADMOB_COMPAT_VERIFIED_REVIEW": "回放环境待复检",
    "ADMOB_COMPAT_UNVERIFIED_REVIEW": "回放环境待复检",
    "REPLAY_EXCEPTION": "回放环境待复检",
    "AGGREGATION_TYPE_EMPTY": "参数待确认",
    "AGGREGATION_RESULT_INCOMPLETE": "参数待确认",
    "AF_KEY_EMPTY": "af_key为空",
    "APPLOVIN_SDK_KEY_EMPTY": "AppLovin SDK Key为空，暂不适配",
    "AD_IDS_EMPTY": "参数待确认",
    "BACKEND_VALIDATION_FAILED": "参数待确认",
    "BACKEND_SUBMIT_FAILED": "后台提交失败",
    "BACKEND_PROTECTION_FAILED": "后台保护检查未通过",
    BACKEND_PACKAGE_NOT_FOUND: PACKAGE_DELISTED_STATUS,
    "BACKEND_SUBMIT_TIMEOUT": "后台提交失败",
    "BACKEND_READBACK_NOT_FOUND": "后台回读待确认",
    "BACKEND_READBACK_MISMATCH": "后台回读待确认",
    "BACKEND_READBACK_PAGINATION_FAILED": "后台回读待确认",
    "BACKEND_READBACK_TIMEOUT": "后台回读待确认",
    "BACKEND_READBACK_FAILED": "后台回读待确认",
    "BACKEND_READBACK_REJECTED": "后台回读待确认",
    "BACKEND_CACHE_CLEAR_TIMEOUT": "缓存清除失败",
    "BACKEND_CACHE_CLEAR_FAILED": "缓存清除失败",
    "BACKEND_CACHE_CLEAR_REJECTED": "缓存清除失败",
    "BACKEND_CLEAR_CACHE_PENDING": "后台缓存待同步",
    "PRECHECK_BLACKLIST_VALIDATION_FAILED": "加黑提交失败",
    "PRECHECK_BLACKLIST_LOOKUP_TIMEOUT": "加黑提交失败",
    "PRECHECK_BLACKLIST_LOOKUP_FAILED": "加黑提交失败",
    "PRECHECK_BLACKLIST_RECORD_NOT_FOUND": "加黑提交失败",
    "PRECHECK_BLACKLIST_SUBMIT_TIMEOUT": "加黑提交失败",
    "PRECHECK_BLACKLIST_SUBMIT_FAILED": "加黑提交失败",
    "PRECHECK_BLACKLIST_SUBMIT_REJECTED": "加黑提交失败",
    "PRECHECK_BLACKLIST_CACHE_TIMEOUT": "加黑缓存刷新失败",
    "PRECHECK_BLACKLIST_CACHE_FAILED": "加黑缓存刷新失败",
    "PRECHECK_BLACKLIST_CACHE_REJECTED": "加黑缓存刷新失败",
    "PRECHECK_BLACKLIST_READBACK_FAILED": "加黑回读失败",
    "PRECHECK_BLACKLIST_PARTIAL": "加黑部分生效待确认",
    "AD_REPLAY_FAILED": "回放失败",
    "REPLAY_TIMEOUT": "回放失败",
    "REPLAY_NOT_TRIGGERED": "广告未触发待验证",
    "REPLAY_UNVERIFIED": "广告展示待验证",
    "APP_CRASHED": "包体闪退",
    "G99_APP_CRASHED": "包体闪退",
    # A missing process without target-specific crash evidence is reviewable;
    # do not turn a clean exit or an instrumentation failure into a terminal
    # package crash.
    "APP_EXITED_DURING_AUTOMATION": "启动待复检",
    "AGGREGATION_RESTART_FAILED": "启动待复检",
    "APP_LAUNCH_NOT_CONFIRMED": "启动失败",
    "APP_FOREGROUND_NOT_CONFIRMED": "页面检查原因未记录",
    "PRECHECK_TASK_EXCEPTION": "预检程序异常",
    "DETECTION_RETRY_CHANGED": "两轮检测结果不一致",
    "DETECTION_STAGE_TIMEOUT": "检测超时待复检",
    "INJECTION_NETWORK_REVIEW": "注入网络异常待复检",
    "APP_LAUNCH_ENTRY_REVIEW": "启动入口待复检",
    "DETECTION_LOG_INCOMPLETE": "日志采集异常",
    "DETECTION_SUPPLEMENT_FAILED": "参数补查失败",
    "DETECTION_REPORT_INCOMPLETE": "参数提取异常",
    "APP_LICENSE_CHECK_FAILED": "启动待复检",
    "NETWORK_BLOCKING_DIALOG": "网络异常，暂不适配",
    "AUTOMATION_FAILED": "工具执行异常",
    "TOOL_EXECUTION_ERROR": "工具执行异常",
    "AUTOMATION_PREPARE_FAILED": "参数提取异常",
}

def backend_cache_pending_status(message=""):
    """Keep the explicit business decision separate from its unfinished sync."""
    reason = next((line.strip() for line in str(message or '').splitlines()
                   if line.strip() and not line.strip().startswith('【APK Tool')), '')
    if reason == '疑似白包，暂不适配':
        return '疑似白包，暂不适配（后台缓存待同步）'
    return '后台缓存待同步'


def automation_failure_status(code, message=""):
    """Use the same concrete status for live results and restored comments."""
    code = str(code or "").strip().upper()
    if is_backend_package_missing(code, message):
        return PACKAGE_DELISTED_STATUS
    if code == 'BACKEND_PROTECTION_FAILED' and re.search(
        r'(?m)^后台数据保护检查未通过，未写入：本次缺少后台已有参数，停止覆盖：manual_applovin_sdk_key\s*$',
        str(message or ''),
    ):
        return _AUTOMATION_CODE_STATUSES['APPLOVIN_SDK_KEY_EMPTY']
    if code == 'BACKEND_CLEAR_CACHE_PENDING':
        return backend_cache_pending_status(message)
    if code in SPECIFIC_REVIEW_CODES:
        return specific_review_status(code, message)
    if code in TOOL_ERROR_CODES or code not in _AUTOMATION_CODE_STATUSES:
        return execution_error_status(message)
    return _AUTOMATION_CODE_STATUSES[code]


_REPROCESSABLE_PRECHECK_STATUSES = frozenset({"待人工检查"})


def _non_game_empty_status(text: str) -> str:
    if "聚合类型识别为空" in text:
        return "聚合类型识别为空，暂不适配"
    if "聚合id识别为空" in text:
        return "聚合id识别为空"
    return "非游戏参数为空"


def _without_no_package_blacklist_sync(stories):
    """Ignore historical blacklist sync side effects of a no-package decision.

    Keep real business decisions and operator blacklists; this changes local
    reconstruction only, never edits comments or restores backend switches.
    """
    ordered = sorted(enumerate(stories or []),
                     key=lambda item: (str(item[1].get("created_at") or ""), item[0]))
    no_package = False
    kept = []
    for _, story in ordered:
        if (story.get("resource_subtype") not in {None, "", "comment_added"}
                or story.get("type") not in {None, "", "comment", "system"}):
            kept.append(story)
            continue
        text = str(story.get("text") or "")
        precheck = _PRECHECK_COMMENT_CODE_RE.search(text)
        automation = _AUTOMATION_COMMENT_CODE_RE.search(text)
        if precheck:
            no_package = precheck[1].upper() == "ALL_NETWORK_NO_PACKAGE"
        elif automation:
            code = automation[1].upper()
            if code.startswith("PRECHECK_BLACKLIST_") and no_package:
                continue
            if not code.startswith("PRECHECK_BLACKLIST_"):
                no_package = code == "ALL_NETWORK_NO_PACKAGE"
        elif ("加黑" in text or "黑名单" in text) and not re.search(
                r"(?:不|未|无需|不能|不要|避免).{0,6}加黑", text):
            no_package = False
        kept.append(story)
    return kept


_MANUAL_AGGREGATION_RESULT_RE = re.compile(
    r"聚合(?:广告)?(?P<stage>适配|回放|测试)?(?:验证)?"
    r"(?:结果|状态|本轮|已经|已|确认|复测|验证|为|是|[:：])*"
    r"(?P<result>未能通过|未通过|不通过|未成功|不成功|未完成|失败|通过|成功|完成)"
)
_UNCERTAIN_AGGREGATION_PREFIX_RE = re.compile(
    r"(?:未确认|尚未确认|还没确认|未验证|无法确认|不能确认|不能认定|不代表|不算|不是|"
    r"不确定|待确认|待验证|需确认|需要确认|请确认|请核实|是否|如果|若|希望|预计|预期)[:：]?$"
)


def _manual_aggregation_result(text: str) -> str:
    """Match an explicit aggregation outcome within a comment clause."""
    for raw_clause in reversed(re.split(r"[，,。；;！!\n]", text)):
        clause = "".join(raw_clause.split())
        if "？" in clause or "?" in clause:
            continue
        for match in reversed(list(_MANUAL_AGGREGATION_RESULT_RE.finditer(clause))):
            if (_UNCERTAIN_AGGREGATION_PREFIX_RE.search(clause[:match.start()])
                    or clause[match.end():].startswith(("与否", "吗", "么", "后再", "后才", "后就"))):
                continue
            if match["result"] not in {"通过", "成功", "完成"}:
                return "failed"
            return "replay_passed" if match["stage"] == "回放" else "passed"
    return ""


def _classify_precheck_workflow_status_compact(
    stories: list[dict[str, Any]],
) -> tuple[str, bool]:
    """Return the latest business status recorded in Asana comments.

    All recognized decisions are terminal for automatic precheck: an operator
    can still select and run one task manually, but repeated list refreshes and
    batch runs must not turn a known issue back into an unprocessed task.
    """
    stories = _without_no_package_blacklist_sync(stories)
    ordered = sorted(
        enumerate(stories or []),
        key=lambda item: (str(item[1].get("created_at") or ""), item[0]),
    )
    latest_status = ""
    latest_automation_status = ""
    latest_status_source = ""
    blacklist_locked = False
    for _index, story in ordered:
        subtype = str(story.get("resource_subtype") or "")
        story_type = str(story.get("type") or "")
        if subtype and subtype != "comment_added":
            continue
        if story_type and story_type not in {"comment", "system"}:
            continue
        text = str(story.get("text") or "").strip()
        if not text:
            continue

        precheck_match = _PRECHECK_COMMENT_CODE_RE.search(text)
        if precheck_match:
            code = precheck_match.group(1).upper()
            status = (specific_review_status(code, text) if code in SPECIFIC_REVIEW_CODES
                      else _PRECHECK_CODE_STATUSES.get(code))
            if status:
                if status == "已加黑" or (not blacklist_locked and latest_status != PACKAGE_DELISTED_STATUS):
                    latest_status = status
                    latest_status_source = "precheck"
                    blacklist_locked = status == "已加黑"
                continue

        automation_match = _AUTOMATION_COMMENT_CODE_RE.search(text)
        if automation_match:
            code = automation_match.group(1).upper()
            if latest_status == '聚合适配成功' and (
                code in PARAMETER_REVIEW_CODES
                or (code == 'BACKEND_PROTECTION_FAILED' and '本次缺少后台已有参数' in text)
            ):
                continue
            if is_backend_package_missing(code, text):
                code = BACKEND_PACKAGE_NOT_FOUND
            if latest_status == PACKAGE_DELISTED_STATUS and code not in {
                'RECHECK_REQUESTED', 'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS',
            }:
                continue
            if code == "RECHECK_REQUESTED":
                blacklist_locked = False
            elif blacklist_locked and code not in {"AGGREGATION_REPLAY_SUCCESS", "AGGREGATION_REPLAY_PARTIAL_SUCCESS"}:
                continue
            elif blacklist_locked:
                blacklist_locked = False
            status = (
                _non_game_empty_status(text)
                if code == "NON_GAME_AGGREGATION_EMPTY"
                else (automation_failure_status(code, text)
                      if code in TOOL_ERROR_CODES | SPECIFIC_REVIEW_CODES | {
                          'BACKEND_CLEAR_CACHE_PENDING', 'BACKEND_PROTECTION_FAILED',
                      }
                      else _AUTOMATION_CODE_STATUSES.get(code))
            )
            if status:
                latest_status = status
                latest_automation_status = status
                latest_status_source = "automation"
                continue

        # Manual comments used before the structured APK Tool markers existed.
        normalized = re.sub(r"\s+", "", text)
        manual_result = _manual_aggregation_result(text)
        manual_success = manual_result in {"passed", "replay_passed"}
        if blacklist_locked and not manual_success:
            continue
        # Action adaptation is a separate downstream stage.  Its success or
        # failure must not overwrite a completed aggregation result.
        if "动作适配" in normalized and "聚合" not in normalized:
            continue
        if manual_success:
            latest_status = "聚合适配成功"
            latest_status_source = "manual"
            blacklist_locked = False
        elif ("加黑" in normalized or "黑名单" in normalized) and not re.search(
            r"(?:不|未|无需|不能|不要|避免).{0,6}加黑", normalized
        ):
            latest_status = "已加黑"
            latest_status_source = "manual"
            blacklist_locked = True
        elif latest_status == PACKAGE_DELISTED_STATUS:
            continue
        elif "google无包" in normalized.lower() or "谷歌无包" in normalized:
            latest_status = "google无包"
            latest_status_source = "manual"
        elif "包体闪退" in normalized or ("闪退" in normalized and "暂不适配" in normalized):
            latest_status = "包体闪退"
            latest_status_source = "manual"
        elif "归因" in normalized and ("暂不适配" in normalized or "不适配" in normalized):
            latest_status = "其他归因"
            latest_status_source = "manual"
        elif "暂不适配" in normalized or "跳过适配" in normalized:
            latest_status = "暂不适配"
            latest_status_source = "manual"
        elif manual_result == "failed" or ("回放" in normalized and ("失败" in normalized or "未确认" in normalized)):
            latest_status = "回放失败"
            latest_status_source = "manual"
        elif "后台" in normalized and "提交" in normalized and "失败" in normalized:
            latest_status = "后台提交失败"
            latest_status_source = "manual"
        elif "聚合类型" in normalized and ("为空" in normalized or "未识别" in normalized):
            latest_status = "参数待确认"
            latest_status_source = "manual"
        elif "af_key" in text.lower() and ("为空" in normalized or "未找到" in normalized):
            latest_status = "af_key为空"
            latest_status_source = "manual"
        elif "设备" in normalized and ("不支持" in normalized or "不兼容" in normalized):
            latest_status = "设备不支持"
            latest_status_source = "manual"
        elif ("国家" in normalized or "地区" in normalized) and "不支持" in normalized:
            latest_status = "地区不支持"
            latest_status_source = "manual"
    # A structured automation outcome is the terminal state of this workflow.
    # A later page-precheck comment is only an intermediate observation and
    # must never turn an adapted/failed package back into a download candidate.
    if (
        latest_automation_status
        and latest_status_source == "precheck"
        and latest_status in {"APKCombo有包", "APKCombo待确认", "APKPure待确认", "第三方下载待确认", "待人工检查", "启动待复检", "待处理"}
    ):
        latest_status = latest_automation_status

    # “待人工检查” is an unresolved intermediate result, not a completed
    # business decision.  Keep the detailed precheck stage separately, but
    # expose the compact task status as actionable so the next refresh can
    # send it through precheck again.
    if latest_status in _REPROCESSABLE_PRECHECK_STATUSES:
        latest_status = "待处理"

    # APKCombo availability used to be a terminal manual-handoff result.  It
    # is now an actionable intermediate state because the tool can download
    # and install that package automatically.
    terminal = bool(latest_status) and not is_execution_error_status(latest_status) and latest_status not in {
        "APKCombo有包",
        "APKCombo待确认",
        "APKPure待确认",
        "第三方下载待确认",
        "启动待复检",
        "待处理",
    }
    return latest_status, terminal


def classify_precheck_workflow_stages(
    stories: list[dict[str, Any]],
) -> WorkflowStageStatuses:
    """Reconstruct every workflow stage without allowing cross-stage overwrite."""
    stories = _without_no_package_blacklist_sync(stories)
    workflow_status, terminal = _classify_precheck_workflow_status_compact(stories)
    precheck_status = ""
    aggregation_detection_status = ""
    backend_submission_status = ""
    interstitial_replay_status = ""
    rewarded_replay_status = ""
    action_adaptation_status = ""
    final_business_status = ""

    ordered = sorted(
        enumerate(stories or []),
        key=lambda item: (str(item[1].get("created_at") or ""), item[0]),
    )
    for _index, story in ordered:
        subtype = str(story.get("resource_subtype") or "")
        story_type = str(story.get("type") or "")
        if subtype and subtype != "comment_added":
            continue
        if story_type and story_type not in {"comment", "system"}:
            continue
        text = str(story.get("text") or "").strip()
        if not text:
            continue
        normalized = re.sub(r"\s+", "", text)

        precheck_match = _PRECHECK_COMMENT_CODE_RE.search(text)
        if precheck_match:
            code = precheck_match.group(1).upper()
            status = (specific_review_status(code, text) if code in SPECIFIC_REVIEW_CODES
                      else _PRECHECK_CODE_STATUSES.get(code))
            if status:
                precheck_status = status
                if status not in {"APKCombo有包", "APKCombo待确认", "APKPure待确认", "第三方下载待确认", "待人工检查", "启动待复检", "待处理"}:
                    final_business_status = status
            continue

        automation_match = _AUTOMATION_COMMENT_CODE_RE.search(text)
        if automation_match:
            code = automation_match.group(1).upper()
            if final_business_status in {'聚合适配成功', PARTIAL_REPLAY_LABEL} and code in PARAMETER_REVIEW_CODES:
                continue
            if is_backend_package_missing(code, text):
                code = BACKEND_PACKAGE_NOT_FOUND
            if code == "ALL_NETWORK_NO_PACKAGE":
                precheck_status = "全网无包"
                final_business_status = "全网无包"
                continue
            if code == "RECHECK_REQUESTED":
                precheck_status = ""
                aggregation_detection_status = ""
                backend_submission_status = ""
                interstitial_replay_status = ""
                rewarded_replay_status = ""
                action_adaptation_status = ""
                final_business_status = ""
                continue
            if code in {"APKPURE_CHECK_FAILED", "THIRD_PARTY_CHECK_FAILED"}:
                precheck_status = _AUTOMATION_CODE_STATUSES[code]
                continue
            if code in {
                "AGGREGATION_REPLAY_SUCCESS",
                "AGGREGATION_REPLAY_PARTIAL_SUCCESS",
            }:
                aggregation_detection_status = "参数已确认"
                backend_submission_status = "提交成功"
                if code == "AGGREGATION_REPLAY_SUCCESS":
                    interstitial_replay_status = "回放成功"
                    rewarded_replay_status = "回放成功"
                else:
                    for label, field in (
                        ("插屏广告", "interstitial"),
                        ("激励视频", "rewarded"),
                    ):
                        value = (
                            "回放成功" if f"{label}：回放成功" in text
                            else "未配置" if f"{label}：未配置" in text
                            else "未触发待验证" if f"{label}：未观察到目标广告请求" in text
                            else "未确认展示" if f"{label}：未确认展示" in text
                            else ""
                        )
                        if field == "interstitial":
                            interstitial_replay_status = value
                        else:
                            rewarded_replay_status = value
                final_business_status = (PARTIAL_REPLAY_LABEL if code == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
                                         else '聚合适配成功')
            elif code == BACKEND_PACKAGE_NOT_FOUND:
                backend_submission_status = '本次未提交'
                final_business_status = PACKAGE_DELISTED_STATUS
            elif code in {"NON_GAME_AGGREGATION_EMPTY", "AGGREGATION_TYPE_EMPTY_NOT_ADAPTED"}:
                aggregation_detection_status = _non_game_empty_status(text)
                final_business_status = aggregation_detection_status
                if code == "AGGREGATION_TYPE_EMPTY_NOT_ADAPTED":
                    backend_submission_status = "提交成功"
                    interstitial_replay_status = "未执行"
                    rewarded_replay_status = "未执行"
            elif code == "UNSUPPORTED_ATTRIBUTION":
                aggregation_detection_status = "参数已识别"
                backend_submission_status = "提交成功"
                final_business_status = "其他归因"
            elif code == "TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED":
                aggregation_detection_status = "TradPlus聚合已识别，广告ID为空"
                backend_submission_status = "备注已提交"
                final_business_status = "TradPlus聚合未识别出聚合广告id，暂不适配"
            elif code == "UNSUPPORTED_AGGREGATION":
                aggregation_detection_status = "TradPlus暂不适配"
                backend_submission_status = "参数已清空"
                final_business_status = "TradPlus暂不适配"
            elif code == "APPLOVIN_SDK_KEY_EMPTY":
                aggregation_detection_status = _AUTOMATION_CODE_STATUSES[code]
                final_business_status = _AUTOMATION_CODE_STATUSES[code]
                backend_submission_status = "本次未提交"
                interstitial_replay_status = "未执行"
                rewarded_replay_status = "未执行"
            elif code == "SUSPECTED_WHITE_PACKAGE":
                aggregation_detection_status = "疑似白包，暂不适配"
                backend_submission_status = "提交成功"
                final_business_status = "疑似白包，暂不适配"
            elif code == "SUSPECTED_WHITE_PACKAGE_REVIEW":
                aggregation_detection_status = "疑似白包，暂不适配"
                backend_submission_status = (
                    "临时参数已清空"
                    if "后台：临时参数已清空" in text
                    else "后台未修改"
                )
                final_business_status = "疑似白包，暂不适配"
            elif code in {
                "INFERRED_REPLAY_UNVERIFIED",
                "MAX_INFERRED_REPLAY_UNVERIFIED",
            }:
                aggregation_detection_status = "聚合推断待复检"
                backend_submission_status = "临时参数已清空"
                final_business_status = ""
            elif code in {
                "REPLAY_ENVIRONMENT_REVIEW",
                "LOGCAT_ENDED",
                "APP_RUNTIME_INJECTION_FAILED",
                "SDK_INITIALIZATION_NOT_READY",
                "ADMOB_MODULE_ISOLATION", "ADMOB_MODULE_LOAD_FAILED",
                "ADMOB_COMPAT_RESTORE_FAILED", "ADMOB_COMPAT_VERIFIED_REVIEW",
                "ADMOB_COMPAT_UNVERIFIED_REVIEW",
                "REPLAY_EXCEPTION",
            }:
                interstitial_replay_status = "环境异常待复检"
                rewarded_replay_status = "环境异常待复检"
                final_business_status = ""
            elif code == "MANUAL_CHECK_REQUIRED":
                aggregation_detection_status = "待人工检查"
                final_business_status = ""
            elif code in {
                "AGGREGATION_TYPE_EMPTY",
                "AGGREGATION_RESULT_INCOMPLETE",
                "AF_KEY_EMPTY",
                "AD_IDS_EMPTY",
                "BACKEND_VALIDATION_FAILED",
            }:
                aggregation_detection_status = _AUTOMATION_CODE_STATUSES.get(
                    code, "参数待确认"
                )
            elif code == 'BACKEND_CLEAR_CACHE_PENDING':
                backend_submission_status = '后台缓存待同步'
                if backend_cache_pending_status(text).startswith('疑似白包'):
                    aggregation_detection_status = '疑似白包，暂不适配'
                    final_business_status = '疑似白包，暂不适配'
            elif code.startswith(("BACKEND_", "PRECHECK_BLACKLIST_")):
                backend_submission_status = _AUTOMATION_CODE_STATUSES.get(
                    code, "后台提交失败"
                )
            elif code in {"AD_REPLAY_FAILED", "REPLAY_TIMEOUT"}:
                interstitial_replay_status = "回放失败"
                rewarded_replay_status = "回放失败"
            elif code == "REPLAY_NOT_TRIGGERED":
                for label, field in (
                    ("插屏广告", "interstitial"),
                    ("激励视频", "rewarded"),
                ):
                    value = (
                        "回放成功" if f"{label}：回放成功" in text
                        else "未触发待验证" if f"{label}：未观察到目标广告请求" in text
                        else "未确认展示" if f"{label}：未检测到真实展示" in text
                        else ""
                    )
                    if field == "interstitial":
                        interstitial_replay_status = value
                    else:
                        rewarded_replay_status = value
            elif code == "REPLAY_UNVERIFIED":
                for label, field in (
                    ("插屏广告", "interstitial"),
                    ("激励视频", "rewarded"),
                ):
                    value = (
                        "回放成功" if f"{label}：回放成功" in text
                        else "未确认展示" if f"{label}：未检测到真实展示" in text
                        else ""
                    )
                    if field == "interstitial":
                        interstitial_replay_status = value
                    else:
                        rewarded_replay_status = value
            elif code in {
                "APP_CRASHED",
                "G99_APP_CRASHED",
                "APP_EXITED_DURING_AUTOMATION",
                "APP_LAUNCH_NOT_CONFIRMED",
                "AGGREGATION_RESTART_FAILED",
                "APP_FOREGROUND_NOT_CONFIRMED",
                "PRECHECK_TASK_EXCEPTION", "DETECTION_RETRY_CHANGED",
                "DETECTION_STAGE_TIMEOUT",
                "DETECTION_SDK_ENVIRONMENT_REVIEW",
                "DETECTION_LOG_INCOMPLETE",
                "DETECTION_SUPPLEMENT_FAILED",
                "DETECTION_REPORT_INCOMPLETE",
                "INJECTION_NETWORK_REVIEW",
                "APP_LAUNCH_ENTRY_REVIEW",
                "APP_LICENSE_CHECK_FAILED",
                "NETWORK_BLOCKING_DIALOG",
                "AUTOMATION_FAILED", "TOOL_EXECUTION_ERROR", "AUTOMATION_PREPARE_FAILED",
            }:
                final_business_status = automation_failure_status(code, text)
            continue

        if "动作适配" in normalized and "聚合" not in normalized:
            if re.search(r"动作适配(?:已)?(?:成功|通过|完成)", normalized):
                action_adaptation_status = "动作适配成功"
            elif any(word in normalized for word in ("失败", "暂不适配", "无法", "不能")):
                action_adaptation_status = "动作适配失败"
            continue

        manual_result = _manual_aggregation_result(text)
        if manual_result == "replay_passed":
            final_business_status = "聚合适配成功"
            if interstitial_replay_status != "回放成功":
                interstitial_replay_status = ""
            if rewarded_replay_status != "回放成功":
                rewarded_replay_status = ""
        elif manual_result == "passed":
            aggregation_detection_status = "参数已确认"
            interstitial_replay_status = "回放成功"
            rewarded_replay_status = "回放成功"
            final_business_status = "聚合适配成功"
        elif ("加黑" in normalized or "黑名单" in normalized) and not re.search(
            r"(?:不|未|无需|不能|不要|避免).{0,6}加黑", normalized
        ):
            final_business_status = "已加黑"
        elif "包体闪退" in normalized or ("闪退" in normalized and "暂不适配" in normalized):
            final_business_status = "包体闪退"
        elif "归因" in normalized and ("暂不适配" in normalized or "不适配" in normalized):
            final_business_status = "其他归因"
        elif "暂不适配" in normalized or "跳过适配" in normalized:
            final_business_status = "暂不适配"
        elif manual_result == "failed" or ("回放" in normalized and ("失败" in normalized or "未确认" in normalized)):
            interstitial_replay_status = "回放失败"
            rewarded_replay_status = "回放失败"
            if final_business_status in {'聚合适配成功', PARTIAL_REPLAY_LABEL}:
                final_business_status = ""

    if workflow_status == "已加黑":
        precheck_status = "已加黑"
        final_business_status = "已加黑"
    elif workflow_status == PACKAGE_DELISTED_STATUS:
        backend_submission_status = '本次未提交'
        final_business_status = PACKAGE_DELISTED_STATUS

    return WorkflowStageStatuses(
        workflow_status=workflow_status,
        terminal=terminal,
        precheck_status=precheck_status,
        aggregation_detection_status=aggregation_detection_status,
        backend_submission_status=backend_submission_status,
        interstitial_replay_status=interstitial_replay_status,
        rewarded_replay_status=rewarded_replay_status,
        action_adaptation_status=action_adaptation_status,
        final_business_status=final_business_status,
    )


def classify_precheck_workflow_status(stories: list[dict[str, Any]]) -> tuple[str, bool]:
    """Backward-compatible compact status used by the existing task list."""
    stages = classify_precheck_workflow_stages(stories)
    return stages.workflow_status, stages.terminal


def build_task_name(package_name: str) -> str:
    """从包名生成 Asana 任务名，加上约定前缀。"""
    return f"聚合/动作适配{package_name}"


def unique_task_names_from_package_rows(package_rows: list[PackageRow]) -> list[str]:
    """从 PackageRow 列表生成去重后的 Asana 任务名，保持首次出现顺序。"""
    seen: set[str] = set()
    result: list[str] = []
    for row in package_rows:
        task_name = build_task_name(row.package_name)
        if task_name not in seen:
            seen.add(task_name)
            result.append(task_name)
    return result


def task_descriptions_from_package_rows(package_rows: list[PackageRow]) -> dict[str, str]:
    """按 Asana 任务名生成描述，优先保留 UP2 appid 不为空的那条行。"""
    result: dict[str, str] = {}
    has_up2_appid: dict[str, bool] = {}
    for row in package_rows:
        task_name = build_task_name(row.package_name)
        row_has_appid = bool(row.up2_appid.strip())
        if task_name not in result or (row_has_appid and not has_up2_appid.get(task_name, False)):
            result[task_name] = build_asana_task_notes(row)
            has_up2_appid[task_name] = row_has_appid
    return result


def task_descriptions_from_cp_records(records: list[dict[str, Any]]) -> dict[str, str]:
    """按 CP 后台原始记录生成 Asana 描述，优先保留 UP2 appid 不为空的那条记录。"""
    result: dict[str, str] = {}
    has_up2_appid: dict[str, bool] = {}
    for record in records:
        package_name = str(record.get("package_name") or "").strip()
        if not package_name:
            continue
        task_name = build_task_name(package_name)
        row = PackageRow(
            package_name=package_name,
            row_number=0,
            task_link="",
            up2_appid=extract_up2_appid(record),
            gp_link=f"https://play.google.com/store/apps/details?id={package_name}",
        )
        row_has_appid = bool(row.up2_appid.strip())
        if task_name not in result or (row_has_appid and not has_up2_appid.get(task_name, False)):
            result[task_name] = build_asana_task_notes(row)
            has_up2_appid[task_name] = row_has_appid
    return result


def build_asana_task_notes(row: PackageRow) -> str:
    """生成 Asana 任务描述。"""
    gp_link = row.gp_link.strip()
    if not gp_link and row.package_name:
        gp_link = f"https://play.google.com/store/apps/details?id={row.package_name}"
    return "\n".join([
        f"包名：{row.package_name}",
        f"UP2 appid：{row.up2_appid}",
        f"GP链接： {gp_link}",
    ])


MANAGED_ASANA_NOTE_PREFIXES = ("包名：", "UP2 appid：", "GP链接：")


def _managed_note_lines_by_prefix(notes: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in (notes or "").splitlines():
        for prefix in MANAGED_ASANA_NOTE_PREFIXES:
            if line.startswith(prefix):
                result[prefix] = line
                break
    return result


def merge_asana_task_notes(current_notes: str, managed_notes: str) -> str:
    """合并同步字段与 Asana 现有描述，保留人工补充内容。"""
    current_managed = _managed_note_lines_by_prefix(current_notes)
    incoming_managed = _managed_note_lines_by_prefix(managed_notes)
    managed_lines: list[str] = []
    for prefix in MANAGED_ASANA_NOTE_PREFIXES:
        line = incoming_managed.get(prefix)
        if (
            prefix == "UP2 appid："
            and line is not None
            and not line.removeprefix(prefix).strip()
            and current_managed.get(prefix, "").removeprefix(prefix).strip()
        ):
            line = current_managed[prefix]
        if line is not None:
            managed_lines.append(line)
    manual_lines = [
        line for line in (current_notes or "").splitlines()
        if not line.startswith(MANAGED_ASANA_NOTE_PREFIXES)
    ]
    while manual_lines and not manual_lines[0].strip():
        manual_lines.pop(0)

    if manual_lines:
        return "\n".join(managed_lines + [""] + manual_lines)
    return "\n".join(managed_lines)


def build_asana_task_link(project_gid: str, task_gid: str) -> str:
    """根据项目 GID 与任务 GID 构造 Asana 任务链接。"""
    return f"https://app.asana.com/0/{project_gid}/{task_gid}"


def column_index_to_a1(column_index: int) -> str:
    """将 0-based 列索引转换为 A1 列名。"""
    if column_index < 0:
        raise ValueError("column_index must be >= 0")

    result = ""
    current = column_index + 1
    while current:
        current, remainder = divmod(current - 1, 26)
        result = chr(ord("A") + remainder) + result
    return result


def quote_sheet_name(sheet_name: str) -> str:
    """将 Sheet 名转成 A1 notation 中安全的工作表名。"""
    escaped = sheet_name.replace("'", "''")
    return f"'{escaped}'"


def build_cell_range(sheet_name: str, row_number: int, column_index: int) -> str:
    """构造单个单元格的 A1 range。"""
    column_name = column_index_to_a1(column_index)
    if sheet_name:
        return f"{quote_sheet_name(sheet_name)}!{column_name}{row_number}"
    return f"{column_name}{row_number}"


def build_row_range(sheet_name: str, row_number: int, column_count: int) -> str:
    """构造整行指定列数的 A1 range。"""
    if column_count <= 0:
        raise ValueError("column_count must be > 0")
    last_column = column_index_to_a1(column_count - 1)
    if sheet_name:
        return f"{quote_sheet_name(sheet_name)}!A{row_number}:{last_column}{row_number}"
    return f"A{row_number}:{last_column}{row_number}"


def parse_up2_appid(raw: Any) -> str:
    """从后台 up2_appid JSON 字符串中提取 appId，去掉 A2: 前缀。"""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raw = str(raw)
    raw = raw.strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        rows = parsed.get("data") if isinstance(parsed, dict) else None
        if rows and isinstance(rows, list):
            app_id = rows[0].get("appId") or ""
            if ":" in app_id:
                return app_id.split(":", 1)[1]
            return app_id
    except Exception:
        pass
    return raw


def extract_up2_appid(record: dict[str, Any]) -> str:
    """兼容不同字段名，提取 UP2 appid。"""
    for key in ("up2_appid", "appId", "UP2 appid"):
        value = record.get(key)
        parsed = parse_up2_appid(value)
        if parsed:
            if ":" in parsed:
                return parsed.split(":", 1)[1]
            return parsed
    return ""


def _yes_no(value: Any) -> str:
    """按后台页面展示规则，把空/0 转成 NO，其余转成 YES。"""
    if value is None or value == "" or value == "0":
        return "NO"
    return "YES"


def _bool_status(value: Any, true_text: str = "YES", false_text: str = "NO") -> str:
    return true_text if bool(value) else false_text


def build_cp_adapt_sheet_values(record: dict[str, Any], sheet_date: str) -> dict[str, str]:
    """把 CP 后台一条记录映射为可写入 Sheet 的表头值。"""
    package_name = str(record.get("package_name") or "").strip()
    gp_link = f"https://play.google.com/store/apps/details?id={package_name}" if package_name else ""
    is_adapted = bool(record.get("is_adapted"))

    return {
        "包名": package_name,
        "游戏名称": record.get("app_name") or "",
        "应用名称": record.get("app_name") or "",
        "大分类": record.get("categ") or "",
        "应用内付费": _yes_no(record.get("in_app_product_price")),
        "应用内广告": _yes_no(record.get("contains_ads")),
        "A2是否开启": _bool_status(record.get("a2_open")),
        "适配完成状态": "已适配" if is_adapted else "未适配",
        "适配人员": record.get("assign") or "",
        "聚合适配": record.get("assign") or "",
        "聚合平台": record.get("aggr_platform") or "",
        "归因平台": record.get("attribution_platform") or "",
        "聚合id-插屏": record.get("aggr_chaping_id") or "",
        "聚合id-激励视频": record.get("aggr_jilishipin_id") or "",
        "自定义applovin_sdk_key": record.get("manual_applovin_sdk_key") or "",
        "activity初始页面": record.get("activity_main_page") or "",
        "activity引导页面": record.get("activity_guide_page") or "",
        "af_key": record.get("af_key") or "",
        "Block原因": record.get("block_ps") or "",
        "备注": record.get("ps") or "",
        "UP2 appid": extract_up2_appid(record),
        "GP链接": gp_link,
        "优先级": record.get("priority") or "",
        "完成时间": sheet_date,
    }


def _header_index_by_name(headers: list[Any]) -> dict[str, int]:
    return {str(header).strip(): idx for idx, header in enumerate(headers)}


def plan_cp_adapt_sheet_upserts(
    sheet_data: list[list],
    records: list[dict[str, Any]],
    sheet_name: str,
    sheet_date: str,
) -> list[SheetRowUpdate]:
    """
    根据后台记录规划 Sheet 行更新：
      - 包名已存在则更新原行
      - 包名不存在则追加到表尾
      - 只更新能在表头中匹配到的字段，其他列保留原值
    """
    if not sheet_data:
        raise ValueError("Sheet 为空，无法定位表头")

    header_row = _find_header_row(sheet_data)
    headers = sheet_data[header_row]
    header_index = _header_index_by_name(headers)
    if "包名" not in header_index:
        raise ValueError("Sheet 缺少必需列: 包名")

    package_col = header_index["包名"]
    existing_rows: dict[str, int] = {}
    for row_index, row in enumerate(sheet_data[header_row + 1:], start=header_row + 1):
        if package_col < len(row):
            package_name = str(row[package_col]).strip()
            if package_name and package_name not in existing_rows:
                existing_rows[package_name] = row_index + 1

    updates: list[SheetRowUpdate] = []
    seen: set[str] = set()
    next_row_number = len(sheet_data) + 1
    column_count = len(headers)

    for record in records:
        package_name = str(record.get("package_name") or "").strip()
        if not package_name or package_name in seen:
            continue
        seen.add(package_name)

        row_number = existing_rows.get(package_name)
        is_new = row_number is None
        if is_new:
            row_number = next_row_number
            next_row_number += 1
            row_values = [""] * column_count
        else:
            current_row = sheet_data[row_number - 1] if row_number - 1 < len(sheet_data) else []
            row_values = [str(v) for v in current_row] + [""] * max(0, column_count - len(current_row))
            row_values = row_values[:column_count]

        values_by_header = build_cp_adapt_sheet_values(record, sheet_date)
        for header, value in values_by_header.items():
            if header in header_index:
                row_values[header_index[header]] = str(value)

        updates.append(SheetRowUpdate(
            row_number=row_number,
            range_name=build_row_range(sheet_name, row_number, column_count),
            values=row_values,
            is_new=is_new,
        ))

    return updates


def get_task_link_column_index(sheet_data: list[list]) -> Optional[int]:
    """获取"任务链接"列的 0-based 索引；不存在时返回 None。"""
    if not sheet_data:
        return None
    header_row = _find_header_row(sheet_data)
    headers = sheet_data[header_row]
    try:
        return headers.index("任务链接")
    except ValueError:
        return None


def plan_task_link_backfills(
    package_rows: list[PackageRow],
    task_links_by_name: dict[str, AsanaTaskInfo],
    sheet_name: str,
    task_link_column_index: int,
) -> list[SheetCellUpdate]:
    """规划需要回填的任务链接，只为空单元格生成更新。"""
    updates: list[SheetCellUpdate] = []
    for row in package_rows:
        if row.task_link.strip():
            continue
        task_name = build_task_name(row.package_name)
        task_info = task_links_by_name.get(task_name)
        if task_info is None:
            continue
        updates.append(SheetCellUpdate(
            row_number=row.row_number,
            column_index=task_link_column_index,
            range_name=build_cell_range(sheet_name, row.row_number, task_link_column_index),
            value=task_info.link,
        ))
    return updates


# ═══════════════════════════════════════════════════════════════
# 纯逻辑：日期生成
# ═══════════════════════════════════════════════════════════════

def generate_target_dates(today: Optional[date] = None) -> tuple[str, str]:
    """
    根据当前日期生成两种目标格式。

    Args:
        today: 可选，指定日期（用于测试注入），默认取 date.today()。

    Returns:
        (sheet_date, asana_section_name)
          - sheet_date:  用于匹配 Google Sheets 中的"完成时间"列，格式 yy.m.d
                         例如 2026-06-08 → "26.6.8"（个位数不补零）
          - asana_name:  用于 Asana 区段命名，格式 m.d执行
                         例如 2026-06-08 → "6.8执行"（个位数不补零）
    """
    if today is None:
        today = date.today()

    yy = str(today.year)[2:]   # 年份后两位，如 "26"
    m = str(today.month)        # 月份，不补零，如 "6"
    d = str(today.day)          # 日期，不补零，如 "8"

    sheet_date = f"{yy}.{m}.{d}"
    asana_name = f"{m}.{d}执行"

    return sheet_date, asana_name


# Weekly CP adaptation parent tasks use names such as
# ``【2026.9.14-9.18】聚合/动作适配``.  The end date normally omits the year,
# so keep the parser deliberately strict about the surrounding title while
# accepting both same-year and explicit-year end dates.
ASANA_ADAPTATION_PARENT_RE = re.compile(
    r"^【(?P<start_year>\d{4})\.(?P<start_month>\d{1,2})\."
    r"(?P<start_day>\d{1,2})-"
    r"(?:(?P<end_year>\d{4})\.)?"
    r"(?P<end_month>\d{1,2})\.(?P<end_day>\d{1,2})】"
    r"\s*聚合/动作适配$"
)
ASANA_MONTHLY_PARENT_RE = re.compile(
    r"^【A2适配】CP适配\s*&\s*巡检[（(](?P<year>\d{4}|\d{2})\."
    r"(?P<start_month>\d{1,2})-(?P<end_month>\d{1,2})[）)]$"
)


def _compact_asana_date(value: date) -> str:
    """Format a date using the compact form used in Asana parent names."""
    return f"{value.year}.{value.month}.{value.day}"


def expected_adaptation_parent_name(target_date: date) -> str:
    """Return the expected Monday-Friday CP adaptation parent name."""
    week_start = target_date - timedelta(days=target_date.weekday())
    week_end = week_start + timedelta(days=4)
    return (
        f"【{_compact_asana_date(week_start)}-"
        f"{week_end.month}.{week_end.day}】聚合/动作适配"
    )


def parse_asana_adaptation_parent_task(
    task: dict[str, Any],
) -> Optional[AsanaDateParent]:
    """Parse an established weekly title or the A2 monthly parent title."""
    name = str(task.get("name") or "").strip()
    gid = str(task.get("gid") or "").strip()
    if not name or not gid:
        return None
    match = ASANA_ADAPTATION_PARENT_RE.fullmatch(name)
    if not match:
        monthly = ASANA_MONTHLY_PARENT_RE.fullmatch(name)
        if not monthly:
            return None
        year = int(monthly.group('year'))
        if len(monthly.group('year')) == 2:
            year += 2000
        start_month, end_month = int(monthly.group('start_month')), int(monthly.group('end_month'))
        if end_month < start_month:
            return None
        try:
            return AsanaDateParent(gid, name, date(year, start_month, 1),
                date(year, end_month, calendar.monthrange(year, end_month)[1]))
        except (ValueError, calendar.IllegalMonthError):
            return None

    try:
        start_date = date(
            int(match.group("start_year")),
            int(match.group("start_month")),
            int(match.group("start_day")),
        )
        end_date = date(
            int(match.group("end_year") or match.group("start_year")),
            int(match.group("end_month")),
            int(match.group("end_day")),
        )
    except ValueError:
        return None
    if end_date < start_date:
        return None
    return AsanaDateParent(gid, name, start_date, end_date)


# ═══════════════════════════════════════════════════════════════
# 纯逻辑：表头定位
# ═══════════════════════════════════════════════════════════════

def _find_header_row(sheet_data: list[list]) -> int:
    """
    在二维数组中定位真正的表头行。
    有些 Sheet 第一行是合并的说明文字，需要跳过。

    Returns:
        表头行索引；找不到返回 0。
    """
    for i, row in enumerate(sheet_data):
        if "包名" in row and "聚合适配" in row:
            return i
    return 0


def _header_index(headers: list[Any], name: str) -> Optional[int]:
    """按去空白后的表头名查找列索引。"""
    target = str(name).strip()
    for idx, header in enumerate(headers):
        if str(header).strip() == target:
            return idx
    return None


# ═══════════════════════════════════════════════════════════════
# 纯逻辑：数据过滤
# ═══════════════════════════════════════════════════════════════

def filter_packages(sheet_data: list[list], target_date: str) -> list[PackageRow]:
    """
    从 Google Sheets 原始二维数组中筛选符合条件的包名行。

    筛选条件（同时满足）：
      1. "聚合适配" 列值为 'rain'（精确匹配，区分大小写）
      2. "完成时间" 列值为 target_date（如 '26.6.8'）

    Args:
        sheet_data: Google Sheets values.get 返回的二维列表。
        target_date: 当天对应的 Sheet 日期格式（由 generate_target_dates 生成）。

    Returns:
        符合条件的 PackageRow 列表，保持 Sheet 中的原始出现顺序。
        缺少必要列或数据为空时返回空列表。
    """
    if not sheet_data or len(sheet_data) < 2:
        return []

    header_row = _find_header_row(sheet_data)
    headers = sheet_data[header_row]

    # 定位列索引
    pkg_idx = _header_index(headers, "包名")
    adapter_idx = _header_index(headers, "聚合适配")
    if pkg_idx is None or adapter_idx is None:
        return []

    # Sheet 中可能有多个"完成时间"列（如 "\n完成时间" 和 "完成时间"），
    # 任意一列匹配 target_date 即视为符合条件
    time_indices = [
        i for i, h in enumerate(headers)
        if h.strip() == "完成时间"
    ]
    if not time_indices:
        return []

    task_link_idx = _header_index(headers, "任务链接")
    up2_appid_idx = _header_index(headers, "UP2 appid")
    gp_link_idx = _header_index(headers, "GP链接")

    # 必需的列（包名、聚合适配）
    required_idx = max(pkg_idx, adapter_idx)
    package_rows: list[PackageRow] = []

    for row_index, row in enumerate(sheet_data[header_row + 1:], start=header_row + 1):
        # 只要包名和聚合适配列存在即可，时间列可能有多个且不同行长短不一
        if len(row) <= required_idx:
            continue
        if row[adapter_idx] != "rain":
            continue
        if any(
            ti < len(row) and row[ti] == target_date
            for ti in time_indices
        ):
            pkg = row[pkg_idx]
            task_link = ""
            if task_link_idx is not None and task_link_idx < len(row):
                task_link = row[task_link_idx]
            up2_appid = ""
            if up2_appid_idx is not None and up2_appid_idx < len(row):
                up2_appid = row[up2_appid_idx]
            gp_link = ""
            if gp_link_idx is not None and gp_link_idx < len(row):
                gp_link = row[gp_link_idx]
            package_rows.append(PackageRow(
                pkg, row_index + 1, task_link, up2_appid, gp_link
            ))

    return package_rows


# ═══════════════════════════════════════════════════════════════
# 纯逻辑：差集计算
# ═══════════════════════════════════════════════════════════════

def compute_diff(packages: list[str], existing_names: set[str]) -> list[str]:
    """
    计算需要新建的包名差集（纯逻辑，不涉及 IO）。

    Args:
        packages: 从 Sheet 中筛选出的全部包名（有序）。
        existing_names: Asana 区段下已存在的任务名称集合。

    Returns:
        在 packages 中但不在 existing_names 中的包名列表，保持原始顺序。
    """
    return [p for p in packages if p not in existing_names]


# ═══════════════════════════════════════════════════════════════
# API 交互：Google Sheets（基于 googleapiclient + 代理）
# ═══════════════════════════════════════════════════════════════

def get_sheet_data(service, sheet_id: str, range_name: str = "A:Z") -> list[list]:
    """
    从 Google Sheets 读取原始数据。

    Args:
        service:  googleapiclient.discovery.build('sheets', 'v4', ...) 产物。
        sheet_id: Google Sheet ID。
        range_name: 读取范围，如 "A:Z" 或 "26年5-6月!A:Z"。

    Returns:
        二维列表；空表格或结果为空时返回 []。
    """
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=sheet_id, range=range_name)
        .execute()
    )
    return result.get("values", [])


def get_spreadsheet_sheet_names(service, sheet_id: str) -> list[str]:
    """Return visible grid-tab names in spreadsheet order."""
    result = (
        service.spreadsheets()
        .get(
            spreadsheetId=sheet_id,
            fields="sheets.properties(title,sheetType,hidden)",
        )
        .execute()
    )
    names = []
    for item in result.get("sheets", []) if isinstance(result, dict) else []:
        properties = item.get("properties") or {}
        if properties.get("sheetType", "GRID") != "GRID" or properties.get("hidden"):
            continue
        title = str(properties.get("title") or "").strip()
        if title:
            names.append(title)
    return names


def update_sheet_value(
    service,
    sheet_id: str,
    range_name: str,
    value: str,
) -> dict:
    """向 Google Sheets 的单个单元格写入值。"""
    result = (
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=sheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": [[value]]},
        )
        .execute()
    )
    return result


def update_sheet_row(
    service,
    sheet_id: str,
    range_name: str,
    values: list[str],
) -> dict:
    """向 Google Sheets 的整行范围写入值。"""
    result = (
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=sheet_id,
            range=range_name,
            valueInputOption="RAW",
            body={"values": [values]},
        )
        .execute()
    )
    return result


def batch_update_sheet_values(
    service,
    sheet_id: str,
    data: list[dict[str, Any]],
    value_input_option: str = "RAW",
) -> dict:
    """批量写入 Google Sheets 多个范围，减少网络请求次数。"""
    if not data:
        return {"totalUpdatedCells": 0, "responses": []}
    result = (
        service.spreadsheets()
        .values()
        .batchUpdate(
            spreadsheetId=sheet_id,
            body={
                "valueInputOption": value_input_option,
                "data": data,
            },
        )
        .execute()
    )
    return result


def backfill_task_links(
    service,
    sheet_id: str,
    updates: list[SheetCellUpdate],
) -> list[dict]:
    """按计划批量回填 Asana 任务链接。"""
    if not updates:
        return []
    result = batch_update_sheet_values(
        service,
        sheet_id,
        [
            {
                "range": update.range_name,
                "values": [[update.value]],
            }
            for update in updates
        ],
    )
    return [result]


def apply_sheet_row_updates(
    service,
    sheet_id: str,
    updates: list[SheetRowUpdate],
) -> list[dict]:
    """按计划批量写入 Google Sheets。"""
    if not updates:
        return []
    result = batch_update_sheet_values(
        service,
        sheet_id,
        [
            {
                "range": update.range_name,
                "values": [update.values],
            }
            for update in updates
        ],
    )
    return [result]


def _aggregation_platform_from_fields(fields: dict[str, Any]) -> str:
    verdict = str((fields or {}).get("最终判断") or "").casefold()
    for marker, value in (
        ("tradplus", "tradplus"),
        ("levelplay", "level_play"),
        ("level_play", "level_play"),
        ("ironsource", "iron_source"),
        ("iron_source", "iron_source"),
        ("admob", "admob"),
        ("topon", "topon"),
        ("anythink", "topon"),
        ("fyber", "fyber"),
        ("digital turbine", "fyber"),
        ("digitalturbine", "fyber"),
        ("max", "max"),
        ("applovin", "max"),
    ):
        if marker in verdict:
            return value
    return ""


def plan_automation_outcome_sheet_updates(
    sheet_data: list[list[Any]],
    *,
    sheet_name: str,
    package_name: str,
    outcome: str,
    fields: dict[str, Any] | None = None,
    message: str = "",
    today: date | None = None,
    allowed_assignee: str = "rain",
) -> list[SheetCellUpdate]:
    """Plan targeted Sheet feedback without touching action-adaptation cells.

    ``success`` and explicit ``not_adapted`` business outcomes are written.
    Transient automation errors are intentionally rejected by this function so
    they cannot become training labels or overwrite a later manual recovery.
    """
    if outcome not in {"success", "not_adapted"}:
        return []
    if not sheet_data or not str(package_name or "").strip():
        return []
    header_row = _find_header_row(sheet_data)
    headers = [re.sub(r"\s+", "", str(value or "")) for value in sheet_data[header_row]]
    try:
        package_col = headers.index("包名")
        aggregation_owner_col = headers.index("聚合适配")
    except ValueError:
        return []
    aggregation_status_col = next(
        (
            index
            for index in range(aggregation_owner_col + 1, len(headers))
            if headers[index] == "适配进度"
        ),
        None,
    )
    if aggregation_status_col is None:
        return []
    def first_column(label: str, *, start: int = 0) -> int | None:
        return next(
            (index for index in range(start, len(headers)) if headers[index] == label),
            None,
        )

    completed_col = first_column("完成时间", start=aggregation_status_col + 1)
    target_date = generate_target_dates(today)[0]
    matches = [
        (index + 1, row)
        for index, row in enumerate(sheet_data)
        if index > header_row
        and str(row[package_col] if package_col < len(row) else "").strip()
        == str(package_name).strip()
        and str(row[aggregation_owner_col] if aggregation_owner_col < len(row) else "").strip().casefold()
        == str(allowed_assignee or "rain").strip().casefold()
    ]
    dated = [
        entry for entry in matches
        if completed_col is not None and completed_col < len(entry[1])
        and str(entry[1][completed_col]).strip() == target_date
    ]
    if len(dated) == 1:
        row_number, row = dated[0]
    elif not dated and len(matches) == 1 and (
        completed_col is None or completed_col >= len(matches[0][1])
        or not str(matches[0][1][completed_col]).strip()
    ):
        # Retain legacy single undated rows, but never choose a historical
        # dated record or guess between duplicate entries for today's run.
        row_number, row = matches[0]
    else:
        return []

    values: dict[int, str] = {
        aggregation_status_col: "已适配" if outcome == "success" else "暂不适配",
    }
    if completed_col is not None:
        values[completed_col] = target_date
    platform_col = first_column("聚合")
    attribution_col = first_column("归因")
    ad_status_col = first_column("广告是否正常")
    issue_col = first_column("适配所遇问题")
    fields = fields or {}
    if platform_col is not None and outcome == "success":
        values[platform_col] = _aggregation_platform_from_fields(fields)
    if attribution_col is not None and outcome == "success":
        values[attribution_col] = str(fields.get("归因平台") or "").strip()
    if ad_status_col is not None:
        values[ad_status_col] = "广告正常" if outcome == "success" else "暂不适配"
    if issue_col is not None and outcome == "not_adapted" and str(message or "").strip():
        values[issue_col] = str(message).strip()

    return [
        SheetCellUpdate(
            row_number=row_number,
            column_index=column_index,
            range_name=build_cell_range(sheet_name, row_number, column_index),
            value=value,
        )
        for column_index, value in sorted(values.items())
    ]


def write_automation_outcome_to_sheet(
    service,
    sheet_id: str,
    sheet_name: str,
    *,
    package_name: str,
    outcome: str,
    fields: dict[str, Any] | None = None,
    message: str = "",
    today: date | None = None,
    allowed_assignee: str = "rain",
) -> dict[str, Any]:
    """Read, plan and batch-write one terminal automation outcome."""
    range_name = f"{quote_sheet_name(sheet_name)}!A:AZ" if sheet_name else "A:AZ"
    sheet_data = get_sheet_data(service, sheet_id, range_name)
    updates = plan_automation_outcome_sheet_updates(
        sheet_data,
        sheet_name=sheet_name,
        package_name=package_name,
        outcome=outcome,
        fields=fields,
        message=message,
        today=today,
        allowed_assignee=allowed_assignee,
    )
    if not updates:
        return {"ok": False, "updated_cells": 0, "message": "Sheet 中未找到可回写的包名行"}
    result = batch_update_sheet_values(
        service,
        sheet_id,
        [
            {"range": update.range_name, "values": [[update.value]]}
            for update in updates
        ],
    )
    return {
        "ok": True,
        "updated_cells": int(result.get("totalUpdatedCells") or len(updates)),
        "message": f"适配结果已回写 Sheet（{len(updates)} 个字段）",
    }


def build_cp_adapt_request_payload(
    assign: str = "rain",
    hide_adapted: bool = True,
    hide_remarked: bool = True,
    hide_no_up2_appid: bool = True,
    limit: int = 999,
    page: int = 1,
) -> dict[str, Any]:
    """构造与后台页面筛选条件一致的请求体。"""
    return {
        "is_adapted": "no" if hide_adapted else "all",
        "hide_remarked": hide_remarked,
        "hide_no_up2_appid": hide_no_up2_appid,
        "assign": assign,
        "limit": limit,
        "page": page,
    }


def fetch_cp_adapt_records(
    api_url: str,
    x_token: str,
    token: str = CP_ADAPT_TOKEN,
    assign: str = "rain",
    limit: int = 999,
    session: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """从 CP 后台列表接口获取符合筛选条件的数据。"""
    if not x_token:
        raise ValueError("缺少后台 X-Token")
    if not token:
        raise ValueError("缺少后台 token")

    http = session or http_requests.Session()
    payload = build_cp_adapt_request_payload(assign=assign, limit=limit)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        **backend_origin_headers(api_url),
        "X-Token": x_token,
        "token": token,
    }
    resp = http.post(api_url, headers=headers, json=payload, timeout=60)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 200:
        raise RuntimeError(f"CP 后台接口返回异常: {body}")
    data = body.get("data") or {}
    rows = data.get("data") or []
    total = int(data.get("total") or len(rows))
    return rows, total


def sync_cp_adapt_records_to_sheet(
    gs_service,
    sheet_id: str,
    sheet_name: str,
    api_url: str,
    x_token: str,
    token: str = CP_ADAPT_TOKEN,
    assign: str = "rain",
    today: Optional[date] = None,
    session: Any = None,
) -> dict[str, Any]:
    """拉取 CP 后台待适配数据，并写入 Google Sheets。"""
    sheet_date, _ = generate_target_dates(today)
    records, total = fetch_cp_adapt_records(
        api_url=api_url,
        x_token=x_token,
        token=token,
        assign=assign,
        session=session,
    )
    notes_by_name = task_descriptions_from_cp_records(records)
    range_name = f"{sheet_name}!A:AZ" if sheet_name else "A:AZ"
    sheet_data = get_sheet_data(gs_service, sheet_id, range_name)
    updates = plan_cp_adapt_sheet_upserts(sheet_data, records, sheet_name, sheet_date)
    apply_sheet_row_updates(gs_service, sheet_id, updates)

    return {
        "sheet_date": sheet_date,
        "fetched_count": len(records),
        "reported_total": total,
        "updated_count": sum(1 for update in updates if not update.is_new),
        "appended_count": sum(1 for update in updates if update.is_new),
        "written_count": len(updates),
        "written_ranges": [update.range_name for update in updates],
        "notes_by_name": notes_by_name,
    }


def _build_gs_service(sa_file=None, proxy_url=None):
    """
    构建 Google Sheets service（兼容 googleapiclient 链式调用接口）。

    使用 requests + 代理 代替 httplib2（后者不尊重代理设置），
    对外暴露与 googleapiclient 相同的 .spreadsheets().values().get().execute() 链。

    Args:
        sa_file:  Service Account JSON 文件路径，默认用模块级 SA_FILE。
        proxy_url: 代理地址，默认用模块级 PROXY_URL。
    """
    if sa_file is None:
        sa_file = SA_FILE
    if proxy_url is None:
        proxy_url = PROXY_URL

    try:
        from google.oauth2 import service_account
        import google.auth.transport.requests as ga_requests
    except ImportError:
        sys.exit("缺少依赖，请运行：pip install google-auth google-api-python-client")

    credentials = service_account.Credentials.from_service_account_file(
        sa_file,
        scopes=GS_SCOPES,
    )

    session = http_requests.Session()
    session.trust_env = False
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
    auth_request = ga_requests.Request(session=session)
    credentials.refresh(auth_request)

    print(f"[GS] 服务账号已认证 → {sa_file}")
    return _SheetsService(session, credentials)


class _SheetsService:
    """googleapiclient 兼容层 — 底层用 requests + 代理。"""

    def __init__(self, session, credentials):
        self._session = session
        self._credentials = credentials

    def spreadsheets(self):
        return _SpreadsheetsResource(self._session, self._credentials)


class _SpreadsheetsResource:
    def __init__(self, session, credentials):
        self._session = session
        self._credentials = credentials

    def values(self):
        return _ValuesResource(self._session, self._credentials)

    def get(self, spreadsheetId, fields=None):
        return _SpreadsheetGetRequest(
            self._session, self._credentials, spreadsheetId, fields
        )


class _SpreadsheetGetRequest:
    BASE = "https://sheets.googleapis.com/v4/spreadsheets"

    def __init__(self, session, credentials, spreadsheet_id, fields):
        self._session = session
        self._credentials = credentials
        self._spreadsheet_id = spreadsheet_id
        self._fields = fields

    def execute(self):
        import google.auth.transport.requests as ga_requests

        self._credentials.refresh(ga_requests.Request(session=self._session))
        url = f"{self.BASE}/{self._spreadsheet_id}"
        headers = {"Authorization": f"Bearer {self._credentials.token}"}
        params = {"fields": self._fields} if self._fields else None
        resp = _request_with_retries(
            lambda: self._session.get(
                url, headers=headers, params=params, timeout=60
            )
        )
        resp.raise_for_status()
        return resp.json()


class _ValuesResource:
    BASE = "https://sheets.googleapis.com/v4/spreadsheets"

    def __init__(self, session, credentials):
        self._session = session
        self._credentials = credentials

    def get(self, spreadsheetId, range):
        return _GetRequest(self._session, self._credentials, spreadsheetId, range)

    def update(self, spreadsheetId, range, valueInputOption, body):
        return _UpdateRequest(
            self._session, self._credentials, spreadsheetId, range, valueInputOption, body
        )

    def batchUpdate(self, spreadsheetId, body):
        return _BatchUpdateRequest(self._session, self._credentials, spreadsheetId, body)


def _request_with_retries(request_fn, attempts: int = 4, base_delay: float = 1.0):
    """对 Google API HTTP 请求做轻量重试，兜住代理/网络偶发断连。"""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return request_fn()
        except http_requests.RequestException as exc:
            last_error = exc
            if attempt == attempts:
                break
            time.sleep(base_delay * attempt)
    raise last_error


class _GetRequest:
    def __init__(self, session, credentials, spreadsheet_id, range_name):
        self._session = session
        self._credentials = credentials
        self._spreadsheet_id = spreadsheet_id
        self._range = range_name

    def execute(self):
        import google.auth.transport.requests as ga_requests

        # refresh token if needed
        self._credentials.refresh(ga_requests.Request(session=self._session))

        url = f"{_ValuesResource.BASE}/{self._spreadsheet_id}/values/{self._range}"
        headers = {"Authorization": f"Bearer {self._credentials.token}"}
        resp = _request_with_retries(
            lambda: self._session.get(url, headers=headers, timeout=60)
        )
        resp.raise_for_status()
        return resp.json()


class _UpdateRequest:
    def __init__(
        self,
        session,
        credentials,
        spreadsheet_id,
        range_name,
        value_input_option,
        body,
    ):
        self._session = session
        self._credentials = credentials
        self._spreadsheet_id = spreadsheet_id
        self._range = range_name
        self._value_input_option = value_input_option
        self._body = body

    def execute(self):
        import google.auth.transport.requests as ga_requests

        # refresh token if needed
        self._credentials.refresh(ga_requests.Request(session=self._session))

        url = f"{_ValuesResource.BASE}/{self._spreadsheet_id}/values/{self._range}"
        headers = {"Authorization": f"Bearer {self._credentials.token}"}
        resp = _request_with_retries(
            lambda: self._session.put(
                url,
                headers=headers,
                params={"valueInputOption": self._value_input_option},
                json=self._body,
                timeout=60,
            )
        )
        resp.raise_for_status()
        return resp.json()


class _BatchUpdateRequest:
    def __init__(self, session, credentials, spreadsheet_id, body):
        self._session = session
        self._credentials = credentials
        self._spreadsheet_id = spreadsheet_id
        self._body = body

    def execute(self):
        import google.auth.transport.requests as ga_requests

        # refresh token if needed
        self._credentials.refresh(ga_requests.Request(session=self._session))

        url = f"{_ValuesResource.BASE}/{self._spreadsheet_id}/values:batchUpdate"
        headers = {"Authorization": f"Bearer {self._credentials.token}"}
        resp = _request_with_retries(
            lambda: self._session.post(
                url,
                headers=headers,
                json=self._body,
                timeout=120,
            )
        )
        resp.raise_for_status()
        return resp.json()


# ═══════════════════════════════════════════════════════════════
# API 交互：Asana（基于 Asana SDK 5.x）
# ═══════════════════════════════════════════════════════════════

# ── Asana SDK 5.x 适配层 ──────────────────────────────────

class AsanaClient:
    """
    Asana SDK 5.x 适配器 — 对外暴露与旧版 SDK 兼容的 .sections / .tasks 接口。
    便于单元测试用 MagicMock 替换。
    """

    def __init__(self, access_token: str):
        from asana import ApiClient, Configuration
        from asana.api.sections_api import SectionsApi
        from asana.api.stories_api import StoriesApi
        from asana.api.tasks_api import TasksApi

        config = Configuration()
        config.access_token = access_token
        self._api_client = ApiClient(config)
        self._sections_api = SectionsApi(self._api_client)
        self._stories_api = StoriesApi(self._api_client)
        self._tasks_api = TasksApi(self._api_client)

    @property
    def sections(self):
        return _SectionsFacade(self._sections_api)

    @property
    def tasks(self):
        return _TasksFacade(self._tasks_api)

    @property
    def stories(self):
        return _StoriesFacade(self._stories_api)


class _SectionsFacade:
    """将 SDK 5.x SectionsApi 适配为旧版链式调用风格。"""

    def __init__(self, api):
        self._api = api

    def get_sections_for_project(self, project_gid):
        return list(self._api.get_sections_for_project(project_gid, {}))

    def create_section_for_project(self, project_gid, body):
        result = self._api.create_section_for_project(
            project_gid, {"body": {"data": body}}
        )
        return result

    def add_task_for_section(self, section_gid, task_gid):
        """Move an existing project task into ``section_gid``."""
        return self._api.add_task_for_section(
            section_gid,
            {"body": {"data": {"task": task_gid}}},
        )


class _TasksFacade:
    """将 SDK 5.x TasksApi 适配为旧版链式调用风格。"""

    def __init__(self, api):
        self._api = api

    def get_task(self, task_gid, opt_fields=None):
        opts = {}
        if opt_fields:
            opts['opt_fields'] = ','.join(opt_fields) if isinstance(opt_fields, list) else opt_fields
        return self._api.get_task(task_gid, opts)

    def set_parent(self, task_gid, parent_gid):
        return self._api.set_parent_for_task({'data': {'parent': parent_gid}}, task_gid, {})

    def get_tasks_for_section(self, section_gid, opt_fields=None):
        opts = {}
        if opt_fields:
            opts["opt_fields"] = ",".join(opt_fields) if isinstance(opt_fields, list) else opt_fields
        return list(self._api.get_tasks_for_section(section_gid, opts))

    def search_tasks_for_workspace(self, workspace_gid, text="", opt_fields=None):
        """Search workspace tasks, used to discover empty date parent tasks."""
        opts = {}
        if text:
            opts["text"] = text
        if opt_fields:
            opts["opt_fields"] = ",".join(opt_fields) if isinstance(opt_fields, list) else opt_fields
        return list(self._api.search_tasks_for_workspace(workspace_gid, opts))

    def create_task(self, body):
        result = self._api.create_task({"data": body}, {})
        return result

    def update_task(self, task_gid, body):
        result = self._api.update_task({"data": body}, task_gid, {})
        return result


class _StoriesFacade:
    """Adapt Asana's Stories API to the small surface used by the GUI."""

    def __init__(self, api):
        self._api = api

    def get_stories_for_task(self, task_gid, opt_fields=None):
        opts = {}
        if opt_fields:
            opts["opt_fields"] = (
                ",".join(opt_fields) if isinstance(opt_fields, list) else opt_fields
            )
        return list(self._api.get_stories_for_task(task_gid, opts))

    def create_comment(self, task_gid: str, text: str):
        return self._api.create_story_for_task(
            {"data": {"text": text}}, task_gid, {}
        )


def _build_asana_client(access_token=None):
    """构建 Asana 适配客户端。

    Args:
        access_token: Asana Personal Access Token，默认用模块级 ASANA_PAT。
    """
    if access_token is None:
        access_token = ASANA_PAT
    try:
        return AsanaClient(access_token)
    except ImportError:
        sys.exit("缺少依赖，请运行：pip install asana")


def build_asana_client(asana_pat: str = None):
    """Build only the Asana client for lightweight task-list operations."""
    try:
        return AsanaClient(asana_pat or ASANA_PAT)
    except ImportError as exc:
        raise RuntimeError("缺少 Asana 依赖，请安装 auto_asana/requirements.txt") from exc


def build_sync_clients(
    sa_file: str = None,
    asana_pat: str = None,
    proxy_url: str = None,
):
    """
    构建 Google Sheets 和 Asana 双客户端（GUI 集成入口）。

    Args:
        sa_file:    Google Service Account JSON 文件路径。
        asana_pat:  Asana Personal Access Token。
        proxy_url:  代理地址（如 http://127.0.0.1:7897）。

    Returns:
        (gs_service, asana_client) 元组。
    """
    gs_service = _build_gs_service(sa_file=sa_file, proxy_url=proxy_url)
    asana_client = _build_asana_client(access_token=asana_pat)
    return gs_service, asana_client


# ── Asana 业务函数（接口不变，与测试一致） ──────────────────


def parse_asana_precheck_task(task: dict[str, Any]) -> AsanaPrecheckTask:
    """Extract package, UP2 AppId and GP link from one Asana task."""
    notes = str(task.get("notes") or "")

    def note_value(label_pattern: str) -> str:
        match = re.search(
            rf"(?im)^\s*(?:{label_pattern})\s*[:：]\s*(.*?)\s*$",
            notes,
        )
        return match.group(1).strip() if match else ""

    package_name = note_value(r"包名|package(?:[_ ]?name)?")
    up2_appid = note_value(r"UP2\s*appid|appid")
    gp_link = note_value(r"GP\s*链接|Google\s*Play(?:\s*链接)?|gp_link")

    if gp_link:
        markdown_match = re.search(r"\[[^\]]*\]\((https?://[^)\s]+)\)", gp_link)
        url_match = re.search(r"https?://[^\s\])]+", gp_link)
        if markdown_match:
            gp_link = markdown_match.group(1)
        elif url_match:
            gp_link = url_match.group(0).rstrip(".,，。")

    if not package_name and gp_link:
        parsed = urllib.parse.urlparse(gp_link)
        package_name = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0].strip()
    if not package_name:
        name = str(task.get("name") or "").strip()
        package_name = re.sub(r"^聚合/动作适配", "", name).strip()

    return AsanaPrecheckTask(
        gid=str(task.get("gid") or ""),
        name=str(task.get("name") or ""),
        package_name=package_name,
        up2_appid=up2_appid,
        gp_link=gp_link,
        notes=notes,
        completed=bool(task.get("completed", False)),
        permalink_url=str(task.get("permalink_url") or ""),
    )


def get_asana_tasks_for_date(
    client,
    project_gid: str,
    today: Optional[date] = None,
) -> dict:
    """Read tasks only from the Asana section matching ``today``.

    Tasks are sorted by ``created_at`` descending to match the Asana list view's
    “建立日期 → 递减” setting.  Asana view sorting is client-side metadata and
    is not reflected in the section API's response order.  Tasks without a
    creation timestamp are placed last while preserving their API order.
    """
    _, section_name = generate_target_dates(today)
    sections = client.sections.get_sections_for_project(project_gid)
    section = next(
        (
            item for item in sections
            if str(item.get("name") or "").strip() == section_name
        ),
        None,
    )
    if section is None:
        return {
            "section_name": section_name,
            "section_gid": "",
            "tasks": [],
        }

    section_gid = str(section.get("gid") or "")
    raw_tasks = client.tasks.get_tasks_for_section(
        section_gid,
        opt_fields=[
            "gid",
            "name",
            "notes",
            "completed",
            "permalink_url",
            "created_at",
        ],
    )
    indexed_tasks = list(enumerate(raw_tasks))
    tasks_with_created_at = [
        item for item in indexed_tasks
        if str(item[1].get("created_at") or "").strip()
    ]
    tasks_without_created_at = [
        item for item in indexed_tasks
        if not str(item[1].get("created_at") or "").strip()
    ]
    tasks_with_created_at.sort(
        key=lambda item: str(item[1].get("created_at") or ""),
        reverse=True,
    )
    raw_tasks = [
        task for _index, task in tasks_with_created_at + tasks_without_created_at
    ]
    tasks = []
    comment_status_errors = []
    for raw_task in raw_tasks:
        task = parse_asana_precheck_task(raw_task)
        if not task.completed and task.gid:
            try:
                stories = client.stories.get_stories_for_task(
                    task.gid,
                    opt_fields=["text", "resource_subtype", "type", "created_at"],
                )
                stage_statuses = classify_precheck_workflow_stages(
                    list(stories or [])
                )
                task = replace(
                    task,
                    workflow_status=stage_statuses.workflow_status,
                    workflow_terminal=stage_statuses.terminal,
                    precheck_status=stage_statuses.precheck_status,
                    aggregation_detection_status=(
                        stage_statuses.aggregation_detection_status
                    ),
                    backend_submission_status=(
                        stage_statuses.backend_submission_status
                    ),
                    interstitial_replay_status=(
                        stage_statuses.interstitial_replay_status
                    ),
                    rewarded_replay_status=stage_statuses.rewarded_replay_status,
                    action_adaptation_status=stage_statuses.action_adaptation_status,
                    final_business_status=stage_statuses.final_business_status,
                )
            except Exception as exc:
                comment_status_errors.append(
                    {"task_gid": task.gid, "package_name": task.package_name, "error": str(exc)}
                )
        tasks.append(task)

    return {
        "section_name": section_name,
        "section_gid": section_gid,
        "tasks": tasks,
        "comment_status_errors": comment_status_errors,
    }


def build_precheck_asana_comment(result: dict) -> str:
    """Build an Asana comment for a terminal or reviewable precheck result."""
    code = str(result.get("code") or "UNKNOWN")
    package_name = str(result.get("package_name") or "").strip()
    messages = {
        "GOOGLE_NO_PACKAGE": "google无包",
        "ALL_NETWORK_NO_PACKAGE": "全网无包，暂不适配",
        "APKCOMBO_AVAILABLE": "Google Play 无法下载，但 APKCombo 存在包体，等待第三方下载",
        "APKCOMBO_CHECK_FAILED": "APKCombo 自动核验失败，需要人工确认",
        "APKPURE_AVAILABLE": "APKCombo 异常任务已尝试 APKPure 下载",
        "APKPURE_CHECK_FAILED": "APKPure 下载或安装未成功，保留待确认",
        "THIRD_PARTY_DOWNLOAD": "按所选策略尝试第三方下载",
        "THIRD_PARTY_CHECK_FAILED": "第三方下载或安装未成功，保留待确认",
        "IAP_ONLY": "应用内购，无广告，加黑",
        "JAPANESE_PACKAGE": "日本包体，加黑",
        "GOOGLE_LOGIN_REVIEW": "Google 登录待人工确认：请人工检查游客、跳过或其他免登录入口；本轮仅记录 Asana，不修改后台、A2 开关或包缓存",
        "LOGIN_ENTRY_REVIEW": "登录入口待复检：请人工确认免登录入口；本轮仅记录 Asana，不修改后台、A2 开关或包缓存",
        "NO_ADS_OR_IAP": "未发现广告或应用内购标识，继续下载安装并自动适配（不加黑）",
        "DEVICE_UNSUPPORTED": "当前设备暂不支持此应用，跳过适配",
        "COUNTRY_UNSUPPORTED": "当前账号所在国家或地区不支持下载此应用，跳过适配",
        "UNKNOWN": "Google Play 页面预检暂时无法判断，需要人工确认",
        "INSTALL_FAILED": "检测到包含广告，但 Google Play 自动下载安装失败，需要人工确认",
        "APP_CRASHED": "包体闪退，暂不适配",
        "APP_EXITED": (
            "应用启动后进程正常退出，未发现明确崩溃堆栈；"
            "保留为启动待复检并继续完整自动适配"
        ),
        "LAUNCH_FAILED": "应用无法正常启动，需要人工确认",
    }
    message = messages.get(code)
    if code == "APP_FOREGROUND_NOT_CONFIRMED":
        message = specific_review_status(code, result.get("detail"))
    if not message:
        return ""

    marker = f"【APK Tool 页面预检：{code}】"
    lines = [marker, message]
    if package_name:
        lines.append(f"包名：{package_name}")
    backend = result.get("backend_blacklist") or {}
    if code in {"IAP_ONLY", "JAPANESE_PACKAGE"} and backend:
        if backend.get('a2_disable_verified') is True:
            lines.append('后台回读：A2 已关闭（a2_open=false）')
        if 'reason_verified' in backend:
            lines.append('后台原因：' + ('Block 原因已确认' if backend['reason_verified'] else 'Block 原因未确认'))
        elif backend.get('ok') and backend.get('a2_disable_verified') is True:
            lines.append('后台回读：Block 原因已确认')
        if 'cache_refresh_verified' in backend:
            lines.append('包缓存：' + ('刷新已确认' if backend['cache_refresh_verified'] else '刷新未确认'))
        if not backend.get('ok'):
            lines.append('后台同步待确认：' + str(backend.get('message') or '需要补查'))
    detail = str(result.get("detail") or "").strip()
    if detail:
        lines.append(f"识别说明：{detail}")
    evidence_fingerprint = str(result.get("evidence_fingerprint") or "").strip()
    if evidence_fingerprint:
        lines.append(f"证据指纹：{evidence_fingerprint}")
    unknown_signature = str(result.get("unknown_signature") or "").strip()
    if unknown_signature:
        lines.append(f"未知异常模式：{unknown_signature}")
    return "\n".join(lines)


RESETTABLE_PRECHECK_STATUSES = frozenset({
    "准备下载", "下载中", "后台下载中", "补下载中", "待补下载", "下载已暂停",
    "Google登录待人工确认",
    "登录入口待复检",
    "自动化失败", "工具执行异常", "参数提取异常", "待人工检查", "待人工", "待处理", "第三方下载待确认", "加黑状态待核验",
    "APKCombo有包", "APKCombo待确认", "APKPure待确认",
    "日志采集异常", "参数补查失败", "检测报告未完成",
    "包体闪退", "启动失败", "启动待复检", "前台状态待复检", "自动化检测异常", "检测超时待复检", "日志采集待复检", "SDK环境待复检", "注入网络异常待复检", "安装失败", "回放失败",
    "参数待确认", "聚合id识别为空", "聚合类型识别为空", "非游戏参数为空",
    "af_key为空", "AppLovin SDK Key为空，暂不适配",
    "后台提交失败", "后台回读待确认", "缓存清除失败",
    "广告未触发待验证", "广告展示待验证", "回放环境待复检",
    "聚合推断待复检", "MAX推断待复检", "TradPlus暂不适配",
    "TradPlus聚合未识别出聚合广告id，暂不适配",
}) | SPECIFIC_REVIEW_STATUSES


def reset_automation_failed_tasks_for_date(
    client, project_gid: str, task_gids: set[str], today: Optional[date] = None,
) -> dict:
    """Reset fresh unfinished failed/review/pending tasks; retain history."""
    result = get_asana_tasks_for_date(client, project_gid, today=today)
    reset_gids = set()
    errors = [{"task_gid": str(item.get("task_gid") or ""),
               "error": "最新评论读取失败，未重置：" + str(item.get("error") or "未知错误")}
              for item in result.get("comment_status_errors", [])
              if str(item.get("task_gid") or "") in task_gids]
    unreadable_gids = {item["task_gid"] for item in errors}
    updated_tasks = []
    for task in result.get("tasks", []):
        current_status = task.workflow_status or (
            "待处理" if not task.workflow_terminal else ""
        )
        if (
            task.gid in task_gids and task.gid not in unreadable_gids and not task.completed
            and (current_status in RESETTABLE_PRECHECK_STATUSES
                 or is_execution_error_status(current_status) or is_specific_review_status(current_status))
        ):
            try:
                # Do not deduplicate this marker: a task can fail again after
                # an earlier reset, and each operator request needs a new story.
                client.stories.create_comment(
                    task.gid,
                    "【APK Tool 自动化适配：RECHECK_REQUESTED】\n"
                    f"手动重置任务状态（原状态：{current_status}），重新进行页面预检和自动适配。\n"
                    f"包名：{task.package_name or task.name}",
                )
            except Exception as exc:
                errors.append({"task_gid": task.gid, "error": str(exc)})
            else:
                reset_gids.add(task.gid)
                task = replace(
                    task, workflow_status="待处理", workflow_terminal=False,
                    precheck_status="", aggregation_detection_status="",
                    backend_submission_status="", interstitial_replay_status="",
                    rewarded_replay_status="", action_adaptation_status="",
                    final_business_status="",
                )
        updated_tasks.append(task)
    return {
        **result, "tasks": updated_tasks, "reset_gids": reset_gids,
        "reset_errors": errors,
        "reset_skipped": len(task_gids - reset_gids - {e["task_gid"] for e in errors}),
    }


def add_precheck_comment_once(client, task_gid: str, result: dict) -> bool:
    """Add one idempotent precheck comment; return whether it was created."""
    comment = build_precheck_asana_comment(result)
    if not comment:
        return False
    marker = comment.splitlines()[0]
    stories = client.stories.get_stories_for_task(
        task_gid,
        opt_fields=["text", "resource_subtype", "type", "created_at"],
    )
    # A reset starts a new detection round; old identical evidence must not
    # suppress the new outcome and leave Asana stuck at RECHECK_REQUESTED.
    ordered = sorted(enumerate(stories or []),
                     key=lambda item: (str(item[1].get('created_at') or ''), item[0]))
    current_run = []
    for _index, story in ordered:
        if '【APK Tool 自动化适配：RECHECK_REQUESTED】' in str(story.get('text') or ''):
            current_run.clear()
        else:
            current_run.append(story)
    has_previous_precheck = False
    current_fingerprint = str(result.get("evidence_fingerprint") or "").strip()
    fingerprint_re = re.compile(r"证据指纹：([0-9a-f]{16})", re.IGNORECASE)
    for story in current_run:
        text = str(story.get("text") or "")
        if marker in text:
            # The meaning of NO_ADS_OR_IAP changed: old comments incorrectly
            # blacklisted these tasks.  Write one correcting comment instead
            # of treating the legacy marker as already handled.
            if (
                result.get("code") == "NO_ADS_OR_IAP"
                and "加黑" in text
                and "不加黑" not in text
            ):
                has_previous_precheck = True
                continue
            existing_match = fingerprint_re.search(text)
            existing_fingerprint = existing_match.group(1) if existing_match else ""
            if not current_fingerprint or existing_fingerprint == current_fingerprint:
                return False
            # Same status code but a different root cause: keep a new comment
            # so the Asana history records the changed evidence.
            has_previous_precheck = True
            continue
        if "【APK Tool 页面预检：" in text:
            has_previous_precheck = True
    if has_previous_precheck:
        comment += "\n更正说明：此前的自动预检结论已被本次结果替代，请以本条为准。"
    client.stories.create_comment(task_gid, comment)
    return True


def find_or_create_section(client, project_gid: str, section_name: str) -> str:
    """
    在 Asana 项目中查找或创建指定名称的区段（幂等）。

    Args:
        client:       AsanaClient 实例或 MagicMock。
        project_gid:  项目 GID。
        section_name: 区段名称（如 "6.8执行"）。

    Returns:
        已有或新创建的 Section GID。
    """
    sections = client.sections.get_sections_for_project(project_gid)
    for section in sections:
        if section.get("name") == section_name:
            return section["gid"]

    new_section = client.sections.create_section_for_project(
        project_gid, {"name": section_name}
    )
    return new_section["gid"]


def find_matching_adaptation_parent_task(
    client,
    target_date: date,
    workspace_gid: str = WORKSPACE_GID,
    preferred_parent_gid: str = "",
) -> AsanaDateParent:
    """Use the specified parent or choose the narrowest current date range.

    If no current parent is found, use the historical parent with the most
    recent end date. Ties at either priority require an explicit choice.
    """
    if preferred_parent_gid:
        gid = str(preferred_parent_gid).strip()
        if not re.fullmatch(r'\d+', gid):
            raise RuntimeError('指定父任务 GID 无效，未执行同步')
        try:
            raw = client.tasks.get_task(gid, opt_fields=[
                'gid', 'name', 'completed', 'workspace.gid', 'parent.gid'])
        except Exception as exc:
            raise RuntimeError(f'指定父任务读取失败，未切换到其他父表：{exc}') from exc
        parsed = parse_asana_adaptation_parent_task(raw)
        parent = raw.get('parent')
        # A date parent can itself be a subtask of the monthly overview.
        # Reject malformed/self references, not a valid container hierarchy.
        parent_valid = parent is None or (isinstance(parent, dict)
            and re.fullmatch(r'\d+', str(parent.get('gid') or ''))
            and str(parent['gid']) != gid)
        if (str(raw.get('gid') or '') != gid
                or str((raw.get('workspace') or {}).get('gid') or '') != str(workspace_gid)
                or raw.get('completed') is not False or not parent_valid or not parsed):
            raise RuntimeError('指定父任务校验失败：请检查工作区、完成状态、日期标题及上级引用；未执行同步')
        if not parsed.start_date <= target_date <= parsed.end_date:
            raise RuntimeError(f'指定父任务日期不匹配：{parsed.name} 不包含 {target_date.isoformat()}，请更新父任务后重试')
        return parsed

    expected_name = expected_adaptation_parent_name(target_date)
    week_start = target_date - timedelta(days=target_date.weekday())
    week_end = week_start + timedelta(days=4)
    search_text = (
        f"{_compact_asana_date(week_start)}-"
        f"{week_end.month}.{week_end.day}"
    )
    opt_fields = ["gid", "name", "parent.gid", "parent.name"]
    def _search(text: str) -> list[dict[str, Any]]:
        try:
            return list(client.tasks.search_tasks_for_workspace(
                workspace_gid,
                text=text,
                opt_fields=opt_fields,
            ) or [])
        except Exception as exc:
            raise RuntimeError(
                f"Asana 日期父表检查失败，无法查询工作区任务（{expected_name}）：{exc}"
            ) from exc

    def _collect(raw_tasks: list[dict[str, Any]]) -> dict[str, AsanaDateParent]:
        parents: dict[str, AsanaDateParent] = {}
        for raw_task in raw_tasks:
            candidates = [raw_task]
            nested_parent = raw_task.get("parent")
            if isinstance(nested_parent, dict):
                candidates.append(nested_parent)
            for candidate in candidates:
                parsed = parse_asana_adaptation_parent_task(candidate)
                if parsed:
                    parents[parsed.gid] = parsed
        return parents

    # A full-week result can coexist with a shorter period whose title does
    # not contain the exact week token. Compare both search results together.
    candidates = _collect(_search(search_text))
    candidates.update(_collect(_search("聚合/动作适配")))
    current = [item for item in candidates.values() if item.start_date <= target_date <= item.end_date]
    if current:
        shortest = min(item.end_date - item.start_date for item in current)
        narrowest = [item for item in current if item.end_date - item.start_date == shortest]
        if len(narrowest) == 1:
            return narrowest[0]
        choices = "、".join(f"{item.name}（{item.gid}）" for item in narrowest)
        raise RuntimeError(
            f"Asana 日期父表检查中止：{expected_name} 存在多个当期父表，日期范围并列最窄：{choices}。"
            "请指定本次同步使用的父任务。"
        )

    historical = [
        item for item in candidates.values()
        if item.end_date < target_date
    ]
    if historical:
        latest_end = max(item.end_date for item in historical)
        latest = [item for item in historical if item.end_date == latest_end]
        if len(latest) == 1:
            return latest[0]
        choices = "、".join(f"{item.name}（{item.gid}）" for item in latest)
        raise RuntimeError(
            "Asana 日期父表检查中止：最新历史父表存在多个候选："
            f"{choices}。请保留一个后再同步。"
        )

    raise RuntimeError(
        f"Asana 日期父表检查中止：本次同步日期为 {target_date.isoformat()}，"
        f"未找到当期父表 {expected_name}，也没有可回退的历史父表。"
        "程序不会继续使用配置中的旧父任务 GID。"
    )


def get_existing_task_names(client, section_gid: str) -> set[str]:
    """
    获取指定区段下已有任务的名称集合。

    Args:
        client:      AsanaClient 实例或 MagicMock。
        section_gid: 区段 GID。

    Returns:
        任务名称的 set[str]。
    """
    tasks = client.tasks.get_tasks_for_section(
        section_gid, opt_fields=["name"]
    )
    return {task["name"] for task in tasks}


def get_existing_tasks_by_name(
    client,
    section_gid: str,
    project_gid: str,
) -> dict[str, AsanaTaskInfo]:
    """获取指定区段下已有任务，并按任务名映射为 AsanaTaskInfo。"""
    tasks = client.tasks.get_tasks_for_section(
        section_gid,
        opt_fields=["gid", "name", "permalink_url", "notes"],
    )
    result: dict[str, AsanaTaskInfo] = {}
    for task in tasks:
        gid = task["gid"]
        name = task["name"]
        link = task.get("permalink_url") or build_asana_task_link(project_gid, gid)
        result[name] = AsanaTaskInfo(name, gid, link, task.get("notes") or "")
    return result


def get_unfinished_tasks_by_name_from_section(
    client,
    section_gid: str,
    project_gid: str,
) -> dict[str, AsanaTaskInfo]:
    """Return unfinished tasks in a section, keyed by task name."""
    tasks = client.tasks.get_tasks_for_section(
        section_gid,
        opt_fields=["gid", "name", "permalink_url", "notes", "completed"],
    )
    result: dict[str, AsanaTaskInfo] = {}
    for task in tasks:
        if bool(task.get("completed")):
            continue
        gid = str(task.get("gid") or "").strip()
        name = str(task.get("name") or "").strip()
        if not gid or not name:
            continue
        link = task.get("permalink_url") or build_asana_task_link(project_gid, gid)
        result[name] = AsanaTaskInfo(name, gid, link, task.get("notes") or "")
    return result


def migrate_previous_day_tasks(
    client,
    project_gid: str,
    target_section_gid: str,
    wanted_task_names: list[str],
    today: Optional[date] = None,
    *,
    delisted_task_names: Optional[set[str]] = None,
) -> dict[str, AsanaTaskInfo]:
    """Reuse unfinished tasks from yesterday instead of creating duplicates.

    Asana's immutable ``created_at`` cannot be rewritten. Moving the existing
    task to today's section preserves its GID, description, comments and other
    history while making it part of today's execution queue.
    """
    current_day = today or date.today()
    _, previous_section_name = generate_target_dates(current_day - timedelta(days=1))
    sections = client.sections.get_sections_for_project(project_gid)
    previous_section = next(
        (
            section for section in sections
            if str(section.get("name") or "").strip() == previous_section_name
        ),
        None,
    )
    if not previous_section:
        return {}

    previous_tasks = get_unfinished_tasks_by_name_from_section(
        client,
        str(previous_section.get("gid") or ""),
        project_gid,
    )
    wanted = set(wanted_task_names)
    migrated: dict[str, AsanaTaskInfo] = {}
    for task_name, task_info in previous_tasks.items():
        if task_name not in wanted:
            continue
        stories = client.stories.get_stories_for_task(
            task_info.gid,
            opt_fields=["text", "resource_subtype", "type", "created_at"],
        )
        stages = classify_precheck_workflow_stages(list(stories or []))
        if stages.final_business_status == PACKAGE_DELISTED_STATUS:
            if delisted_task_names is not None:
                delisted_task_names.add(task_name)
            continue
        client.sections.add_task_for_section(target_section_gid, task_info.gid)
        migrated[task_name] = task_info
    return migrated


def create_tasks_for_packages(
    client,
    project_gid: str,
    section_gid: str,
    packages: list[str],
    workspace_gid: str = WORKSPACE_GID,
    parent_task_gid: str = PARENT_TASK_GID,
    notes_by_name: Optional[dict[str, str]] = None,
) -> dict[str, AsanaTaskInfo]:
    """
    为给定任务名列表创建 Asana 任务，绑定到指定项目与区段。

    Args:
        client:       AsanaClient 实例或 MagicMock。
        project_gid:  项目 GID。
        section_gid:  区段 GID（任务将归入此区段）。
        packages:     待创建的任务名列表（应为增量差集结果）。
        workspace_gid: 工作区 GID。
        parent_task_gid: 父任务 GID，新建任务将作为其子任务。
        notes_by_name: 任务名到 Asana 描述的映射。

    Returns:
        任务名到 AsanaTaskInfo 的映射。
    """
    created: dict[str, AsanaTaskInfo] = {}
    for pkg_name in packages:
        body = {
            "workspace": workspace_gid,
            "name": pkg_name,
            "parent": parent_task_gid,
            "memberships": [
                {"project": project_gid, "section": section_gid}
            ],
        }
        notes = (notes_by_name or {}).get(pkg_name)
        if notes:
            body["notes"] = notes
        task = client.tasks.create_task(body)
        gid = task["gid"]
        link = task.get("permalink_url") or build_asana_task_link(project_gid, gid)
        created[pkg_name] = AsanaTaskInfo(pkg_name, gid, link, notes or "")
    return created


def update_task_notes_for_packages(
    client,
    tasks_by_name: dict[str, AsanaTaskInfo],
    notes_by_name: dict[str, str],
) -> int:
    """把包信息描述写入已有或新建的 Asana 任务。"""
    updated = 0
    for task_name, notes in notes_by_name.items():
        task_info = tasks_by_name.get(task_name)
        if not task_info or not notes:
            continue
        merged_notes = merge_asana_task_notes(task_info.notes, notes)
        if merged_notes == task_info.notes:
            continue
        client.tasks.update_task(task_info.gid, {"notes": merged_notes})
        updated += 1
    return updated


# ═══════════════════════════════════════════════════════════════
# 编排：主同步流程
# ═══════════════════════════════════════════════════════════════

def sync_packages(
    gs_service,
    asana_client,
    sheet_id: str,
    project_gid: str,
    sheet_name: str = "",
    today: Optional[date] = None,
    parent_task_gid: str = PARENT_TASK_GID,
    notes_by_name: Optional[dict[str, str]] = None,
    validated_parent_task: Optional[AsanaDateParent] = None,
    preferred_parent_task_gid: str = "",
) -> dict:
    """
    主同步编排函数 — Sheet → 过滤 → 差集 → Asana 增量同步（幂等）。

    Args:
        gs_service:   Google Sheets API service。
        asana_client: Asana API client。
        sheet_id:     Google Sheet ID。
        project_gid:  Asana 项目 GID。
        sheet_name:   工作表名称（如 "26年5-6月"），空则读全表。
        today:        可选，注入日期用于测试。
        parent_task_gid: 历史兼容参数；实际父任务由同步日期自动匹配。
        validated_parent_task: 可选，已在本次组合流程开始前校验过的日期父表。
        preferred_parent_task_gid: 明确启用的指定父任务；必须属于当前日期，失败不回退。

    Returns:
        dict 同步结果摘要。
    """
    # 1. 日期
    sync_date = today or date.today()
    sheet_date, section_name = generate_target_dates(sync_date)

    # 2. 读取 Sheet
    range_name = f"{sheet_name}!A:AZ" if sheet_name else "A:AZ"
    raw_data = get_sheet_data(gs_service, sheet_id, range_name)

    # 3. 筛选包名
    packages = filter_packages(raw_data, sheet_date)

    # 3.5 拼接任务标题前缀（与已有任务命名保持一致，确保 diff 能匹配）
    task_names = unique_task_names_from_package_rows(packages)
    task_notes_by_name = task_descriptions_from_package_rows(packages)
    if notes_by_name:
        task_notes_by_name.update({k: v for k, v in notes_by_name.items() if v})

    # 4. 安全前置检查：优先使用当期父表；当新父表尚未创建时允许使用
    #    目标日期之前最新的历史父表。这个检查必须位于任何 Asana 写入之前。
    adaptation_parent = validated_parent_task
    if preferred_parent_task_gid and adaptation_parent is not None:
        if (adaptation_parent.gid != preferred_parent_task_gid
                or not adaptation_parent.start_date <= sync_date <= adaptation_parent.end_date):
            raise RuntimeError('预校验父任务与指定父任务或同步日期不一致，未执行同步')
    if adaptation_parent is None:
        if preferred_parent_task_gid:
            adaptation_parent = find_matching_adaptation_parent_task(
                asana_client, sync_date, preferred_parent_gid=preferred_parent_task_gid)
        else:
            adaptation_parent = find_matching_adaptation_parent_task(asana_client, sync_date)
    elif adaptation_parent.start_date > sync_date:
        raise RuntimeError(
            "Asana 日期父表检查中止：预校验的父表 "
            f"{adaptation_parent.name} 晚于本次同步日期 {sync_date.isoformat()}。"
        )

    # 5. 幂等区段
    section_gid = find_or_create_section(asana_client, project_gid, section_name)

    # 6. 定位任务链接列
    task_link_col = get_task_link_column_index(raw_data)

    # 7. 已有任务名 + 链接信息
    existing_tasks = get_existing_tasks_by_name(asana_client, section_gid, project_gid)
    existing_names = set(existing_tasks.keys())

    # 8. 先复用昨日仍未完成的同名任务，避免每天重复创建。CP 后台写入
    # Sheet 时已经把既有行的“完成时间”更新为今天；这里同步迁移 Asana 分组。
    missing_today_names = compute_diff(task_names, existing_names)
    delisted_task_names: set[str] = set()
    migrated_tasks = migrate_previous_day_tasks(
        asana_client,
        project_gid,
        section_gid,
        missing_today_names,
        today=today,
        delisted_task_names=delisted_task_names,
    )
    existing_tasks.update(migrated_tasks)
    existing_names.update(migrated_tasks.keys())
    if preferred_parent_task_gid:
        for migrated_task in migrated_tasks.values():
            asana_client.tasks.set_parent(migrated_task.gid, adaptation_parent.gid)

    # 9. 只有今天与昨日均不存在的任务才新建
    new_task_names = compute_diff(task_names, existing_names | delisted_task_names)

    # 10. 创建任务。parent_task_gid 作为历史配置参数保留兼容性，但不再
    #     决定新任务归属；实际使用每次由 Asana 日期父表检查解析出的 GID。
    created_tasks = create_tasks_for_packages(
        asana_client, project_gid, section_gid, new_task_names,
        parent_task_gid=adaptation_parent.gid,
        notes_by_name=task_notes_by_name,
    )

    # 11. 合并已有和新创建的任务链接映射
    task_links_by_name = {**existing_tasks, **created_tasks}

    # 11.5 写入/补齐 Asana 任务描述
    notes_updated_count = update_task_notes_for_packages(
        asana_client, task_links_by_name, task_notes_by_name
    )

    # 12. 回填任务链接
    if task_link_col is None:
        updates = []
        backfill_skipped = "missing_task_link_column"
    else:
        updates = plan_task_link_backfills(
            packages, task_links_by_name, sheet_name, task_link_col
        )
        backfill_task_links(gs_service, sheet_id, updates)
        backfill_skipped = None

    return {
        "sheet_date": sheet_date,
        "section_name": section_name,
        "section_gid": section_gid,
        "parent_task_gid": adaptation_parent.gid,
        "parent_task_name": adaptation_parent.name,
        "parent_task_start_date": adaptation_parent.start_date.isoformat(),
        "parent_task_end_date": adaptation_parent.end_date.isoformat(),
        "parent_task_fallback": adaptation_parent.end_date < sync_date,
        "total_packages": len(packages),
        "existing_count": len(existing_names),
        "migrated_count": len(migrated_tasks),
        "migrated_gids": [task.gid for task in migrated_tasks.values()],
        "new_count": len(new_task_names),
        "created_gids": [task.gid for task in created_tasks.values()],
        "notes_updated_count": notes_updated_count,
        "backfilled_count": len(updates),
        "backfilled_ranges": [u.range_name for u in updates],
        "backfill_skipped_reason": backfill_skipped,
    }


# ═══════════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════════

def main() -> None:
    """主入口：构建客户端 → 执行同步 → 打印结果。"""
    print("=" * 60)
    print("  Google Sheets → Asana 幂等同步")
    print("=" * 60)

    if not all((SHEET_ID, SHEET_NAME, PROJECT_GID)):
        raise SystemExit("请设置 APK_TOOL_SHEET_ID、APK_TOOL_SHEET_NAME 和 APK_TOOL_PROJECT_GID")

    # 1. 构建客户端
    print("\n[1/4] 初始化认证 ...")
    gs_service = _build_gs_service()
    asana_client = _build_asana_client()
    print("  认证通过 ✓")

    # 2. 日期
    sheet_date, section_name = generate_target_dates()
    print(f"\n[2/4] 目标日期: Sheet={sheet_date} / Section={section_name}")

    # 3. 执行同步
    print(f"\n[3/4] 执行同步 ...")
    print(f"  Sheet    : {SHEET_NAME}")
    print(f"  Project  : {PROJECT_GID}")

    result = sync_packages(
        gs_service=gs_service,
        asana_client=asana_client,
        sheet_id=SHEET_ID,
        project_gid=PROJECT_GID,
        sheet_name=SHEET_NAME,
    )

    # 4. 输出结果
    print(f"\n[4/4] 同步结果:")
    print(f"  Sheet 匹配日期 : {result['sheet_date']}")
    print(f"  Asana 区段名称 : {result['section_name']}")
    print(f"  Asana 区段 GID  : {result['section_gid']}")
    print(f"  Sheet 筛选包数 : {result['total_packages']}")
    print(f"  Asana 已有任务 : {result['existing_count']}")
    print(f"  本次新建任务   : {result['new_count']}")
    print(f"  本次回填链接   : {result['backfilled_count']}")
    if result["backfill_skipped_reason"]:
        print(f"  回填跳过原因   : {result['backfill_skipped_reason']}")
    if result["created_gids"]:
        print(f"  新建任务 GIDs  : {', '.join(result['created_gids'])}")
    print("=" * 60)

    if result["new_count"] == 0:
        print("✓ 幂等：无需新建任务，所有包名已存在。")
    else:
        print(f"✓ 同步完成：新建 {result['new_count']} 个任务。")


if __name__ == "__main__":
    main()
