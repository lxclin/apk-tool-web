"""Deterministic Android ad replay detection shared by desktop and Web flows.

The detector deliberately separates ad loading from a real display.  A replay
only succeeds when a display/impression/revenue callback belongs to the
configured ad unit and to an ad type that is required for the current task.
"""

from __future__ import annotations

import re
import json
from max_log_events import parse_max_log_event, parse_unity_max_event
from max_replay_diagnostics import MAX_DEBUGGER_ACTIVITY, MaxReplayDiagnostics, max_load_diagnostic_lines
from mediation_events import parse_mediation_event, EVENT_TAG
from replay_callbacks import parse_unified_callback
from replay_reporting import (replay_timing_lines, prior_display_lines, replay_progress_lines,
                              sdk_failure_message, replay_failure_detail)
from replay_activity import (ReplayActivityEvidence, OwnedReplayActivityEvidence,
                             main_process_pid, CODE as ACTIVITY_UNAVAILABLE)
from replay_configuration import ReplayConfiguration, CODE as CONFIGURATION_CHANGED
from sdk_runtime_guard import LevelPlayInitRecovery, TopOnLoadModeEvidence, LOAD_MODE_CODE
from replay_setup_guard import MediationSetupEvidence, CODE as MEDIATION_SETUP_CODE, MESSAGE as MEDIATION_SETUP_MESSAGE
from replay_progress_guard import SingleFormatProgressGuard, is_close_service_error
from launch_diagnostics import collect_launch_failure_diagnostics, summarize_launch_attempt, format_launch_diagnostics
from ad_unit_validation import normalize_ad_unit_id
from admob_environment import (AdmobModuleEvidence, diagnose as diagnose_admob_environment,
                               ISOLATION as ADMOB_ISOLATION_CODE, LOAD_FAILED as ADMOB_MODULE_FAILED_CODE,
                               ENV_CODES as ADMOB_ENV_CODES)
import queue
import subprocess
import threading
import time
from replay_rotation_policy import current_budget, BUDGET_REVIEW, REVIEW_CODES, minimum_start_budget
from dataclasses import dataclass, field
from typing import Callable, Iterable, Pattern

from adb_pusher import (
    PackageRuntimeMonitor,
    build_open_app_cmd,
    force_stop_app,
    get_adb_path,
    normalize_optional_parameter,
    parse_autodetector_fields,
    prioritized_ad_unit_ids,
    start_logcat_stream,
    stop_logcat_stream,
)


DEFAULT_REPLAY_TIMEOUT_SECONDS = 300
MIN_REPLAY_TIMEOUT_SECONDS = 10
MAX_REPLAY_TIMEOUT_SECONDS = 600
REPLAY_LOG_QUEUE_POLL_SECONDS = 0.25
REPLAY_IN_FLIGHT_GRACE_SECONDS = 30
REPLAY_TERMINAL_FAILURE_GRACE_SECONDS = 20
REPLAY_LOG_DRAIN_BATCH_SIZE = 512
REPLAY_PROGRESS_HEARTBEAT_SECONDS = 30
REWARDED_ENTRY_FIRST_CHECK_SECONDS = 45
REWARDED_ENTRY_RECHECK_SECONDS = 60
REWARDED_ENTRY_MAX_CHECKS = 3
FOREGROUND_WATCH_FIRST_CHECK_SECONDS = 30
FOREGROUND_WATCH_INTERVAL_SECONDS = 20
FOREGROUND_WATCH_MAX_CHECKS = 3
MAX_DEBUGGER_BLOCKED = 'REPLAY_MAX_DEBUGGER_BLOCKED'

INTERSTITIAL = "interstitial"
REWARDED = "rewarded"


def split_ad_unit_ids(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Return normalized, de-duplicated ad unit IDs in stable order."""
    if value is None:
        return ()
    chunks = [value] if isinstance(value, str) else list(value)
    result: list[str] = []
    for chunk in chunks:
        for item in re.split(r"[,，\s]+", str(chunk or "")):
            item = normalize_ad_unit_id(normalize_optional_parameter(item))
            if item and item not in result:
                result.append(item)
    return tuple(result)


def validate_replay_timeout(value: int | str | float) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("回放监听时间必须是整数") from exc
    if not MIN_REPLAY_TIMEOUT_SECONDS <= timeout <= MAX_REPLAY_TIMEOUT_SECONDS:
        raise ValueError(
            f"回放监听时间需为 {MIN_REPLAY_TIMEOUT_SECONDS}-"
            f"{MAX_REPLAY_TIMEOUT_SECONDS} 秒"
        )
    return timeout


@dataclass(frozen=True)
class ReplayExpectation:
    interstitial_ids: tuple[str, ...] = ()
    rewarded_ids: tuple[str, ...] = ()
    platform_log_token: str = ""

    @classmethod
    def from_values(
        cls,
        interstitial_ids: str | Iterable[str] | None,
        rewarded_ids: str | Iterable[str] | None,
        aggregation_verdict: str | None = None,
    ) -> "ReplayExpectation":
        if aggregation_verdict:
            interstitial_ids = prioritized_ad_unit_ids(", ".join(split_ad_unit_ids(interstitial_ids)), aggregation_verdict, "插屏聚合id")
            rewarded_ids = prioritized_ad_unit_ids(", ".join(split_ad_unit_ids(rewarded_ids)), aggregation_verdict, "激励视频聚合id")
        return cls(
            interstitial_ids=split_ad_unit_ids(interstitial_ids),
            rewarded_ids=split_ad_unit_ids(rewarded_ids),
            platform_log_token=replay_platform_log_token(aggregation_verdict),
        )

    @property
    def required_types(self) -> tuple[str, ...]:
        required: list[str] = []
        if self.interstitial_ids:
            required.append(INTERSTITIAL)
        if self.rewarded_ids:
            required.append(REWARDED)
        return tuple(required)

    def ids_for(self, ad_type: str) -> tuple[str, ...]:
        return self.interstitial_ids if ad_type == INTERSTITIAL else self.rewarded_ids


def replay_platform_log_token(aggregation_verdict: str | None) -> str:
    """Map the detected mediation verdict to the operator's Logcat keyword."""
    verdict = normalize_optional_parameter(aggregation_verdict).casefold()
    if "levelplay" in verdict or "level_play" in verdict:
        return "level"
    if "ironsource" in verdict or "iron_source" in verdict:
        return "iron"
    if "admob" in verdict:
        return "admob"
    if "topon" in verdict or "anythink" in verdict:
        return "topon"
    if "fyber" in verdict or "digital turbine" in verdict or "digitalturbine" in verdict:
        return "fyber"
    if "max" in verdict or "applovin" in verdict:
        return "max"
    if "tradplus" in verdict or "trad_plus" in verdict:
        return "tradplus"
    return ""


@dataclass
class AdTypeReplayState:
    required: bool
    expected_ids: tuple[str, ...]
    displayed: bool = False
    revenue_reported: bool = False
    request_observed: bool = False
    evidence: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    request_started_at: float | None = None
    last_load_seconds: float | None = None
    display_after_request_seconds: float | None = None
    last_failure_status: str = ''
    last_failure_reason: str = ''
    last_failure_code: str = ''
    last_failure_platform: str = ''
    last_request_status: str = ''
    load_timeout_source: str = ''
    load_callback_diagnosis: str = ''

    def as_dict(self) -> dict:
        return {
            "required": self.required,
            "expected_ids": list(self.expected_ids),
            "displayed": self.displayed,
            "revenue_reported": self.revenue_reported,
            "request_observed": self.request_observed,
            "evidence": list(self.evidence),
            "errors": list(self.errors),
            "last_load_seconds": self.last_load_seconds,
            "display_after_request_seconds": self.display_after_request_seconds,
            "last_failure_status": self.last_failure_status,
            "last_failure_reason": self.last_failure_reason,
            "last_failure_code": self.last_failure_code,
            "last_failure_platform": self.last_failure_platform,
            "last_request_status": self.last_request_status,
            "load_timeout_source": self.load_timeout_source,
            "load_callback_diagnosis": self.load_callback_diagnosis,
        }


_SESSION_RE = re.compile(r'"session_id"\s*:\s*"([^"]+)"', re.I)
_STATUS_RE = re.compile(r'"status"\s*:\s*"([^"]+)"', re.I)
_JSON_AD_TYPE_RE = re.compile(r'"adType"\s*:\s*"([^"]+)"', re.I)
_TEXT_AD_TYPE_RE = re.compile(r"\badType\s*=\s*([A-Z_]+)", re.I)
_FORMAT_RE = re.compile(r"\bformat\s*=\s*([A-Z_]+)", re.I)
_AD_UNIT_PATTERNS = (
    re.compile(r'"adUnitId"\s*:\s*"([^"]*)"', re.I),
    re.compile(r"\badUnitId\s*=\s*['\"]?([^,'\"}\s)]+)", re.I),
)


def _ad_type_from_token(token: str) -> str | None:
    token = token.strip().lower()
    if token in {"interstitial", "inter", "inter_video"}:
        return INTERSTITIAL
    if token in {"reward", "rewarded", "reward_video", "rewarded_video"}:
        return REWARDED
    return None


def _extract_ad_type(line: str) -> str | None:
    for pattern in (_JSON_AD_TYPE_RE, _TEXT_AD_TYPE_RE, _FORMAT_RE):
        match = pattern.search(line)
        if match:
            ad_type = _ad_type_from_token(match.group(1))
            if ad_type:
                return ad_type
    lowered = line.lower()
    if "interstitial ad shown" in lowered:
        return INTERSTITIAL
    if "onuserearnedreward" in lowered or "reward confirmed" in lowered:
        return REWARDED
    return None


def _extract_ad_unit_id(line: str) -> str:
    for pattern in _AD_UNIT_PATTERNS:
        match = pattern.search(line)
        if match and match.group(1).strip():
            value = match.group(1).strip()
            if pattern is _AD_UNIT_PATTERNS[0]:
                try:
                    value = json.loads('"' + value + '"')
                except ValueError:
                    return ''
            return normalize_ad_unit_id(value)
    return ""


def _short_evidence(line: str, limit: int = 600) -> str:
    clean = line.strip()
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


class AdReplayEvaluator:
    """Consume logcat lines and track replay completion for configured IDs."""

    _DISPLAY_MARKERS = (
        "onAdDisplayed",
        "onAdImpression",
        "onAdShown",
        "Interstitial ad shown",
        '"status":"display_success"',
        '"status": "display_success"',
        "onAdRevenuePaid",
    )
    _REWARD_CONFIRM_MARKERS = (
        "onUserEarnedReward",
        "Reward confirmed",
        "onAdRewarded",
    )
    _REQUEST_RE = re.compile(
        r"\b(?:loadAd|showAd|loadInterstitial|showInterstitial|"
        r"loadRewarded|showRewarded)\b", re.I
    )
    _ERROR_RULES = (
        (re.compile(r"(?:error\s*508|errorCode[\"'=:\s]+508|init\(\) must be called before)", re.I), "Error 508：SDK 未正确初始化"),
        (re.compile(r"\bno[ _-]?fill\b", re.I), "No Fill：本次请求无广告填充"),
        (re.compile(r"\bnot[ _-]?ready\b", re.I), "Not Ready：广告尚未准备完成"),
        (
            re.compile(r"(?:ad\s+load\s+timed?\s*out|广告(?:加载)?超时)", re.I),
            "广告加载超时：本次请求未在时限内完成",
        ),
        (re.compile(r'"status"\s*:\s*"(?:display_failed|load_failed)"', re.I), "广告加载或展示失败"),
    )

    def __init__(
        self,
        expectation: ReplayExpectation,
        action_success_patterns: Iterable[str | Pattern[str]] = (),
    ):
        if not expectation.required_types:
            raise ValueError("至少需要一个插屏或激励视频聚合 ID")
        self.expectation = expectation
        self.max_load_diagnostics = MaxReplayDiagnostics(expectation)
        self.states = {
            INTERSTITIAL: AdTypeReplayState(
                required=bool(expectation.interstitial_ids),
                expected_ids=expectation.interstitial_ids,
            ),
            REWARDED: AdTypeReplayState(
                required=bool(expectation.rewarded_ids),
                expected_ids=expectation.rewarded_ids,
            ),
        }
        self._sessions: dict[str, tuple[str, str]] = {}
        self._active_attempts: set[tuple[str, str, str]] = set()
        self._terminal_failures: set[str] = set()
        self._last_terminal_failure_at: float | None = None
        self.invocation_failure: dict | None = None
        self.action_success_patterns = tuple(
            re.compile(item, re.I) if isinstance(item, str) else item
            for item in action_success_patterns
        )
        self.action_success = False
        self.action_evidence = ""
        self.live_log_diagnostics = {'lines_received': 0, 'structured_events': 0,
            'typed_callbacks': 0, 'matched_target_events': 0, 'display_events': 0}

    @property
    def aggregation_success(self) -> bool:
        return all(self.states[item].displayed for item in self.expectation.required_types)

    @property
    def complete(self) -> bool:
        return self.aggregation_success or self.action_success

    @property
    def has_in_flight_attempt(self) -> bool:
        """Whether a configured ad request has started but not yet terminated."""
        return bool(self._active_attempts)

    @property
    def terminal_failure_settled(self) -> bool:
        """Every required type either displayed or ended with a final failure."""
        unresolved = {
            item for item in self.expectation.required_types
            if not self.states[item].displayed
        }
        return bool(unresolved) and unresolved <= self._terminal_failures and not any(
            item[1] in unresolved for item in self._active_attempts
        )

    @property
    def last_terminal_failure_at(self) -> float | None:
        return self._last_terminal_failure_at

    def feed(self, line: str) -> bool:
        """Consume one line and return True once either success route completes."""
        if not line:
            return self.complete
        load_callback_diagnosis = self.max_load_diagnostics.feed(line)
        self.live_log_diagnostics['lines_received'] += 1
        structured = parse_mediation_event(line)
        if structured is not None:
            self.live_log_diagnostics['structured_events'] += 1
        if EVENT_TAG in line:
            # Malformed, duplicated or copied event JSON cannot fall back to
            # substring matching of callback names inside an error message.
            if structured is None:
                return self.complete
            platform = replay_platform_log_token(structured.get('platform'))
            expected = self.expectation.platform_log_token
            if platform and expected and platform != expected and {platform, expected} != {'iron', 'level'}:
                return self.complete
        # Plugin versions differ in their structured-event coverage. Normalize
        # typed object callbacks before generic substring/field parsing.
        callback = parse_unified_callback(line)
        if callback:
            self.live_log_diagnostics['typed_callbacks'] += 1
            platform = replay_platform_log_token(callback['platform'])
            expected = self.expectation.platform_log_token
            if expected and platform != expected and {platform, expected} != {'iron', 'level'}:
                return self.complete
            # Preserve the existing live-replay impression/revenue rule, now
            # with an explicit matching platform, unit and format.
            structured = dict(callback, status='display_success') if callback['status'] == 'revenue' else callback
        elif 'ZGSDK.scheduledAds:' in line and 'unifiedAd =' in line:
            # A malformed/conflicting object must not fall through to the old
            # loose parser and accidentally accept a nested or foreign ID.
            return self.complete
        max_event = parse_max_log_event(line)
        if max_event:
            if self.expectation.platform_log_token not in {'', 'max'}:
                return self.complete
            if max_event['status'] == 'load_start':
                max_event['status'] = 'sdk_request_observed'
            line = 'ZGSDK.mediationEvent: loadAd extra = ' + json.dumps(max_event)

        for pattern in self.action_success_patterns:
            if pattern.search(line):
                self.action_success = True
                self.action_evidence = _short_evidence(line)
                return True

        # AutoMediaDetect/mDetector replay old SDK lines and are inference only.
        # They remain useful for errors, but must never create a display success.
        inference_only = "ZGSDK.AutoMediaDetect" in line or "ZGSDK.mDetector" in line

        ad_type = (_ad_type_from_token(structured.get('adType', '')) if structured is not None else _extract_ad_type(line))
        ad_unit_id = (structured.get('adUnitId', '') if structured is not None else _extract_ad_unit_id(line))
        session_match = _SESSION_RE.search(line)
        session_id = structured.get('session_id', '') if structured is not None else session_match.group(1) if session_match else ""
        status_match = _STATUS_RE.search(line)
        status = structured.get('status', '').strip().casefold() if structured is not None else status_match.group(1).strip().casefold() if status_match else ""

        if session_id and ad_type and ad_unit_id:
            self._sessions[session_id] = (ad_type, ad_unit_id)
        elif session_id and session_id in self._sessions:
            session_type, session_ad_unit = self._sessions[session_id]
            ad_type = ad_type or session_type
            ad_unit_id = ad_unit_id or session_ad_unit

        matches_expected_ad = (
            ad_type in self.expectation.required_types
            and ad_unit_id in self.expectation.ids_for(ad_type)
        )
        if matches_expected_ad:
            self.live_log_diagnostics['matched_target_events'] += 1
            state = self.states[ad_type]
            if structured is not None and not inference_only and ('zgsdk.mediationevent' in line.casefold() or callback):
                state.last_request_status = status
                if status in {'load_start', 'load_success', 'load_failed', 'display_start', 'display_success'}:
                    state.load_callback_diagnosis = load_callback_diagnosis or ''
            now = time.monotonic()
            if status == 'load_start' or (state.request_started_at is None and status == 'sdk_request_observed'):
                state.request_started_at = now
            if status in {'load_success', 'load_failed'} and state.request_started_at is not None:
                state.last_load_seconds = round(now - state.request_started_at, 3)
            if status in {'load_failed', 'display_failed', 'mediation_call_failed'}:
                state.last_failure_status = status
                if structured is not None and not inference_only and 'zgsdk.mediationevent' in line.casefold():
                    state.last_failure_code = str(structured.get('errorCode', ''))
                    state.last_failure_platform = replay_platform_log_token(structured.get('platform'))
                    failure_message = sdk_failure_message(structured.get('errorMessage'))
                    state.last_failure_reason = failure_message or (
                        'No fill.' if state.last_failure_platform == 'admob'
                        and state.last_failure_code == '3' else '')
            if (structured is not None and status == 'load_failed'
                    and replay_platform_log_token(structured.get('platform')) == 'admob'
                    and 'no ads meet ecpm floor' in str(structured.get('errorMessage', '')).casefold()):
                state.last_failure_reason = '未满足 eCPM 底价'
            if status == 'load_failed' and 'zgsdk.mediationevent' in line.casefold() and re.search(r'ad\s+load\s+timed?\s*out', line, re.I):
                state.load_timeout_source = '广告模块加载失败回调；区别于桌面总监听超时'
            if not inference_only and ("zgsdk.mediationevent" in line.casefold() or callback):
                if status in {"load_failed", "display_failed", "mediation_call_failed"}:
                    # This is the app-facing result for the ad unit. A single
                    # mediated network's No Fill can still lead to a fill from
                    # another network in the same MAX waterfall.
                    self._terminal_failures.add(ad_type)
                    self._last_terminal_failure_at = time.monotonic()
                elif status in {
                    "load_start", "load_success", "display_start", "display_success"
                }:
                    self._terminal_failures.discard(ad_type)
            if not inference_only and (
                status in {
                    "load_start", "load_success", "load_failed", "mediation_call_failed",
                    "display_start", "display_failed", "display_success",
                }
                or self._REQUEST_RE.search(line)
                or any(pattern.search(line) for pattern, _message in self._ERROR_RULES)
            ):
                self.states[ad_type].request_observed = True
            attempt = (session_id, ad_type, ad_unit_id)
            if status in {"load_start", "display_start"}:
                # A later status for the same session replaces its previous
                # phase without creating a second in-flight attempt.
                self._active_attempts = {
                    item for item in self._active_attempts
                    if not (session_id and item[0] == session_id)
                }
                self._active_attempts.add(attempt)
            elif status in {
                "load_failed", "display_failed", "mediation_call_failed", "display_success", "clicked"
            }:
                self._active_attempts = {
                    item for item in self._active_attempts
                    if not (
                        (session_id and item[0] == session_id)
                        or (not session_id and item[1:] == attempt[1:])
                    )
                }

        # Code 625 alone is not enough: require the target LevelPlay load
        # callback and its explicit initialization-state message. Reinitializing
        # a host SDK from here could race with the application's own lifecycle.
        if (matches_expected_ad and not inference_only and structured is not None
                and status == 'load_failed'
                and structured.get('adUnitId') == ad_unit_id
                and _ad_type_from_token(str(structured.get('adType', ''))) == ad_type
                and replay_platform_log_token(structured.get('platform')) == 'level'
                and str(structured.get('errorCode')) == '625'
                and re.fullmatch(
                    r'Load\s+must\s+be\s+called\s+after\s+init\s+success\s+callback[.!]?',
                    str(structured.get('errorMessage') or '').strip(), re.I)):
            error = str(structured['errorMessage'])
            self.states[ad_type].last_failure_reason = 'LevelPlay 初始化尚未成功'
            self.states[ad_type].errors.append('LevelPlay 初始化异常（625）：' + error)
            self.invocation_failure = {
                'ok': False, 'code': 'SDK_INITIALIZATION_NOT_READY',
                'message': 'LevelPlay 广告参数已提取，但初始化尚未成功（625）；'
                           '已停止无效回放重试，待确认初始化状态后复检',
                'summary': error, 'crashed': False, 'error_code': 625,
                'ad_type': ad_type, 'ad_unit_id': ad_unit_id,
                'platform': str(structured.get('platform') or ''),
            }
            return self.complete

        if matches_expected_ad and not inference_only and status == "mediation_call_failed":
            # Only a target-unit authoritative event proves invocation failed.
            # Free-standing class-loader warnings may still precede a real ad.
            if structured is not None:
                event = structured or {}
                if (isinstance(event, dict)
                        and event.get("status") == "mediation_call_failed"
                        and event.get("adUnitId") == ad_unit_id
                        and _ad_type_from_token(str(event.get("adType", ""))) == ad_type):
                    error = str(event.get("errorMessage") or "广告回放调用失败")
                    message = "广告回放调用失败：" + error[:1000]
                    if message not in self.states[ad_type].errors:
                        self.states[ad_type].errors.append(message)
                    linkage = re.search(
                        r"\b(?:VerifyError|NoSuchMethodError|NoClassDefFoundError|"
                        r"ClassNotFoundException|IncompatibleClassChangeError|"
                        r"AbstractMethodError|IllegalAccessError|NoSuchFieldError)\b", error
                    )
                    platform = replay_platform_log_token(str(event.get("platform") or ""))
                    gma_backend_failure = bool(
                        platform == 'admob' and linkage
                        and linkage[0] in {'NoClassDefFoundError', 'ClassNotFoundException'}
                        and error.startswith('No compatible AdMob SDK backend is available:')
                        and re.search(r'No compatible (?:interstitial|rewarded) GMA API and AdActivity in host', error))
                    # Host SDK linkage messages name the missing Google API,
                    # not necessarily our injection classes. Require the exact
                    # format-specific invocation prefix and load signature.
                    gma_format = {
                        INTERSTITIAL: ('interstitial', 'InterstitialAd'),
                        REWARDED: ('rewarded', 'RewardedAd'),
                    }.get(ad_type)
                    gma_load_failure = bool(
                        platform == 'admob' and linkage
                        and linkage[0] == 'NoSuchMethodError' and gma_format
                        and error.startswith(f'AdMob {gma_format[0]} load invocation failed:')
                        and re.search(
                            r'No static method load\(Landroid/content/Context;'
                            r'Ljava/lang/String;Lcom/google/android/gms/ads/AdRequest;'
                            + rf'Lcom/google/android/gms/ads/{gma_format[0]}/{gma_format[1]}LoadCallback;'
                            + rf'\)V in class Lcom/google/android/gms/ads/{gma_format[0]}/{gma_format[1]};',
                            error,
                        )
                    )
                    if (linkage and ("com.zygote." in error or gma_backend_failure or gma_load_failure)
                            and platform
                            and (not self.expectation.platform_log_token
                                 or platform == self.expectation.platform_log_token)):
                        self.invocation_failure = {
                            "ok": False,
                            "code": "APP_RUNTIME_INJECTION_FAILED",
                            "message": (
                                "AdMob 广告参数已提取，但 load() 调用与目标 SDK 不兼容"
                                "（NoSuchMethodError），已停止无效重试，需排查 SDK／注入模块后复检"
                                if gma_load_failure else
                                "回放模块与目标 SDK 不兼容（" + linkage[0] + "），需修复注入模块后复检"
                            ),
                            "summary": error[:2000],
                            "crashed": False,
                            "ad_type": ad_type,
                            "ad_unit_id": ad_unit_id,
                            "platform": str(event.get("platform") or ""),
                        }
            # Error text can quote callback names; it is never a display.
            return self.complete

        for pattern, message in self._ERROR_RULES:
            if matches_expected_ad and pattern.search(line):
                if message not in self.states[ad_type].errors:
                    self.states[ad_type].errors.append(message)

        if inference_only or not matches_expected_ad:
            return self.complete

        is_display = (status == 'display_success' if structured is not None
                      else any(marker.lower() in line.lower() for marker in self._DISPLAY_MARKERS))
        if ad_type == REWARDED:
            is_display = is_display or (status == 'rewarded' if structured is not None else any(
                marker.lower() in line.lower() for marker in self._REWARD_CONFIRM_MARKERS
            ))
        if is_display:
            state = self.states[ad_type]
            # Multiple callbacks can describe the same display. Count the
            # first accepted proof for each configured format.
            if not state.displayed:
                self.live_log_diagnostics['display_events'] += 1
            if state.request_started_at is not None and state.display_after_request_seconds is None:
                state.display_after_request_seconds = round(time.monotonic() - state.request_started_at, 3)
            state.displayed = True
            evidence = _short_evidence(line)
            if evidence not in state.evidence:
                state.evidence.append(evidence)
            if "revenuepaid" in line.lower():
                state.revenue_reported = True
        return self.complete

    def result(self, *, timed_out: bool = False, elapsed_seconds: float = 0.0) -> dict:
        if self.action_success:
            code = "ACTION_REPLAY_SUCCESS"
            message = "检测到动作适配广告播放成功"
        elif self.aggregation_success:
            code = "AGGREGATION_REPLAY_SUCCESS"
            message = "已配置的聚合广告均回放成功"
        elif timed_out:
            untriggered = [
                item for item in self.expectation.required_types
                if not self.states[item].displayed
                and not self.states[item].request_observed
            ]
            code = "REPLAY_NOT_TRIGGERED" if untriggered else "REPLAY_TIMEOUT"
            missing = [
                "插屏" if item == INTERSTITIAL else "激励视频"
                for item in self.expectation.required_types
                if not self.states[item].displayed
            ]
            message = (
                "监听结束，至少一种目标广告未观察到请求；需要人工触发后验证"
                if untriggered else
                "回放监听超时，未确认" + "、".join(missing) + "广告展示"
            )
            callback_timeouts = [
                '插屏' if item == INTERSTITIAL else '激励视频'
                for item in self.expectation.required_types
                if not self.states[item].displayed and self.states[item].load_callback_diagnosis
            ]
            if callback_timeouts:
                message += '。' + '、'.join(callback_timeouts) + ' MAX SDK 已加载，回放插件等待加载成功回调超时'
        else:
            code = "REPLAY_PENDING"
            message = "正在等待广告展示"
        result = {
            "ok": self.complete,
            "code": code,
            "message": message,
            "elapsed_seconds": round(elapsed_seconds, 1),
            "interstitial": self.states[INTERSTITIAL].as_dict(),
            "rewarded": self.states[REWARDED].as_dict(),
            "action_success": self.action_success,
            "action_evidence": self.action_evidence,
            "live_log_diagnostics": dict(self.live_log_diagnostics),
        }
        if getattr(self, 'close_service_diagnostics', None):
            result['close_service_diagnostics'] = self.close_service_diagnostics
        if self.max_load_diagnostics.rows:
            result['max_load_diagnostics'] = self.max_load_diagnostics.snapshot()
        if self.max_load_diagnostics.scheduler_blocks:
            result['max_scheduler_blocks'] = [dict(row) for row in self.max_load_diagnostics.scheduler_blocks.values()]
        if self.invocation_failure and not self.complete:
            result.update(
                ok=False, code=self.invocation_failure["code"],
                message=self.invocation_failure["message"],
                runtime=dict(self.invocation_failure),
            )
        for kind in (INTERSTITIAL, REWARDED):
            result[kind]['request_in_flight'] = any(attempt[1] == kind for attempt in self._active_attempts)
        if getattr(self, 'initialization_recovery', None):
            result['initialization_recovery'] = dict(self.initialization_recovery)
        return result


def is_replay_diagnostic_line(
    line: str,
    expectation: ReplayExpectation | None = None,
) -> bool:
    """Return whether one raw UID line is useful to a human replay diagnosis.

    The evaluator still consumes every line.  This predicate only controls
    what is forwarded to the GUI, preventing verbose mediation SDK startup
    logs from flooding Tk/WebSocket output and delaying success detection.
    """
    lowered = str(line or "").casefold()
    if not lowered:
        return False
    if is_close_service_error(line):
        return True
    zgsdk_authoritative = (
        "zgsdk.mediationevent" in lowered
        or "zgsdk.scheduledads" in lowered
        or ("zgsdk.max:" in lowered and ("超时" in lowered or "timed out" in lowered))
    )
    callback_markers = (
        "onaddisplayed",
        "onadimpression",
        "onadshown",
        "interstitial ad shown",
        "display_success",
        "onadrevenuepaid",
        "onuserearnedreward",
        "reward confirmed",
        "onadrewarded",
    )
    severe_markers = (
        "start task failed: admediation = null",
        "start task failed: currentactivity = null",
        "error 508",
        "init() must be called before",
    )
    if expectation is not None and expectation.platform_log_token:
        # Mirror Android Studio's common AND query, for example "ZGSDK max".
        # Fatal initialization errors are retained even when the SDK itself
        # did not tag them with the expected platform keyword.
        if any(marker in lowered for marker in severe_markers):
            return True
        return (
            "zgsdk" in lowered
            and expectation.platform_log_token in lowered
        )
    if not (
        zgsdk_authoritative
        or any(marker in lowered for marker in callback_markers)
        or any(marker in lowered for marker in severe_markers)
    ):
        return False
    if expectation is None:
        return True
    expected_ids = expectation.interstitial_ids + expectation.rewarded_ids
    # Only fatal SDK errors are useful without an ID. Adapter-level No Fill
    # lines remain available to the evaluator but are deliberately hidden;
    # the authoritative ZGSDK load_failed event summarizes the request once.
    if any(marker in lowered for marker in severe_markers):
        return True
    return (
        zgsdk_authoritative and not _extract_ad_unit_id(line)
    ) or any(ad_id.casefold() in lowered for ad_id in expected_ids)


class LogcatReadFailure:
    def __init__(self, error):
        self.error_type = type(error).__name__


def _start_logcat_reader(proc: subprocess.Popen, output: queue.Queue) -> threading.Thread:
    """Continuously drain stdout on a dedicated thread to prevent pipe backlog."""
    def _read():
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    output.put(line)
        except (OSError, UnicodeError) as exc:
            output.put(LogcatReadFailure(exc))
        finally:
            output.put(None)

    thread = threading.Thread(target=_read, name="ad-replay-logcat-reader", daemon=True)
    thread.start()
    return thread


def _drain_logcat_queue(output: queue.Queue, limit: int = REPLAY_LOG_DRAIN_BATCH_SIZE):
    """Drain a bounded batch so a noisy SDK cannot starve timeout checks."""
    pending = []
    for _ in range(max(1, int(limit))):
        try:
            pending.append(output.get_nowait())
        except queue.Empty:
            break
    return pending


def accept_single_format_replay(result: dict) -> dict:
    """Accept one verified ad format without inventing success for the other.

    Apply this business rule only after a normal replay observation has ended.
    Transport failures, app exits and operator cancellation remain failures.
    """
    if result.get('platform_confirmation_pending') or result.get("ok") or result.get("code") not in {
        "REPLAY_TIMEOUT", "REPLAY_NOT_TRIGGERED", "REPLAY_ID_CANDIDATES_EXHAUSTED", *REVIEW_CODES
    }:
        return result
    states = {
        INTERSTITIAL: result.get(INTERSTITIAL) or {},
        REWARDED: result.get(REWARDED) or {},
    }
    verified = [
        ad_type for ad_type, state in states.items()
        if state.get("required") and state.get("displayed")
    ]
    missing = [
        ad_type for ad_type, state in states.items()
        if state.get("required") and not state.get("displayed")
    ]
    if not verified or not missing:
        return result
    names = {INTERSTITIAL: "插屏广告", REWARDED: "激励视频"}
    details = []
    for ad_type in missing:
        state = states[ad_type]
        outcome = (
            "未观察到请求" if state.get("request_observed") is False
            else "未确认展示"
        )
        if detail := replay_failure_detail(state):
            outcome = detail + '，未确认展示'
        details.append(f"{names[ad_type]}{outcome}")
    return dict(
        result,
        ok=True,
        code="AGGREGATION_REPLAY_PARTIAL_SUCCESS",
        partial_success=True,
        message=(
            "聚合适配通过："
            + "、".join(names[item] for item in verified)
            + "回放成功；"
            + "、".join(details)
        ),
    )


def build_replay_failure_comment(package_name: str, result: dict) -> str:
    """Build a replay evidence comment without overstating missing triggers."""
    code = result.get("code")
    untriggered = code == "REPLAY_NOT_TRIGGERED"
    unverified = code in {
        "REPLAY_UNVERIFIED", "REPLAY_TIMEOUT", "REPLAY_ID_CANDIDATES_EXHAUSTED", *REVIEW_CODES
    }
    lines = [
        "【APK Tool 自动化适配：REPLAY_NOT_TRIGGERED】"
        if untriggered else (
            "【APK Tool 自动化适配：REPLAY_UNVERIFIED】"
            if unverified else "【APK Tool 自动化适配：AD_REPLAY_FAILED】"
        ),
        "至少一种目标广告未观察到请求，无法完成验证；请人工进入广告页面并触发后复测"
        if untriggered else (
            "已观察到广告请求，但本次未确认全部真实展示；聚合识别不因此失效，待延后复测或人工验证"
            if unverified else "广告回放监听超时，自动化适配失败，需要测试人员确认"
        ),
        f"包名：{package_name}",
    ]
    lines.extend(replay_timing_lines(result) + prior_display_lines(result) + replay_progress_lines(result))
    attribution = result.get('admob_module_attribution') or {}
    if attribution.get('suspected_isolation'):
        lines.extend([
            "AdMob 模块隔离疑似证据（本次未自动解除隔离、未执行兼容对照）：",
            str(attribution.get('summary') or '同一进程动态模块加载失败'),
        ])
    if code == CONFIGURATION_CHANGED:
        for item in result.get('configuration_mismatch') or []:
            lines.append(f"{item['ad_type']}：监听 {', '.join(item['expected_ids'])}；本轮实际请求 {item['requested_id']}")
    runtime = result.get("runtime") or {}
    if code in REVIEW_CODES:
        lines[1] = result.get('message') or '本次回放预算已用尽，保留参数及候选待验证'
    if result.get("code") in {MEDIATION_SETUP_CODE, LOAD_MODE_CODE, CONFIGURATION_CHANGED, "APP_RUNTIME_INJECTION_FAILED", "INJECTION_NETWORK_REVIEW", "SDK_INITIALIZATION_NOT_READY", "REPLAY_ACTIVITY_UNAVAILABLE", "APP_LAUNCH_ENTRY_REVIEW", *ADMOB_ENV_CODES}:
        lines[0] = "【APK Tool 自动化适配：REPLAY_ENVIRONMENT_REVIEW】"
    if result.get("code") in {
        "APP_CRASHED",
        "APP_EXITED_DURING_AUTOMATION",
        "APP_LAUNCH_NOT_CONFIRMED",
        MEDIATION_SETUP_CODE, CONFIGURATION_CHANGED, LOAD_MODE_CODE,
        "APP_RUNTIME_INJECTION_FAILED",
        "INJECTION_NETWORK_REVIEW",
        "SDK_INITIALIZATION_NOT_READY",
        "REPLAY_ACTIVITY_UNAVAILABLE", "APP_LAUNCH_ENTRY_REVIEW",
        *ADMOB_ENV_CODES,
    }:
        lines[1] = result.get("message") or "应用在广告回放过程中异常退出"
        summary = str(runtime.get("summary") or "").strip()
        if summary:
            label = (
                "关键运行时日志："
                if result.get("code") in {MEDIATION_SETUP_CODE, LOAD_MODE_CODE, "APP_RUNTIME_INJECTION_FAILED", "INJECTION_NETWORK_REVIEW", "SDK_INITIALIZATION_NOT_READY", "REPLAY_ACTIVITY_UNAVAILABLE", "APP_LAUNCH_ENTRY_REVIEW", *ADMOB_ENV_CODES}
                else "关键崩溃日志："
            )
            lines.extend([label, summary])
    for label, key in (("插屏广告", "interstitial"), ("激励视频", "rewarded")):
        state = result.get(key) or {}
        if not state.get("required"):
            lines.append(f"{label}：未配置，不要求验证")
        elif state.get("displayed"):
            suffix = '兼容环境展示成功' if result.get('replay_environment') == 'single_package_compatibility' else '回放成功'
            lines.append(f"{label}：{suffix}")
        elif untriggered and state.get("request_observed") is False:
            lines.append(f"{label}：未观察到目标广告请求，待触发验证")
        else:
            lines.append(f"{label}：未检测到真实展示")
            if state.get('load_callback_diagnosis') and (detail := replay_failure_detail(state)):
                lines.append(f"最近一次失败：{detail}")
            elif state.get('last_failure_code') is not None and state.get('last_failure_platform'):
                reason = state.get('last_failure_reason') or state.get('last_failure_status') or '原因未提供'
                lines.append(f"最近一次失败：{state['last_failure_platform']} code={state['last_failure_code']}，{reason}")
            if state.get('errors'):
                lines.append('监听期间累计错误：')
            for error in state.get("errors") or []:
                lines.append(f"- {error}")
        if state.get('last_load_seconds') is not None:
            lines.append(f"{label}最近一次加载耗时：{state['last_load_seconds']} 秒")
        if state.get('display_after_request_seconds') is not None:
            lines.append(f"{label}请求至展示耗时：{state['display_after_request_seconds']} 秒")
        if state.get('load_timeout_source'):
            lines.append(f"{label}超时来源：{state['load_timeout_source']}")
    if runtime.get("injection_warning"):
        summary = str(runtime.get("summary") or "").strip()
        if summary:
            lines.extend(["注入兼容警告（已继续监听）：", summary])
    lines.extend(max_load_diagnostic_lines(result.get('max_load_diagnostics'), result.get('max_scheduler_blocks')))
    return "\n".join(lines)


def _replay_launch_diagnostics(result, package, started_at, attempts, stop_event, shared_budget):
    """Failure-only evidence; never replace an unknown exit with a guessed crash."""
    if result.get('ok') or stop_event.is_set():
        return result
    if result.get('code') not in {'APP_LAUNCH_NOT_CONFIRMED', 'APP_EXITED_DURING_AUTOMATION', 'LAUNCH_FAILED'}:
        return result
    budget = min(5.0, shared_budget.remaining) if shared_budget is not None else 5.0
    if budget < 1:
        details = {'status': 'unavailable', 'reason': '剩余回放预算不足，启动诊断未执行'}
    else:
        try:
            details = collect_launch_failure_diagnostics(get_adb_path(), package,
                started_at=started_at, attempts=attempts, stop_event=stop_event, budget_seconds=budget)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            details = {'status': 'unavailable', 'reason': '启动诊断采集失败', 'error_type': type(exc).__name__}
    result = dict(result, launch_diagnostics=details)
    result['message'] = str(result.get('message') or '回放启动失败') + '\n启动诊断：' + format_launch_diagnostics(details)
    if details.get('reason_code') in {'NO_LAUNCHER', 'ACTIVITY_NOT_FOUND', 'PERMISSION_DENIED'}:
        result['code'] = 'APP_LAUNCH_ENTRY_REVIEW'
    return result


def attach_admob_module_attribution(result: dict, evidence, expectation) -> dict:
    """Label a non-display result with same-process module failure evidence.

    Attribution only: the replay code and retry budget stay untouched, and no
    device compatibility trial is armed from this evidence alone.
    """
    if not isinstance(result, dict) or result.get('ok'):
        return result
    if (expectation.platform_log_token != 'admob' or result.get('admob_environment')
            or result.get('code') not in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED', *REVIEW_CODES}):
        return result
    finding = evidence.module_attribution(expectation)
    if not finding:
        return result
    result['admob_module_attribution'] = finding
    message = str(result.get('message') or '').strip()
    result['message'] = (message + '；' if message else '') + finding['summary']
    return result


def run_ad_replay_check(
    package_name: str,
    uid: str,
    expectation: ReplayExpectation,
    timeout_seconds: int = DEFAULT_REPLAY_TIMEOUT_SECONDS,
    *,
    action_success_patterns: Iterable[str | Pattern[str]] = (),
    stop_event: threading.Event | None = None,
    on_line: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
    dismiss_interrupting_dialog: Callable[[], dict] | None = None,
    trigger_rewarded_entry: Callable[[], dict] | None = None,
    restore_foreground_focus: Callable[[], dict] | None = None,
    aggregation_change_detector: Callable[[dict], bool] | None = None,
    aggregation_change_grace_seconds: int = 90,
) -> dict:
    """Force-stop/relaunch one app and monitor only fresh UID logcat output."""
    package_name = package_name.strip()
    uid = uid.strip()
    timeout_seconds = validate_replay_timeout(timeout_seconds)
    if not package_name:
        raise ValueError("请输入包名")
    if not uid:
        raise ValueError("请输入应用 UID")

    evaluator = AdReplayEvaluator(expectation, action_success_patterns)
    if stop_event is not None and stop_event.is_set():
        return dict(evaluator.result(), ok=False, code='REPLAY_CANCELLED', message='用户已停止广告回放')
    shared_budget = current_budget()
    if shared_budget is not None and shared_budget.remaining < minimum_start_budget():
        result = evaluator.result(timed_out=True)
        return dict(result, ok=False, code=BUDGET_REVIEW, message='本次回放剩余预算不足，保留参数待验证', replay_not_started=True)
    module_evidence = AdmobModuleEvidence()
    configuration = ReplayConfiguration(expectation)
    load_mode = TopOnLoadModeEvidence(expectation)
    configuration_probe_at = -10.0
    runtime_monitor = PackageRuntimeMonitor(
        package_name,
        auto_recover_anr=True,
        on_event=on_progress,
    )

    def checked_success(result):
        # Display callbacks already queued before a crash must not turn the
        # run into success after the periodic runtime check has finished.
        runtime = runtime_monitor.poll()
        if not runtime.get('ok', True):
            result = dict(result, ok=False,
                          code=runtime.get('code', 'APP_EXITED_DURING_AUTOMATION'),
                          message=runtime.get('message', '应用在广告回放过程中异常退出'),
                          runtime=runtime)
            return _replay_launch_diagnostics(result, package_name, launch_started_at,
                                             launch_attempts, stop_event, shared_budget)
        return result

    stop_event = stop_event or threading.Event()
    from device_operation_audit import operation_context, run_audited
    with operation_context('ad_replay.verify', '聚合回放准备：停止上一进程'):
        ok, message = force_stop_app(package_name)
    if not ok:
        return {"ok": False, "code": "FORCE_STOP_FAILED", "message": message}

    if on_progress:
        on_progress("已强制停止应用，开始监听新日志")
    proc = start_logcat_stream("", uid)
    started = time.monotonic()
    launch_started_at = time.time()
    launch_attempts = []
    activity_evidence = (ReplayActivityEvidence(launch_started_at)
                         if expectation.platform_log_token == 'max'
                         else OwnedReplayActivityEvidence(launch_started_at, package_name))
    init_recovery = LevelPlayInitRecovery(launch_started_at, clock=time.monotonic)
    setup_evidence = MediationSetupEvidence(package_name, launch_started_at)
    setup_probe_at = -10.0
    setup_probes = 0
    activity_probe_at = -15.0
    activity_probes = 0
    try:
        try:
            launch = run_audited(
                build_open_app_cmd(package_name),
                runner=subprocess.run, source='ad_replay.verify', reason='聚合回放启动',
                capture_output=True,
                text=True,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            launch_attempts.append(summarize_launch_attempt('命令超时', started_at=launch_started_at,
                ended_at=time.time(), error=True))
            return _replay_launch_diagnostics({'ok': False, 'code': 'LAUNCH_FAILED',
                'message': '回放启动命令超时，尚未确认应用是否启动'}, package_name,
                launch_started_at, launch_attempts, stop_event, shared_budget)
        detail = str(launch.stdout or '') + str(launch.stderr or '')
        launch_attempts.append(summarize_launch_attempt(detail + f'\nexit={launch.returncode}',
            started_at=launch_started_at, ended_at=time.time(), error=launch.returncode != 0))
        if launch.returncode != 0:
            return _replay_launch_diagnostics({
                "ok": False,
                "code": "LAUNCH_FAILED",
                "message": detail.strip() or "应用启动失败",
            }, package_name, launch_started_at, launch_attempts, stop_event, shared_budget)
        # force-stop and the launch command must not consume the process
        # monitor's startup allowance or the replay timeout.
        runtime_monitor.reset(launch_started_at=launch_started_at)
        started = time.monotonic()
        progress_guard = SingleFormatProgressGuard(expectation, launch_started_at,
            clock=time.monotonic, wall_clock=time.time)
        progress_probe_at = -15.0
        progress_probes = 0
        if on_progress:
            on_progress(f"应用已启动，最长监听 {timeout_seconds} 秒")
            if expectation.platform_log_token:
                on_progress(
                    "回放日志过滤：ZGSDK " + expectation.platform_log_token
                )

        if proc.stdout is None:
            return {"ok": False, "code": "LOGCAT_FAILED", "message": "无法读取 logcat"}
        line_queue: queue.Queue = queue.Queue()
        _start_logcat_reader(proc, line_queue)
        last_runtime_check = 0.0
        last_dialog_check = -3.0
        dialog_dismissed = False
        reader_finished = False
        grace_announced = False
        autodetector_lines: list[str] = []
        deferred_success: dict | None = None
        last_progress_at = 0.0
        terminal_failure_announced = False
        rewarded_entry_checks = 0
        last_rewarded_entry_check = -REWARDED_ENTRY_RECHECK_SECONDS
        foreground_checks = 0
        last_foreground_check = -FOREGROUND_WATCH_INTERVAL_SECONDS
        debugger_checks = 0
        debugger_announced = False
        aggregation_change_grace_seconds = max(
            0,
            min(int(aggregation_change_grace_seconds), timeout_seconds),
        )
        if aggregation_change_detector is not None and on_progress:
            on_progress(
                "临时聚合配置回放中，同时监听 AutoDetector 明确聚合类型"
            )
        while not stop_event.is_set():
            elapsed = time.monotonic() - started
            rewarded_state = evaluator.states[REWARDED]
            interstitial_state = evaluator.states[INTERSTITIAL]
            if (
                trigger_rewarded_entry is not None
                and rewarded_state.required
                and not rewarded_state.request_observed
                and not rewarded_state.displayed
                and (not interstitial_state.required or interstitial_state.displayed)
                and rewarded_entry_checks < REWARDED_ENTRY_MAX_CHECKS
                and elapsed >= REWARDED_ENTRY_FIRST_CHECK_SECONDS
                and elapsed - last_rewarded_entry_check
                >= REWARDED_ENTRY_RECHECK_SECONDS
            ):
                rewarded_entry_checks += 1
                last_rewarded_entry_check = elapsed
                try:
                    entry_result = dict(trigger_rewarded_entry() or {})
                except Exception as exc:
                    entry_result = {"message": f"激励入口检查失败：{exc}"}
                if on_progress and entry_result.get("message"):
                    on_progress(str(entry_result["message"]))
                if entry_result.get("triggered"):
                    rewarded_entry_checks = REWARDED_ENTRY_MAX_CHECKS
                    progress_guard.entry_triggered()
            if (
                dismiss_interrupting_dialog is not None
                and not dialog_dismissed
                and elapsed - last_dialog_check >= 3.0
            ):
                last_dialog_check = elapsed
                try:
                    dialog_result = dict(dismiss_interrupting_dialog() or {})
                except Exception:
                    dialog_result = {}
                if dialog_result.get("dismissed"):
                    dialog_dismissed = True
                    if on_progress:
                        on_progress(
                            dialog_result.get("message")
                            or "已自动关闭通知权限弹窗"
                        )
            debugger_confirmed = False
            if (
                restore_foreground_focus is not None
                and not evaluator.complete
                and foreground_checks < FOREGROUND_WATCH_MAX_CHECKS
                and elapsed >= FOREGROUND_WATCH_FIRST_CHECK_SECONDS
                and elapsed - last_foreground_check >= FOREGROUND_WATCH_INTERVAL_SECONDS
            ):
                # A market/guard app can jump in front of a live target; the
                # injected ad can then never be shown. Bounded reclaim only.
                foreground_checks += 1
                last_foreground_check = elapsed
                try:
                    focus_result = dict(restore_foreground_focus() or {})
                except Exception as exc:
                    focus_result = {"message": f"前台恢复检查失败：{exc}"}
                if expectation.platform_log_token == 'max' and focus_result.get('activity') == MAX_DEBUGGER_ACTIVITY:
                    debugger_checks += 1
                    debugger_confirmed = debugger_checks >= 2
                    if not debugger_announced and on_progress:
                        debugger_announced = True
                        on_progress('MAX 调试页占用前台，请退出调试页回到应用后继续验证')
                else:
                    debugger_checks = 0
                if focus_result.get("message") and on_progress:
                    on_progress(str(focus_result["message"]))
            if elapsed - last_runtime_check >= 1.0:
                runtime = runtime_monitor.poll()
                last_runtime_check = elapsed
                if not runtime.get("ok", True):
                    result = evaluator.result(elapsed_seconds=elapsed)
                    result.update(
                        ok=False,
                        code=runtime.get("code", "APP_EXITED_DURING_AUTOMATION"),
                        message=runtime.get("message", "应用在广告回放过程中异常退出"),
                        runtime=runtime,
                    )
                    return _replay_launch_diagnostics(result, package_name, launch_started_at,
                        launch_attempts, stop_event, shared_budget)

            monitor_deadline = timeout_seconds
            if evaluator.has_in_flight_attempt:
                monitor_deadline += REPLAY_IN_FLIGHT_GRACE_SECONDS
            if shared_budget is not None:
                monitor_deadline = min(monitor_deadline, elapsed + shared_budget.remaining)
            wait = min(
                REPLAY_LOG_QUEUE_POLL_SECONDS,
                max(0.0, monitor_deadline - elapsed),
            )
            try:
                first_line = line_queue.get(timeout=wait) if wait > 0 else line_queue.get_nowait()
                pending = [first_line]
                # Drain every line already captured by the reader before doing
                # UI work, but cap the batch. A continuously noisy SDK must
                # not starve the timeout and runtime checks below.
                pending.extend(_drain_logcat_queue(line_queue))
            except queue.Empty:
                pending = []

            aggregation_snapshot_dirty = False
            for line in pending:
                if isinstance(line, LogcatReadFailure):
                    result = evaluator.result(elapsed_seconds=time.monotonic() - started)
                    result.update(ok=False, code='LOGCAT_READ_FAILED',
                        message='实时广告日志读取异常，不能据此判定广告未触发',
                        log_reader_error=line.error_type)
                    return result
                if line is None:
                    reader_finished = True
                    continue
                clean = line.rstrip()
                configuration.observe(clean)
                setup_evidence.observe(clean)
                activity_evidence.feed(clean)
                if expectation.platform_log_token == 'admob':
                    module_evidence.feed(clean)
                observe_runtime_line = getattr(runtime_monitor, "observe_log_line", None)
                if callable(observe_runtime_line):
                    try:
                        runtime_failure = observe_runtime_line(clean)
                    except Exception:
                        runtime_failure = None
                    if isinstance(runtime_failure, dict) and not runtime_failure.get(
                        "ok", True
                    ):
                        result = evaluator.result(
                            elapsed_seconds=time.monotonic() - started
                        )
                        result.update(
                            ok=False,
                            code=runtime_failure.get(
                                "code", "APP_RUNTIME_INJECTION_FAILED"
                            ),
                            message=runtime_failure.get(
                                "message", "应用自动化注入运行时失败"
                            ),
                            runtime=runtime_failure,
                        )
                        return result
                if ("ZGSDK.AutoDetector" in clean or parse_unity_max_event(clean)
                        or ('ZGSDK.mediationEvent' in clean and any(p in clean for p in ('LEVEL_PLAY', 'MAX')))):
                    autodetector_lines.append(clean)
                    if len(autodetector_lines) > 1000:
                        autodetector_lines = autodetector_lines[-1000:]
                    aggregation_snapshot_dirty = True
                if on_line and is_replay_diagnostic_line(clean, expectation):
                    on_line(clean)
                mode_issue = load_mode.observe(clean)
                if (mode_issue and main_process_pid(get_adb_path(), package_name) == mode_issue['pid']):
                    evaluator.feed(clean)
                    result = evaluator.result(elapsed_seconds=time.monotonic() - started)
                    result.update(ok=False, code=LOAD_MODE_CODE,
                        message='TopOn广告位处于Auto-load模式，插件的手动load调用已被SDK拒绝；停止本轮回放及ID轮换，需要插件适配对应加载接口，不能据此判定广告ID无效',
                        runtime={'crashed':False,'summary':mode_issue['summary'],
                                 'load_mode_incompatibility':mode_issue})
                    if on_line and not is_replay_diagnostic_line(clean, expectation):
                        on_line(clean)
                    if on_progress:
                        on_progress(result['message'])
                    return result
                init_recovery.observe(clean, evaluator)
                progress_guard.observe(clean)
                evaluator.close_service_diagnostics = progress_guard.diagnostics()
                if evaluator.feed(line):
                    completed = evaluator.result(
                        elapsed_seconds=time.monotonic() - started
                    )
                    if aggregation_change_detector is None:
                        return checked_success(completed)
                    deferred_success = completed
                init_recovery.observe(clean, evaluator)
                if evaluator.invocation_failure and not evaluator.complete:
                    if init_recovery.waiting(evaluator):
                        if on_progress and not init_recovery.notified:
                            on_progress('LevelPlay首次请求早于初始化成功；在本轮预算内观察最多45秒，等待同一进程继续请求，不重启或切换ID')
                            init_recovery.notified = True
                        continue
                    result = evaluator.result(elapsed_seconds=time.monotonic() - started)
                    if on_progress:
                        on_progress(result["message"])
                    return result

                if expectation.platform_log_token == 'admob' and not evaluator.complete:
                    candidate = module_evidence.candidate(clean, expectation)
                    if candidate:
                        environment = diagnose_admob_environment(get_adb_path(), package_name, uid, candidate)
                        result = evaluator.result(elapsed_seconds=time.monotonic() - started)
                        message = ('AdMob 动态广告模块受当前进程隔离影响，参数保留，环境待复检'
                                   if environment.get('confirmed') else
                                   'AdMob 动态广告模块加载失败，参数保留，环境待复检')
                        result.update(ok=False,
                            code=ADMOB_ISOLATION_CODE if environment.get('confirmed') else ADMOB_MODULE_FAILED_CODE,
                            message=message, admob_environment=environment,
                            runtime={'summary': '目标广告位错误0与同进程 Google 动态模块路径/上下文失败对应；未据此判定无广告'})
                        if on_progress:
                            on_progress(message)
                        return result

            if (on_progress and not debugger_announced and not evaluator.complete
                    and evaluator.max_load_diagnostics.scheduler_blocks):
                debugger_announced = True
                on_progress('日志记录到 MAX 调试页阻挡广告触发，请确认已回到应用页面')

            if (evaluator.invocation_failure and not evaluator.complete
                    and not init_recovery.waiting(evaluator)):
                return evaluator.result(elapsed_seconds=time.monotonic() - started)

            setup_candidates = {}
            if setup_evidence.failures and expectation.required_types:
                setup_snapshot = evaluator.result(elapsed_seconds=time.monotonic() - started)
                setup_candidates = setup_evidence.candidates(setup_snapshot)
            if (setup_candidates and setup_probes < 3 and elapsed - setup_probe_at >= 10
                    and (shared_budget is None or shared_budget.remaining >= 2)):
                setup_probe_at = elapsed
                setup_probes += 1
                pid = main_process_pid(get_adb_path(), package_name)
                if pid in setup_candidates:
                    finding = setup_candidates[pid]
                    result = dict(setup_snapshot, ok=False, code=MEDIATION_SETUP_CODE,
                        message=MEDIATION_SETUP_MESSAGE,
                        runtime={'crashed': False, 'pid': pid, 'summary': finding['summary'],
                                 'mediation_setup_failure': finding})
                    if on_progress: on_progress(MEDIATION_SETUP_MESSAGE)
                    return result

            # Shared scheduler failure: non-MAX evidence also requires a fresh
            # target AppConfig and startTask/startShowAd chain. Drain captured
            # callbacks before deciding that no ad requests were observed.
            if (expectation.platform_log_token in {'max', 'admob', 'topon', 'tradplus', 'level', 'iron', 'fyber'}
                    and (expectation.platform_log_token == 'max' or not reader_finished)
                    and line_queue.empty()
                    and not stop_event.is_set() and activity_probes < 3
                    and elapsed - activity_probe_at >= 15
                    and (shared_budget is None or shared_budget.remaining >= 2)):
                candidates = activity_evidence.candidates(time.time(), elapsed,
                    [evaluator.states[k] for k in expectation.required_types])
                if candidates:
                    activity_probe_at = elapsed
                    activity_probes += 1
                    pid = main_process_pid(get_adb_path(), package_name)
                    if pid in candidates:
                        result = evaluator.result(elapsed_seconds=time.monotonic() - started)
                        result.update(ok=False, code=ACTIVITY_UNAVAILABLE,
                            message='插件在本次回放主进程中持续无法取得Activity，未观察到目标广告请求；保留参数并停止ID轮换，需人工检查目标页面及插件Activity生命周期',
                            runtime={'summary': 'ZGSDK.scheduledAds持续报告currentActivity = null',
                                     'crashed': False, 'activity_unavailable': candidates[pid], 'pid': pid})
                        return result

            # Only a complete current configuration plus its own fresh
            # scheduler request can stop a mismatched replay early. Query the
            # bound target's current main PID lazily, at most once per 10s.
            if (configuration.requests and configuration.configs and elapsed - configuration_probe_at >= 10
                    and not evaluator.complete):
                configuration_probe_at = elapsed
                snapshot = evaluator.result(elapsed_seconds=time.monotonic() - started)
                changed = configuration.mismatch(snapshot,
                    main_process_pid(get_adb_path(), package_name), complete_only=True)
                if changed.get('code') == CONFIGURATION_CHANGED:
                    if on_progress:
                        on_progress(changed['message'])
                    return changed

            if aggregation_snapshot_dirty and aggregation_change_detector is not None:
                detected_fields = parse_autodetector_fields(autodetector_lines)
                try:
                    aggregation_changed = bool(
                        aggregation_change_detector(detected_fields)
                    )
                except Exception:
                    aggregation_changed = False
                if aggregation_changed:
                    result = evaluator.result(
                        elapsed_seconds=time.monotonic() - started
                    )
                    result.update(
                        ok=False,
                        code="AGGREGATION_TYPE_CHANGED_DURING_REPLAY",
                        message=(
                            "回放期间 AutoDetector 检测到更高优先级的明确聚合类型"
                        ),
                        detected_fields=detected_fields,
                    )
                    return result

            elapsed = time.monotonic() - started
            if reader_finished and proc.poll() is not None:
                result = evaluator.result(elapsed_seconds=elapsed)
                if evaluator.invocation_failure:
                    return result
                return dict(result, ok=False, code='LOGCAT_ENDED', message='Logcat 监听进程已提前结束')
            if shared_budget is not None and shared_budget.remaining <= 0:
                if evaluator.invocation_failure:
                    return evaluator.result(elapsed_seconds=elapsed)
                if deferred_success is not None:
                    # A platform-change watcher still needs its own grace;
                    # do not promote its deferred evidence at the budget limit.
                    result = evaluator.result(timed_out=True, elapsed_seconds=elapsed)
                    result.update(ok=False, code=BUDGET_REVIEW, message='本次回放总预算已用尽，平台确认尚未完成，待验证')
                    result['platform_confirmation_pending'] = True
                    return result
                result = evaluator.result(timed_out=True, elapsed_seconds=elapsed)
                result.update(ok=False, code=BUDGET_REVIEW, message='本次回放总预算6分钟已用尽，保留参数及剩余候选待验证')
                return result
            if (
                on_progress
                and elapsed - last_progress_at >= REPLAY_PROGRESS_HEARTBEAT_SECONDS
            ):
                last_progress_at = elapsed
                on_progress(f"回放监听中，已等待 {int(elapsed)} 秒")
            if (
                deferred_success is not None
                and elapsed >= aggregation_change_grace_seconds
            ):
                return checked_success(deferred_success)
            if (
                not stop_event.is_set()
                and line_queue.empty()
                and not evaluator.invocation_failure
                and not evaluator.has_in_flight_attempt
                and not any(evaluator.states[kind].displayed for kind in expectation.required_types)
            ):
                debugger_pid = evaluator.max_load_diagnostics.debugger_block_candidate()
                if debugger_confirmed or (
                        debugger_pid and main_process_pid(get_adb_path(), package_name) == debugger_pid
                        and line_queue.empty()):
                    result = evaluator.result(elapsed_seconds=elapsed)
                    result.update(ok=False, code=MAX_DEBUGGER_BLOCKED,
                                  message='MAX 调试页持续阻挡广告调度，已结束本轮回放。退出调试页后可重新验证')
                    if on_progress:
                        on_progress(result['message'])
                    return result
            terminal_failure_settled = evaluator.terminal_failure_settled
            if init_recovery.waiting(evaluator):
                terminal_failure_settled = False
            if terminal_failure_settled and not terminal_failure_announced:
                terminal_failure_announced = True
                if on_progress:
                    on_progress(
                        "目标广告位已返回最终失败，观察 "
                        f"{REPLAY_TERMINAL_FAILURE_GRACE_SECONDS} 秒是否重试"
                    )
            elif not terminal_failure_settled:
                terminal_failure_announced = False
            terminal_failure_at = evaluator.last_terminal_failure_at
            if (
                terminal_failure_settled
                and deferred_success is None
                and terminal_failure_at is not None
                and time.monotonic() - terminal_failure_at
                >= REPLAY_TERMINAL_FAILURE_GRACE_SECONDS
                and (
                    aggregation_change_detector is None
                    or elapsed >= aggregation_change_grace_seconds
                )
            ):
                result = evaluator.result(timed_out=True, elapsed_seconds=elapsed)
                result["message"] = (
                    "目标广告位明确加载或展示失败，观察后未重试，提前结束本轮"
                )
                result["early_terminal_failure"] = True
                if any(configuration.delays.values()):
                    result = configuration.with_startup_timing(result,
                        main_process_pid(get_adb_path(), package_name))
                result = attach_admob_module_attribution(result, module_evidence, expectation)
                if on_progress:
                    on_progress(result["message"])
                return result
            # This ends a normal observation, not a failed SDK call. Keep all
            # existing recovery chances, process queued logs first, and require
            # a complete fresh display chain in the still-current main PID.
            if (aggregation_change_detector is None and not reader_finished
                    and timeout_seconds - elapsed >= 2
                    and not evaluator.invocation_failure and not evaluator.complete
                    and not stop_event.is_set() and line_queue.empty()
                    and (trigger_rewarded_entry is None or rewarded_entry_checks >= REWARDED_ENTRY_MAX_CHECKS)
                    and progress_probes < 3 and elapsed - progress_probe_at >= 15
                    and (shared_budget is None or shared_budget.remaining >= 2)):
                candidate = progress_guard.candidate(evaluator.states, elapsed,
                    has_in_flight=evaluator.has_in_flight_attempt)
                if candidate:
                    progress_probe_at = elapsed
                    progress_probes += 1
                    pid = main_process_pid(get_adb_path(), package_name)
                    if stop_event.is_set():
                        break
                    if pid == candidate['pid'] and line_queue.empty():
                        result = evaluator.result(timed_out=True, elapsed_seconds=time.monotonic() - started)
                        result['early_single_format_no_progress'] = dict(candidate, current_main_pid_verified=True)
                        result = accept_single_format_replay(result)
                        if result.get('ok'):
                            result['message'] += '；已结束本轮有界观察，另一类仍需人工触发验证'
                            if on_progress:
                                on_progress(result['message'])
                            return checked_success(result)
                        result = attach_admob_module_attribution(result, module_evidence, expectation)
            if elapsed >= timeout_seconds:
                if (
                    evaluator.has_in_flight_attempt
                    and elapsed < timeout_seconds + REPLAY_IN_FLIGHT_GRACE_SECONDS
                ):
                    if on_progress and not grace_announced:
                        on_progress(
                            "监听时间已到，目标广告请求仍在执行，"
                            f"宽限最多 {REPLAY_IN_FLIGHT_GRACE_SECONDS} 秒"
                        )
                        grace_announced = True
                    continue
                # The reader drains independently and the queue was emptied
                # above, so a timeout now reflects processed current logs, not
                # stale pipe backlog.
                result = evaluator.result(timed_out=True, elapsed_seconds=elapsed)
                if any(configuration.delays.values()):
                    result = configuration.with_startup_timing(result,
                        main_process_pid(get_adb_path(), package_name))
                if configuration.requests and result.get('code') in {'REPLAY_NOT_TRIGGERED', 'REPLAY_TIMEOUT'}:
                    result = configuration.mismatch(result, main_process_pid(get_adb_path(), package_name))
                injection_warnings = getattr(
                    runtime_monitor, "injection_warnings", None
                )
                if isinstance(injection_warnings, list) and injection_warnings:
                    result["runtime"] = {
                        "summary": "\n".join(injection_warnings[-6:]),
                        "injection_warning": True,
                    }
                    result["message"] += "；期间存在注入兼容警告，但已继续监听至超时"
                result = attach_admob_module_attribution(result, module_evidence, expectation)
                return result
        result = evaluator.result(elapsed_seconds=time.monotonic() - started)
        result.update(ok=False, code="REPLAY_CANCELLED", message="广告回放监听已停止")
        return result
    finally:
        stop_logcat_stream(proc)
