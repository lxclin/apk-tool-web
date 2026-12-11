import json
import re
import sys
import threading
import time
import traceback
import codecs
import math
import urllib.request
import zipfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from datetime import datetime, timedelta, timezone
from pathlib import Path
from PIL import Image, ImageTk
import os
import selectors
import subprocess
from types import SimpleNamespace
from dataclasses import replace, is_dataclass
from contextlib import contextmanager, ExitStack, nullcontext
from collections import deque
from requests import RequestException

from qr_generator import generate_qr
from automation_log_archive import RawLogArchive
from automation_errors import (TOOL_ERROR_CODE, TOOL_ERROR_CODES,
                               ART_RUNTIME_REVIEW_CODE, ART_RUNTIME_REVIEW_STATUS,
                               execution_error_message, is_execution_error_status,
                               specific_review_status, is_specific_review_status,
                               BACKEND_PACKAGE_NOT_FOUND, PACKAGE_DELISTED_STATUS, is_backend_package_missing)
from process_watch import ProcessWatch
from device_operation_audit import CommandAudit, operation_context, resolve_command_serial
from device_execution import execution_for, run_device_workflow
from action_script_replay_setup import prepare_action_script_replay
from batch_progress import BatchProgress, adaptation_outcome, batch_status_hint
from batch_queue import (BatchQueuePlan, BatchQueueServices, run_batch_queue,
                         wait_for_deferred_retry, wait_if_paused)
from automation_timing import (ElapsedBudget, StageTimeline, DETECTION_REVIEW_CODES,
                               detection_review, operation_budget, operation_timeout,
                               precheck_timeout_result)
from app_paths import app_data_dir
from apk_read_session import ApkReadSession
from supplement_cadence import SupplementCadence
from adb_pusher import _adb_prefix, bound_adb_serial
from device_selection import (selected_serial, select_serial, parse_devices,
                              default_serial, bind_command)
from admob_environment import (optional_trial as run_admob_compatibility_trial,
    recover_pending as recover_admob_compatibility, ENV_CODES as ADMOB_ENV_CODES,
    RESTORE_FAILED as ADMOB_RESTORE_FAILED, format_compatibility_state)
from log_upload import LogUploadManager, check_receiver
from network_dialog import should_check_network_dialog, probe_network_dialog, NOTE as NETWORK_DIALOG_NOTE
from foreground_state import (probe_foreground_state, apply_foreground_review,
                              EarlyForegroundGuard, needs_foreground_recovery,
                              permission_dialog_blocking,
                              restore_foreground, foreground_occupier,
                              REVIEW_CODE as FOREGROUND_REVIEW_CODE)
from launch_diagnostics import (collect_launch_failure_diagnostics, format_launch_diagnostics,
                                summarize_launch_attempt, LAUNCH_FAILURE_CODES, safe_line)
from adb_pusher import extract_runtime_ad_unit_ids
from apkpure_recovery import (
    THIRD_PARTY_RETRY_STATUSES, apkcombo_recovery_candidate,
    third_party_download_result, download_and_install_apkpure, download_and_install_aptoide,
    DOWNLOAD_MODES, download_and_install_third_party,
)
from workflow_engine import resolve_download_outcome, BACKGROUND_DOWNLOAD_STATUSES
from auto_asana.main import (
    add_precheck_comment_once as _add_precheck_comment_once_impl,
    build_asana_client,
    build_sync_clients,
    _build_gs_service,
    get_asana_tasks_for_date,
    classify_precheck_workflow_status,
    parse_asana_precheck_task,
    automation_failure_status,
    reset_automation_failed_tasks_for_date,
    RESETTABLE_PRECHECK_STATUSES,
    get_sheet_data,
    get_spreadsheet_sheet_names,
    quote_sheet_name,
    find_matching_adaptation_parent_task,
    sync_packages,
    sync_cp_adapt_records_to_sheet,
    write_automation_outcome_to_sheet,
    SHEET_ID as DEFAULT_SHEET_ID,
    SHEET_NAME as DEFAULT_SHEET_NAME,
    PROJECT_GID as DEFAULT_PROJECT_GID,
    ASANA_PAT as DEFAULT_ASANA_PAT,
    SA_FILE as DEFAULT_SA_FILE,
    PROXY_URL as DEFAULT_PROXY_URL,
    PARENT_TASK_GID as DEFAULT_PARENT_TASK_GID,
    CP_ADAPT_LIST_URL as DEFAULT_CP_ADAPT_LIST_URL,
    CP_ADAPT_TOKEN as DEFAULT_CP_ADAPT_TOKEN,
)
from adb_pusher import (
    check_device, push_apk, push_apk_with_acceptance, set_adb_path, get_adb_path,
    get_app_uid, get_app_bitness, get_installed_version_code, start_logcat_stream, stop_logcat_stream,
    run_stream, cmd_to_str, clear_logcat_buffer,
    build_push_config_cmd, build_fix_zygotehole_permissions_cmd, build_zygote_build_cmd,
    build_get_uid_cmd, build_clear_cache_cmd, build_force_stop_cmd,
    build_open_app_cmd, build_logcat_cmd,
    list_third_party_packages, packages_to_uninstall,
    uninstall_third_party_package, check_package_manager_ready,
    is_package_manager_fatal_error,
    extract_logcat_fields, dump_apk_android_manifest, download_and_install, download_and_install_apkcombo,
    build_backend_url, extract_uid_from_dumpsys, parse_fill_url,
    extract_google_play_package, is_apk_download_url,
    build_apkcombo_search_url, resolve_google_play_package,
    normalize_action_script_text,
    normalize_optional_parameter, normalize_detected_ad_unit_ids,
    DEFAULT_FOLLOWING_ACTION_MIN_DELAY_MS,
    DEFAULT_KEEP_THIRD_PARTY_PACKAGES,
    cancel_zygotehole_injection,
    install_google_play_app,
    launch_app_with_fallback,
    is_package_installed,
    has_google_crash_apks,
    install_google_crash_apks,
    save_google_crash_apks,
    force_stop_app,
    open_google_play_page,
    run_app_launch_precheck,
    PackageRuntimeMonitor,
    dismiss_safe_interrupting_dialog,
    trigger_visible_rewarded_ad,
    capture_max_debugger_ad_units,
    get_connected_device_profile,
    ensure_clash_vpn_connected,
    inspect_installed_package_attribution,
    run_apkcombo_only_precheck,
    run_google_play_precheck,
)
from ad_replay import (
    DEFAULT_REPLAY_TIMEOUT_SECONDS,
    INTERSTITIAL,
    MAX_DEBUGGER_BLOCKED,
    REWARDED,
    ReplayExpectation,
    accept_single_format_replay,
    build_replay_failure_comment,
    run_ad_replay_check,
    split_ad_unit_ids,
    validate_replay_timeout,
)
from automation_deferred_retry import (
    deferred_retry_delay_seconds,
    deferred_retry_due_at,
    should_defer_automation_failure,
)
from automation_adaptation import (
    add_automation_comment_once as _add_automation_comment_once_impl,
    missing_af_key_replay_success_note,
    aggregation_gate_issue,
    applovin_key_gate_issue,
    attribution_gate_issue,
    build_aggregation_assessment, is_authoritative_aggregation_upgrade,
    clear_backend_adaptation_via_api,
    LAUNCH_UNCONFIRMED_NOTE, launch_unconfirmed_fields,
    detect_aggregation_with_one_retry,
    detection_field_issue,
    prepare_empty_setup_download_review, finish_empty_setup_download_review,
    TRADPLUS_AD_IDS_EMPTY_CODE, TRADPLUS_AD_IDS_EMPTY_NOTE,
    fetch_google_play_install_count,
    format_aggregation_fields,
    aggregation_verdict_display,
    format_detection_review_evidence,
    format_detection_timeout_evidence,
    has_any_ad_unit_id,
    has_explicit_attribution,
    has_aggregation_type,
    has_completed_empty_detection,
    has_completed_detection_outcome, has_finished_detection_snapshot,
    validate_backend_fields,
    is_inferred_aggregation_result,
    is_inferred_max_aggregation_result,
    non_game_empty_backend_note,
    empty_aggregation_download_note,
    reconcile_detection_result,
    read_backend_package_for_adaptation,
    submit_backend_via_api,
    submit_precheck_blacklist_via_api,
    update_asana_aggregation_notes,
)
from daily_summary import SHANGHAI_TZ, generate_daily_asana_panda_issues, generate_daily_asana_summary
from cp_candidate_assignment import (
    CP_PRIORITY_RANK,
    assign_cp_candidates,
    build_historical_success_profile_from_sheets,
    load_cp_assignment_candidates,
)
from private_features import (
    ALL_PRIVATE_FEATURES,
    FEATURE_LABELS,
    install_permission_license,
    issue_permission_license,
    machine_code,
    machine_id,
    owner_identity_available,
    private_feature_enabled,
    verify_permission_license,
)
from selected_retry import STAGES as SELECTED_RETRY_STAGES, validated_retry_fields
from automation_adaptation import verify_backend_for_replay_via_api

from automation_checkpoint import (
    AutomationCheckpointStore,
    new_batch_checkpoint,
    pending_task_indexes,
    resumable_summary,
    interruption_notice,
)
from automation_report import AutomationReportStore
from automation_process import matching_package_processes
from automation_diagnostics import (
    analyze_reports,
    field_snapshot,
    load_reports,
    render_text,
    replay_snapshot,
)
from device_health import run_device_health_check
from retry_policy import is_transient_automation_error, run_with_retry
from workflow_engine import (
    needs_precheck_backend_submission,
    normalize_login_review_result,
    precheck_comment_result,
    precheck_task_status,
    should_install_after_precheck,
    is_blacklisted_task,
)
from app_version import build_label
from recognition_rules import RULESET_VERSION
from replay_reporting import (FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL, replay_success_label,
                              prior_display_matches, replay_timing_lines, prior_display_lines,
                              replay_failure_detail)
from replay_reconciliation import check_current_device_replay
from manual_replay_review import (current_task_context, display_check_message,
                                 read_manual_max_replay_fields, replay_check_failure_message)
from replay_result_sync import (queue_replay_sync, current_replay_sync,
                                deliver_replay_sync, replay_status_text, replay_failure_text)
from copy import deepcopy
from replay_rotation_policy import (rotation_budget, current_budget as current_replay_budget,
    MAX_ROUNDS as REPLAY_MAX_ROUNDS, MULTI_ID_ROUND_SECONDS,
    BUDGET_REVIEW as REPLAY_BUDGET_REVIEW, ROTATION_REVIEW as REPLAY_ROTATION_REVIEW,
    REVIEW_CODES as REPLAY_BUDGET_CODES, failure_kind as replay_failure_kind, prioritize_loaded_candidates,
    minimum_start_budget)


def add_precheck_comment_once(*args, **kwargs):
    """Keep restricted builds read-only toward Asana."""
    if not private_feature_enabled("asana_write"):
        return False
    return _add_precheck_comment_once_impl(*args, **kwargs)


def add_automation_comment_once(*args, **kwargs):
    """Keep restricted builds read-only toward Asana."""
    if not private_feature_enabled("asana_write"):
        return False
    return _add_automation_comment_once_impl(*args, **kwargs)

CONFIG_DEFAULT = os.path.expanduser(
    os.getenv("APK_TOOL_CONFIG_PATH", os.path.join(os.getenv("APK_TOOL_WORK_DIR", "~/APK Tool"), "config.json"))
)
MULTI_ID_REPLAY_TIMEOUT_SECONDS = MULTI_ID_ROUND_SECONDS
TRANSIENT_REPLAY_RETRY_LIMIT = 1
UNKNOWN_PRECHECK_RETRY_DELAY_SECONDS = 3
CLEANUP_UNINSTALL_INTERVAL_SECONDS = 2.0
CLEANUP_UNINSTALL_BATCH_SIZE = 10
CLEANUP_UNINSTALL_BATCH_COOLDOWN_SECONDS = 10.0
WORK_DIR_DEFAULT = os.path.expanduser(os.getenv("APK_TOOL_WORK_DIR", "~/APK Tool"))

SETTINGS_PATH = str(app_data_dir() / "gui_settings.json")
CRASH_LOG = str(app_data_dir() / "gui_crash.log")
AUTOMATION_CHECKPOINT_PATH = os.path.join(
    str(app_data_dir()), "automation_checkpoint.json"
)
AUTOMATION_REPORT_DIR = os.path.join(
    str(app_data_dir()), "automation_reports"
)
AUTOMATION_AGGREGATION_TASK_UUID = "mediation_test_snow"
AUTOMATION_INFRASTRUCTURE_FAILURE_CODES = frozenset(
    {
        "ADB_NOT_FOUND",
        "ADB_UNAUTHORIZED",
        "ADB_OFFLINE",
        "ADB_NO_DEVICE",
        "ADB_MULTIPLE_DEVICES",
        "ADB_SERVER_TIMEOUT",
        "LOGCAT_READ_TIMEOUT",
        "LOGCAT_READ_FAILED",
    }
)
REPLAY_ENVIRONMENT_FAILURE_CODES = frozenset(
    {"REPLAY_MEDIATION_UNAVAILABLE", "SDK_AD_LOAD_MODE_INCOMPATIBLE", "REPLAY_CONFIGURATION_CHANGED", "LOGCAT_ENDED", "LOGCAT_READ_FAILED", "APP_RUNTIME_INJECTION_FAILED", "INJECTION_NETWORK_REVIEW", "SDK_INITIALIZATION_NOT_READY", "REPLAY_EXCEPTION", "REPLAY_ACTIVITY_UNAVAILABLE", "APP_LAUNCH_ENTRY_REVIEW", MAX_DEBUGGER_BLOCKED, *ADMOB_ENV_CODES}
)
INFERRED_AGGREGATION_REVIEW_NOTE = "聚合类型未确认，待人工触发广告复检"
INFERRED_MAX_REVIEW_NOTE = "MAX聚合推断未验证，待人工触发广告复检"
WHITE_PACKAGE_BACKEND_NOTE = "疑似白包，暂不适配"
G99_CRASH_RESULT_CODE = "G99_APP_CRASHED"
G99_CRASH_TERMINAL_NOTE = "闪退，g99也闪退，暂不适配"


class AutomationTaskRequeued(RuntimeError):
    """A recoverable preparation result that sends the task back to precheck."""

    code = "TARGET_APP_NOT_INSTALLED"


class AutomationVPNUnavailable(RuntimeError):
    """A device-level VPN prerequisite, not a package business failure."""

    def __init__(self, message, *, code='VPN_UNAVAILABLE'):
        super().__init__(message)
        self.code = code


def load_gui_settings(settings_path: str = SETTINGS_PATH) -> dict:
    try:
        with open(settings_path, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_gui_settings(settings: dict, settings_path: str = SETTINGS_PATH) -> None:
    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    with open(settings_path, "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)


def get_remembered_path(settings: dict, key: str, default: str) -> str:
    value = settings.get(key)
    return value if isinstance(value, str) and value.strip() else default


def get_remembered_text(settings: dict, key: str, default: str) -> str:
    value = settings.get(key)
    return value if isinstance(value, str) else default


def extract_asana_task_gid(value: str) -> str:
    """Extract the task GID from a pasted Asana task URL or a raw GID."""
    text = (value or "").strip()
    if re.fullmatch(r"\d+", text):
        return text

    # Inbox activity links identify the actual task after /item/.  The
    # trailing /story/ number is an activity/comment GID and must be ignored.
    match = re.search(r"/(?:item|task)/(\d+)(?=[/?#]|$)", text, re.IGNORECASE)
    if match:
        return match.group(1)

    # Canonical Asana links commonly use /0/<project_gid>/<task_gid>.
    match = re.search(
        r"app\.asana\.com/(?:0|1)/(\d+)/(\d+)(?=[/?#]|$)",
        text,
        re.IGNORECASE,
    )
    if match:
        return match.group(2)

    raise ValueError(
        "未从地址中找到 Asana 任务 GID；请粘贴包含 /item/、/task/ 的任务地址"
    )


def _setup_crash_log():
    """捕获未处理异常并写入日志文件"""
    def _handler(exc_type, exc_val, exc_tb):
        tb_str = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg = f"\n=== CRASH {ts} ===\n{tb_str}\n"
        try:
            with open(CRASH_LOG, "a") as f:
                f.write(msg)
        except Exception:
            pass
        sys.__excepthook__(exc_type, exc_val, exc_tb)

    sys.excepthook = _handler


class APKToolApp:
    def __init__(self, root: tk.Tk):
        _setup_crash_log()
        self.root = root
        self.root.title(f'{build_label()} | 规则 {RULESET_VERSION}')
        # The precheck and automation tabs contain several action buttons,
        # long package names, and live status messages on the same rows.  The
        # old 900 px default squeezed those rows and made their right-hand
        # controls/messages appear truncated on first launch.
        self.root.geometry("1280x900")
        self.root.minsize(1100, 720)
        self.root.resizable(True, True)
        self._qr_image: ImageTk.PhotoImage | None = None
        self._cached_uid: str | None = None
        self._logcat_proc: subprocess.Popen | None = None
        self._logcat_thread: threading.Thread | None = None
        self._active_pattern: str | None = None
        self._manual_fields_extract_running = False
        self._running_command = False
        self._last_fill_data: dict = {}
        self._fill_poller_running = True
        self._sync_running = False
        self._precheck_running = False
        self._precheck_cancel_requested = False
        self._precheck_auto_adapt_btn = None
        self._precheck_tasks: dict[str, object] = {}
        self._precheck_new_task_gids: set[str] = set()
        self._precheck_manual_selection = False
        # Google Play/APKCombo downloads may finish long after page precheck.
        # Keep them in a persistent in-process watcher so the old ten-minute
        # wait window cannot strand a package in "后台下载中" forever.
        self._background_install_watch_lock = threading.Lock()
        self._background_install_watch_entries: dict[str, dict] = {}
        self._background_install_resetting_gids: set[str] = set()
        self._background_install_watch_thread: threading.Thread | None = None
        self._background_install_watch_stop_event = threading.Event()
        self._background_auto_adapt_scheduled = False
        self._closing = False
        self._manual_replay_watch = None
        self._replay_sync_job = None
        self._replay_sync_retry_running = False
        self.manual_replay_status_var = tk.StringVar(value='广告展示：尚未开始｜Asana：尚未同步')
        self._after_ids: set[str] = set()
        self._settings = load_gui_settings()
        self._device_choices = {}
        self._device_refresh_running = False
        self._device_choice = str(self._settings.get('selected_adb_serial') or '')
        select_serial(self._device_choice)
        self._third_party_download_mode = self._settings.get("third_party_download_mode", "fallback")
        if self._third_party_download_mode not in DOWNLOAD_MODES:
            self._third_party_download_mode = "fallback"
        self.third_party_download_mode_var = tk.StringVar(value=self._third_party_download_mode)
        self.third_party_download_mode_var.trace_add("write", self._on_download_mode_changed)
        self._sync_settings_after_id: str | None = None
        self._command_state_token = 0
        self._button_restore_after_id: str | None = None
        self._console_line_count = 0
        self._console_max_lines = 1200
        self._current_command_proc: subprocess.Popen | None = None
        self._op_buttons: list[ttk.Button] = []
        self.cleanup_preview_var = tk.StringVar(value="未预览")
        self.cleanup_progress_var = tk.IntVar(value=0)
        self.cleanup_progress_text_var = tk.StringVar(value="卸载进度：未开始")
        self.precheck_auto_install_var = tk.BooleanVar(value=True)
        self.precheck_download_limit_var = tk.StringVar(value="6")
        self.precheck_download_cooldown_var = tk.StringVar(value="60")
        self.precheck_launch_check_var = tk.BooleanVar(value=True)
        self.precheck_launch_observation_var = tk.StringVar(value="20")
        self.automation_task_gid_var = tk.StringVar(value="")
        self.automation_package_var = tk.StringVar(value="")
        self.automation_appid_var = tk.StringVar(value="")
        self.automation_replay_timeout_var = tk.StringVar(
            value=str(DEFAULT_REPLAY_TIMEOUT_SECONDS)
        )
        self.admob_compatibility_var = tk.BooleanVar(value=False)
        self.admob_compatibility_status_var = tk.StringVar(value=format_compatibility_state('off'))
        self.automation_package_var.trace_add('write', lambda *_: self._reset_admob_compatibility_option())
        self.automation_batch_progress_var = tk.IntVar(value=0)
        self.automation_batch_progress_text_var = tk.StringVar(
            value="总体进度：未开始"
        )
        self.automation_batch_stage_var = tk.StringVar(
            value="当前任务：—"
        )
        self.process_watch_status_var = tk.StringVar(value='进程监控：等待流程启动')
        self._automation_batch_progress_state = {
            "position": 0,
            "total": 0,
            "completed": 0,
            "package_name": "",
            "stage": "未开始",
            "succeeded": 0,
            "crashed": 0,
            "launch_failed": 0,
            "failed": 0,
            "other": 0,
        }
        self._automation_task_notes = ""
        # Immutable snapshot for the task currently owned by the worker.
        # UI variables remain editable and are updated through Tk callbacks;
        # Asana/backend writes must never resolve their target from those
        # mutable widgets after a batch task has started.
        self._automation_active_task_gid = ""
        self._automation_active_package_name = ""
        self._automation_active_appid = ""
        self._automation_precheck_item_id = ""
        self._automation_task_outcome = ""
        self._automation_batch_attempt = 0
        self._automation_last_result_code = ""
        self._automation_last_result_message = ""
        self._automation_deferred_failure: dict | None = None
        self._automation_fields: dict = {}
        self._automation_replay_id_candidates: dict[str, tuple[str, ...]] = {}
        # Incremented whenever the current automation task/field extraction
        # context changes.  Delayed Tk callbacks from package A must not paint
        # its fields back onto package B after the batch switches tasks.
        self._automation_context_version = 0
        self._automation_running = False
        self._automation_stop_event = threading.Event()
        self._automation_pause_event = threading.Event()
        self._automation_batch_active = False
        self._automation_detector_stalls = {}
        self._automation_batch_device_profile: dict = {}
        self._automation_batch_btn = None
        self._automation_pause_btn = None
        self._automation_health_btn = None
        # Manual replay is intentionally available for every task outcome.
        # Keep a reference so it can only be locked while another automation
        # worker is actually using the device, rather than being hidden or
        # gated by the previous task status.
        self._automation_replay_btn = None
        self._automation_checkpoint_store = AutomationCheckpointStore(
            AUTOMATION_CHECKPOINT_PATH
        )
        self._automation_checkpoint: dict | None = (
            self._automation_checkpoint_store.load()
        )
        self._automation_resume_btn = None
        self._automation_discard_checkpoint_btn = None
        self._automation_report_store = AutomationReportStore(AUTOMATION_REPORT_DIR)
        self._automation_report_path = ""
        self._automation_report_store.reconcile_interrupted()
        self._automation_report_store.cleanup()
        self._process_watch = ProcessWatch(
            get_adb_path(), os.path.join(os.path.dirname(AUTOMATION_REPORT_DIR), 'process_watch'),
            on_status=lambda text: self._safe_after(0, self.process_watch_status_var.set, text),
            on_alert=lambda text: self._safe_after(0, self._automation_log, text),
        )
        self._process_watch_context = None
        self._log_uploader = LogUploadManager(
            os.path.dirname(AUTOMATION_REPORT_DIR), AUTOMATION_REPORT_DIR,
            secret_supplier=lambda: tuple(self._settings.get(key, '') for key in (
                'sync_asana_pat', 'sync_cp_adapt_x_token', 'sync_cp_adapt_token'))
                + (DEFAULT_ASANA_PAT, DEFAULT_CP_ADAPT_TOKEN),
        )
        self._daily_summary_running = False
        self._cp_candidate_running = False
        self._cp_candidate_preview: list[dict] = []
        self._cp_candidate_sync_pending = False
        self._cp_candidate_enabled = private_feature_enabled(
            "cp_candidate_assignment"
        )
        self._batch_automation_enabled = private_feature_enabled("batch_automation")
        self._backend_submission_enabled = private_feature_enabled("backend_submission")
        self._asana_write_enabled = private_feature_enabled("asana_write")
        self._bulk_device_cleanup_enabled = private_feature_enabled(
            "bulk_device_cleanup"
        )
        self.daily_summary_date_var = tk.StringVar(
            value=datetime.now(SHANGHAI_TZ).date().isoformat()
        )
        self._syncing_cleanup_keep_text = False

        # ── 数据同步配置 ──
        self.sheet_id_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_sheet_id", DEFAULT_SHEET_ID)
        )
        self.sheet_name_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_sheet_name", DEFAULT_SHEET_NAME)
        )
        self.project_gid_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_project_gid", DEFAULT_PROJECT_GID)
        )
        self.asana_pat_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_asana_pat", DEFAULT_ASANA_PAT)
        )
        self.sa_file_var = tk.StringVar(
            value=get_remembered_path(self._settings, "sync_sa_file", DEFAULT_SA_FILE)
        )
        self.proxy_url_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_proxy_url", DEFAULT_PROXY_URL)
        )
        self.parent_task_gid_var = tk.StringVar(
            value=get_remembered_text(
                self._settings, "sync_parent_task_gid", DEFAULT_PARENT_TASK_GID
            )
        )
        self.use_configured_parent_var = tk.BooleanVar(
            value=self._settings.get("sync_use_configured_parent") is True)
        self.parent_task_url_var = tk.StringVar(value="")
        self.cp_adapt_api_url_var = tk.StringVar(
            value=get_remembered_text(
                self._settings, "sync_cp_adapt_api_url", DEFAULT_CP_ADAPT_LIST_URL
            )
        )
        self.cp_adapt_x_token_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_cp_adapt_x_token", "")
        )
        self.cp_adapt_token_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_cp_adapt_token", DEFAULT_CP_ADAPT_TOKEN)
        )
        self.cp_adapt_assign_var = tk.StringVar(
            value=get_remembered_text(self._settings, "sync_cp_adapt_assign", "rain")
        )
        self.following_action_delay_var = tk.StringVar(
            value=str(DEFAULT_FOLLOWING_ACTION_MIN_DELAY_MS // 1000)
        )
        self.config_path_var = tk.StringVar(
            value=get_remembered_path(self._settings, "config_path", CONFIG_DEFAULT)
        )
        self.work_dir_var = tk.StringVar(
            value=get_remembered_path(self._settings, "work_dir", WORK_DIR_DEFAULT)
        )
        self.cleanup_keep_packages_var = tk.StringVar(
            value=get_remembered_text(
                self._settings,
                "cleanup_keep_packages",
                ", ".join(DEFAULT_KEEP_THIRD_PARTY_PACKAGES),
            )
        )

        self._build_ui()
        self._recover_admob_compatibility_on_startup()
        self._automation_refresh_checkpoint_ui()
        self._setup_sync_settings_memory()
        self._update_adb_status()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")
        # Hidden support entry: users can inspect/install a signed license, but
        # only the owner's computer (which holds the external signing key) can
        # open the permission-issuing console.
        if owner_identity_available():
            self.root.bind(
                "<Command-Shift-L>", self._show_owner_permission_console, add="+"
            )
            self.root.bind(
                "<Control-Shift-L>", self._show_owner_permission_console, add="+"
            )
        else:
            self.root.bind(
                "<Command-Shift-L>", self._show_device_license_dialog, add="+"
            )
            self.root.bind(
                "<Control-Shift-L>", self._show_device_license_dialog, add="+"
            )

        # 由 main() 在窗口构建完成后启动，避免仅构建窗口的调用方产生
        # 不必要的网络轮询线程。
        self._fill_poller: threading.Thread | None = None

    def start_background_services(self):
        """Start long-running desktop services after the UI is ready."""
        self.root.after(0, self._refresh_device_choices)
        self._start_fill_poller()
        self._log_uploader.start()

    def _show_log_upload_dialog(self):
        dialog = tk.Toplevel(self.root)
        dialog.title('日志共享')
        dialog.geometry('650x370')
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        manager = self._log_uploader
        config = dict(manager.config)
        enabled = tk.BooleanVar(value=config.get('enabled', False))
        url = tk.StringVar(value=config.get('url', ''))
        token = tk.StringVar(value=config.get('token', ''))
        name = tk.StringVar(value=config.get('client_name', ''))
        ttk.Checkbutton(body, text='允许上传本机新产生的适配日志和执行报告', variable=enabled).pack(anchor='w')
        ttk.Label(body, text='每次适配结束后后台发送；接收端离线时保留本机缓存。日志包含广告 SDK 诊断参数。',
                  wraplength=610).pack(anchor='w', pady=8)
        for label, variable, hidden in [('接收地址', url, False), ('接入密钥', token, True), ('客户端名称', name, False)]:
            row = ttk.Frame(body)
            row.pack(fill='x', pady=5)
            ttk.Label(row, text=label+'：', width=12).pack(side='left')
            ttk.Entry(row, textvariable=variable, show='•' if hidden else '').pack(side='left', fill='x', expand=True)
        ttk.Label(body, text='地址示例：http://192.168.1.20:8766；名称可填写同事或测试机的代号。').pack(anchor='w', pady=5)
        state = tk.StringVar()
        ttk.Label(body, textvariable=state, wraplength=610).pack(anchor='w', pady=8)
        connection = tk.StringVar()
        ttk.Label(body, textvariable=connection, wraplength=610).pack(anchor='w')
        def update_status():
            if not dialog.winfo_exists():
                return
            data = manager.status()
            state.set(f"{'共享已开启' if data['enabled'] else '共享已关闭'}｜待上传 {data['pending']} 份｜失败包 {data['rejected']} 份｜本次已发送 {data['sent_this_session']} 份\n" + data['last_error'])
            self._safe_after(1500, update_status)
        def save():
            try:
                manager.configure(enabled=enabled.get(), url=url.get(), token=token.get(), client_name=name.get())
                manager.start()
                state.set('配置已保存，后续日志按此设置处理。')
            except (ValueError, OSError) as exc:
                messagebox.showerror('日志共享', str(exc), parent=dialog)
        def test():
            address, key = url.get(), token.get()
            connection.set('正在测试连接…')
            def run():
                try:
                    message = check_receiver(address, key)
                except ValueError as exc:
                    message = str(exc)
                except Exception:
                    message = '连接失败，请检查接收端、局域网地址和防火墙。'
                self._safe_after(0, lambda:connection.set(message) if dialog.winfo_exists() else None)
            threading.Thread(target=run, daemon=True).start()
        row = ttk.Frame(body)
        row.pack(fill='x', pady=6)
        ttk.Button(row, text='保存配置', command=save).pack(side='left')
        ttk.Button(row, text='测试连接', command=test).pack(side='left', padx=8)
        ttk.Button(row, text='立即重试缓存', command=manager.retry_now).pack(side='left')
        update_status()

    def _show_device_license_dialog(self, _event=None):
        """Hidden support dialog used to inspect a device and install a license."""
        dialog = tk.Toplevel(self.root)
        dialog.title("设备授权")
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        status = verify_permission_license()
        ttk.Label(body, text=f"设备码：{machine_code()}").grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=3
        )
        device_id = machine_id()
        device_var = tk.StringVar(value=device_id)
        ttk.Entry(body, textvariable=device_var, width=70, state="readonly").grid(
            row=1, column=0, sticky=tk.EW, pady=3
        )
        ttk.Button(
            body, text="复制设备 ID", command=lambda: self._copy_to_clipboard(device_id)
        ).grid(row=1, column=1, padx=(8, 0), pady=3)
        status_var = tk.StringVar(
            value=(
                f"{status.reason}；授权给 {status.subject}；到期 {status.expires_at}"
                if status.valid else status.reason
            )
        )
        ttk.Label(body, textvariable=status_var, foreground="#2e7d32" if status.valid else "#e53935").grid(
            row=2, column=0, columnspan=2, sticky=tk.W, pady=(8, 3)
        )

        def _install():
            source = filedialog.askopenfilename(
                parent=dialog,
                title="选择 APK Tool 授权文件",
                filetypes=[("APK Tool License", "*.json"), ("All files", "*.*")],
            )
            if not source:
                return
            try:
                installed = install_permission_license(source)
                status_var.set(f"授权安装成功；授权给 {installed.subject}；到期 {installed.expires_at}")
                messagebox.showinfo("设备授权", "授权安装成功，重启工具后生效。", parent=dialog)
            except Exception as exc:
                messagebox.showerror("设备授权", str(exc), parent=dialog)

        ttk.Button(body, text="安装授权文件", command=_install).grid(
            row=3, column=0, sticky=tk.W, pady=(10, 0)
        )
        ttk.Button(body, text="关闭", command=dialog.destroy).grid(
            row=3, column=1, sticky=tk.E, pady=(10, 0)
        )
        return "break"

    def _show_owner_permission_console(self, _event=None):
        """Hidden license issuer; unavailable without the owner's private key."""
        if not owner_identity_available():
            return "break"
        dialog = tk.Toplevel(self.root)
        dialog.title("所有者权限配置")
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Label(body, text="目标设备 ID:").grid(row=0, column=0, sticky=tk.E, pady=4)
        target_var = tk.StringVar(value=machine_id())
        ttk.Entry(body, textvariable=target_var, width=70).grid(row=0, column=1, sticky=tk.EW, pady=4)
        ttk.Label(body, text="授权对象:").grid(row=1, column=0, sticky=tk.E, pady=4)
        subject_var = tk.StringVar(value="Rain")
        ttk.Entry(body, textvariable=subject_var, width=40).grid(row=1, column=1, sticky=tk.W, pady=4)
        ttk.Label(body, text="有效天数:").grid(row=2, column=0, sticky=tk.E, pady=4)
        days_var = tk.StringVar(value="365")
        ttk.Entry(body, textvariable=days_var, width=12).grid(row=2, column=1, sticky=tk.W, pady=4)
        permissions = ttk.LabelFrame(body, text="允许使用的功能", padding=8)
        permissions.grid(row=3, column=0, columnspan=2, sticky=tk.EW, pady=(8, 4))
        feature_vars = {}
        for row, feature in enumerate(ALL_PRIVATE_FEATURES):
            variable = tk.BooleanVar(value=True)
            feature_vars[feature] = variable
            ttk.Checkbutton(
                permissions, text=FEATURE_LABELS[feature], variable=variable
            ).grid(row=row, column=0, sticky=tk.W, pady=2)
        output_var = tk.StringVar(
            value=os.path.expanduser("~/Downloads/apk-tool-license.json")
        )
        ttk.Label(body, text="输出文件:").grid(row=4, column=0, sticky=tk.E, pady=4)
        ttk.Entry(body, textvariable=output_var, width=62).grid(row=4, column=1, sticky=tk.EW, pady=4)

        def _browse_output():
            selected = filedialog.asksaveasfilename(
                parent=dialog, title="保存授权文件", initialfile="apk-tool-license.json",
                defaultextension=".json", filetypes=[("JSON", "*.json")],
            )
            if selected:
                output_var.set(selected)

        ttk.Button(body, text="选择", command=_browse_output).grid(row=4, column=2, padx=(8, 0))

        def _issue():
            try:
                days = int(days_var.get().strip())
                if not 1 <= days <= 3650:
                    raise ValueError("有效天数必须在 1 到 3650 之间")
                output = issue_permission_license(
                    target_var.get(),
                    [name for name, variable in feature_vars.items() if variable.get()],
                    subject=subject_var.get(),
                    expires_at=datetime.now(timezone.utc) + timedelta(days=days),
                    output_path=output_var.get(),
                )
                messagebox.showinfo("所有者权限配置", f"授权文件已生成：\n{output}", parent=dialog)
            except Exception as exc:
                messagebox.showerror("所有者权限配置", str(exc), parent=dialog)

        ttk.Button(body, text="生成签名授权", command=_issue).grid(
            row=5, column=1, sticky=tk.W, pady=(12, 0)
        )
        ttk.Button(body, text="关闭", command=dialog.destroy).grid(
            row=5, column=1, sticky=tk.E, pady=(12, 0)
        )
        return "break"

    def _on_root_destroy(self, event):
        if event.widget is self.root:
            self._closing = True
            self._fill_poller_running = False
            self._background_install_watch_stop_event.set()

    def _root_exists(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except (tk.TclError, RuntimeError):
            return False

    def _safe_after(self, delay_ms: int, callback, *args):
        """Schedule a Tk callback only while the main window is alive."""
        if self._closing or not self._root_exists():
            return None
        if delay_ms == 0 and threading.current_thread() is threading.main_thread():
            callback(*args)
            return None

        after_id = None

        def _run():
            if after_id is not None:
                self._after_ids.discard(after_id)
            if self._closing or not self._root_exists():
                return
            try:
                callback(*args)
            except tk.TclError:
                if not self._closing:
                    raise

        try:
            after_id = self.root.after(delay_ms, _run)
            self._after_ids.add(after_id)
            return after_id
        except (RuntimeError, tk.TclError):
            return None

    def _cancel_pending_afters(self):
        for after_id in list(self._after_ids):
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
            finally:
                self._after_ids.discard(after_id)

    def _on_close(self):
        if self._closing:
            return
        self._closing = True
        self._manual_replay_watch = None
        APKToolApp._stop_manual_replay_archive(self)
        watcher = self.__dict__.get('_process_watch')
        if watcher:
            watcher.stop()
        uploader = getattr(self, '_log_uploader', None)
        if uploader:
            uploader.stop()
        self._fill_poller_running = False
        self._background_install_watch_stop_event.set()
        if self._logcat_proc is not None:
            try:
                stop_logcat_stream(self._logcat_proc, timeout=0.2)
            except Exception:
                pass
            self._logcat_proc = None
            self._logcat_thread = None
            self._active_pattern = None
        self._automation_stop_event.set()
        if self._automation_checkpoint and self._automation_checkpoint.get("status") == "active":
            try:
                self._automation_checkpoint = self._automation_checkpoint_store.mark_interrupted(
                    self._automation_checkpoint, "工具窗口已关闭"
                )
            except OSError:
                pass
        self._cancel_pending_afters()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _fill_poller_loop(self):
        """后台线程：轮询 localhost:9528/fill/latest，有新数据则回填"""
        while self._fill_poller_running:
            try:
                req = urllib.request.Request(
                    "http://localhost:9528/fill/latest"
                )
                resp = urllib.request.urlopen(req, timeout=2)
                body = json.loads(resp.read())
                fill = body.get("data", {})
                if fill and fill != self._last_fill_data:
                    self._last_fill_data = fill
                    self._safe_after(0, self._apply_fill_data, fill)
            except Exception:
                pass
            time.sleep(2)

    def _start_fill_poller(self):
        if self._closing or not self._fill_poller_running:
            return
        if self._fill_poller is not None and self._fill_poller.is_alive():
            return
        self._fill_poller = threading.Thread(
            target=self._fill_poller_loop, daemon=True
        )
        self._fill_poller.start()

    def _apply_fill_data(self, data: dict):
        """将回填数据写入输入框"""
        pkg = data.get("package_name") or data.get("packageName") or ""
        app_id = data.get("up2_appid") or data.get("appId") or ""
        gp_url = data.get("gp_url") or data.get("gpUrl") or ""
        filled = []
        if pkg:
            self.pkg_entry.delete(0, tk.END)
            self.pkg_entry.insert(0, pkg)
            filled.append("包名")
        if app_id:
            self.appid_entry.delete(0, tk.END)
            self.appid_entry.insert(0, app_id)
            filled.append("AppId")
        if gp_url:
            self.url_entry.delete(0, tk.END)
            self.url_entry.insert(0, gp_url)
            filled.append("GP链接")
        if filled:
            self.status_label.config(
                text=f"✅ 已自动填入: {', '.join(filled)}"
            )

    def _update_adb_status(self):
        adb = get_adb_path()
        if adb:
            self.status_label.config(text=f"就绪  |  ADB: {adb}")
        else:
            self.status_label.config(text="就绪  |  ADB: 未找到，请点击「设置ADB」指定路径")

    def _device_selection_blockers(self):
        state = self.__dict__
        # Saved replay results and Asana-only sync do not use the device.
        blockers = [label for label, names in (
            ('自动适配', ('_automation_running',)),
            ('页面预检或任务读取', ('_precheck_running',)),
            ('ADB 命令', ('_running_command', '_current_command_proc')),
            ('参数提取', ('_manual_fields_extract_running',)),
            ('推送任务配置', ('_device_task_loading',)),
            ('回放核验', ('_manual_replay_watch', '_manual_replay_check_running')),
            ('自动化脚本准备', ('_action_script_setup_running',)),
        ) if any(state.get(name) for name in names)]
        if self._has_active_logcat():
            blockers.append('Logcat 日志监听')
        if (state.get('_manual_replay_archive_run') or {}).get('preparing'):
            blockers.append('手动回放日志准备')
        return blockers

    def _refresh_device_choices(self):
        if self._device_refresh_running:
            return
        self._device_refresh_running = True
        self._device_refresh_btn.configure(state=tk.DISABLED)
        def read():
            try:
                adb = get_adb_path()
                if not adb:
                    raise ValueError('未找到 ADB')
                result = subprocess.run([adb, 'devices', '-l'], capture_output=True,
                                        text=True, timeout=3)
                if result.returncode:
                    raise ValueError('ADB 设备列表读取失败')
                rows, error = parse_devices(result.stdout), ''
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                rows, error = [], '读取设备失败：' + type(exc).__name__
            self._safe_after(0, self._apply_device_choices, rows, error)
        threading.Thread(target=read, daemon=True).start()

    def _apply_device_choices(self, rows, error=''):
        self._device_refresh_running = False
        self._device_refresh_btn.configure(state=tk.NORMAL)
        current = self._device_choice
        choice = default_serial(rows, current)
        blockers = self._device_selection_blockers() if choice and not current else []
        if blockers:
            choice = ''
        self._device_choices = {row['label']: row['serial'] for row in rows}
        labels = list(self._device_choices)
        label = next((row['label'] for row in rows if row['serial'] == choice), '')
        if choice and not label:
            label = f'{choice} · 未连接（保留选择）'
            labels.insert(0, label)
            self._device_choices[label] = choice
        self._device_combo.configure(values=labels)
        self._device_var.set(label or '请选择设备')
        if choice != current:
            self._set_device_choice(choice)
        hint = self._device_switch_busy_text(blockers) if blockers else f'检测到 {len(rows)} 台设备；默认 Pixel 5'
        self._device_hint.configure(text=error or hint)

    @staticmethod
    def _device_switch_busy_text(blockers):
        return f'正在执行{"、".join(blockers)}，结束后可切换设备'

    def _set_device_choice(self, serial):
        APKToolApp._stop_manual_replay_archive(self)
        select_serial(serial)
        self._device_choice = serial
        self._cached_uid = None
        self.uid_var.set('')
        self._manual_replay_capture = None
        self._automation_clear_detected_fields('设备已切换，请重新提取参数')
        self._manual_replay_watch = None
        self._settings['selected_adb_serial'] = serial
        save_gui_settings(self._settings)

    def _on_device_selected(self, _event=None):
        serial = self._device_choices.get(self._device_var.get(), '')
        blockers = self._device_selection_blockers()
        if blockers:
            label = next((label for label, value in self._device_choices.items()
                          if value == self._device_choice), '请选择设备')
            self._device_var.set(label)
            self._device_hint.configure(text=self._device_switch_busy_text(blockers))
            return
        self._set_device_choice(serial)
        self._device_hint.configure(text=f'当前目标设备：{serial}')

    # ── APK 工具 Tab ──────────────────────────────────────────────

    def _on_download_mode_changed(self, *_args):
        mode = self.third_party_download_mode_var.get()
        self._third_party_download_mode = mode if mode in DOWNLOAD_MODES else "fallback"
        self._settings["third_party_download_mode"] = self._third_party_download_mode
        save_gui_settings(self._settings)

    def _build_download_mode_controls(self, parent):
        row = ttk.Frame(parent)
        row.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(row, text="第三方下载策略：").pack(side=tk.LEFT)
        for mode, label in DOWNLOAD_MODES.items():
            ttk.Radiobutton(
                row, text=label, value=mode,
                variable=self.third_party_download_mode_var,
            ).pack(side=tk.LEFT, padx=(0, 10))

    def _download_third_party_package(self, package_name, *, on_progress=None,
                                      cancelled=None, force_reinstall=False, automatic=False):
        local_failure = None
        if has_google_crash_apks(package_name) and not (cancelled and cancelled()):
            profile = get_connected_device_profile()
            if profile.get("is_g99") and profile.get("serial"):
                if on_progress:
                    on_progress(f"优先安装电脑缓存：{package_name}")
                local_result = install_google_crash_apks(package_name, profile["serial"], cancelled=cancelled)
                if local_result.get("ok"):
                    if on_progress:
                        on_progress(local_result["message"])
                    return local_result
                if local_result.get("code") == "DOWNLOAD_PAUSED":
                    return local_result
                local_failure = local_result["message"]
                if on_progress:
                    on_progress(f"{local_failure}；尝试第三方下载")

        cache = getattr(self, '_batch_download_failures', None) if automatic and getattr(self, '_automation_batch_active', False) else None
        key = (package_name, getattr(self, '_third_party_download_mode', 'fallback'),
               str((getattr(self, '_automation_batch_device_profile', {}) or {}).get('serial') or ''))
        if isinstance(cache, dict) and key in cache and not (cancelled and cancelled()):
            if on_progress:
                on_progress('本批次相同包下载已失败，复用失败证据；手动下载或新批次可重新尝试')
            result = deepcopy(cache[key])
        else:
            result = download_and_install_third_party(
                package_name, mode=getattr(self, "_third_party_download_mode", "fallback"),
                on_progress=on_progress, cancelled=cancelled, force_reinstall=force_reinstall,
                apkcombo_installer=download_and_install_apkcombo,
                apkpure_installer=download_and_install_apkpure,
                aptoide_installer=download_and_install_aptoide,
                site_failures=self.__dict__.setdefault('_apkpure_site_failures', {}),
            )
            if (isinstance(cache, dict) and not result.get('ok')
                    and result.get('code') in {'THIRD_PARTY_CHECK_FAILED', 'THIRD_PARTY_NOT_FOUND'}
                    and not any(a.get('code') in {'APKPURE_ENDPOINT_DISCONNECTED', 'APKPURE_SITE_UNAVAILABLE'}
                                for a in result.get('download_attempts', []))
                    and not (cancelled and cancelled()) and len(cache) < 256):
                cache[key] = deepcopy(result)
        if local_failure and not result.get("ok") and result.get("code") != "DOWNLOAD_PAUSED":
            result = dict(result, message=f"{local_failure}；{result.get('message') or '第三方下载失败'}")
            if result.get("code") == "THIRD_PARTY_NOT_FOUND":
                result["code"] = "LOCAL_APK_INSTALL_FAILED"
        return result

    def _build_apk_tab(self, parent: ttk.Frame):
        top = ttk.Frame(parent, padding=10)
        top.pack(fill=tk.X)

        ttk.Label(top, text="APK/XAPK 路径 / Google Play 地址 / 下载直链:").pack(anchor=tk.W)
        self.url_entry = ttk.Entry(top)
        self.url_entry.pack(fill=tk.X, pady=(4, 8))

        btn_frame = ttk.Frame(top)
        btn_frame.pack(fill=tk.X)
        first_row = ttk.Frame(btn_frame)
        first_row.pack(anchor=tk.W)
        second_row = ttk.Frame(btn_frame)
        second_row.pack(anchor=tk.W, pady=(6, 0))
        ttk.Button(first_row, text="生成二维码", command=self._on_generate_qr).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(first_row, text="解析URL", command=self._on_parse_fill_url).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(first_row, text="推送安装", command=self._on_push_apk).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(first_row, text="APKCombo 下载", command=self._on_apkcombo_download).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(first_row, text="APKPure 下载", command=self._on_apkpure_download).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(second_row, text="选择APK", command=self._on_browse).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(second_row, text="选择目录", command=self._on_browse_apk_dir).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(second_row, text="设置ADB", command=self._on_set_adb).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(second_row, text="日志共享", command=self._show_log_upload_dialog).pack(side=tk.LEFT, padx=(0, 6))
        self._build_download_mode_controls(top)

        # APKPure 搜索
        apkpure_frame = ttk.Frame(top)
        apkpure_frame.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(apkpure_frame, text="APKPure 包名搜索 (手机打开):").pack(anchor=tk.W)
        search_row = ttk.Frame(apkpure_frame)
        search_row.pack(fill=tk.X, pady=(4, 0))
        self.apkpure_pkg_entry = ttk.Entry(search_row)
        self.apkpure_pkg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
        ttk.Button(search_row, text="搜索安装", command=self._on_apkpure_search).pack(side=tk.LEFT)

        cleanup_frame = ttk.LabelFrame(top, text="第三方包清理", padding=10)
        self._cleanup_frame = cleanup_frame
        if self._bulk_device_cleanup_enabled:
            cleanup_frame.pack(fill=tk.X, pady=(10, 0))

        cleanup_row = ttk.Frame(cleanup_frame)
        cleanup_row.pack(fill=tk.X, pady=2)
        ttk.Label(cleanup_row, text="保留包名:").pack(side=tk.LEFT, anchor=tk.N, pady=4)

        keep_text_frame = ttk.Frame(cleanup_row)
        keep_text_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        self.cleanup_keep_entry = tk.Text(
            keep_text_frame,
            height=3,
            wrap=tk.WORD,
            font=("Menlo", 10),
            bg="white",
            fg="black",
            insertbackground="black",
            relief=tk.SOLID,
            borderwidth=1,
        )
        keep_scrollbar = ttk.Scrollbar(
            keep_text_frame, command=self.cleanup_keep_entry.yview
        )
        self.cleanup_keep_entry.configure(yscrollcommand=keep_scrollbar.set)
        self.cleanup_keep_entry.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        keep_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.cleanup_keep_entry.insert("1.0", self.cleanup_keep_packages_var.get())
        self.cleanup_keep_entry.bind("<KeyRelease>", self._on_cleanup_keep_text_changed)
        self.cleanup_keep_entry.bind("<FocusOut>", self._on_cleanup_keep_text_changed)
        self.cleanup_keep_packages_var.trace_add("write", self._on_cleanup_keep_var_changed)

        cleanup_btn_row = ttk.Frame(cleanup_frame)
        cleanup_btn_row.pack(fill=tk.X, pady=(6, 0))
        for text, cmd in [
            ("预览清理", self._on_preview_third_party_cleanup),
            ("一键清理第三方包", self._on_cleanup_third_party_packages),
        ]:
            b = ttk.Button(cleanup_btn_row, text=text, command=cmd)
            b.pack(side=tk.LEFT, padx=2)
            self._op_buttons.append(b)
        ttk.Label(
            cleanup_btn_row,
            text="ADB 页包名输入框里的包会自动保留",
            foreground="gray",
        ).pack(side=tk.LEFT, padx=8)

        self.cleanup_preview_label = ttk.Label(
            cleanup_frame,
            textvariable=self.cleanup_preview_var,
            foreground="gray",
            anchor=tk.W,
        )
        self.cleanup_preview_label.pack(fill=tk.X, pady=(8, 4))

        cleanup_progress_row = ttk.Frame(cleanup_frame)
        cleanup_progress_row.pack(fill=tk.X, pady=(0, 6))
        self.cleanup_progress = ttk.Progressbar(
            cleanup_progress_row,
            mode="determinate",
            maximum=1,
            variable=self.cleanup_progress_var,
        )
        self.cleanup_progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(
            cleanup_progress_row,
            textvariable=self.cleanup_progress_text_var,
            anchor=tk.W,
        ).pack(side=tk.LEFT, padx=(8, 0))

        preview_frame = ttk.Frame(cleanup_frame)
        preview_frame.pack(fill=tk.BOTH, expand=True)
        self.cleanup_preview_text = tk.Text(
            preview_frame,
            height=7,
            wrap=tk.NONE,
            state=tk.DISABLED,
            font=("Menlo", 10),
            bg="#1e1e1e",
            fg="#d4d4d4",
            insertbackground="white",
        )
        preview_scrollbar = ttk.Scrollbar(
            preview_frame, command=self.cleanup_preview_text.yview
        )
        self.cleanup_preview_text.configure(yscrollcommand=preview_scrollbar.set)
        self.cleanup_preview_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        preview_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.cleanup_preview_text.tag_config("done", foreground="#81c784")
        self.cleanup_preview_text.tag_config("error", foreground="#ef5350")
        self.cleanup_preview_text.tag_config("keep", foreground="#6acbff")
        self.cleanup_preview_text.tag_config("target", foreground="#ffb74d")

        qr_frame = ttk.LabelFrame(parent, text="二维码", padding=10)
        qr_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.qr_label = ttk.Label(qr_frame)
        self.qr_label.pack()

    # ── Google Play 页面预检 Tab ────────────────────────────────

    def _build_precheck_tab(self, parent: ttk.Frame):
        pad = {"padx": 10, "pady": 6}
        today_section = f"{datetime.now().month}.{datetime.now().day}执行"

        intro = ttk.LabelFrame(parent, text="预检说明", padding=10)
        intro.pack(fill=tk.X, **pad)
        self._build_download_mode_controls(intro)
        ttk.Label(
            intro,
            text=(
                "优先读取手机 UI 控件，信息不足时自动使用内存截图 OCR，不保留正常截图。"
                "检测到加黑结论后，自动提交加黑原因、关闭 A2，并刷新缓存及回读确认；"
                "提交失败会保留明确状态和 Asana 失败评论。"
            ),
            foreground="gray",
            wraplength=800,
            justify=tk.LEFT,
        ).pack(anchor=tk.W)

        asana_frame = ttk.LabelFrame(
            parent, text=f"今日 Asana 任务（仅 {today_section}）", padding=8
        )
        self._precheck_asana_frame = asana_frame
        asana_frame.pack(fill=tk.BOTH, expand=False, **pad)
        asana_toolbar = ttk.Frame(asana_frame)
        asana_toolbar.pack(fill=tk.X, pady=(0, 5))
        self._precheck_load_asana_btn = ttk.Button(
            asana_toolbar,
            text="读取今日任务",
            command=self._on_load_today_asana_tasks,
        )
        self._precheck_load_asana_btn.pack(side=tk.LEFT)
        self._precheck_batch_btn = ttk.Button(
            asana_toolbar,
            text="批量预检今日待处理",
            command=self._on_start_batch_precheck,
        )
        self._precheck_batch_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._precheck_auto_adapt_btn = ttk.Button(
            asana_toolbar,
            text="批量预检并自动适配",
            command=self._on_start_precheck_then_automation,
        )
        if self._batch_automation_enabled:
            self._precheck_auto_adapt_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._precheck_stop_btn = ttk.Button(
            asana_toolbar,
            text="停止",
            command=self._on_stop_batch_precheck,
            state=tk.DISABLED,
        )
        self._precheck_stop_btn.pack(side=tk.LEFT, padx=(6, 0))
        self._precheck_pause_btn = ttk.Button(
            asana_toolbar, text="暂停队列", command=self._automation_toggle_pause,
        )
        self._precheck_pause_btn.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Label(
            asana_toolbar,
            text="自动跳过已完成任务",
            foreground="gray",
        ).pack(side=tk.LEFT, padx=10)
        self._precheck_asana_status = ttk.Label(
            asana_toolbar, text="尚未读取", foreground="gray"
        )
        self._precheck_asana_status.pack(side=tk.RIGHT)

        search_row = ttk.Frame(asana_frame)
        search_row.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(search_row, text="包名搜索:").pack(side=tk.LEFT)
        self.precheck_search_var = tk.StringVar()
        self._precheck_search_matches = []
        self._precheck_search_index = -1
        self._precheck_search_query = ""
        self._precheck_syncing_selection = False
        self._precheck_search_from_selection = False
        self.precheck_search_entry = ttk.Entry(
            search_row,
            textvariable=self.precheck_search_var,
        )
        self.precheck_search_entry.pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 6)
        )
        self.precheck_search_entry.bind(
            "<Return>", self._on_precheck_search_next
        )
        self.precheck_search_entry.bind(
            "<Escape>", self._on_precheck_search_clear
        )
        ttk.Button(
            search_row,
            text="下一个",
            command=self._on_precheck_search_next,
        ).pack(side=tk.LEFT)
        self._precheck_search_status = ttk.Label(
            search_row,
            text="输入完整或部分包名",
            foreground="gray",
            width=18,
        )
        self._precheck_search_status.pack(side=tk.LEFT, padx=(8, 0))
        self._precheck_reset_failed_btn = ttk.Button(
            search_row, text="全部重置为待处理",
            command=self._on_reset_automation_failed_tasks,
        )
        ttk.Button(
            search_row, text="重试下载并适配",
            command=self._on_retry_third_party_downloads,
        ).pack(side=tk.LEFT, padx=(8, 0))
        if self._asana_write_enabled:
            self._precheck_reset_failed_btn.pack(side=tk.LEFT, padx=(8, 0))
        self.precheck_search_var.trace_add(
            "write", self._on_precheck_search_changed
        )

        retry_row = ttk.Frame(asana_frame)
        retry_row.pack(fill=tk.X, pady=(4, 4))
        ttk.Label(retry_row, text="选中任务重试起点：").pack(side=tk.LEFT)
        self._selected_retry_stage_var = tk.StringVar(value="重新检测并适配")
        ttk.Combobox(retry_row, textvariable=self._selected_retry_stage_var,
                     values=list(SELECTED_RETRY_STAGES), state="readonly", width=20).pack(side=tk.LEFT)
        ttk.Button(retry_row, text="仅重试选中任务", command=self._on_retry_selected_tasks).pack(side=tk.LEFT, padx=6)
        ttk.Label(retry_row, text="可按 Command / Shift 多选；只处理选中的包", foreground="gray").pack(side=tk.LEFT)

        task_table_frame = ttk.Frame(asana_frame)
        task_table_frame.pack(fill=tk.BOTH, expand=True)
        self.precheck_task_tree = ttk.Treeview(
            task_table_frame,
            columns=("order", "package", "gp", "status"),
            displaycolumns=("order", "package", "status"),
            show="headings",
            height=6,
            selectmode="extended",
        )
        self.precheck_task_tree.heading("order", text="顺序")
        self.precheck_task_tree.heading("package", text="包名")
        self.precheck_task_tree.heading("gp", text="GP 链接")
        self.precheck_task_tree.heading("status", text="任务状态")
        self.precheck_task_tree.column(
            "order", width=48, minwidth=48, anchor=tk.CENTER, stretch=False
        )
        self.precheck_task_tree.column("package", width=650, minwidth=360)
        self.precheck_task_tree.column("gp", width=390, minwidth=280)
        # Statuses such as "APKCombo待确认" and "已加黑(后台)" were clipped
        # by the old fixed 80 px column. Keep enough reserved space for the
        # complete workflow state while allowing package/GP columns to absorb
        # window resizing.
        self.precheck_task_tree.column(
            "status", width=180, minwidth=160, anchor=tk.W, stretch=False
        )
        task_scrollbar = ttk.Scrollbar(
            task_table_frame, orient=tk.VERTICAL, command=self.precheck_task_tree.yview
        )
        self.precheck_task_tree.configure(yscrollcommand=task_scrollbar.set)
        self.precheck_task_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        task_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.precheck_task_tree.bind("<<TreeviewSelect>>", self._on_precheck_task_selected)

        inspect_frame = ttk.LabelFrame(parent, text="页面检查", padding=10)
        inspect_frame.pack(fill=tk.X, **pad)
        # Page actions consume the package selected by the search/list.  Keep
        # the value as internal state instead of showing a duplicate GP URL
        # field and an unrelated import button.
        self.precheck_input = tk.StringVar()

        action_row = ttk.Frame(inspect_frame)
        action_row.pack(fill=tk.X)
        ttk.Button(
            action_row, text="只打开页面", command=self._on_precheck_open_page
        ).pack(side=tk.LEFT)
        self._precheck_start_btn = ttk.Button(
            action_row, text="开始页面预检", command=self._on_start_precheck
        )
        self._precheck_start_btn.pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(
            action_row,
            text="检测到广告后自动下载安装",
            variable=self.precheck_auto_install_var,
        ).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Label(action_row, text="单批上限").pack(side=tk.LEFT)
        ttk.Spinbox(
            action_row,
            from_=1,
            to=10,
            width=3,
            textvariable=self.precheck_download_limit_var,
        ).pack(side=tk.LEFT, padx=(3, 3))
        ttk.Label(action_row, text="个，间隔").pack(side=tk.LEFT)
        ttk.Spinbox(
            action_row,
            from_=0,
            to=600,
            increment=10,
            width=4,
            textvariable=self.precheck_download_cooldown_var,
        ).pack(side=tk.LEFT, padx=(3, 3))
        ttk.Label(action_row, text="秒").pack(side=tk.LEFT, padx=(0, 6))
        self._precheck_status = ttk.Label(action_row, text="就绪", foreground="gray")
        self._precheck_status.pack(side=tk.LEFT, padx=8)

        launch_row = ttk.Frame(inspect_frame)
        launch_row.pack(fill=tk.X, pady=(6, 0))
        ttk.Checkbutton(
            launch_row,
            text="安装完成后启动应用检查闪退",
            variable=self.precheck_launch_check_var,
        ).pack(side=tk.LEFT)
        ttk.Label(launch_row, text="观察").pack(side=tk.LEFT, padx=(8, 0))
        ttk.Spinbox(
            launch_row,
            from_=5,
            to=120,
            increment=5,
            width=4,
            textvariable=self.precheck_launch_observation_var,
        ).pack(side=tk.LEFT, padx=3)
        ttk.Label(
            launch_row,
            text="秒；检查结束后自动强制停止应用，再处理下一条",
            foreground="gray",
        ).pack(side=tk.LEFT)

        result_frame = ttk.LabelFrame(parent, text="预检结果", padding=8)
        result_frame.pack(fill=tk.BOTH, expand=True, **pad)
        self._precheck_result_title = ttk.Label(
            result_frame, text="等待检查", font=("TkDefaultFont", 13, "bold")
        )
        self._precheck_result_title.pack(anchor=tk.W, pady=(0, 5))
        output_wrap = ttk.Frame(result_frame)
        output_wrap.pack(fill=tk.BOTH, expand=True)
        self.precheck_output = tk.Text(
            output_wrap,
            wrap=tk.WORD,
            state=tk.DISABLED,
            height=10,
            font=("Menlo", 10),
            bg="#1e1e1e",
            fg="#d4d4d4",
            insertbackground="white",
        )
        result_scrollbar = ttk.Scrollbar(output_wrap, command=self.precheck_output.yview)
        self.precheck_output.configure(yscrollcommand=result_scrollbar.set)
        self.precheck_output.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        result_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

    def _set_precheck_input(self, value: str):
        if not value:
            return
        self.precheck_input.set(value)

    def _on_precheck_use_apk_input(self):
        self._set_precheck_input(self.url_entry.get().strip())

    def _on_precheck_task_selected(self, _event=None, *, sync_search: bool = True):
        if _event is not None:
            self._precheck_manual_selection = True
        selected = self.precheck_task_tree.selection()
        if not selected:
            return
        task = self._precheck_tasks.get(selected[0])
        if task is None:
            return
        item_id = selected[0]
        value = str(getattr(task, "package_name", "") or "").strip()
        self._set_precheck_input(value)
        if (
            not sync_search
            or not value
            or self.precheck_search_var.get().strip() == value
        ):
            return

        # Show the selected package in the visible quick-search field.  The
        # write trace normally selects the first search match, so suppress it
        # while synchronizing a row selection to avoid a selection loop.
        self._precheck_search_from_selection = True
        self._precheck_syncing_selection = True
        try:
            self.precheck_search_var.set(value)
        finally:
            self._precheck_syncing_selection = False
        self._precheck_search_query = value.casefold()
        self._precheck_search_matches = self._precheck_package_search_matches(value)
        if item_id in self._precheck_search_matches:
            self._precheck_search_index = self._precheck_search_matches.index(item_id)
        else:
            self._precheck_search_index = -1
        if self._precheck_search_matches:
            self._precheck_search_status.configure(
                text=(
                    f"已定位 {self._precheck_search_index + 1}/"
                    f"{len(self._precheck_search_matches)}"
                ),
                foreground="#2e7d32",
            )

    def _precheck_package_search_matches(self, query: str) -> list[str]:
        """Return exact matches first, followed by partial matches in row order."""
        query = str(query or "").strip().casefold()
        if not query:
            return []
        exact = []
        partial = []
        for item_id in self.precheck_task_tree.get_children():
            task = self._precheck_tasks.get(item_id)
            package_name = str(
                getattr(task, "package_name", "")
                or (
                    self.precheck_task_tree.item(item_id, "values")[1]
                    if len(self.precheck_task_tree.item(item_id, "values")) > 1
                    else ""
                )
            ).strip()
            normalized = package_name.casefold()
            if normalized == query:
                exact.append(item_id)
            elif query in normalized:
                partial.append(item_id)
        return exact + partial

    def _select_precheck_search_match(self, index: int) -> None:
        if not self._precheck_search_matches:
            return
        self._precheck_search_index = index % len(self._precheck_search_matches)
        item_id = self._precheck_search_matches[self._precheck_search_index]
        self._select_precheck_item(item_id, sync_search=False)
        self._precheck_manual_selection = True
        self._precheck_search_status.configure(
            text=(
                f"已定位 {self._precheck_search_index + 1}/"
                f"{len(self._precheck_search_matches)}"
            ),
            foreground="#2e7d32",
        )

    def _on_precheck_search_changed(self, *_args):
        if self._precheck_syncing_selection:
            return
        self._precheck_search_from_selection = False
        query = self.precheck_search_var.get().strip()
        self._precheck_search_query = query.casefold()
        self._precheck_search_matches = self._precheck_package_search_matches(query)
        self._precheck_search_index = -1
        if not query:
            self._precheck_search_status.configure(
                text="输入完整或部分包名", foreground="gray"
            )
            return
        if not self._precheck_search_matches:
            self._precheck_search_status.configure(
                text="未找到包名", foreground="#e53935"
            )
            return
        self._select_precheck_search_match(0)

    def _on_precheck_search_next(self, _event=None):
        query = self.precheck_search_var.get().strip()
        if not query:
            self.precheck_search_entry.focus_set()
            return "break" if _event is not None else None
        normalized = query.casefold()
        if normalized != self._precheck_search_query:
            self._on_precheck_search_changed()
        elif self._precheck_search_matches:
            self._select_precheck_search_match(self._precheck_search_index + 1)
        else:
            self._on_precheck_search_changed()
        return "break" if _event is not None else None

    def _on_precheck_search_clear(self, _event=None):
        self.precheck_search_var.set("")
        return "break" if _event is not None else None

    def _selected_precheck_task(self):
        selected = self.precheck_task_tree.selection()
        if not selected:
            return None, None
        item_id = selected[0]
        return item_id, self._precheck_tasks.get(item_id)

    def _precheck_batch_queue_from_selection(self, *, ignore_selection=False):
        """Return rows that still need page precheck.

        Incremental mode (the default) queues newly discovered rows plus older
        rows still marked "待处理" — tasks already read from Asana but never
        page-prechecked.  Without this such rows could never enter the
        precheck queue and would stay stuck outside adaptation as well.
        Selecting an older row keeps the historic behaviour of prechecking
        everything from that position onwards.
        """
        ordered_item_ids = list(self.precheck_task_tree.get_children())
        selected = (
            []
            if ignore_selection
            else self.precheck_task_tree.selection()
        )
        start_index = 0
        if selected and selected[0] in ordered_item_ids:
            start_index = ordered_item_ids.index(selected[0])
        selected_gid = ""
        if selected:
            selected_task = self._precheck_tasks.get(selected[0])
            selected_gid = str(getattr(selected_task, "gid", "") or "")
        new_gids = self._precheck_new_task_gids
        broad_from_selection = (
            (not new_gids and self._precheck_manual_selection)
            or (
                bool(new_gids)
                and bool(selected_gid)
                and selected_gid not in new_gids
            )
        )
        queue = []
        for item_id in ordered_item_ids[start_index:]:
            task = self._precheck_tasks.get(item_id)
            gid = str(getattr(task, "gid", "") or "")
            values = self.precheck_task_tree.item(item_id, "values")
            status = str(values[3] or "") if len(values) >= 4 else ""
            if (
                task is None
                or getattr(task, "completed", False)
                or getattr(task, "workflow_terminal", False)
                or self._precheck_task_is_blacklisted(item_id, task)
            ):
                continue
            if not broad_from_selection:
                if gid in new_gids:
                    if status not in ({"新增待预检", "待处理"} | THIRD_PARTY_RETRY_STATUSES | BACKGROUND_DOWNLOAD_STATUSES):
                        continue
                # Rows read earlier that were never prechecked stay "待处理";
                # they must run through page precheck like any new row
                # instead of being skipped forever or adapted directly.
                elif status != "待处理" and status not in (THIRD_PARTY_RETRY_STATUSES | BACKGROUND_DOWNLOAD_STATUSES):
                    continue
            queue.append((item_id, task))
        return queue, start_index + 1

    def _precheck_seen_key(self) -> str:
        project_gid = self.project_gid_var.get().strip()
        return f"{project_gid}:{datetime.now().date().isoformat()}"

    def _known_precheck_gids(self) -> set[str]:
        records = self._settings.get("precheck_seen_task_gids")
        if not isinstance(records, dict):
            return set()
        values = records.get(self._precheck_seen_key())
        return {str(value) for value in values} if isinstance(values, list) else set()

    def _remember_precheck_gids(self, gids: set[str]):
        records = self._settings.get("precheck_seen_task_gids")
        records = dict(records) if isinstance(records, dict) else {}
        records[self._precheck_seen_key()] = sorted(gids)
        # Keep the settings file bounded while preserving recent workdays.
        if len(records) > 14:
            records = dict(sorted(records.items())[-14:])
        self._settings["precheck_seen_task_gids"] = records
        try:
            save_gui_settings(self._settings)
        except OSError as exc:
            self._precheck_asana_status.config(
                text=f"任务增量记录保存失败: {exc}", foreground="#ef5350"
            )

    def _pending_precheck_gids(self) -> set[str]:
        records = self._settings.get("precheck_pending_task_gids")
        if not isinstance(records, dict):
            return set()
        values = records.get(self._precheck_seen_key())
        return {str(value) for value in values} if isinstance(values, list) else set()

    def _remember_pending_precheck_gids(self, gids: set[str]):
        records = self._settings.get("precheck_pending_task_gids")
        records = dict(records) if isinstance(records, dict) else {}
        records[self._precheck_seen_key()] = sorted(gids)
        if len(records) > 14:
            records = dict(sorted(records.items())[-14:])
        self._settings["precheck_pending_task_gids"] = records
        try:
            save_gui_settings(self._settings)
        except OSError as exc:
            self._precheck_asana_status.config(
                text=f"增量待办记录保存失败: {exc}", foreground="#ef5350"
            )

    def _precheck_task_is_blacklisted(self, item_id, task=None):
        current = self._precheck_tasks.get(item_id)
        if current is None and task is not None:
            current = next((
                candidate for candidate in self._precheck_tasks.values()
                if str(getattr(candidate, "gid", "") or "")
                == str(getattr(task, "gid", "") or "")
                and getattr(task, "gid", "")
            ), None)
        status = ""
        if self.precheck_task_tree.exists(item_id):
            values = self.precheck_task_tree.item(item_id, "values")
            status = str(values[3] or "") if len(values) >= 4 else ""
        return is_blacklisted_task(current, status) or is_blacklisted_task(task)

    def _automation_task_blacklist_guard_sync(self, item_id, task, *, recheck_delisted=False,
                                              defer_report=False) -> bool:
        """Recheck the business lock before stale queues can reset or launch it."""
        def finish_report(status, code, message):
            if defer_report:
                self._automation_begin_report('batch')
            self._automation_finish_report(status, code, message)

        if self._automation_stop_event.is_set():
            return False
        status = ''
        gid = str(getattr(task, 'gid', '') or '').strip()
        blocked = self._precheck_task_is_blacklisted(item_id, task)
        if not blocked:
            try:
                if not gid:
                    raise ValueError('任务缺少 Asana GID')
                stories = self._automation_asana_client().stories.get_stories_for_task(
                    gid, opt_fields=['text', 'resource_subtype', 'type', 'created_at'])
                if stories is None:
                    raise ValueError('Asana 评论读取结果为空，无法核验')
                status, _terminal = classify_precheck_workflow_status(list(stories))
                blocked = status.startswith('已加黑')
            except Exception as exc:
                message = '执行前加黑状态核验失败，暂缓适配：' + str(exc)
                self._automation_task_outcome = 'needs_review'
                self._automation_deferred_failure = None
                self._automation_last_result_code = 'ASANA_BLACKLIST_CHECK_FAILED'
                self._automation_last_result_message = message
                finish_report('needs_review', 'ASANA_BLACKLIST_CHECK_FAILED', message)
                self._safe_after(0, self._automation_log, message)
                self._safe_after(0, self._set_precheck_task_status, item_id, '加黑状态待核验')
                return False
        if self._automation_stop_event.is_set():
            return False
        if not blocked:
            if not recheck_delisted and status == '聚合适配成功':
                message = 'Asana 已确认聚合适配成功，跳过旧批次中的重复执行'
                self._automation_deferred_failure = None
                self._automation_last_result_code = 'AGGREGATION_ALREADY_ADAPTED'
                self._automation_last_result_message = message
                finish_report('skipped', 'AGGREGATION_ALREADY_ADAPTED', message)
                self._safe_after(0, self._automation_log, message)
                display = getattr(self._precheck_tasks.get(item_id), 'final_business_status', '')
                self._safe_after(0, self._set_precheck_task_status, item_id,
                                 PARTIAL_REPLAY_LABEL if display == PARTIAL_REPLAY_LABEL else FULL_REPLAY_LABEL)
                return False
            local_delisted = any(
                getattr(row, 'workflow_status', '') == PACKAGE_DELISTED_STATUS
                and str(getattr(row, 'gid', '')) == gid for row in self._precheck_tasks.values()
            )
            if (not recheck_delisted and status != '聚合适配成功'
                    and (status == PACKAGE_DELISTED_STATUS or local_delisted)):
                message = '包体已下架\n已恢复该任务的CP无记录结论，跳过重复适配。'
                self._automation_task_outcome = 'not_adapted'
                self._automation_deferred_failure = None
                self._automation_last_result_code = BACKEND_PACKAGE_NOT_FOUND
                self._automation_last_result_message = message
                finish_report('skipped', BACKEND_PACKAGE_NOT_FOUND, message)
                self._safe_after(0, self._automation_log, message)
                self._safe_after(0, self._set_precheck_task_status, item_id, PACKAGE_DELISTED_STATUS)
                return False
            return True
        if is_dataclass(task):
            self._precheck_tasks[item_id] = replace(
                task, workflow_status='已加黑', workflow_terminal=True,
                precheck_status='已加黑', final_business_status='已加黑')
        self._automation_task_outcome = 'blacklisted'
        self._automation_deferred_failure = None
        self._automation_last_result_code = 'BLACKLISTED_TASK_SKIPPED'
        self._automation_last_result_message = '该包已加黑，跳过重置、下载安装、参数提交及回放；后台同步失败不解除加黑'
        finish_report('skipped', 'BLACKLISTED_TASK_SKIPPED', self._automation_last_result_message)
        self._safe_after(0, self._automation_log, self._automation_last_result_message)
        self._safe_after(0, self._set_precheck_task_status, item_id, '已加黑')
        return False

    def _remember_precheck_blacklist(self, item_id, result):
        if result.get("code") not in {"IAP_ONLY", "JAPANESE_PACKAGE"}:
            return
        task = self._precheck_tasks.get(item_id)
        if task is not None and is_dataclass(task):
            self._precheck_tasks[item_id] = replace(
                task, workflow_status="已加黑", workflow_terminal=True,
                precheck_status="已加黑", final_business_status="已加黑",
            )

    def _set_precheck_task_status(self, item_id: str, status: str, recheck_delisted: bool = False):
        if not item_id or not self.precheck_task_tree.exists(item_id):
            return
        task = self._precheck_tasks.get(item_id)
        if is_dataclass(task):
            if status in {'聚合适配成功', FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL}:
                self._precheck_tasks[item_id] = replace(task, workflow_status='聚合适配成功',
                    final_business_status=status, workflow_terminal=True)
            elif status == PACKAGE_DELISTED_STATUS:
                self._precheck_tasks[item_id] = replace(task, workflow_status=status,
                    final_business_status=status, backend_submission_status='本次未提交', workflow_terminal=True)
            elif getattr(task, 'workflow_status', '') == PACKAGE_DELISTED_STATUS:
                if recheck_delisted:
                    self._precheck_tasks[item_id] = replace(task, workflow_status='待处理',
                        final_business_status='', backend_submission_status='', workflow_terminal=False)
                elif status not in {'已完成', '聚合适配成功', '已加黑'}:
                    return
        values = list(self.precheck_task_tree.item(item_id, "values"))
        if len(values) >= 4:
            values[3] = status
            self.precheck_task_tree.item(item_id, values=values)
        gid = str(getattr(task, "gid", "") or "")
        active_statuses = {
            "新增待预检",
            "检查中",
            "准备下载",
            "下载中",
            "补下载中",
            "启动检查",
            "后台下载中",
            "待补下载",
            "下载已暂停",
        }
        if gid in self._precheck_new_task_gids and status not in active_statuses:
            self._precheck_new_task_gids.discard(gid)
            self._remember_pending_precheck_gids(self._precheck_new_task_gids)

    def _refresh_completed_background_downloads(self) -> int:
        """Replace stale download states when the package is now installed."""
        background_statuses = {
            "准备下载",
            "下载中",
            "后台下载中",
            "补下载中",
            "待补下载",
            "下载已暂停",
        }
        refreshed = 0
        for item_id in self.precheck_task_tree.get_children():
            values = self.precheck_task_tree.item(item_id, "values")
            status = str(values[3] if len(values) >= 4 else "").strip()
            if status not in background_statuses:
                continue
            task = self._precheck_tasks.get(item_id)
            package_name = str(getattr(task, "package_name", "") or "").strip()
            if package_name and is_package_installed(package_name):
                self._set_precheck_task_status(item_id, "安装完成")
                refreshed += 1
        if refreshed:
            self._precheck_status.config(
                text=f"已检测到 {refreshed} 个后台下载包体安装完成",
                foreground="#2e7d32",
            )
        return refreshed

    @staticmethod
    def _precheck_task_status_for_result(result: dict) -> str:
        return precheck_task_status(result)

    def _precheck_ensure_clash_vpn_sync(self):
        """Require Android Clash before any precheck network operation."""
        result = ensure_clash_vpn_connected(
            on_progress=lambda message: self._safe_after(
                0,
                lambda message=message: self._precheck_status.config(
                    text=f"VPN | {message}", foreground="#1976d2"
                ),
            ),
        )
        if not result.get("ok"):
            raise AutomationVPNUnavailable(
                result.get("message") or "Clash VPN 尚未就绪"
            )

    def _precheck_record_task_exception(self, item_id, task, exc, client, operation=None):
        """Isolate one program error only after its app is confirmed stopped."""
        from launch_recovery import device_error_code
        if device_error_code(exc) or str(exc).startswith('设备体检未通过:'):
            self._precheck_cancel_requested = True
            self._safe_after(0, self._automation_log,
                '设备连接异常，预检队列已停止；保留包体原结论及未完成任务：' + safe_line(exc))
            return False
        package = str(getattr(task, 'package_name', '') or '')
        error = type(exc).__name__ + ': ' + safe_line(exc)
        try:
            stopped, cleanup_message = force_stop_app(package)
        except Exception as cleanup_exc:
            stopped, cleanup_message = False, safe_line(cleanup_exc)
        message = ('预检程序异常：' + error + '\n包名：' + package
            + '\n人工检查：检查工具报错后重新预检；本次未形成包体适配结论。'
            + ('\n本包已停止，继续其他任务。' if stopped else '\n未确认本包进程停止，暂停队列。'))
        self._safe_after(0, self._set_precheck_task_status, item_id,
                         specific_review_status('PRECHECK_TASK_EXCEPTION', message))
        self._safe_after(0, self._automation_log, message)
        if operation is not None:
            operation.record(task, 'needs_review', '预检程序异常：'+error)
            self._safe_after(0, self._batch_progress_publish, operation)
        try:
            folder = Path(app_data_dir())/'diagnostics'/'precheck_task_errors'
            folder.mkdir(parents=True, exist_ok=True)
            path = folder/(datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.json')
            path.write_text(json.dumps({'package_name':package, 'task_gid':str(getattr(task,'gid','')),
                'code':'PRECHECK_TASK_EXCEPTION', 'exception':error, 'cleanup_verified':bool(stopped),
                'cleanup_message':safe_line(cleanup_message),
                'traceback':[safe_line(s) for s in traceback.format_exc().splitlines()]}, ensure_ascii=False, indent=2))
        except OSError as save_exc:
            self._safe_after(0, self._automation_log, '预检异常记录保存失败：'+safe_line(save_exc))
        try:
            add_automation_comment_once(client, str(task.gid), 'PRECHECK_TASK_EXCEPTION', message)
        except Exception as comment_exc:
            self._safe_after(0, self._automation_log, '预检异常的Asana评论未写入：'+safe_line(comment_exc))
        return bool(stopped)

    def _run_precheck_for_connected_device(
        self,
        value: str,
        device_profile: dict | None = None,
    ) -> dict:
        """Preserve Play precheck, then use the selected third-party policy."""
        profile = device_profile or get_connected_device_profile()
        mode = getattr(self, "_third_party_download_mode", "fallback")
        if profile.get("use_apkcombo_only"):
            package_name = resolve_google_play_package(value)
            if has_google_crash_apks(package_name):
                return {
                    **third_party_download_result(package_name),
                    "title": "已找到电脑缓存的包体",
                    "detail": "G99 将优先安装 Google 设备保存的完整 APK。",
                    "source": "电脑缓存",
                    "play_download_unavailable": True,
                }
            if mode != "apkcombo":
                return {**third_party_download_result(package_name),
                        'play_download_unavailable': True}
            result = run_apkcombo_only_precheck(value, device_profile=profile)
        else:
            result = run_google_play_precheck(value, verify_apkcombo=mode == "apkcombo")
        if result.get("code") in {
            "APKCOMBO_CHECK_FAILED", "ALL_NETWORK_NO_PACKAGE", "GOOGLE_NO_PACKAGE",
            "DEVICE_UNSUPPORTED", "COUNTRY_UNSUPPORTED",
        }:
            return {**result, **third_party_download_result(result.get("package_name", "")),
                    'play_download_unavailable': True}
        if result.get('code') == 'APKCOMBO_AVAILABLE':
            return {**result, 'play_download_unavailable': True}
        return result

    def _run_precheck_with_unknown_retry(
        self, value: str, device_profile: dict | None = None, *, on_retry=None,
    ) -> dict:
        # One budget covers both attempts; nested device/OCR helpers inherit it.
        with operation_budget(120) as timer:
            try:
                result = self._run_precheck_with_unknown_retry_impl(value, device_profile, on_retry=on_retry)
            except subprocess.TimeoutExpired:
                if timer.remaining > 0:
                    raise
                return precheck_timeout_result(resolve_google_play_package(value), timer)
            if timer.remaining <= 0:
                return precheck_timeout_result(resolve_google_play_package(value), timer)
            return result

    def _run_precheck_with_unknown_retry_impl(
        self,
        value: str,
        device_profile: dict | None = None,
        *,
        on_retry=None,
    ) -> dict:
        """Reopen and retry only inconclusive Play Store page results once."""
        def inspect(attempt):
            self._automation_set_batch_stage('Google Play 页面预检')
            timer = ElapsedBudget(operation_timeout(120))
            try:
                return self._run_precheck_for_connected_device(value, device_profile=device_profile)
            finally:
                self._automation_report_event('operation_timing', details={
                    'operation': 'Google Play 页面预检', 'attempt': attempt, **timer.snapshot()})
        first_result = inspect(1)
        if first_result.get('precheck_timed_out'):
            return first_result
        if str(first_result.get("code") or "").upper() != "UNKNOWN":
            return first_result

        if on_retry:
            on_retry("页面信息不足，3 秒后重新打开同一页面复检一次")
        time.sleep(operation_timeout(UNKNOWN_PRECHECK_RETRY_DELAY_SECONDS))
        retry_result = inspect(2)
        retry_code = str(retry_result.get("code") or "").upper()

        # A transient reopen/device failure is less informative than the first
        # UNKNOWN result. Keep the reviewable result and record why its retry
        # could not replace it.
        if retry_code in {"NO_DEVICE", "OPEN_FAILED"}:
            retry_detail = str(
                retry_result.get("detail")
                or retry_result.get("title")
                or "页面重新打开失败"
            ).strip()
            return {
                **first_result,
                "detail": (
                    f"{str(first_result.get('detail') or '').strip()}"
                    f"；已自动重新打开页面复检一次，但{retry_detail}"
                ).lstrip("；"),
                "precheck_retry": {
                    "performed": True,
                    "first_code": "UNKNOWN",
                    "retry_code": retry_code,
                },
            }

        evidence = list(retry_result.get("evidence") or [])
        if retry_code == "UNKNOWN":
            evidence.append("首次检查与自动复检均未取得足够的 Play Store 页面信息")
            detail = str(
                retry_result.get("detail")
                or "没有取得足够的 Play Store 页面信息。"
            ).strip()
            retry_result = {
                **retry_result,
                "detail": f"{detail}；已自动重新打开同一页面复检一次，仍需人工确认",
                "evidence": evidence,
            }
        else:
            evidence.append("首次页面信息不足，自动重新打开页面后复检成功")
            retry_result = {**retry_result, "evidence": evidence}

        retry_result["precheck_retry"] = {
            "performed": True,
            "first_code": "UNKNOWN",
            "retry_code": retry_code,
        }
        return retry_result

    def _submit_precheck_blacklist(self, result: dict) -> dict:
        if not needs_precheck_backend_submission(result):
            return result
        if not private_feature_enabled("backend_submission"):
            return {
                **result,
                "backend_blacklist": {
                    "ok": False,
                    "code": "PERMISSION_DENIED",
                    "message": "当前版本未启用适配后台自动提交权限",
                },
            }
        backend_result = submit_precheck_blacklist_via_api(
            result,
            api_url=self.cp_adapt_api_url_var.get().strip(),
            x_token=self.cp_adapt_x_token_var.get().strip(),
            token=self.cp_adapt_token_var.get().strip(),
            user_name=self.cp_adapt_assign_var.get().strip() or "rain",
        )
        if (self.__dict__.get('_automation_report_path')
                and self._automation_current_package_name() == result.get('package_name')):
            self._automation_report_event('precheck_backend_verification',
                status='success' if backend_result.get('ok') else 'needs_review', details={
                    'business_code': result.get('code'),
                    **{k: backend_result.get(k) for k in (
                        'code', 'submit_status', 'a2_disable_verified', 'reason_verified',
                        'cache_refresh_verified', 'cache_attempted', 'readback_status',
                        'pending_steps', 'partial_applied', 'reason_submit_status',
                        'backend_completion_marker_changed', 'backend_completion_marker',
                        'changed_preserved_fields')},
                })
        return {**result, "backend_blacklist": backend_result}

    def _automation_complete_precheck_backend_review_sync(self, result):
        """Keep the business decision and an incomplete backend sync distinct."""
        if not needs_precheck_backend_submission(result):
            return False
        backend = result.get('backend_blacklist') or {}
        if not backend or backend.get('ok'):
            return False
        fields = dict(self.__dict__.get('_automation_fields') or {})
        fields['_precheck_business_code'] = result.get('code')
        fields['_backend_blacklist_verification'] = {
            k: backend.get(k) for k in ('code', 'a2_disable_verified', 'reason_verified',
                                       'cache_refresh_verified', 'readback_status', 'pending_steps')}
        self._automation_fields = fields
        task_gid = self._automation_current_task_gid()
        if task_gid:
            try:
                add_precheck_comment_once(self._automation_asana_client(), task_gid, result)
            except Exception as exc:
                self._safe_after(0, self._automation_log, f'Asana 业务结论记录失败: {exc}')
        self._automation_comment_review(
            backend.get('code') or 'PRECHECK_BLACKLIST_READBACK_FAILED',
            str(result.get('detail') or result.get('title') or result.get('code'))
            + '\n包名：' + str(result.get('package_name') or '')
            + '\n后台同步：' + str(backend.get('message') or '待确认'),
            '加黑部分生效待确认' if backend.get('partial_applied') else '加黑同步待确认',
        )
        return True

    def _install_after_precheck(
        self,
        result: dict,
        return_after_start: bool = False,
    ) -> dict:
        """Install one app after a successful ads precheck in a worker thread."""
        if not should_install_after_precheck(result):
            return result

        def _progress(message: str):
            self._safe_after(
                0,
                lambda message=message: self._precheck_status.config(
                    text=message, foreground="#1976d2"
                ),
            )

        play_unavailable = bool(result.get('play_download_unavailable'))
        if result.get("code") in {"APKPURE_AVAILABLE", "APKCOMBO_AVAILABLE", "THIRD_PARTY_DOWNLOAD"}:
            if not self._precheck_cancel_requested and is_package_installed(result.get("package_name", "")):
                return {**result, "install_result": {
                    "ok": True, "code": "ALREADY_INSTALLED", "message": "应用已经安装，无需重复下载",
                }}
            install_result = self._download_third_party_package(
                result.get("package_name", ""), on_progress=_progress,
                cancelled=lambda: self._precheck_cancel_requested,
            )
        else:
            install_result = install_google_play_app(
                result.get("package_name", ""),
                on_progress=_progress,
                return_after_start=return_after_start,
                cancelled=lambda: self._precheck_cancel_requested,
            )
            if (not install_result.get("ok")
                    and install_result.get("code") != "DOWNLOAD_STARTED"
                    and not self._precheck_cancel_requested):
                play_unavailable = install_result.get('code') in {'GOOGLE_NO_PACKAGE','DEVICE_UNSUPPORTED','COUNTRY_UNSUPPORTED'}
                _progress("Google Play 下载未成功，进入第三方兜底")
                install_result = self._download_third_party_package(
                    result.get("package_name", ""), on_progress=_progress,
                    cancelled=lambda: self._precheck_cancel_requested,
                )
        combined = resolve_download_outcome({**result, "install_result": install_result},
                                            play_unavailable=play_unavailable)
        if combined.get('code') == 'ALL_NETWORK_NO_PACKAGE':
            return self._submit_precheck_blacklist(combined)
        return combined

    def _device_execution(self):
        return execution_for(self)

    def _run_device_workflow(self, worker):
        return self._device_execution().run(worker)

    def _launch_check_after_install(self, result: dict, observation_seconds: int) -> dict:
        return self._device_execution().run(
            lambda: self._launch_check_after_install_owned(result, observation_seconds))

    def _launch_check_after_install_owned(
        self, result: dict, observation_seconds: int,
    ) -> dict:
        context = None
        if (result.get('install_result') or {}).get('ok'):
            context = self._process_watch_begin(result.get('package_name'), 'startup_precheck')
        try:
            return self._launch_check_after_install_impl(result, observation_seconds, _watch_context=context)
        finally:
            watcher = self.__dict__.get('_process_watch')
            if watcher and context:
                self._process_watch_note('workflow_finished', context=context)

    def _launch_check_after_install_impl(
        self,
        result: dict,
        observation_seconds: int,
        _watch_context=None,
    ) -> dict:
        install_result = result.get("install_result") or {}
        if not install_result.get("ok"):
            return result

        def _progress(message: str):
            self._safe_after(
                0,
                lambda message=message: self._precheck_status.config(
                    text=message, foreground="#7b1fa2"
                ),
            )

        package_name = result.get("package_name", "")
        watcher = self.__dict__.get('_process_watch')
        if watcher and _watch_context:
            self._process_watch_note('launch_requested', context=_watch_context, operation='首次启动预检')
        first_result = run_app_launch_precheck(
            package_name,
            observation_seconds=observation_seconds,
            on_progress=_progress,
        )
        retryable_codes = {
            "APP_CRASHED",
            "APP_EXITED",
            "LAUNCH_FAILED",
            "LAUNCH_CHECK_TIMEOUT",
        }
        from launch_recovery import can_retry_explicit
        explicit_retry = first_result.get('code') in {'LAUNCH_FAILED', 'APP_FOREGROUND_NOT_CONFIRMED'} and can_retry_explicit(
            first_result.get('launch_diagnostics') or {})
        if explicit_retry:
            retryable_codes.add('APP_FOREGROUND_NOT_CONFIRMED')
        if first_result.get("ok") or first_result.get("code") not in retryable_codes:
            return self._finalize_precheck_launch_result(
                result, first_result, expected_serial=(_watch_context or {}).get("serial"),
            )

        _progress(
            f"首次启动检查异常（{first_result.get('code', 'UNKNOWN')}），"
            "正在进行第二次确认..."
        )
        time.sleep(2)
        if watcher and _watch_context:
            self._process_watch_note('launch_requested', context=_watch_context, operation='第二次启动预检')
        from adb_pusher import bound_adb_serial
        from contextlib import nullcontext
        with (bound_adb_serial(first_result['launch_diagnostics']['device_serial']) if explicit_retry else nullcontext()):
            second_result = run_app_launch_precheck(
                package_name,
                observation_seconds=observation_seconds,
                on_progress=_progress,
                **({'explicit_only': True} if explicit_retry else {}),
            )
        if second_result.get("ok"):
            second_result = {
                **second_result,
                "message": "首次启动异常，第二次启动正常；以第二次结果为准",
                "attempts": 2,
                "first_attempt": first_result,
                "recovered_after_retry": True,
            }
        else:
            first_code = str(first_result.get("code") or "UNKNOWN")
            second_code = str(second_result.get("code") or "UNKNOWN")
            second_result = {
                **second_result,
                "message": (
                    "连续两次启动检查异常，按第二次结果处理："
                    + str(second_result.get("message") or "应用启动异常")
                ),
                "attempts": 2,
                "first_attempt": first_result,
                "retry_summary": f"首次 {first_code}；第二次 {second_code}",
            }
        return self._finalize_precheck_launch_result(
            result, second_result, expected_serial=(_watch_context or {}).get("serial"),
        )

    def _finalize_precheck_launch_result(
        self,
        result: dict,
        launch_result: dict,
        *,
        expected_serial=None,
    ) -> dict:
        diagnostics = launch_result.get("launch_diagnostics") or {}
        if diagnostics.get('device_code'):
            raise RuntimeError('设备体检未通过:' + str(launch_result.get('message') or launch_result['code']))
        if launch_result.get("code") == "APP_CRASHED":
            cache_note = self._save_google_crash_apks(
                result.get("package_name", ""), expected_serial or diagnostics.get("device_serial"),
            )
            if cache_note:
                self._safe_after(0, self._automation_log, cache_note)
                launch_result = dict(
                    launch_result, message=f"{launch_result.get('message', '')}\n{cache_note}",
                )
        combined = normalize_login_review_result({**result, "launch_result": launch_result})
        if launch_result.get("code") == "LOGIN_ENTRY_REVIEW":
            return {**combined, "code": "LOGIN_ENTRY_REVIEW", "title": "登录入口待复检",
                    "detail": launch_result.get("message", ""), "continue_adaptation": False}
        return combined

    def _save_google_crash_apks(self, package_name, expected_serial=None):
        profile = get_connected_device_profile()
        serial = profile.get("serial")
        if (not serial or profile.get("is_g99") or not profile.get("has_play_store")
                or not profile.get("has_google_play_services")
                or (expected_serial and expected_serial != serial)):
            return ""
        try:
            count = save_google_crash_apks(package_name, serial)
        except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as exc:
            return f"Google 设备闪退包体保存失败：{package_name}；{exc}"
        return f"已保存 Google 设备闪退包体：{package_name}（{count} 个 APK，供 G99 复检）"

    @staticmethod
    def _comment_result_for_precheck(result: dict) -> dict:
        return precheck_comment_result(result)

    def _select_precheck_item(self, item_id: str, *, sync_search: bool = True):
        if not self.precheck_task_tree.exists(item_id):
            return
        self.precheck_task_tree.selection_set(item_id)
        self.precheck_task_tree.focus(item_id)
        self.precheck_task_tree.see(item_id)
        self._on_precheck_task_selected(sync_search=sync_search)

    def _render_today_asana_tasks(self, result: dict):
        self._precheck_loaded_section_name = result.get("section_name", "")
        self._precheck_manual_selection = False
        previous_search_query = self.precheck_search_var.get().strip()
        previous_search_from_selection = self._precheck_search_from_selection
        previous_statuses = {}
        for item_id in self.precheck_task_tree.get_children():
            task = self._precheck_tasks.get(item_id)
            values = self.precheck_task_tree.item(item_id, "values")
            gid = str(getattr(task, "gid", "") or "")
            if gid and len(values) >= 4:
                previous_statuses[gid] = str(values[3] or "")
        for item_id in self.precheck_task_tree.get_children():
            self.precheck_task_tree.delete(item_id)
        self._precheck_tasks.clear()

        tasks = result.get("tasks", [])
        known_gids = self._known_precheck_gids()
        current_gids = {
            str(getattr(task, "gid", "") or "") for task in tasks
            if getattr(task, "gid", "")
        }
        actionable_restored_statuses = THIRD_PARTY_RETRY_STATUSES
        eligible_gids = {
            str(getattr(task, "gid", "") or "")
            for task in tasks
            if getattr(task, "gid", "")
            and not getattr(task, "completed", False)
            and not getattr(task, "workflow_terminal", False)
            and (
                not getattr(task, "workflow_status", "")
                or getattr(task, "workflow_status", "")
                in (actionable_restored_statuses | {"待处理"})
            )
        }
        actionable_restored_gids = {
            str(getattr(task, "gid", "") or "")
            for task in tasks
            if getattr(task, "gid", "")
            and getattr(task, "workflow_status", "")
            in actionable_restored_statuses
            and not getattr(task, "completed", False)
            and not getattr(task, "workflow_terminal", False)
        }
        pending_gids = self._pending_precheck_gids() & eligible_gids
        self._precheck_new_task_gids = (
            (eligible_gids - known_gids)
            | pending_gids
            | actionable_restored_gids
        )
        # On the first read of a workday there is no baseline, so all current
        # eligible tasks are the initial batch. Subsequent reads contain only
        # genuinely new Task GIDs in this set.
        self._remember_precheck_gids(known_gids | current_gids)
        self._remember_pending_precheck_gids(self._precheck_new_task_gids)
        first_incomplete = None
        for index, task in enumerate(tasks, start=1):
            if task.completed:
                status = "已完成"
            elif str(getattr(task, 'gid', '') or '') in result.get('reset_gids', set()):
                status = "待处理"
            elif (
                getattr(task, "workflow_status", "")
                and getattr(task, "workflow_status", "")
                not in actionable_restored_statuses
            ):
                status = str(task.workflow_status)
                if status == '聚合适配成功':
                    status = (PARTIAL_REPLAY_LABEL if getattr(task, 'final_business_status', '') == PARTIAL_REPLAY_LABEL
                              else FULL_REPLAY_LABEL)
            else:
                gid = str(getattr(task, "gid", "") or "")
                status = (
                    str(getattr(task, "workflow_status", "") or "")
                    or previous_statuses.get(gid)
                    or (
                    "新增待预检" if gid in self._precheck_new_task_gids else "待处理"
                    )
                )
            item_id = self.precheck_task_tree.insert(
                "",
                tk.END,
                values=(
                    index,
                    task.package_name or task.name,
                    task.gp_link or "未填写",
                    status,
                ),
            )
            self._precheck_tasks[item_id] = task
            if (
                first_incomplete is None
                and not task.completed
                and not getattr(task, "workflow_terminal", False)
                and str(getattr(task, "gid", "") or "") in self._precheck_new_task_gids
            ):
                first_incomplete = item_id

        # A package can finish after the previous batch's finite monitoring
        # window. Re-reading today's tasks must reconcile those stale local
        # download states against the device instead of preserving them
        # forever as "后台下载中".
        self._refresh_completed_background_downloads()

        section_name = result.get("section_name", "")
        if tasks:
            comment_errors = result.get("comment_status_errors") or []
            restored = sum(
                bool(getattr(task, "workflow_status", "")) for task in tasks
            )
            status_text = (
                f"{section_name} · {len(tasks)} 个任务（建立日期递减），"
                f"本次新增 {len(self._precheck_new_task_gids)} 个，"
                f"评论恢复 {restored} 个状态"
            )
            if comment_errors:
                status_text += f"，{len(comment_errors)} 个评论读取失败"
            self._precheck_asana_status.config(
                text=status_text,
                foreground="#ef6c00" if comment_errors else "#2e7d32",
            )
            selected = first_incomplete or self.precheck_task_tree.get_children()[0]
            self.precheck_task_tree.selection_set(selected)
            self.precheck_task_tree.focus(selected)
            self.precheck_task_tree.see(selected)
            self._on_precheck_task_selected(
                sync_search=(
                    not bool(previous_search_query)
                    or previous_search_from_selection
                )
            )
            if previous_search_query and not previous_search_from_selection:
                self._on_precheck_search_changed()
        else:
            self._precheck_asana_status.config(
                text=f"{section_name} 没有任务", foreground="#ef5350"
            )
            if self.precheck_search_var.get().strip():
                self._on_precheck_search_changed()
        if hasattr(self, '_automation_checkpoint_status'):
            self._automation_restore_pending_batch()
            self._automation_refresh_checkpoint_ui()

    def _on_load_today_asana_tasks(self):
        self._load_today_asana_tasks_async()

    def _on_reset_automation_failed_tasks(self):
        """Reset all retryable rows in today's loaded list, regardless of selection."""
        if not private_feature_enabled("asana_write"):
            self._precheck_asana_status.config(
                text="当前版本未启用 Asana 自动写入权限", foreground="#ef5350"
            )
            return False
        if self._precheck_running or self._automation_running:
            self._precheck_asana_status.config(
                text="请先停止当前预检或自动适配，再重置任务状态", foreground="#ef6c00"
            )
            return False
        today = datetime.now().date()
        section = f"{today.month}.{today.day}执行"
        if getattr(self, "_precheck_loaded_section_name", "") != section:
            self._precheck_asana_status.config(
                text="请先读取今日任务，再重置任务状态", foreground="#ef6c00"
            )
            return False
        candidates = []
        for item_id in self.precheck_task_tree.get_children():
            task = self._precheck_tasks.get(item_id)
            values = self.precheck_task_tree.item(item_id, "values")
            if (
                task is not None and task.gid and not task.completed
                and not self._precheck_task_is_blacklisted(item_id, task)
                and len(values) >= 4 and (values[3] in RESETTABLE_PRECHECK_STATUSES
                                        or is_execution_error_status(values[3]) or is_specific_review_status(values[3]))
            ):
                candidates.append(task)
        if not candidates:
            self._precheck_asana_status.config(
                text="今日列表中没有可重置任务；成功、加黑及其他明确不适配结论不会重置", foreground="#2e7d32"
            )
            return False
        project_gid = self.project_gid_var.get().strip()
        pat = self.asana_pat_var.get().strip()
        if not project_gid or not pat:
            self._precheck_asana_status.config(
                text="请先填写项目 GID 和 Asana PAT", foreground="#ef5350"
            )
            return False
        packages = "\n".join(t.package_name or t.name for t in candidates[:10])
        if len(candidates) > 10:
            packages += f"\n……另 {len(candidates) - 10} 个"
        if not messagebox.askyesno(
            "全部重置为待处理",
            f"将重置 {section} 当前已读取列表中的全部 {len(candidates)} 个可重试任务（无需选中）：\n{packages}\n\n"
            "会新增 Asana 复检评论并恢复为待处理，保留历史评论，不修改后台参数。\n"
            "成功、加黑及其他明确不适配结论不重置；历史 TradPlus 和缺少 AppLovin Key 可重新检查。\n"
            "重置后需手动启动自动适配，不会自动开始其他任务。",
        ):
            return False
        target_gids = {t.gid for t in candidates}
        self._background_download_pause(target_gids)
        buttons = [self._precheck_reset_failed_btn, self._precheck_load_asana_btn,
                   self._precheck_batch_btn, self._precheck_auto_adapt_btn]
        self._precheck_running = True
        for button in buttons:
            button.configure(state=tk.DISABLED)
        self._precheck_asana_status.config(text="正在重置任务状态...", foreground="#1976d2")

        def _apply(result=None, error=""):
            try:
                if result is not None:
                    self._background_download_forget(result.get('reset_gids', set()))
                    self._render_today_asana_tasks(result)
                    count = len(result.get("reset_gids", set()))
                    failures = result.get("reset_errors", [])
                    skipped = result.get("reset_skipped", 0)
                    detail = f"重置成功 {count} 个，失败 {len(failures)} 个，状态已变化或移出今日任务跳过 {skipped} 个"
                    if count:
                        detail += "；可点击“批量预检并自动适配”重新执行"
                    if failures:
                        detail += "；" + "；".join(f'{e["task_gid"]}: {e["error"]}' for e in failures)
                    self._precheck_asana_status.config(text=detail, foreground="#ef6c00" if failures else "#2e7d32")
                else:
                    self._precheck_asana_status.config(text=f"重置失败：{error}", foreground="#ef5350")
            finally:
                self._background_download_unpause(target_gids)
                self._precheck_running = False
                for button in buttons:
                    button.configure(state=tk.NORMAL)

        def _run():
            try:
                with self._background_download_idle(target_gids):
                    result = reset_automation_failed_tasks_for_date(
                        build_asana_client(pat), project_gid, target_gids, today=today,
                    )
            except Exception as exc:
                self._safe_after(0, lambda exc=exc: _apply(error=str(exc)))
            else:
                self._safe_after(0, lambda: _apply(result=result))

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _load_today_asana_tasks_async(self, on_loaded=None):
        """Refresh today's Asana rows, then optionally continue one workflow.

        The combined precheck/adaptation action uses this same path so tasks
        created since the last manual refresh are part of the current run.
        """
        if self._precheck_running:
            return False
        # The window may have remained open across midnight. Refresh the
        # visible date before starting the asynchronous Asana request so the
        # heading never continues to show yesterday's execution section.
        today_section = f"{datetime.now().month}.{datetime.now().day}执行"
        if getattr(self, "_precheck_asana_frame", None) is not None:
            self._precheck_asana_frame.configure(
                text=f"今日 Asana 任务（仅 {today_section}）"
            )
        project_gid = self.project_gid_var.get().strip()
        asana_pat = self.asana_pat_var.get().strip()
        if not project_gid or not asana_pat:
            self._precheck_asana_status.config(
                text="请先在数据同步页填写项目 GID 和 Asana PAT", foreground="#ef5350"
            )
            return False

        self._precheck_running = True
        self._precheck_load_asana_btn.configure(state=tk.DISABLED)
        self._precheck_asana_status.config(text="正在读取今日任务...", foreground="#ffa726")

        def _run():
            try:
                client = build_asana_client(asana_pat)
                result = get_asana_tasks_for_date(
                    client,
                    project_gid,
                    today=datetime.now().date(),
                )
                def _apply_result():
                    self._render_today_asana_tasks(result)
                    self._precheck_load_asana_btn.configure(state=tk.NORMAL)
                    self._precheck_running = False
                    if on_loaded is not None:
                        on_loaded()

                self._safe_after(0, _apply_result)
            except Exception as exc:
                def _apply_error(exc=exc):
                    self._precheck_asana_status.config(
                        text=f"读取失败: {exc}", foreground="#ef5350"
                    )
                    self._precheck_load_asana_btn.configure(state=tk.NORMAL)
                    self._precheck_running = False

                self._safe_after(0, _apply_error)

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _on_stop_batch_precheck(self):
        if self._precheck_running:
            self._precheck_cancel_requested = True
            self._automation_pause_event.set()
            self._refresh_workflow_pause_buttons()
            self._precheck_status.config(
                text="当前预检结束后停止，后台预检保持暂停", foreground="#ef6c00"
            )

    def _on_start_precheck_then_automation(self):
        """Precheck pending rows, then adapt every installed eligible row."""
        if not self._automation_access_allowed():
            return False
        if self._precheck_running:
            return
        if self._automation_running:
            self._precheck_status.config(
                text="自动化适配队列正在运行", foreground="#ef6c00"
            )
            return

        self._precheck_status.config(
            text="正在刷新今日 Asana 任务，随后开始预检和自动适配...",
            foreground="#1976d2",
        )
        self._load_today_asana_tasks_async(
            self._start_precheck_then_automation_from_current_list
        )

    def _start_precheck_then_automation_from_current_list(self):
        """Continue the combined workflow after the latest rows are rendered."""

        # Refresh late Google Play installations before deciding whether the
        # visible list contains an automation-eligible installed package.
        self._refresh_completed_background_downloads()

        # The combined action is a whole-list operation.  A row selected by
        # package search must not turn into an implicit batch start position;
        # otherwise pending rows above that row are silently skipped.
        queue, _ = self._precheck_batch_queue_from_selection(
            ignore_selection=True
        )
        if not queue:
            # This also makes the combined entry useful after the operator has
            # already completed precheck and installation in an earlier run.
            if self._automation_eligible_precheck_tasks():
                self._precheck_status.config(
                    text="没有新的待预检任务，直接启动已安装合格任务队列",
                    foreground="#1976d2",
                )
                self._automation_run_eligible_batch()
            else:
                self._precheck_status.config(
                    text="没有待预检任务，也没有可自动适配的已安装任务",
                    foreground="#ef5350",
                )
            return
        self._on_start_batch_precheck(
            start_automation_after=True,
            ignore_selection=True,
        )

    def _start_automation_after_precheck(self, operation=None):
        if self.__dict__.get('_closing'):
            return
        if self._workflow_pause_requested():
            self._safe_after(1000, self._start_automation_after_precheck, operation)
            return
        eligible_count = len(self._automation_eligible_precheck_tasks())
        if not eligible_count:
            if self._background_install_watch_count(auto_adapt_only=True):
                self._precheck_status.config(
                    text="预检已完成；后台下载持续监控中，任一包安装完成后自动续接适配",
                    foreground="#1976d2",
                )
                return
            self._precheck_status.config(
                text="批量预检完成，但没有已安装且合格的自动适配任务",
                foreground="#ef6c00",
            )
            if operation is not None:
                self._batch_reconcile_pending(operation, allow_continue=False)
            return
        self._precheck_status.config(
            text=f"批量预检完成，开始自动适配 {eligible_count} 个合格任务",
            foreground="#1976d2",
        )
        self._automation_run_eligible_batch(operation=operation)

    def _background_download_pause(self, gids):
        paused = self.__dict__.setdefault('_background_install_resetting_gids', set())
        with self.__dict__.get('_background_install_watch_lock', nullcontext()):
            paused.update(str(gid) for gid in gids)

    def _background_download_unpause(self, gids):
        with self.__dict__.get('_background_install_watch_lock', nullcontext()):
            self.__dict__.setdefault('_background_install_resetting_gids', set()).difference_update(str(gid) for gid in gids)

    @contextmanager
    def _background_download_idle(self, gids):
        # Let any in-flight comment finish before the newer reset marker.
        # Other downloads continue; no network call holds the global lock.
        with self.__dict__.get('_background_install_watch_lock', nullcontext()):
            entries = [entry for key, entry in self.__dict__.get('_background_install_watch_entries', {}).items()
                       if str(key) in gids]
        with ExitStack() as stack:
            for entry in entries:
                stack.enter_context(entry.setdefault('processing_lock', threading.RLock()))
            yield

    def _background_download_forget(self, gids):
        with self.__dict__.get('_background_install_watch_lock', nullcontext()):
            entries = self.__dict__.get('_background_install_watch_entries', {})
            for gid in gids:
                entries.pop(str(gid), None)

    def _background_download_current(self, entry):
        with self._background_install_watch_lock:
            return (self._background_install_watch_entries.get(entry['key']) is entry
                    and str(entry['key']) not in self.__dict__.get('_background_install_resetting_gids', set()))

    def _background_install_watch_count(self, *, auto_adapt_only: bool = False) -> int:
        with self._background_install_watch_lock:
            entries = list(self._background_install_watch_entries.values())
        if auto_adapt_only:
            entries = [entry for entry in entries if entry.get("auto_adapt")]
        return len(entries)

    def _enqueue_background_install_watch(
        self,
        entries,
        *,
        asana_pat: str,
        launch_check: bool,
        launch_observation: int,
        auto_adapt: bool,
        task_gids: set[str] | None = None,
        operation=None,
    ):
        """Persist pending installs and monitor them independently of precheck."""
        with self._background_install_watch_lock:
            for item_id, task, result in entries:
                package_name = str(result.get("package_name") or "").strip()
                if not package_name:
                    continue
                key = str(getattr(task, "gid", "") or package_name)
                self._background_install_watch_entries[key] = {
                    "key": key,
                    "processing_lock": threading.RLock(),
                    "item_id": item_id,
                    "task": task,
                    "result": result,
                    "asana_pat": asana_pat,
                    # Login-only gating belongs to precheck, so even combined
                    # precheck + adaptation must finish this launch check
                    # before an installed package enters the automation queue.
                    "launch_check": bool(launch_check),
                    "launch_observation": launch_observation,
                    "auto_adapt": auto_adapt,
                    "operation": operation,
                    "task_gids": sorted(task_gids) if task_gids is not None else None,
                }
        self._ensure_background_install_watcher()

    def _ensure_background_install_watcher(self):
        with self._background_install_watch_lock:
            thread = self._background_install_watch_thread
            if thread is not None and thread.is_alive():
                return
            if not self._background_install_watch_entries or self._closing:
                return
            thread = threading.Thread(
                target=self._background_install_watch_loop,
                daemon=True,
            )
            self._background_install_watch_thread = thread
        thread.start()

    def _background_install_watch_loop(self):
        while not self._background_install_watch_stop_event.is_set():
            self._poll_background_install_watch_once()
            with self._background_install_watch_lock:
                if not self._background_install_watch_entries:
                    self._background_install_watch_thread = None
                    return
            self._background_install_watch_stop_event.wait(3)

    def _poll_background_install_watch_once(self):
        """Check every pending package once; useful for deterministic tests too."""
        with self._background_install_watch_lock:
            entries = list(self._background_install_watch_entries.values())

        for entry in entries:
            if self._workflow_pause_requested():
                return
            with entry.setdefault('processing_lock', threading.RLock()):
                if not self._background_download_current(entry) or entry.get('completion_pending'):
                    continue
                result = entry["result"]
                package_name = str(result.get("package_name") or "").strip()
                try:
                    installed = bool(package_name and is_package_installed(package_name))
                except Exception:
                    installed = False
                if not installed:
                    continue

                completed_result = {
                    **result,
                    "install_result": {
                        "ok": True,
                        "code": "INSTALLED",
                        "message": "后台下载并安装完成",
                    },
                }
                if entry.get("launch_check"):
                    # A pending adaptation gets priority over another startup
                    # probe. The lease also closes the check/start race.
                    with self._device_execution().try_hold() as acquired:
                        if self._workflow_pause_requested():
                            return
                        if not acquired or self.__dict__.get('_automation_running'):
                            if not entry.get('launch_deferred'):
                                entry['launch_deferred'] = True
                                self._safe_after(0, lambda package=package_name: self._precheck_status.config(
                                    text=package + ' 已安装，等待当前设备任务结束后检查启动', foreground='#ef6c00'))
                            continue
                        entry.pop('launch_deferred', None)
                        completed_result = self._launch_check_after_install(
                            completed_result, int(entry.get("launch_observation") or 20))

                if not self._background_download_current(entry):
                    continue
                try:
                    client = build_asana_client(entry["asana_pat"])
                    add_precheck_comment_once(
                        client,
                        entry["task"].gid,
                        self._comment_result_for_precheck(completed_result),
                    )
                except Exception:
                    # Installation is a device fact. A temporary Asana failure
                    # must not prevent the package from entering adaptation.
                    pass

                if not self._background_download_current(entry):
                    continue
                entry['completion_pending'] = True

                self._safe_after(
                    0,
                    self._apply_background_install_completion,
                    entry,
                    completed_result,
                )

    def _apply_background_install_completion(self, entry: dict, result: dict):
        with self._background_install_watch_lock:
            if (self._background_install_watch_entries.get(entry['key']) is not entry
                    or str(entry['key']) in self.__dict__.get('_background_install_resetting_gids', set())):
                entry['completion_pending'] = False
                return
            self._background_install_watch_entries.pop(entry['key'], None)
        operation = entry.get('operation')
        if operation is not None:
            operation.precheck(entry['task'], result)
            self._batch_progress_publish(operation)
        status = self._precheck_task_status_for_result(result)
        item_id = entry["item_id"]
        if item_id not in self.precheck_task_tree.get_children():
            task_gid = str(getattr(entry.get("task"), "gid", "") or "")
            item_id = next(
                (
                    current_item_id
                    for current_item_id, task in self._precheck_tasks.items()
                    if str(getattr(task, "gid", "") or "") == task_gid
                ),
                "",
            )
        if item_id:
            self._set_precheck_task_status(item_id, status)
        self._render_precheck_result(result)
        remaining = self._background_install_watch_count()
        self._precheck_status.config(
            text=(
                f"{result.get('package_name', '')} 已安装完成"
                + (f"，仍持续监控 {remaining} 个后台下载" if remaining else "")
            ),
            foreground="#2e7d32",
        )
        if entry.get("auto_adapt"):
            if entry.get("task_gids") is not None:
                gids = set(entry["task_gids"])
                self._safe_after(300, lambda: self._maybe_start_scoped_background_auto_adapt(gids, operation))
            else:
                self._schedule_background_auto_adapt(operation)

    def _maybe_start_scoped_background_auto_adapt(self, gids, operation=None):
        if self._closing:
            return
        if self._workflow_pause_requested() or self._precheck_running or self._automation_running:
            self._safe_after(1000, lambda: self._maybe_start_scoped_background_auto_adapt(gids, operation))
            return
        self._automation_run_eligible_batch(task_gids=gids, **({"operation": operation} if operation is not None else {}))

    def _schedule_background_auto_adapt(self, operation=None):
        if self._background_auto_adapt_scheduled or self._closing:
            return
        self._background_auto_adapt_scheduled = True
        self._safe_after(300, lambda: self._maybe_start_background_auto_adapt(operation))

    def _maybe_start_background_auto_adapt(self, operation=None):
        if self.__dict__.get('_closing'):
            return
        if self._workflow_pause_requested() or self._precheck_running or self._automation_running:
            self._safe_after(1000, lambda: self._maybe_start_background_auto_adapt(operation))
            return
        self._background_auto_adapt_scheduled = False
        eligible_count = len(self._automation_eligible_precheck_tasks())
        if not eligible_count:
            return
        self._precheck_status.config(
            text=f"后台安装已完成，自动续接 {eligible_count} 个任务进行适配",
            foreground="#1976d2",
        )
        self._automation_run_eligible_batch(**({"operation": operation} if operation is not None else {}))

    def _on_retry_selected_tasks(self):
        if self._precheck_running or self._automation_running:
            self._precheck_status.config(text="请先停止当前队列", foreground="#ef6c00")
            return False
        if not self._automation_access_allowed():
            return False
        gids = {str(self._precheck_tasks[item].gid) for item in self.precheck_task_tree.selection()
                if item in self._precheck_tasks}
        if not gids:
            self._precheck_status.config(text="请先选中需要重试的任务", foreground="#ef6c00")
            return False
        mode = SELECTED_RETRY_STAGES[self._selected_retry_stage_var.get()]
        # Capture identities before refresh; refresh may change the selected row.
        return self._load_today_asana_tasks_async(lambda: self._start_selected_retry(gids, mode))

    def _start_selected_retry(self, gids, mode):
        if self._precheck_running or self._automation_running:
            return False
        existing = self._automation_checkpoint_store.load()
        if resumable_summary(existing):
            self._precheck_status.config(text="存在未完成队列，请先恢复或放弃断点", foreground="#ef6c00")
            return False
        queue = [(item, task) for item, task in self._precheck_tasks.items() if str(task.gid) in gids]
        if {str(task.gid) for _, task in queue} != gids:
            self._precheck_status.config(text="部分选中任务已移出今日队列，未启动重试", foreground="#ef6c00")
            return False
        if any(task.completed or self._precheck_task_is_blacklisted(item, task) for item, task in queue):
            self._precheck_status.config(text="选中项包含已完成或加黑任务，未启动重试", foreground="#ef6c00")
            return False
        if mode == "precheck":
            return self._on_start_batch_precheck(start_automation_after=True,
                                                 selected_gids=gids)
        try:
            replay_timeout = validate_replay_timeout(self.automation_replay_timeout_var.get())
            saved = {str(task.gid): validated_retry_fields(task) for _, task in queue} if mode in {"submit", "replay"} else {}
        except ValueError as exc:
            self._precheck_status.config(text=str(exc), foreground="#ef6c00")
            return False
        checkpoint = new_batch_checkpoint(queue, replay_timeout_seconds=replay_timeout)
        for record in checkpoint["tasks"]:
            record["selected_retry_stage"] = mode
            record["retry_fields"] = saved.get(str(record["gid"]), {})
        self._automation_checkpoint = self._automation_checkpoint_store.save(checkpoint)
        self._automation_start_batch_queue(queue, start_index=0, resume_stage="queued")
        return True

    def _automation_replay_selected_only_sync(self):
        verified = verify_backend_for_replay_via_api(
            self._automation_fields, self._automation_current_package_name(),
            api_url=self.cp_adapt_api_url_var.get().strip(),
            x_token=self.cp_adapt_x_token_var.get().strip(),
            token=self.cp_adapt_token_var.get().strip())
        self._safe_after(0, self._automation_log, verified.get("message", ""))
        if not verified.get("ok"):
            self._automation_mark_failed(verified["message"], code=verified["code"])
            self._automation_comment_failure(verified["code"], verified["message"])
            return False
        # No ID rotation: rotating an ID would write parameters in replay-only mode.
        prior = APKToolApp._automation_prior_display_evidence_sync(self)
        replay = dict(self._automation_replay_sync(), prior_display_evidence=prior)
        if replay.get("ok"):
            if not self._automation_confirm_cleanup_after_replay_sync():
                return False
            self._automation_comment_success(replay)
        self._safe_after(0, self._automation_handle_replay_result, replay)
        return bool(replay.get("ok"))

    def _on_retry_third_party_downloads(self):
        if self._precheck_running or self._automation_running:
            self._precheck_status.config(text="请先停止当前预检或适配队列", foreground="#ef6c00")
            return
        if not self._automation_access_allowed():
            return
        self._precheck_status.config(text="正在读取今日任务，按所选下载策略重试异常任务...", foreground="#1976d2")
        self._load_today_asana_tasks_async(
            lambda: self._on_start_batch_precheck(
                start_automation_after=True, ignore_selection=True, retry_downloads=True
            )
        )

    def _apkpure_recovery_queue(self):
        queue = []
        for item_id in self.precheck_task_tree.get_children():
            task = self._precheck_tasks.get(item_id)
            values = self.precheck_task_tree.item(item_id, "values")
            status = str(values[3] or "") if len(values) >= 4 else ""
            if (
                task is not None and apkcombo_recovery_candidate(task, status)
                and not self._precheck_task_is_blacklisted(item_id, task)
            ):
                queue.append((item_id, task))
        return queue

    def _on_start_batch_precheck(
        self,
        *,
        start_automation_after: bool = False,
        ignore_selection: bool = False,
        retry_downloads: bool = False,
        selected_gids: set[str] | None = None,
        operation=None,
    ):
        if self._precheck_running:
            return
        if retry_downloads and self._automation_running:
            self._precheck_status.config(text="自动化适配队列正在运行", foreground="#ef6c00")
            return
        self._refresh_completed_background_downloads()
        project_gid = self.project_gid_var.get().strip()
        asana_pat = self.asana_pat_var.get().strip()
        if not project_gid or not asana_pat:
            self._precheck_status.config(
                text="请先在数据同步页填写 Asana 项目 GID 和 PAT",
                foreground="#ef5350",
            )
            return

        # The combined action is explicitly "precheck + auto adaptation".
        # It must always start the install hand-off even when the optional
        # standalone precheck checkbox was turned off.  Otherwise a download
        # eligible row is left at the page-check result and there is nothing
        # for the follow-up automation queue to consume.
        auto_install = (
            self.precheck_auto_install_var.get() or start_automation_after
        )
        # Combined precheck + adaptation may not bypass the install-time UI
        # gate even if the optional standalone crash-check box was unchecked.
        launch_check = (
            self.precheck_launch_check_var.get() or start_automation_after
        )
        try:
            download_limit = int(self.precheck_download_limit_var.get().strip())
            download_cooldown = int(
                self.precheck_download_cooldown_var.get().strip()
            )
            launch_observation = int(
                self.precheck_launch_observation_var.get().strip()
            )
        except ValueError:
            self._precheck_status.config(
                text="下载上限和安装间隔必须是整数", foreground="#ef5350"
            )
            return
        if download_limit < 1 or download_limit > 10 or download_cooldown < 0:
            self._precheck_status.config(
                text="单批下载上限需为 1-10，安装间隔不能小于 0",
                foreground="#ef5350",
            )
            return
        if launch_observation < 5 or launch_observation > 120:
            self._precheck_status.config(
                text="启动观察时间需为 5-120 秒", foreground="#ef5350"
            )
            return

        explicit_recheck = selected_gids is not None and operation is None
        if selected_gids is not None:
            queue = [(item, replace(task, workflow_terminal=False, workflow_status="待处理"))
                     for item, task in self._precheck_tasks.items()
                     if str(task.gid) in selected_gids and not task.completed
                     and not self._precheck_task_is_blacklisted(item, task)]
            batch_start_position = 1
        elif retry_downloads:
            queue, batch_start_position = self._apkpure_recovery_queue(), 1
        else:
            queue, batch_start_position = self._precheck_batch_queue_from_selection(
                ignore_selection=ignore_selection
            )
        if not queue:
            self._precheck_status.config(
                text="选中项及其后没有待处理任务", foreground="#ef5350"
            )
            return

        download_retry_gids = set()
        for item_id, task in queue:
            status = str(getattr(task, "workflow_status", "") or "")
            if self.precheck_task_tree.exists(item_id):
                values = self.precheck_task_tree.item(item_id, "values")
                if len(values) >= 4:
                    status = str(values[3] or status)
            if apkcombo_recovery_candidate(task, status):
                download_retry_gids.add(str(task.gid))
        if start_automation_after:
            extra = [] if (selected_gids is not None or retry_downloads) else self._automation_eligible_precheck_tasks()
            if operation is None:
                operation = self._batch_progress_begin(queue + extra)
            else:
                from pending_batch import unfinished_tasks
                if (self.__dict__.get('_batch_operation') is not operation
                        or len(unfinished_tasks(operation, queue)) != len(queue)):
                    self._precheck_status.config(text='原批次已切换，未启动旧任务', foreground='#ef6c00')
                    return
        download_retry_scope = {str(task.gid) for _, task in queue}
        self._background_download_pause(download_retry_scope)
        self._precheck_running = True
        self._precheck_cancel_requested = False
        self._precheck_load_asana_btn.configure(state=tk.DISABLED)
        self._precheck_batch_btn.configure(state=tk.DISABLED)
        if self._precheck_auto_adapt_btn is not None:
            self._precheck_auto_adapt_btn.configure(state=tk.DISABLED)
        self._precheck_start_btn.configure(state=tk.DISABLED)
        self._precheck_stop_btn.configure(state=tk.NORMAL)
        self._precheck_status.config(
            text=(
                f"从列表第 {batch_start_position} 项开始，"
                f"准备批量预检 {len(queue)} 个待处理任务..."
            ),
            foreground="#ffa726",
        )

        def _run():
            processed = 0
            new_downloads = 0
            downloaded_total = 0
            deferred_downloads = []
            pending_downloads = []
            remaining_background_downloads = 0
            backend_blacklist_failures = 0
            batch_completed = False
            try:
                with self._background_download_idle(download_retry_scope):
                    self._background_download_forget(download_retry_scope)
                self._background_download_unpause(download_retry_scope)
                client = build_asana_client(asana_pat)
                device_profile = get_connected_device_profile()
                total = len(queue)
                for position, (item_id, task) in enumerate(queue, start=1):
                    if not self._wait_for_precheck_resume():
                        break
                    if self._precheck_task_is_blacklisted(item_id, task):
                        if operation is not None:
                            operation.record(task, 'other', '预检已加黑，跳过')
                            self._safe_after(0, self._batch_progress_publish, operation)
                        processed += 1
                        continue
                    self._precheck_ensure_clash_vpn_sync()
                    processed_before = processed
                    try:
                        if explicit_recheck:
                            client.stories.create_comment(task.gid,
                                "【APK Tool 自动化适配：RECHECK_REQUESTED】\n"
                                f"包名：{task.package_name}\n用户指定仅重试此任务，从页面预检与下载继续。")
                        value = getattr(task, "gp_link", "") or getattr(task, "package_name", "")
                        self._safe_after(0, self._select_precheck_item, item_id)
                        if explicit_recheck:
                            self._safe_after(0, self._set_precheck_task_status, item_id, "检查中", True)
                        else:
                            self._safe_after(0, self._set_precheck_task_status, item_id, "检查中")
                        self._safe_after(
                            0,
                            lambda position=position, total=total: self._precheck_status.config(
                                text=f"正在检查 {position}/{total}...", foreground="#ffa726"
                            ),
                        )

                        if retry_downloads or str(task.gid) in download_retry_gids:
                            result = third_party_download_result(getattr(task, "package_name", ""))
                        else:
                            result = self._run_precheck_with_unknown_retry(
                                value,
                                device_profile=device_profile,
                                on_retry=lambda message, position=position,
                                total=total: self._safe_after(
                                    0,
                                    lambda message=message, position=position,
                                    total=total: self._precheck_status.config(
                                        text=f"复检 {position}/{total}：{message}",
                                        foreground="#1976d2",
                                    ),
                                ),
                            )
                        self._safe_after(0, self._remember_precheck_blacklist, item_id, result)
                        result = self._submit_precheck_blacklist(result)
                        backend_blacklist = result.get("backend_blacklist") or {}
                        if backend_blacklist and not backend_blacklist.get("ok"):
                            backend_blacklist_failures += 1
                        if auto_install and (
                            result.get("continue_adaptation") is True
                            or result.get("code") in {
                                "HAS_ADS",
                                "NO_ADS_OR_IAP",
                                "APKCOMBO_AVAILABLE",
                                "APKPURE_AVAILABLE",
                                "THIRD_PARTY_DOWNLOAD",
                            }
                        ):
                            if new_downloads >= download_limit:
                                deferred_downloads.append((item_id, task, result))
                                result = {
                                    **result,
                                    "install_result": {
                                        "ok": None,
                                        "code": "DOWNLOAD_DEFERRED",
                                        "message": (
                                            f"已达到本轮下载上限 {download_limit} 个；"
                                            "全部页面预检完成后自动补下载"
                                        ),
                                    },
                                }
                            else:
                                # The eligibility check has passed, but Play has
                                # not necessarily accepted an Install tap yet.
                                if not self._wait_for_precheck_resume():
                                    break
                                self._safe_after(
                                    0, self._set_precheck_task_status, item_id, "准备下载"
                                )
                                result = self._install_after_precheck(result, True)
                                install_result = result.get("install_result") or {}
                                if install_result.get("code") in {
                                    "DOWNLOAD_STARTED",
                                    "INSTALLED",
                                    "APKCOMBO_INSTALLED",
                                    "APKPURE_INSTALLED", "APTOIDE_INSTALLED",
                                }:
                                    new_downloads += 1
                                    downloaded_total += 1
                                if install_result.get("code") == "DOWNLOAD_STARTED":
                                    pending_downloads.append((item_id, task, result))
                                if launch_check and install_result.get("ok"):
                                    if not self._wait_for_precheck_resume():
                                        break
                                    self._safe_after(
                                        0,
                                        self._set_precheck_task_status,
                                        item_id,
                                        "启动检查",
                                    )
                                    result = self._launch_check_after_install(
                                        result,
                                        launch_observation,
                                    )

                        if operation is not None:
                            operation.precheck(task, result)
                            self._safe_after(0, self._batch_progress_publish, operation)
                        status = self._precheck_task_status_for_result(result)
                        comment_error = ""
                        if (
                            result.get("code") not in {"NO_DEVICE", "OPEN_FAILED"}
                            and not self._precheck_cancel_requested
                        ):
                            try:
                                add_precheck_comment_once(
                                    client,
                                    task.gid,
                                    self._comment_result_for_precheck(result),
                                )
                                backend_blacklist = result.get("backend_blacklist") or {}
                                if backend_blacklist and not backend_blacklist.get("ok"):
                                    add_automation_comment_once(
                                        client,
                                        task.gid,
                                        backend_blacklist.get(
                                            "code", "PRECHECK_BLACKLIST_SUBMIT_FAILED"
                                        ),
                                        backend_blacklist.get(
                                            "message", "预检后台标记提交失败，需要人工处理"
                                        ),
                                    )
                            except Exception as exc:
                                comment_error = str(exc)
                                status = "评论失败"
                                if operation is not None:
                                    operation.comment_failed(task)
                                    self._safe_after(0, self._batch_progress_publish, operation)

                        self._safe_after(0, self._set_precheck_task_status, item_id, status)
                        self._safe_after(0, self._render_precheck_result, result)
                        if comment_error:
                            self._safe_after(
                                0,
                                lambda comment_error=comment_error: self._precheck_status.config(
                                    text=f"Asana 评论失败: {comment_error}", foreground="#ef5350"
                                ),
                            )
                        processed += 1

                        if result.get("code") == "NO_DEVICE":
                            break

                        install_result = result.get("install_result") or {}
                        if (
                            install_result.get("code") in {
                                "DOWNLOAD_STARTED",
                                "INSTALLED",
                                "APKCOMBO_INSTALLED",
                                "APKPURE_INSTALLED", "APTOIDE_INSTALLED",
                            }
                            and download_cooldown > 0
                            and position < total
                        ):
                            remaining = download_cooldown
                            while remaining > 0 and not self._precheck_cancel_requested:
                                self._safe_after(
                                    0,
                                    lambda remaining=remaining: self._precheck_status.config(
                                        text=f"安装冷却中，{remaining} 秒后继续预检...",
                                        foreground="#1976d2",
                                    ),
                                )
                                sleep_for = min(5, remaining)
                                time.sleep(sleep_for)
                                remaining -= sleep_for

                    except AutomationVPNUnavailable:
                        raise
                    except Exception as exc:
                        if self._precheck_cancel_requested:
                            break
                        pending_downloads = [row for row in pending_downloads if str(row[1].gid) != str(task.gid)]
                        deferred_downloads = [row for row in deferred_downloads if str(row[1].gid) != str(task.gid)]
                        if not self._precheck_record_task_exception(item_id, task, exc, client, operation):
                            raise RuntimeError("设备连接异常，预检队列已暂停" if self._precheck_cancel_requested
                                               else "预检异常后进程清理未确认，队列已暂停") from exc
                        processed = max(processed, processed_before+1)

                # 第二阶段：页面全部检查完成后，回头处理因本轮上限而延后的下载。
                if (
                    deferred_downloads
                    and not self._precheck_cancel_requested
                ):
                    new_downloads = 0
                    deferred_total = len(deferred_downloads)
                    self._safe_after(
                        0,
                        lambda deferred_total=deferred_total: self._precheck_status.config(
                            text=f"页面预检已完成，开始补下载 {deferred_total} 个任务...",
                            foreground="#1976d2",
                        ),
                    )
                    for deferred_position, (item_id, task, base_result) in enumerate(
                        deferred_downloads,
                        start=1,
                    ):
                        if not self._wait_for_precheck_resume():
                            break
                        if self._precheck_task_is_blacklisted(item_id, task):
                            if operation is not None:
                                operation.record(task, 'other', '预检已加黑，跳过')
                                self._safe_after(0, self._batch_progress_publish, operation)
                            continue
                        self._precheck_ensure_clash_vpn_sync()
                        try:
                            value = (
                                getattr(task, "gp_link", "")
                                or getattr(task, "package_name", "")
                            )
                            self._safe_after(0, self._select_precheck_item, item_id)
                            self._safe_after(
                                0, self._set_precheck_task_status, item_id, "补下载中"
                            )
                            self._safe_after(
                                0,
                                lambda deferred_position=deferred_position,
                                deferred_total=deferred_total: self._precheck_status.config(
                                    text=(
                                        f"正在补下载 {deferred_position}/{deferred_total}..."
                                    ),
                                    foreground="#1976d2",
                                ),
                            )

                            if base_result.get("code") in {"APKCOMBO_AVAILABLE", "APKPURE_AVAILABLE", "THIRD_PARTY_DOWNLOAD"}:
                                result = self._install_after_precheck(base_result, True)
                            else:
                                opened, open_message, _ = open_google_play_page(value)
                                if opened:
                                    result = self._install_after_precheck(base_result, True)
                                else:
                                    result = {
                                        **base_result,
                                        "install_result": {
                                            "ok": False,
                                            "code": "OPEN_FAILED",
                                            "message": open_message,
                                        },
                                    }

                            install_result = result.get("install_result") or {}
                            if install_result.get("code") in {
                                "DOWNLOAD_STARTED",
                                "INSTALLED",
                                "APKCOMBO_INSTALLED",
                                "APKPURE_INSTALLED", "APTOIDE_INSTALLED",
                            }:
                                new_downloads += 1
                                downloaded_total += 1
                            if install_result.get("code") == "DOWNLOAD_STARTED":
                                pending_downloads.append((item_id, task, result))

                            if launch_check and install_result.get("ok"):
                                if not self._wait_for_precheck_resume():
                                    break
                                self._safe_after(
                                    0,
                                    self._set_precheck_task_status,
                                    item_id,
                                    "启动检查",
                                )
                                result = self._launch_check_after_install(
                                    result,
                                    launch_observation,
                                )

                            if operation is not None:
                                operation.precheck(task, result)
                                self._safe_after(0, self._batch_progress_publish, operation)
                            status = self._precheck_task_status_for_result(result)
                            try:
                                add_precheck_comment_once(
                                    client,
                                    task.gid,
                                    self._comment_result_for_precheck(result),
                                )
                            except Exception:
                                status = "评论失败"
                                if operation is not None:
                                    operation.comment_failed(task)
                                    self._safe_after(0, self._batch_progress_publish, operation)
                            self._safe_after(
                                0, self._set_precheck_task_status, item_id, status
                            )
                            self._safe_after(0, self._render_precheck_result, result)

                            if new_downloads >= download_limit:
                                new_downloads = 0
                            if (
                                install_result.get("code") in {
                                    "DOWNLOAD_STARTED",
                                    "INSTALLED",
                                    "APKCOMBO_INSTALLED",
                                    "APKPURE_INSTALLED", "APTOIDE_INSTALLED",
                                }
                                and download_cooldown > 0
                                and deferred_position < deferred_total
                            ):
                                remaining = download_cooldown
                                while (
                                    remaining > 0
                                    and not self._precheck_cancel_requested
                                ):
                                    self._safe_after(
                                        0,
                                        lambda remaining=remaining: self._precheck_status.config(
                                            text=f"补下载冷却中，{remaining} 秒后继续...",
                                            foreground="#1976d2",
                                        ),
                                    )
                                    sleep_for = min(5, remaining)
                                    time.sleep(sleep_for)
                                    remaining -= sleep_for

                        except AutomationVPNUnavailable:
                            raise
                        except Exception as exc:
                            if self._precheck_cancel_requested:
                                break
                            pending_downloads = [row for row in pending_downloads if str(row[1].gid) != str(task.gid)]
                            if not self._precheck_record_task_exception(item_id, task, exc, client, operation):
                                raise RuntimeError("补下载异常后进程清理未确认，队列已暂停") from exc

                # All downloads have now been initiated. Hand unfinished ones
                # to the persistent watcher instead of blocking this worker
                # for ten minutes. This allows installed packages to enter the
                # adaptation queue while a large package keeps downloading.
                if pending_downloads and not self._precheck_cancel_requested:
                    self._enqueue_background_install_watch(
                        pending_downloads,
                        asana_pat=asana_pat,
                        launch_check=launch_check,
                        launch_observation=launch_observation,
                        auto_adapt=start_automation_after,
                        operation=operation,
                        **({"task_gids": selected_gids} if selected_gids is not None else {}),
                    )
                    remaining_background_downloads = len(pending_downloads)

                cancelled = self._precheck_cancel_requested
                batch_completed = not cancelled and processed == len(queue)
                self._safe_after(
                    0,
                    lambda downloaded_total=downloaded_total,
                    remaining_background_downloads=remaining_background_downloads,
                    backend_blacklist_failures=backend_blacklist_failures: self._precheck_status.config(
                        text=(
                            f"已停止，完成 {processed}/{len(queue)}"
                            if cancelled
                            else (
                                f"批量预检完成，共处理 {processed} 个任务，"
                                f"新增下载 {downloaded_total} 个"
                                + (
                                    f"，仍在后台下载 {remaining_background_downloads} 个"
                                    if remaining_background_downloads
                                    else ""
                                )
                                + (
                                    f"，后台提交失败 {backend_blacklist_failures} 个"
                                    if backend_blacklist_failures
                                    else ""
                                )
                            )
                        ),
                        foreground=(
                            "#ef6c00"
                            if cancelled
                            else (
                                "#ef5350"
                                if backend_blacklist_failures
                                else "#2e7d32"
                            )
                        ),
                    ),
                )
            except Exception as exc:
                self._safe_after(
                    0,
                    lambda exc=exc: self._precheck_status.config(
                        text=f"批量预检失败: {exc}", foreground="#ef5350"
                    ),
                )
            finally:
                self._background_download_unpause(download_retry_scope)
                self._precheck_cancel_requested = False
                self._precheck_running = False
                self._safe_after(
                    0, lambda: self._precheck_load_asana_btn.configure(state=tk.NORMAL)
                )
                self._safe_after(
                    0, lambda: self._precheck_batch_btn.configure(state=tk.NORMAL)
                )
                if self._precheck_auto_adapt_btn is not None:
                    self._safe_after(
                        0,
                        lambda: self._precheck_auto_adapt_btn.configure(
                            state=(
                                tk.DISABLED
                                if self._automation_running
                                else tk.NORMAL
                            )
                        ),
                    )
                self._safe_after(
                    0, lambda: self._precheck_start_btn.configure(state=tk.NORMAL)
                )
                self._safe_after(
                    0, lambda: self._precheck_stop_btn.configure(state=tk.DISABLED)
                )
                if start_automation_after and batch_completed:
                    if retry_downloads or selected_gids is not None:
                        retry_gids = {str(task.gid) for _, task in queue}
                        self._safe_after(
                            0, self._maybe_start_scoped_background_auto_adapt, retry_gids, operation
                        )
                    else:
                        self._safe_after(0, self._start_automation_after_precheck, operation)
                elif operation is not None:
                    self._safe_after(0, lambda: self._batch_reconcile_pending(operation, allow_continue=False))

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _on_precheck_open_page(self):
        value = self.precheck_input.get().strip()
        if not value:
            self._precheck_status.config(
                text="请先搜索并定位包名", foreground="#ef5350"
            )
            return
        self._precheck_status.config(text="正在打开手机页面...", foreground="#ffa726")

        def _run():
            try:
                self._precheck_ensure_clash_vpn_sync()
            except AutomationVPNUnavailable as exc:
                self._safe_after(
                    0,
                    lambda exc=exc: self._precheck_status.config(
                        text=f"打开页面中止: {exc}", foreground="#ef5350"
                    ),
                )
                return
            ok, message, _package_name = open_google_play_page(value)
            self._safe_after(
                0,
                lambda: self._precheck_status.config(
                    text=message,
                    foreground="#2e7d32" if ok else "#ef5350",
                ),
            )

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _render_precheck_result(self, result: dict):
        code = result.get("code", "UNKNOWN")
        colors = {
            "HAS_ADS": "#2e7d32",
            "GOOGLE_NO_PACKAGE": "#c62828",
            "ALL_NETWORK_NO_PACKAGE": "#c62828",
            "APKCOMBO_AVAILABLE": "#1976d2",
            "APKCOMBO_CHECK_FAILED": "#ef6c00",
            "IAP_ONLY": "#ef6c00",
            "JAPANESE_PACKAGE": "#ef6c00",
            "NO_ADS_OR_IAP": "#ef6c00",
            "DEVICE_UNSUPPORTED": "#c62828",
            "COUNTRY_UNSUPPORTED": "#c62828",
        }
        self._precheck_result_title.config(
            text=result.get("title", "预检完成"),
            foreground=colors.get(code, "#616161"),
        )
        decision = result.get("continue_adaptation")
        if code == "NO_ADS_OR_IAP":
            recommendation = "继续下载安装，启动检查后自动适配；不自动加黑"
        elif decision is True:
            recommendation = "继续下载安装和适配"
        elif code in {"IAP_ONLY", "JAPANESE_PACKAGE"}:
            recommendation = "加黑并跳过，不下载、不适配"
        elif code == "ALL_NETWORK_NO_PACKAGE":
            recommendation = "Google Play 无法下载且 APKCombo 无可用包，暂不适配"
        elif code == "APKCOMBO_AVAILABLE":
            recommendation = "按所选第三方下载策略获取包体，再继续检查和适配"
        elif code == "THIRD_PARTY_DOWNLOAD":
            recommendation = "按所选第三方下载策略下载安装，验收通过后继续适配"
        elif code == "APKCOMBO_CHECK_FAILED":
            recommendation = "APKCombo 自动核验无明确结果，需要人工确认"
        elif code == "GOOGLE_NO_PACKAGE":
            recommendation = "Google Play 无包，等待 APKCombo 核验"
        elif decision is False:
            recommendation = "跳过当前任务"
        else:
            recommendation = "等待页面加载后重试，暂不自动加黑"

        lines = [
            f"包名：{result.get('package_name') or '未识别'}",
            f"结论：{result.get('title', '')}",
            f"建议：{recommendation}",
            f"识别方式：{result.get('source') or '未取得页面信息'}",
            "",
            result.get("detail", ""),
        ]
        evidence = result.get("evidence", [])
        if evidence:
            lines.extend(["", "判断依据："])
            lines.extend(f"- {item}" for item in evidence)
        install_result = result.get("install_result") or {}
        if install_result:
            lines.extend([
                "",
                "自动下载：",
                f"- 状态：{install_result.get('code', '')}",
                f"- 结果：{install_result.get('message', '')}",
            ])
        launch_result = result.get("launch_result") or {}
        if launch_result:
            lines.extend([
                "",
                "启动预检：",
                f"- 状态：{launch_result.get('code', '')}",
                f"- 结果：{launch_result.get('message', '')}",
            ])
            if launch_result.get("rule_id"):
                lines.append(
                    f"- 规则判定：{launch_result.get('rule_id')}"
                    f" / {launch_result.get('reason', '')}"
                )
            if launch_result.get("root_cause"):
                lines.append(f"- 根因：{launch_result.get('root_cause')}")
            if launch_result.get("resource_detail"):
                lines.append(f"- 资源详情：{launch_result.get('resource_detail')}")
            if launch_result.get("summary"):
                lines.extend(["- 崩溃摘要：", launch_result["summary"]])
        backend_blacklist = result.get("backend_blacklist") or {}
        if backend_blacklist:
            lines.extend([
                "",
                "后台提交：",
                f"- 状态：{backend_blacklist.get('code', '')}",
                f"- 结果：{backend_blacklist.get('message', '')}",
            ])
        visible_texts = result.get("visible_texts", [])
        if visible_texts:
            lines.extend(["", "页面识别文字："])
            lines.extend(f"- {item}" for item in visible_texts)

        self.precheck_output.configure(state=tk.NORMAL)
        self.precheck_output.delete("1.0", tk.END)
        self.precheck_output.insert("1.0", "\n".join(lines))
        self.precheck_output.configure(state=tk.DISABLED)
        if backend_blacklist and not backend_blacklist.get("ok"):
            self._precheck_status.config(text="预检完成，但后台提交失败", foreground="#ef5350")
        elif backend_blacklist.get("ok"):
            self._precheck_status.config(text="预检完成，后台提交及缓存刷新成功", foreground="#2e7d32")
        else:
            self._precheck_status.config(text="预检完成", foreground=colors.get(code, "#616161"))

    def _on_start_precheck(self):
        if self._precheck_running:
            return
        value = self.precheck_input.get().strip()
        if not value:
            self._precheck_status.config(
                text="请先搜索并定位包名", foreground="#ef5350"
            )
            return
        selected_item_id, selected_task = self._selected_precheck_task()
        package_name = resolve_google_play_package(value)
        if any(
            getattr(task, "package_name", "") == package_name
            and self._precheck_task_is_blacklisted(item_id, task)
            for item_id, task in self._precheck_tasks.items()
        ):
            self._precheck_status.config(text="该包已加黑，跳过重复检查；后台提交异常不改变加黑结论", foreground="#ef6c00")
            return
        asana_pat = self.asana_pat_var.get().strip()
        auto_install = self.precheck_auto_install_var.get()
        launch_check = self.precheck_launch_check_var.get()
        try:
            launch_observation = int(
                self.precheck_launch_observation_var.get().strip()
            )
        except ValueError:
            self._precheck_status.config(
                text="启动观察时间必须是整数", foreground="#ef5350"
            )
            return
        if launch_observation < 5 or launch_observation > 120:
            self._precheck_status.config(
                text="启动观察时间需为 5-120 秒", foreground="#ef5350"
            )
            return
        self._precheck_running = True
        self._precheck_start_btn.configure(state=tk.DISABLED)
        self._precheck_status.config(text="正在打开并识别手机页面...", foreground="#ffa726")

        def _run():
            try:
                if not self._wait_for_precheck_resume():
                    return
                self._precheck_ensure_clash_vpn_sync()
                if (
                    selected_task is not None
                    and apkcombo_recovery_candidate(
                        selected_task,
                        str(self.precheck_task_tree.item(selected_item_id, "values")[3]),
                    )
                ):
                    result = third_party_download_result(selected_task.package_name)
                else:
                    result = self._run_precheck_with_unknown_retry(
                        value,
                        on_retry=lambda message: self._safe_after(
                            0,
                            lambda message=message: self._precheck_status.config(
                                text=message,
                                foreground="#1976d2",
                            ),
                        ),
                    )
                self._safe_after(0, self._remember_precheck_blacklist, selected_item_id, result)
                result = self._submit_precheck_blacklist(result)
                if auto_install and (
                    result.get("continue_adaptation") is True
                    or result.get("code") in {
                        "HAS_ADS",
                        "NO_ADS_OR_IAP",
                        "APKCOMBO_AVAILABLE",
                        "APKPURE_AVAILABLE",
                        "THIRD_PARTY_DOWNLOAD",
                    }
                ):
                    if not self._wait_for_precheck_resume():
                        return
                    if selected_item_id:
                        self._safe_after(
                            0, self._set_precheck_task_status, selected_item_id, "准备下载"
                        )
                    result = self._install_after_precheck(result)
                    if launch_check and (result.get("install_result") or {}).get("ok"):
                        if not self._wait_for_precheck_resume():
                            return
                        if selected_item_id:
                            self._safe_after(
                                0,
                                self._set_precheck_task_status,
                                selected_item_id,
                                "启动检查",
                            )
                        result = self._launch_check_after_install(
                            result,
                            launch_observation,
                        )
                comment_error = ""
                if (
                    selected_task is not None
                    and selected_task.gid
                    and selected_task.package_name == result.get("package_name")
                    and result.get("code") not in {"NO_DEVICE", "OPEN_FAILED"}
                    and asana_pat
                ):
                    try:
                        client = build_asana_client(asana_pat)
                        add_precheck_comment_once(
                            client,
                            selected_task.gid,
                            self._comment_result_for_precheck(result),
                        )
                        backend_blacklist = result.get("backend_blacklist") or {}
                        if backend_blacklist and not backend_blacklist.get("ok"):
                            add_automation_comment_once(
                                client,
                                selected_task.gid,
                                backend_blacklist.get(
                                    "code", "PRECHECK_BLACKLIST_SUBMIT_FAILED"
                                ),
                                backend_blacklist.get(
                                    "message", "预检后台标记提交失败，需要人工处理"
                                ),
                            )
                        self._safe_after(
                            0,
                            self._set_precheck_task_status,
                            selected_item_id,
                            self._precheck_task_status_for_result(result),
                        )
                    except Exception as exc:
                        comment_error = str(exc)
                        self._safe_after(
                            0, self._set_precheck_task_status, selected_item_id, "评论失败"
                        )
                self._safe_after(0, self._render_precheck_result, result)
                if comment_error:
                    self._safe_after(
                        0,
                        lambda comment_error=comment_error: self._precheck_status.config(
                            text=f"预检完成，但 Asana 评论失败: {comment_error}",
                            foreground="#ef5350",
                        ),
                    )
            except Exception as exc:
                self._safe_after(
                    0,
                    lambda exc=exc: self._precheck_status.config(
                        text=f"预检失败: {exc}", foreground="#ef5350"
                    ),
                )
            finally:
                self._safe_after(
                    0, lambda: self._precheck_start_btn.configure(state=tk.NORMAL)
                )
                self._safe_after(0, lambda: setattr(self, "_precheck_running", False))

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    # ── 自动化脚本 Tab ────────────────────────────────────────────

    def _build_action_script_tab(self, parent: ttk.Frame):
        pad = {"padx": 10, "pady": 8}

        info_frame = ttk.LabelFrame(parent, text="Delay 规则", padding=10)
        info_frame.pack(fill=tk.X, **pad)
        ttk.Label(
            info_frame,
            text=("粘贴自动化脚本 JSON 后一键调整：首个 delay 固定至少 15000ms，其余 delay 使用下方配置。\n"
                  "当前 taskUUID 为 rec_window_test_snow 时，调整后会清除目标应用数据并推送 test_snow 配置。"),
            foreground="gray",
            justify=tk.LEFT,
            wraplength=760,
        ).pack(anchor=tk.W)
        delay_row = ttk.Frame(info_frame)
        delay_row.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(delay_row, text="其余动作最小 delay:").pack(side=tk.LEFT)
        self.following_action_delay_entry = ttk.Entry(
            delay_row,
            textvariable=self.following_action_delay_var,
            width=8,
        )
        self.following_action_delay_entry.pack(side=tk.LEFT, padx=(6, 4))
        ttk.Label(delay_row, text="秒").pack(side=tk.LEFT)

        script_frame = ttk.LabelFrame(parent, text="自动化脚本", padding=5)
        script_frame.pack(fill=tk.BOTH, expand=True, **pad)

        toolbar = ttk.Frame(script_frame)
        toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(
            toolbar,
            text="调整 delay",
            command=self._on_normalize_action_delays,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            toolbar,
            text="复制结果",
            command=self._on_copy_action_script,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            toolbar,
            text="清空",
            command=self._on_clear_action_script,
        ).pack(side=tk.RIGHT)
        self.action_script_status = ttk.Label(toolbar, text="待粘贴", foreground="gray")
        self.action_script_status.pack(side=tk.LEFT, padx=8)

        self.action_script_text = tk.Text(
            script_frame,
            wrap=tk.NONE,
            font=("Menlo", 11),
            bg="#1e1e1e",
            fg="#d4d4d4",
            insertbackground="white",
            height=24,
        )
        y_scrollbar = ttk.Scrollbar(script_frame, command=self.action_script_text.yview)
        x_scrollbar = ttk.Scrollbar(
            script_frame,
            orient=tk.HORIZONTAL,
            command=self.action_script_text.xview,
        )
        self.action_script_text.configure(
            yscrollcommand=y_scrollbar.set,
            xscrollcommand=x_scrollbar.set,
        )
        self.action_script_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        y_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        x_scrollbar.pack(side=tk.BOTTOM, fill=tk.X)

    # ── ADB 指令 Tab ──────────────────────────────────────────────

    def _build_adb_tab(self, parent: ttk.Frame):
        if self.__dict__.get('manual_replay_status_var') is None:
            self.manual_replay_status_var = tk.StringVar(master=parent, value='广告展示：尚未开始｜Asana：尚未同步')
        pad = {"padx": 10, "pady": 5}

        # --- 配置区域 ---
        config_frame = ttk.LabelFrame(parent, text="配置 (config.json)", padding=10)
        config_frame.pack(fill=tk.X, **pad)

        # 行1: 包名 + appId
        row1 = ttk.Frame(config_frame)
        row1.pack(fill=tk.X, pady=2)
        ttk.Label(row1, text="包名:").pack(side=tk.LEFT)
        self.pkg_entry = ttk.Entry(row1, width=30)
        self.pkg_entry.pack(side=tk.LEFT, padx=5)
        ttk.Label(row1, text="AppId:").pack(side=tk.LEFT, padx=(10, 0))
        self.appid_entry = ttk.Entry(row1, width=30)
        self.appid_entry.pack(side=tk.LEFT, padx=5)

        # 行2: taskUUID 下拉 + 读写按钮
        row2 = ttk.Frame(config_frame)
        row2.pack(fill=tk.X, pady=2)
        ttk.Label(row2, text="taskUUID:").pack(side=tk.LEFT)
        TASK_UUID_OPTIONS = [
            "mediation_test_snow",
            "test_snow",
            "rec_view_test_snow",
            "rec_window_test_snow",
        ]
        self.task_uuid_var = tk.StringVar(value=TASK_UUID_OPTIONS[0])
        self.task_uuid_combo = ttk.Combobox(
            row2, textvariable=self.task_uuid_var, values=TASK_UUID_OPTIONS,
            state="readonly", width=24,
        )
        self.task_uuid_combo.pack(side=tk.LEFT, padx=5)
        ttk.Button(row2, text="读取配置", command=self._on_load_config).pack(side=tk.RIGHT, padx=2)
        ttk.Button(row2, text="写入配置", command=self._on_save_config).pack(side=tk.RIGHT, padx=2)

        # 行3: Config 路径
        row3 = ttk.Frame(config_frame)
        row3.pack(fill=tk.X, pady=2)
        ttk.Label(row3, text="Config:").pack(side=tk.LEFT)
        self.config_entry = ttk.Entry(row3, textvariable=self.config_path_var)
        self.config_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Button(row3, text="选择", command=self._on_browse_config).pack(side=tk.LEFT)

        # 行4: 工作目录
        row4 = ttk.Frame(config_frame)
        row4.pack(fill=tk.X, pady=2)
        ttk.Label(row4, text="工作目录:").pack(side=tk.LEFT)
        self.work_dir_entry = ttk.Entry(row4, textvariable=self.work_dir_var)
        self.work_dir_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Button(row4, text="cd 到此目录", command=self._on_cd_work_dir).pack(side=tk.LEFT)
        ttk.Button(row4, text="选择", command=self._on_browse_work_dir).pack(side=tk.LEFT)

        # 行5: UID 显示
        row5 = ttk.Frame(config_frame)
        row5.pack(fill=tk.X, pady=2)
        ttk.Label(row5, text="应用 UID:").pack(side=tk.LEFT)
        self.uid_var = tk.StringVar(value="(未获取)")
        self.uid_label = ttk.Label(row5, textvariable=self.uid_var, foreground="gray")
        self.uid_label.pack(side=tk.LEFT, padx=5)
        ttk.Label(row5, text="应用位数:").pack(side=tk.LEFT, padx=(18, 0))
        self.app_bitness_var = tk.StringVar(value="(未检测)")
        self.app_bitness_label = ttk.Label(
            row5,
            textvariable=self.app_bitness_var,
            foreground="gray",
        )
        self.app_bitness_label.pack(side=tk.LEFT, padx=5)

        # --- 操作按钮 ---
        action_frame = ttk.LabelFrame(parent, text="操作指令", padding=10)
        action_frame.pack(fill=tk.X, **pad)

        # 第一行：4 个按钮
        btn_row1 = ttk.Frame(action_frame)
        btn_row1.pack(fill=tk.X, pady=2)
        for text, cmd in [
            ("推送 Config", self._on_push_config),
            ("执行 zygote_build", self._on_zygote_build),
            ("获取应用 UID", self._on_get_uid),
            ("检测应用位数", self._on_get_app_bitness),
            ("清除应用数据并停止", self._on_clear_cache),
        ]:
            b = ttk.Button(btn_row1, text=text, command=cmd)
            b.pack(side=tk.LEFT, padx=2)
            self._op_buttons.append(b)

        # 第二行：3 个按钮
        btn_row2 = ttk.Frame(action_frame)
        btn_row2.pack(fill=tk.X, pady=2)
        for text, cmd in [
            ("强制停止", self._on_force_stop),
            ("打开应用", self._on_open_app),
            ("清除 Play Store 数据", self._on_clear_play_store),
            ("修复 zygotehole 权限", self._on_fix_zygotehole_permissions),
            ("取消当前游戏注入", self._on_cancel_zygotehole_injection),
        ]:
            b = ttk.Button(btn_row2, text=text, command=cmd)
            b.pack(side=tk.LEFT, padx=2)
            self._op_buttons.append(b)

        stop_row = ttk.Frame(action_frame)
        stop_row.pack(fill=tk.X, pady=(6, 2))
        self._stop_command_btn = ttk.Button(
            stop_row, text="停止当前命令", command=self._on_stop_current_command
        )
        self._stop_command_btn.pack(side=tk.LEFT, padx=2)
        self._stop_command_btn.configure(state=tk.DISABLED)

        # --- Logcat 区域 ---
        logcat_frame = ttk.LabelFrame(parent, text="Logcat 实时监听", padding=10)
        logcat_frame.pack(fill=tk.X, **pad)

        # 按 UID 过滤（醒目独立按钮）
        uid_filter_row = ttk.Frame(logcat_frame)
        uid_filter_row.pack(fill=tk.X, pady=(0, 6))
        self._uid_filter_btn = ttk.Button(
            uid_filter_row, text="按 UID 过滤 ZGSDK.AutoDetector",
            command=self._on_uid_filter_logcat
        )
        self._uid_filter_btn.pack(side=tk.LEFT, padx=2)
        self._stop_logcat_btn = ttk.Button(
            uid_filter_row, text="停止监听", command=self._on_stop_logcat
        )
        self._stop_logcat_btn.pack(side=tk.LEFT, padx=2)
        self.monitor_label = ttk.Label(uid_filter_row, text="当前未监听", foreground="gray")
        self.monitor_label.pack(side=tk.LEFT, padx=10)
        ttk.Label(logcat_frame, text="聚合回放自动核对真实展示并同步结果；参数识别不代表广告已展示。",
                  foreground="#616161").pack(anchor=tk.W, pady=(0, 4))

        # 崩溃日志按钮（独立一行，醒目，不需要 UID）
        crash_row = ttk.Frame(logcat_frame)
        crash_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(
            crash_row, text="Java 崩溃",
            command=lambda: self._on_start_logcat_no_uid("AndroidRuntime")
        ).pack(side=tk.LEFT, padx=2)
        ttk.Button(
            crash_row, text="Native 崩溃",
            command=lambda: self._on_start_logcat_no_uid("Fatal signal")
        ).pack(side=tk.LEFT, padx=2)
        ttk.Label(crash_row, text="← 游戏闪退后点这里输出崩溃堆栈", foreground="#81c784").pack(side=tk.LEFT, padx=8)

        # 字段提取按钮
        extract_row = ttk.Frame(logcat_frame)
        extract_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(
            extract_row, text="🔍 提取聚合参数",
            command=self._on_extract_fields
        ).pack(side=tk.LEFT, padx=2)
        self._replay_retry_sync_btn = ttk.Button(extract_row, text='重试同步', state=tk.DISABLED,
                                               command=self._on_retry_replay_sync)
        more = ttk.Menubutton(extract_row, text='更多操作')
        menu = tk.Menu(more, tearoff=False)
        menu.add_command(label='重新核对当前日志', command=lambda: self._on_verify_adb_replay(sync=True))
        menu.add_command(label='重试当前任务同步', command=lambda: self._on_retry_replay_sync(load_current=True))
        menu.add_command(label='停止当前回放核验', command=self._stop_manual_replay_watch)
        more.configure(menu=menu)
        more.pack(side=tk.LEFT, padx=2)
        ttk.Label(extract_row, text='手动打开应用后自动核验；重试同步不会重新播放广告',
                  foreground='#616161').pack(side=tk.LEFT, padx=8)
        ttk.Label(logcat_frame, textvariable=self.manual_replay_status_var,
                  wraplength=980).pack(anchor=tk.W)

        # --- 输出控制台 ---
        output_frame = ttk.LabelFrame(parent, text="ADB 控制台", padding=5)
        output_frame.pack(fill=tk.BOTH, expand=True, **pad)

        output_toolbar = ttk.Frame(output_frame)
        output_toolbar.pack(fill=tk.X, pady=(0, 2))
        ttk.Button(output_toolbar, text="清空", command=self._on_clear_output).pack(side=tk.RIGHT)

        self.output_text = tk.Text(
            output_frame, wrap=tk.WORD, state=tk.DISABLED,
            font=("Menlo", 11), bg="#1e1e1e", fg="#d4d4d4",
            insertbackground="white", height=14,
        )
        scrollbar = ttk.Scrollbar(output_frame, command=self.output_text.yview)
        self.output_text.configure(yscrollcommand=scrollbar.set)
        self.output_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # 配置语法高亮 tag
        self.output_text.tag_config("cmd", foreground="#6acbff")
        self.output_text.tag_config("done", foreground="#81c784")
        self.output_text.tag_config("error", foreground="#ef5350")
        self.output_text.tag_config("logline", foreground="#d4d4d4")

    # ── 数据同步 Tab ──────────────────────────────────────────────

    def _build_sync_tab(self, parent: ttk.Frame):
        pad = {"padx": 10, "pady": 5}

        outer = ttk.Frame(parent)
        outer.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(outer, highlightthickness=0)
        sync_scrollbar = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=sync_scrollbar.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sync_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        content = ttk.Frame(canvas)
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")

        def _on_content_configure(_event):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def _on_canvas_configure(event):
            canvas.itemconfigure(window_id, width=event.width)

        def _on_mousewheel(event):
            if event.delta:
                canvas.yview_scroll(int(-event.delta / 120), "units")
            elif getattr(event, "num", None) == 4:
                canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                canvas.yview_scroll(1, "units")

        content.bind("<Configure>", _on_content_configure)
        canvas.bind("<Configure>", _on_canvas_configure)
        def _bind_scroll_events(_event):
            canvas.bind_all("<MouseWheel>", _on_mousewheel)
            canvas.bind_all("<Button-4>", _on_mousewheel)
            canvas.bind_all("<Button-5>", _on_mousewheel)

        def _unbind_scroll_events(_event):
            canvas.unbind_all("<MouseWheel>")
            canvas.unbind_all("<Button-4>")
            canvas.unbind_all("<Button-5>")

        canvas.bind("<Enter>", _bind_scroll_events)
        canvas.bind("<Leave>", _unbind_scroll_events)

        # --- 凭证配置 ---
        cfg_frame = ttk.LabelFrame(content, text="API 凭证与目标", padding=10)
        cfg_frame.pack(fill=tk.X, **pad)

        rows = [
            (
                "Sheet ID",
                self.sheet_id_var,
                None,
                "Google 表格 URL 中 /spreadsheets/d/ 后面的长字符串。",
            ),
            (
                "Sheet 名称",
                self.sheet_name_var,
                None,
                "表格底部的工作表标签名，例如 26年5-6月，需完全一致。",
            ),
            (
                "Asana 项目 GID",
                self.project_gid_var,
                None,
                "Asana 项目 URL 里的项目数字 ID，决定任务同步到哪个项目。",
            ),
            (
                "Asana PAT",
                self.asana_pat_var,
                None,
                "Asana Personal Access Token，用于调用 Asana API，请当作密码保管。",
            ),
            (
                "SA 密钥文件",
                self.sa_file_var,
                self._on_browse_sa_file,
                "Google Service Account 的 JSON 密钥文件，需有该 Sheet 的读写权限。",
            ),
            (
                "代理地址",
                self.proxy_url_var,
                None,
                "访问 Google Sheets API 的本机 HTTP 代理；不需要代理可留空。",
            ),
        ]
        for label, var, browse_cmd, help_text in rows:
            row_frame = ttk.Frame(cfg_frame)
            row_frame.pack(fill=tk.X, pady=4)
            ttk.Label(row_frame, text=label + ":", width=15, anchor=tk.E).pack(
                side=tk.LEFT, anchor=tk.N
            )

            field_frame = ttk.Frame(row_frame)
            field_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)

            entry_row = ttk.Frame(field_frame)
            entry_row.pack(fill=tk.X)
            entry = ttk.Entry(entry_row, textvariable=var)
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            if browse_cmd:
                ttk.Button(entry_row, text="选择", command=browse_cmd).pack(
                    side=tk.LEFT, padx=(8, 0)
                )

            ttk.Label(
                field_frame,
                text=help_text,
                foreground="gray",
                wraplength=640,
                justify=tk.LEFT,
            ).pack(fill=tk.X, pady=(2, 0))

        parent_url_row = ttk.Frame(cfg_frame)
        parent_url_row.pack(fill=tk.X, pady=4)
        ttk.Label(
            parent_url_row, text="父任务地址:", width=15, anchor=tk.E
        ).pack(side=tk.LEFT, anchor=tk.N)
        parent_url_field = ttk.Frame(parent_url_row)
        parent_url_field.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        parent_url_entry_row = ttk.Frame(parent_url_field)
        parent_url_entry_row.pack(fill=tk.X)
        self.parent_task_url_entry = ttk.Entry(
            parent_url_entry_row, textvariable=self.parent_task_url_var
        )
        self.parent_task_url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.parent_task_fill_btn = ttk.Button(
            parent_url_entry_row,
            text="解析填充",
            command=self._on_fill_parent_task_gid_from_url,
        )
        self.parent_task_fill_btn.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(
            parent_url_field,
            text="粘贴 Asana 任务地址，自动识别任务 GID；不会误取末尾的 story 评论 GID。",
            foreground="gray",
            wraplength=640,
            justify=tk.LEFT,
        ).pack(fill=tk.X, pady=(2, 0))

        parent_gid_row = ttk.Frame(cfg_frame)
        parent_gid_row.pack(fill=tk.X, pady=4)
        ttk.Label(
            parent_gid_row, text="父任务 GID:", width=15, anchor=tk.E
        ).pack(side=tk.LEFT, anchor=tk.N)
        parent_gid_field = ttk.Frame(parent_gid_row)
        parent_gid_field.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Entry(parent_gid_field, textvariable=self.parent_task_gid_var).pack(fill=tk.X)
        ttk.Checkbutton(parent_gid_field, text="使用指定父任务（同步前校验日期范围）",
                        variable=self.use_configured_parent_var).pack(anchor=tk.W)
        self.parent_task_url_status_label = ttk.Label(
            parent_gid_field,
            text="未勾选时优先使用覆盖当天且日期范围最窄的父任务。勾选后仅使用指定 GID，并校验日期。",
            foreground="gray",
            wraplength=640,
            justify=tk.LEFT,
        )
        self.parent_task_url_status_label.pack(fill=tk.X, pady=(2, 0))

        # --- CP 后台数据源 ---
        source_frame = ttk.LabelFrame(content, text="前置数据源（CP 后台 → Google Sheet）", padding=10)
        source_frame.pack(fill=tk.X, **pad)

        source_rows = [
            (
                "接口地址",
                self.cp_adapt_api_url_var,
                "CP 后台列表接口，默认读取待适配 CP 信息表。",
            ),
            (
                "X-Token",
                self.cp_adapt_x_token_var,
                "从浏览器开发者工具或 HAR 请求头复制；登录过期后需要更新。",
            ),
            (
                "固定 token",
                self.cp_adapt_token_var,
                "后台接口固定 token 请求头，通常无需修改。",
            ),
            (
                "适配人员",
                self.cp_adapt_assign_var,
                "筛选目标适配人，默认 rain。",
            ),
        ]
        for label, var, help_text in source_rows:
            row_frame = ttk.Frame(source_frame)
            row_frame.pack(fill=tk.X, pady=4)
            ttk.Label(row_frame, text=label + ":", width=15, anchor=tk.E).pack(
                side=tk.LEFT, anchor=tk.N
            )
            field_frame = ttk.Frame(row_frame)
            field_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
            ttk.Entry(field_frame, textvariable=var).pack(fill=tk.X)
            ttk.Label(
                field_frame,
                text=help_text,
                foreground="gray",
                wraplength=640,
                justify=tk.LEFT,
            ).pack(fill=tk.X, pady=(2, 0))

        # --- 操作按钮 ---
        action_frame = ttk.LabelFrame(content, text="操作", padding=10)
        action_frame.pack(fill=tk.X, **pad)

        btn_row = ttk.Frame(action_frame)
        btn_row.pack()
        self._prefill_sync_btn = ttk.Button(
            btn_row, text="⬇ 写入 Sheet 并同步", command=self._on_start_prefill_and_sync
        )
        if self._asana_write_enabled:
            self._prefill_sync_btn.pack(side=tk.LEFT, padx=3)
        self._sync_btn = ttk.Button(
            btn_row, text="🔄 仅同步 Asana", command=self._on_start_sync
        )
        if self._asana_write_enabled:
            self._sync_btn.pack(side=tk.LEFT, padx=3)
        self._cp_candidate_btn = None
        if self._cp_candidate_enabled:
            self._cp_candidate_btn = ttk.Button(
                btn_row,
                text="候选筛选",
                command=self._on_preview_cp_candidates,
            )
            self._cp_candidate_btn.pack(side=tk.LEFT, padx=3)
        self._sync_status = ttk.Label(btn_row, text="就绪", foreground="gray")
        self._sync_status.pack(side=tk.LEFT, padx=10)

        # --- 同步输出 ---
        output_frame = ttk.LabelFrame(content, text="同步输出", padding=5)
        output_frame.pack(fill=tk.BOTH, expand=True, **pad)

        toolbar = ttk.Frame(output_frame)
        toolbar.pack(fill=tk.X, pady=(0, 2))
        ttk.Button(toolbar, text="清空", command=self._on_clear_sync_output).pack(side=tk.RIGHT)

        self.sync_output = tk.Text(
            output_frame, wrap=tk.WORD, state=tk.DISABLED,
            font=("Menlo", 11), bg="#1e1e1e", fg="#d4d4d4",
            insertbackground="white", height=8,
        )
        sync_scrollbar = ttk.Scrollbar(output_frame, command=self.sync_output.yview)
        self.sync_output.configure(yscrollcommand=sync_scrollbar.set)
        self.sync_output.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sync_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # 配置 tag
        self.sync_output.tag_config("cmd", foreground="#6acbff")
        self.sync_output.tag_config("done", foreground="#81c784")
        self.sync_output.tag_config("error", foreground="#ef5350")
        self.sync_output.tag_config("info", foreground="#d4d4d4")

    def _on_browse_sa_file(self):
        path = filedialog.askopenfilename(
            title="选择 Google Service Account JSON 密钥文件",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if path:
            self.sa_file_var.set(path)
            self._save_sync_settings()

    def _on_clear_sync_output(self):
        self.sync_output.configure(state=tk.NORMAL)
        self.sync_output.delete("1.0", tk.END)
        self.sync_output.configure(state=tk.DISABLED)

    def _sync_log(self, text: str, tag: str = "info"):
        """向同步输出区追加一行日志。"""
        self.sync_output.configure(state=tk.NORMAL)
        self.sync_output.insert(tk.END, text + "\n", tag)
        self.sync_output.see(tk.END)
        self.sync_output.configure(state=tk.DISABLED)

    def _on_preview_cp_candidates(self):
        """Load unassigned CP records and open a user-confirmed score preview."""
        if not private_feature_enabled("cp_candidate_assignment"):
            self._sync_status.config(text="当前设备未启用此功能", foreground="#ef5350")
            return
        if self._cp_candidate_running:
            self._sync_status.config(text="候选数据正在读取", foreground="#ffa726")
            return
        api_url = self.cp_adapt_api_url_var.get().strip()
        x_token = self.cp_adapt_x_token_var.get().strip()
        token = self.cp_adapt_token_var.get().strip()
        sheet_id = self.sheet_id_var.get().strip()
        sheet_name = self.sheet_name_var.get().strip()
        sa_file = self.sa_file_var.get().strip()
        proxy_url = self.proxy_url_var.get().strip()
        if not api_url or not x_token or not token:
            self._sync_log("请先填写 CP 后台接口、X-Token 和固定 token", "error")
            self._sync_status.config(text="后台凭证不完整", foreground="#ef5350")
            return
        self._save_sync_settings()
        self._cp_candidate_running = True
        if self._cp_candidate_btn is not None:
            self._cp_candidate_btn.configure(state=tk.DISABLED)
        self._sync_status.config(text="正在读取候选...", foreground="#ffa726")

        def _run():
            try:
                historical_profile = None
                if sheet_id and sheet_name and sa_file and os.path.isfile(sa_file):
                    try:
                        gs_service = _build_gs_service(
                            sa_file=sa_file,
                            proxy_url=proxy_url or None,
                        )
                        all_sheet_names = get_spreadsheet_sheet_names(
                            gs_service, sheet_id
                        )
                        historical_sheet_names = [
                            name
                            for name in all_sheet_names
                            if re.fullmatch(r"\d{2}年(?:\d+-\d+月)?", name)
                        ]
                        if not historical_sheet_names:
                            historical_sheet_names = [sheet_name]
                        historical_sheets = [
                            get_sheet_data(
                                gs_service,
                                sheet_id,
                                f"{quote_sheet_name(name)}!A:AZ",
                            )
                            for name in historical_sheet_names
                        ]
                        historical_profile = (
                            build_historical_success_profile_from_sheets(
                                historical_sheets,
                                assignees=("rain", "snow"),
                            )
                        )
                        sample_count = int(
                            (historical_profile.get("__overall__") or {}).get(
                                "total", 0
                            )
                        )

                        def _log_historical_profile(
                            names=len(historical_sheet_names),
                            samples=sample_count,
                        ):
                            self._sync_log(
                                f"候选评分已读取 {names} 张历史表，"
                                f"rain+snow 去重有效样本 {samples} 条",
                                "success",
                            )

                        self._safe_after(
                            0,
                            _log_historical_profile,
                        )
                    except Exception as exc:
                        self._safe_after(
                            0,
                            lambda exc=exc: self._sync_log(
                                f"历史评分读取失败，已退回内置基准: {exc}",
                                "error",
                            ),
                        )
                result = load_cp_assignment_candidates(
                    api_url=api_url,
                    x_token=x_token,
                    token=token,
                    historical_profile=historical_profile,
                )
                self._safe_after(
                    0,
                    lambda result=result: self._show_cp_candidate_dialog(
                        result,
                        api_url=api_url,
                        x_token=x_token,
                        token=token,
                    ),
                )
            except Exception as exc:
                self._safe_after(
                    0,
                    lambda exc=exc: self._sync_log(
                        f"读取候选失败: {exc}", "error"
                    ),
                )
                self._safe_after(
                    0,
                    lambda: self._sync_status.config(
                        text="候选读取失败", foreground="#ef5350"
                    ),
                )
            finally:
                self._safe_after(0, self._finish_cp_candidate_operation)

        threading.Thread(target=_run, daemon=True).start()

    def _finish_cp_candidate_operation(self):
        self._cp_candidate_running = False
        if (
            self._cp_candidate_btn is not None
            and self._cp_candidate_btn.winfo_exists()
        ):
            self._cp_candidate_btn.configure(state=tk.NORMAL)

    def _show_cp_candidate_dialog(
        self,
        result: dict,
        *,
        api_url: str,
        x_token: str,
        token: str,
    ):
        candidates = list(result.get("candidates") or [])
        self._cp_candidate_preview = candidates
        self._sync_status.config(
            text=(
                f"未分配 {result.get('unassigned_count', 0)} 条，"
                f"高优先级 {result.get('high_priority_count', 0)} 条，"
                f"推荐候选 {result.get('recommended_count', 0)} 条，"
                f"预检候选 {result.get('quick_black_count', 0)} 条"
            ),
            foreground="#81c784",
        )
        self._sync_log(
            f"候选筛选：后台可见 {result.get('visible_count', 0)} 条，"
            f"未分配 {result.get('unassigned_count', 0)} 条，"
            f"高优先级 {result.get('high_priority_count', 0)} 条，"
            f"推荐候选 {result.get('recommended_count', 0)} 条，"
            f"预检候选 {result.get('quick_black_count', 0)} 条，"
            f"默认勾选 {result.get('default_selected_count', 0)} 条，"
            f"排除信息不完整 {result.get('excluded_incomplete_count', 0)} 条，"
            f"历史有效样本 {result.get('historical_sample_count', 0)} 条",
            "done",
        )

        dialog = tk.Toplevel(self.root)
        dialog.title("候选预览与分配")
        dialog.geometry("1280x590")
        dialog.transient(self.root)

        ttk.Label(
            dialog,
            text=(
                "评分只用于调整队列优先级，不代表最终一定适配成功。"
                "候选会先按后台 CP 优先级（高、中、低）排列，"
                "优先使用当前 Sheet 中 Snow 已处理数据动态计算；"
                "同时默认勾选应用内广告为 NO 的预检候选。"
                "游戏名称/大分类均空且付费、广告均为 NO 的记录会被排除。"
                "提交前可自由增删。"
            ),
            foreground="gray",
            wraplength=1020,
            justify=tk.LEFT,
        ).pack(fill=tk.X, padx=12, pady=(12, 8))

        filter_row = ttk.Frame(dialog)
        filter_row.pack(fill=tk.X, padx=12, pady=(0, 8))
        ttk.Label(filter_row, text="CP 优先级").pack(side=tk.LEFT, padx=(0, 6))
        priority_filter = ttk.Combobox(
            filter_row, values=("全部", *CP_PRIORITY_RANK, "未标注"),
            state="readonly", width=8,
        )
        priority_filter.current(0)
        priority_filter.pack(side=tk.LEFT)
        filter_status = ttk.Label(filter_row)
        filter_status.pack(side=tk.LEFT, padx=8)

        table_frame = ttk.Frame(dialog)
        table_frame.pack(fill=tk.BOTH, expand=True, padx=12)
        columns = (
            "selected", "priority", "group", "score", "package", "signals",
            "category", "reason",
        )
        tree = ttk.Treeview(table_frame, columns=columns, show="headings")
        headings = {
            "selected": "选择",
            "priority": "CP优先级",
            "group": "筛选分组",
            "score": "预计成功率",
            "package": "包名",
            "signals": "付费/广告",
            "category": "类型",
            "reason": "判断依据",
        }
        widths = {
            "selected": 55, "priority": 75, "group": 125, "score": 90,
            "package": 250, "signals": 95, "category": 95, "reason": 420,
        }
        for column in columns:
            tree.heading(column, text=headings[column])
            tree.column(column, width=widths[column], anchor=tk.W)
        selected: set[str] = set()
        row_priorities: dict[str, str] = {}
        for index, item in enumerate(candidates):
            iid = str(index)
            row_priorities[iid] = item.get("priority") or "未标注"
            if item.get("default_selected"):
                selected.add(iid)
            tree.insert(
                "",
                tk.END,
                iid=iid,
                values=(
                    "☑" if iid in selected else "☐",
                    row_priorities[iid],
                    {"高概率": "推荐候选", "高概率+加黑候选": "推荐/预检候选",
                     "低概率/加黑候选": "预检候选"}.get(
                        item.get("selection_group", ""), item.get("selection_group", "")),
                    f"{item.get('score', 0)}%",
                    item.get("package_name", ""),
                    ("付费YES" if item.get("has_iap") else "付费NO")
                    + "/"
                    + ("广告YES" if item.get("has_ads") else "广告NO"),
                    item.get("category", ""),
                    item.get("reason", ""),
                ),
            )
        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        def _paint(iid: str):
            values = list(tree.item(iid, "values"))
            values[0] = "☑" if iid in selected else "☐"
            tree.item(iid, values=values)

        selected_count_var = tk.StringVar()

        def _update_selected_count():
            count = len(selected)
            count_text = f"当前已勾选 {count} / {len(candidates)} 个 CP"
            hidden_count = len(selected.difference(tree.get_children()))
            if hidden_count:
                count_text += f"（{hidden_count} 个在当前筛选中隐藏）"
            selected_count_var.set(count_text)
            submit_btn.configure(text=f"将勾选的 {count} 个 CP 分配为 rain")

        def _filter_priority(_event):
            priority = priority_filter.get()
            visible = [iid for iid, value in row_priorities.items()
                       if priority == "全部" or value == priority]
            tree.focus("")
            tree.set_children("", *visible)
            tree.yview_moveto(0)
            filter_status.configure(
                text=f"显示 {len(visible)} 个 CP" if visible else "当前优先级无候选包体"
            )
            _update_selected_count()

        priority_filter.bind("<<ComboboxSelected>>", _filter_priority)

        def _toggle(event=None):
            iid = (
                tree.identify_row(event.y)
                if event is not None and getattr(event, "num", None) == 1
                else tree.focus()
            )
            if not iid:
                return
            if iid in selected:
                selected.remove(iid)
            else:
                selected.add(iid)
            _paint(iid)
            _update_selected_count()

        tree.bind("<ButtonRelease-1>", _toggle)
        tree.bind("<space>", _toggle)

        button_row = ttk.Frame(dialog)
        button_row.pack(fill=tk.X, padx=12, pady=12)

        def _select_recommended():
            selected.clear()
            selected.update(
                str(index)
                for index, item in enumerate(candidates)
                if item.get("default_selected")
            )
            for iid in row_priorities:
                _paint(iid)
            _update_selected_count()

        def _clear_selection():
            selected.clear()
            for iid in row_priorities:
                _paint(iid)
            _update_selected_count()

        ttk.Button(button_row, text="恢复默认勾选", command=_select_recommended).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(button_row, text="清空选择", command=_clear_selection).pack(
            side=tk.LEFT
        )
        ttk.Label(
            button_row,
            textvariable=selected_count_var,
            foreground="#1976d2",
        ).pack(side=tk.LEFT, padx=16)
        ttk.Button(button_row, text="关闭", command=dialog.destroy).pack(side=tk.RIGHT)
        submit_btn = ttk.Button(button_row, text="将勾选项分配为 rain")
        submit_btn.pack(side=tk.RIGHT, padx=8)
        _update_selected_count()

        def _submit():
            packages = [
                candidates[int(iid)]["package_name"]
                for iid in sorted(selected, key=int)
            ]
            if not packages:
                messagebox.showwarning("未选择", "请至少勾选一个包体", parent=dialog)
                return
            if not messagebox.askyesno(
                "确认分配",
                f"确定把 {len(packages)} 个包体分配给 rain 吗？",
                parent=dialog,
            ):
                return
            submit_btn.configure(state=tk.DISABLED)
            self._sync_status.config(text="正在批量分配 rain...", foreground="#ffa726")

            def _assign():
                result = assign_cp_candidates(
                    packages,
                    api_url=api_url,
                    x_token=x_token,
                    token=token,
                    assignee="rain",
                    user_name="rain",
                )
                self._safe_after(0, lambda result=result: _finish(result))

            threading.Thread(target=_assign, daemon=True).start()

        def _finish(assign_result: dict):
            for item in assign_result.get("results") or []:
                if item.get("ok"):
                    self._sync_log(
                        f"✓ {item.get('package_name')} 已分配给 rain", "done"
                    )
                else:
                    self._sync_log(
                        f"✗ {item.get('package_name')} 分配失败: {item.get('error')}",
                        "error",
                    )
            success_count = int(assign_result.get("success_count") or 0)
            failure_count = int(assign_result.get("failure_count") or 0)
            self._sync_status.config(
                text=f"分配完成：成功 {success_count}，失败 {failure_count}",
                foreground="#81c784" if not failure_count else "#ffa726",
            )
            self._request_prefill_and_sync_after_cp_assignment(success_count)
            if failure_count:
                submit_btn.configure(state=tk.NORMAL)
                messagebox.showwarning(
                    "部分失败",
                    f"成功 {success_count} 条，失败 {failure_count} 条；"
                    "成功项将自动写入 Sheet 并同步，请查看同步输出。",
                    parent=dialog,
                )
            else:
                messagebox.showinfo(
                    "分配完成",
                    f"已将 {success_count} 个包体分配给 rain，并完成后台回读确认；"
                    "接下来将自动写入 Sheet 并同步。",
                    parent=dialog,
                )
                dialog.destroy()

        submit_btn.configure(command=_submit)

    def _request_prefill_and_sync_after_cp_assignment(self, success_count: int) -> bool:
        """Run the full data sync whenever at least one CP assignment succeeds."""
        if int(success_count or 0) <= 0:
            return False
        if not private_feature_enabled("asana_write"):
            self._sync_log(
                "CP 筛选已有成功项，但当前版本未启用 Asana 自动写入权限。",
                "info",
            )
            return False
        if self._sync_running:
            self._cp_candidate_sync_pending = True
            self._sync_log(
                "CP 筛选已有成功项；当前同步结束后将自动写入 Sheet 并同步。",
                "info",
            )
            return False
        self._sync_log(
            f"CP 筛选成功 {int(success_count)} 个，自动执行写入 Sheet 并同步。",
            "done",
        )
        self._on_start_prefill_and_sync()
        return True

    def _finish_sync_operation(self):
        """Restore sync controls and drain a CP-triggered pending full sync."""
        self._sync_btn.configure(state=tk.NORMAL)
        self._prefill_sync_btn.configure(state=tk.NORMAL)
        self._sync_running = False
        if not getattr(self, "_cp_candidate_sync_pending", False):
            return
        self._cp_candidate_sync_pending = False
        self._sync_log(
            "开始执行筛选成功后排队的写入 Sheet 并同步。",
            "done",
        )
        self._on_start_prefill_and_sync()

    def _on_start_sync(self):
        """在后台线程中执行 Google Sheets → Asana 单向同步。"""
        if not private_feature_enabled("asana_write"):
            self._sync_status.config(
                text="当前版本未启用 Asana 自动写入权限",
                foreground="#ef5350",
            )
            return False
        if self._sync_running:
            self._sync_status.config(text="同步已在运行中", foreground="#ef5350")
            return

        # 读取配置
        sheet_id      = self.sheet_id_var.get().strip()
        sheet_name    = self.sheet_name_var.get().strip()
        project_gid   = self.project_gid_var.get().strip()
        asana_pat     = self.asana_pat_var.get().strip()
        sa_file       = self.sa_file_var.get().strip()
        proxy_url     = self.proxy_url_var.get().strip()
        parent_gid    = self.parent_task_gid_var.get().strip()
        preferred_parent_gid = parent_gid if self.use_configured_parent_var.get() else ""
        self._save_sync_settings()

        # 基本校验
        missing = []
        if self.use_configured_parent_var.get() and not parent_gid: missing.append("指定父任务 GID")
        if not sheet_id: missing.append("Sheet ID")
        if not project_gid: missing.append("Asana 项目 GID")
        if not asana_pat: missing.append("Asana PAT")
        if not sa_file: missing.append("SA 密钥文件")
        if missing:
            self._sync_log(f"配置缺失: {', '.join(missing)}", "error")
            self._sync_status.config(text="配置不完整", foreground="#ef5350")
            return

        if not os.path.isfile(sa_file):
            self._sync_log(f"SA 密钥文件不存在: {sa_file}", "error")
            self._sync_status.config(text="SA 文件不存在", foreground="#ef5350")
            return

        # 禁用按钮
        self._sync_running = True
        self._sync_btn.configure(state=tk.DISABLED)
        self._prefill_sync_btn.configure(state=tk.DISABLED)
        self._sync_status.config(text="同步中...", foreground="#ffa726")

        def _run():
            import traceback
            try:
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                self._safe_after(0, lambda: self._sync_log("  开始 Google Sheets → Asana 同步", "cmd"))
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet    : {sheet_id} / {sheet_name}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Project  : {project_gid}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  SA 文件  : {sa_file}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  代理     : {proxy_url or '(无)'}", "info"))
                self._safe_after(0, lambda: self._sync_log("", "info"))

                # 1. 构建客户端
                self._safe_after(0, lambda: self._sync_log("[1/3] 初始化认证 ...", "cmd"))
                gs_service, asana_client = build_sync_clients(
                    sa_file=sa_file,
                    asana_pat=asana_pat,
                    proxy_url=proxy_url or None,
                )
                self._safe_after(0, lambda: self._sync_log("  认证通过 ✓", "done"))

                # 2. 执行同步
                self._safe_after(0, lambda: self._sync_log("[2/3] 执行同步 ...", "cmd"))
                result = sync_packages(
                    gs_service=gs_service,
                    asana_client=asana_client,
                    sheet_id=sheet_id,
                    project_gid=project_gid,
                    sheet_name=sheet_name,
                    parent_task_gid=parent_gid or None,
                    preferred_parent_task_gid=preferred_parent_gid,
                )

                # 3. 展示结果
                self._safe_after(0, lambda: self._sync_log("[3/3] 同步结果:", "cmd"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet 匹配日期 : {result['sheet_date']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Asana 区段名称 : {result['section_name']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Asana 区段 GID  : {result['section_gid']}", "info"))
                parent_label = "日期父表（回退）" if result.get("parent_task_fallback") else "日期父表"
                self._safe_after(0, lambda: self._sync_log(
                    f"  {parent_label:<14}: {result['parent_task_name']}",
                    "info" if result.get("parent_task_fallback") else "done",
                ))
                self._safe_after(0, lambda: self._sync_log(f"  父表 GID       : {result['parent_task_gid']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet 筛选包数 : {result['total_packages']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Asana 已有任务 : {result['existing_count']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  昨日任务迁入   : {result.get('migrated_count', 0)}", "done"))
                self._safe_after(0, lambda: self._sync_log(f"  本次新建任务   : {result['new_count']}", "done"))
                self._safe_after(0, lambda: self._sync_log(f"  本次写入描述   : {result['notes_updated_count']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  本次回填链接   : {result['backfilled_count']}", "info"))
                if result.get("backfill_skipped_reason"):
                    self._safe_after(0, lambda: self._sync_log(
                        f"  回填跳过原因   : {result['backfill_skipped_reason']}", "error"
                    ))
                if result["created_gids"]:
                    self._safe_after(0, lambda: self._sync_log(
                        f"  新建任务 GIDs  : {', '.join(result['created_gids'])}", "info"
                    ))
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                if result["new_count"] == 0:
                    self._safe_after(0, lambda: self._sync_log("✓ 幂等：无需新建任务，所有包名已存在。", "done"))
                else:
                    self._safe_after(0, lambda: self._sync_log(
                        f"✓ 同步完成：新建 {result['new_count']} 个任务。", "done"
                    ))
                self._safe_after(0, lambda: self._sync_status.config(
                    text=f"完成 — 新建 {result['new_count']} 个任务", foreground="#81c784"
                ))
            except ImportError as e:
                self._safe_after(0, lambda: self._sync_log(
                    f"缺少依赖: {e}\n请运行: pip install google-auth google-api-python-client asana", "error"
                ))
                self._safe_after(0, lambda: self._sync_status.config(text="缺少依赖", foreground="#ef5350"))
            except Exception as e:
                tb = traceback.format_exc()
                self._safe_after(0, lambda e=e: self._sync_log(f"同步失败: {e}", "error"))
                self._safe_after(0, lambda tb=tb: self._sync_log(tb, "error"))
                self._safe_after(0, lambda: self._sync_status.config(text="同步失败", foreground="#ef5350"))
            finally:
                self._safe_after(0, self._finish_sync_operation)

        threading.Thread(target=_run, daemon=True).start()

    def _on_start_prefill_and_sync(self):
        """先拉取 CP 后台数据写入 Sheet，再执行 Google Sheets → Asana 同步。"""
        if not private_feature_enabled("asana_write"):
            self._sync_status.config(
                text="当前版本未启用 Asana 自动写入权限",
                foreground="#ef5350",
            )
            return False
        if self._sync_running:
            self._sync_status.config(text="同步已在运行中", foreground="#ef5350")
            return

        sheet_id      = self.sheet_id_var.get().strip()
        sheet_name    = self.sheet_name_var.get().strip()
        project_gid   = self.project_gid_var.get().strip()
        asana_pat     = self.asana_pat_var.get().strip()
        sa_file       = self.sa_file_var.get().strip()
        proxy_url     = self.proxy_url_var.get().strip()
        parent_gid    = self.parent_task_gid_var.get().strip()
        preferred_parent_gid = parent_gid if self.use_configured_parent_var.get() else ""
        api_url       = self.cp_adapt_api_url_var.get().strip()
        x_token       = self.cp_adapt_x_token_var.get().strip()
        cp_token      = self.cp_adapt_token_var.get().strip()
        assign        = self.cp_adapt_assign_var.get().strip() or "rain"
        self._save_sync_settings()

        missing = []
        if self.use_configured_parent_var.get() and not parent_gid: missing.append("指定父任务 GID")
        if not sheet_id: missing.append("Sheet ID")
        if not project_gid: missing.append("Asana 项目 GID")
        if not asana_pat: missing.append("Asana PAT")
        if not sa_file: missing.append("SA 密钥文件")
        if not api_url: missing.append("接口地址")
        if not x_token: missing.append("X-Token")
        if not cp_token: missing.append("固定 token")
        if missing:
            self._sync_log(f"配置缺失: {', '.join(missing)}", "error")
            self._sync_status.config(text="配置不完整", foreground="#ef5350")
            return

        if not os.path.isfile(sa_file):
            self._sync_log(f"SA 密钥文件不存在: {sa_file}", "error")
            self._sync_status.config(text="SA 文件不存在", foreground="#ef5350")
            return

        self._sync_running = True
        self._sync_btn.configure(state=tk.DISABLED)
        self._prefill_sync_btn.configure(state=tk.DISABLED)
        self._sync_status.config(text="写入 Sheet 并同步中...", foreground="#ffa726")

        def _run():
            import traceback
            try:
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                self._safe_after(0, lambda: self._sync_log("  开始 CP 后台 → Google Sheets → Asana 同步", "cmd"))
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet    : {sheet_id} / {sheet_name}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Project  : {project_gid}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  CP 接口  : {api_url}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  筛选人员 : {assign}", "info"))
                self._safe_after(0, lambda: self._sync_log("", "info"))

                self._safe_after(0, lambda: self._sync_log("[1/5] 初始化认证 ...", "cmd"))
                gs_service, asana_client = build_sync_clients(
                    sa_file=sa_file,
                    asana_pat=asana_pat,
                    proxy_url=proxy_url or None,
                )
                self._safe_after(0, lambda: self._sync_log("  认证通过 ✓", "done"))

                self._safe_after(0, lambda: self._sync_log("[2/5] 检查 Asana 日期父表 ...", "cmd"))
                sync_date = datetime.now().date()
                if preferred_parent_gid:
                    validated_parent_task = find_matching_adaptation_parent_task(
                        asana_client, sync_date, preferred_parent_gid=preferred_parent_gid)
                else:
                    validated_parent_task = find_matching_adaptation_parent_task(asana_client, sync_date)
                parent_is_fallback = validated_parent_task.end_date < sync_date
                self._safe_after(0, lambda: self._sync_log(
                    (
                        f"  日期父表回退使用 ⚠ {validated_parent_task.name}"
                        if parent_is_fallback
                        else f"  日期父表匹配 ✓ {validated_parent_task.name}"
                    ),
                    "info" if parent_is_fallback else "done",
                ))

                self._safe_after(0, lambda: self._sync_log("[3/5] 拉取 CP 后台并写入 Sheet ...", "cmd"))
                prefill_result = sync_cp_adapt_records_to_sheet(
                    gs_service=gs_service,
                    sheet_id=sheet_id,
                    sheet_name=sheet_name,
                    api_url=api_url,
                    x_token=x_token,
                    token=cp_token,
                    assign=assign,
                )
                self._safe_after(0, lambda: self._sync_log(
                    f"  后台返回 {prefill_result['fetched_count']} / total={prefill_result['reported_total']} 条", "info"
                ))
                self._safe_after(0, lambda: self._sync_log(
                    f"  Sheet 更新 {prefill_result['updated_count']} 行，追加 {prefill_result['appended_count']} 行", "done"
                ))

                self._safe_after(0, lambda: self._sync_log("[4/5] 执行 Asana 同步 ...", "cmd"))
                result = sync_packages(
                    gs_service=gs_service,
                    asana_client=asana_client,
                    sheet_id=sheet_id,
                    project_gid=project_gid,
                    sheet_name=sheet_name,
                    parent_task_gid=parent_gid or None,
                    preferred_parent_task_gid=preferred_parent_gid,
                    notes_by_name=prefill_result.get("notes_by_name") or None,
                    validated_parent_task=validated_parent_task,
                )

                self._safe_after(0, lambda: self._sync_log("[5/5] 同步结果:", "cmd"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet 匹配日期 : {result['sheet_date']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Asana 区段名称 : {result['section_name']}", "info"))
                parent_label = "日期父表（回退）" if result.get("parent_task_fallback") else "日期父表"
                self._safe_after(0, lambda: self._sync_log(
                    f"  {parent_label:<14}: {result['parent_task_name']}",
                    "info" if result.get("parent_task_fallback") else "done",
                ))
                self._safe_after(0, lambda: self._sync_log(f"  父表 GID       : {result['parent_task_gid']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  Sheet 筛选包数 : {result['total_packages']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  昨日任务迁入   : {result.get('migrated_count', 0)}", "done"))
                self._safe_after(0, lambda: self._sync_log(f"  本次新建任务   : {result['new_count']}", "done"))
                self._safe_after(0, lambda: self._sync_log(f"  本次写入描述   : {result['notes_updated_count']}", "info"))
                self._safe_after(0, lambda: self._sync_log(f"  本次回填链接   : {result['backfilled_count']}", "info"))
                self._safe_after(0, lambda: self._sync_log("=" * 50, "cmd"))
                self._safe_after(0, lambda: self._sync_log("✓ 完整链路同步完成。", "done"))
                self._safe_after(0, lambda: self._sync_status.config(
                    text=f"完成 — 写入 {prefill_result['written_count']} 行，新建 {result['new_count']} 个任务",
                    foreground="#81c784",
                ))
            except ImportError as e:
                self._safe_after(0, lambda: self._sync_log(
                    f"缺少依赖: {e}\n请运行: pip install google-auth google-api-python-client asana", "error"
                ))
                self._safe_after(0, lambda: self._sync_status.config(text="缺少依赖", foreground="#ef5350"))
            except Exception as e:
                tb = traceback.format_exc()
                self._safe_after(0, lambda e=e: self._sync_log(f"同步失败: {e}", "error"))
                self._safe_after(0, lambda tb=tb: self._sync_log(tb, "error"))
                self._safe_after(0, lambda: self._sync_status.config(text="同步失败", foreground="#ef5350"))
            finally:
                self._safe_after(0, self._finish_sync_operation)

        threading.Thread(target=_run, daemon=True).start()

    # ── 整体布局 ──────────────────────────────────────────────────

    def _build_ui(self):
        # Reserve the bottom status bar before the expanding notebook. Packing
        # it after the notebook lets a tall tab consume the whole window and
        # leaves the status text clipped even though background jobs update it.
        self.status_label = ttk.Label(
            self.root, text="就绪", relief=tk.SUNKEN, anchor=tk.W, padding=(6, 2)
        )
        self.status_label.pack(side=tk.BOTTOM, fill=tk.X)

        device_row = ttk.Frame(self.root, padding=(10, 5))
        device_row.pack(fill=tk.X)
        ttk.Label(device_row, text='目标设备').pack(side=tk.LEFT)
        self._device_var = tk.StringVar(value='正在读取设备…')
        self._device_combo = ttk.Combobox(device_row, textvariable=self._device_var,
                                         state='readonly', width=64)
        self._device_combo.pack(side=tk.LEFT, padx=8)
        self._device_combo.bind('<<ComboboxSelected>>', self._on_device_selected)
        self._device_refresh_btn = ttk.Button(device_row, text='刷新设备', command=self._refresh_device_choices)
        self._device_refresh_btn.pack(side=tk.LEFT)
        self._device_hint = ttk.Label(device_row, text='默认 Pixel 5')
        self._device_hint.pack(side=tk.LEFT, padx=8)

        notebook = ttk.Notebook(self.root)
        self._main_notebook = notebook
        notebook.pack(fill=tk.BOTH, expand=True)

        apk_tab = ttk.Frame(notebook)
        notebook.add(apk_tab, text="APK 工具")
        self._build_apk_tab(apk_tab)

        precheck_tab = ttk.Frame(notebook)
        notebook.add(precheck_tab, text="页面预检")
        self._build_precheck_tab(precheck_tab)

        adb_tab = ttk.Frame(notebook)
        notebook.add(adb_tab, text="ADB 指令")
        self._build_adb_tab(adb_tab)

        action_script_tab = ttk.Frame(notebook)
        notebook.add(action_script_tab, text="自动化脚本")
        self._build_action_script_tab(action_script_tab)

        automation_tab = ttk.Frame(notebook)
        self._automation_tab = automation_tab
        if self._batch_automation_enabled:
            notebook.add(automation_tab, text="自动化适配")
        self._build_automation_tab(automation_tab)

        summary_tab = ttk.Frame(notebook)
        notebook.add(summary_tab, text="当日总结")
        self._daily_summary_tab = summary_tab
        self._daily_summary_built = False
        notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed, add="+")

        sync_tab = ttk.Frame(notebook)
        notebook.add(sync_tab, text="数据同步")
        self._build_sync_tab(sync_tab)

    def _on_notebook_tab_changed(self, event):
        if self._daily_summary_built:
            return
        notebook = event.widget
        if notebook.select() != str(self._daily_summary_tab):
            return
        self._daily_summary_built = True
        self._build_daily_summary_tab(self._daily_summary_tab)

    # ── 当日总结 Tab ──────────────────────────────────────────────

    def _build_daily_summary_tab(self, parent: ttk.Frame):
        container = ttk.Frame(parent, padding=18)
        container.pack(fill=tk.BOTH, expand=True)

        info = ttk.LabelFrame(container, text="Asana 当日适配总结", padding=12)
        info.pack(fill=tk.X)
        ttk.Label(
            info,
            text=(
                "读取所选日期执行分组中的当日评论，自动归类聚合通过、动作通过、"
                "暂不适配和加黑，也可单独导出 @panda 的问题。"
                "使用“数据同步”页中的项目 GID 与 Asana PAT。"
            ),
            foreground="#757575",
            wraplength=780,
        ).pack(anchor=tk.W)

        toolbar = ttk.Frame(container)
        toolbar.pack(fill=tk.X, pady=(12, 8))
        ttk.Label(toolbar, text="日期：").pack(side=tk.LEFT)
        self._daily_summary_date_entry = ttk.Entry(
            toolbar, textvariable=self.daily_summary_date_var, width=14
        )
        self._daily_summary_date_entry.pack(side=tk.LEFT, padx=(0, 8))
        self._daily_summary_generate_btn = ttk.Button(
            toolbar, text="生成总结", command=self._on_generate_daily_summary
        )
        self._daily_summary_generate_btn.pack(side=tk.LEFT)
        self._daily_panda_issues_btn = ttk.Button(
            toolbar, text="生成 @panda 问题",
            command=lambda: self._on_generate_daily_summary(panda_only=True),
        )
        self._daily_panda_issues_btn.pack(side=tk.LEFT, padx=(8, 0))
        self._daily_summary_copy_btn = ttk.Button(
            toolbar, text="一键复制", state=tk.DISABLED, command=self._copy_daily_summary,
        )
        self._daily_summary_copy_btn.pack(side=tk.LEFT, padx=(8, 0))
        status_row = ttk.Frame(container)
        status_row.pack(fill=tk.X)
        self._daily_summary_status = ttk.Label(
            status_row, text="就绪", foreground="#757575"
        )
        self._daily_summary_status.pack(anchor=tk.W, pady=(0, 8))

        self._daily_summary_result_frame = result_frame = ttk.LabelFrame(container, text="输出预览", padding=8)
        result_frame.pack(fill=tk.BOTH, expand=True)
        self.daily_summary_text = tk.Text(
            result_frame,
            wrap=tk.WORD,
            font=("SF Mono", 11),
            padx=10,
            pady=10,
            state=tk.DISABLED,
        )
        scroll = ttk.Scrollbar(
            result_frame, orient=tk.VERTICAL, command=self.daily_summary_text.yview
        )
        self.daily_summary_text.configure(yscrollcommand=scroll.set)
        self.daily_summary_text.tag_configure("asana_link", foreground="#1565c0", underline=True)
        self.daily_summary_text.tag_bind("asana_link", "<Button-1>", self._open_daily_summary_link)
        self.daily_summary_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.daily_summary_date_var.trace_add("write", self._on_daily_summary_date_changed)

    def _on_daily_summary_date_changed(self, *_args):
        self._set_daily_summary_preview("")
        self._daily_summary_status.config(text="就绪", foreground="#757575")

    def _open_daily_summary_link(self, event):
        import webbrowser

        preview = self.daily_summary_text
        row = preview.index(f"@{event.x},{event.y}").split(".")[0]
        url = preview.get(f"{row}.0", f"{row}.end")
        if re.fullmatch(r"https://app\.asana\.com/[^\s]+", url):
            webbrowser.open(url)

    def _set_daily_summary_preview(self, text: str, target_date=None):
        preview = self.daily_summary_text
        preview.configure(state=tk.NORMAL)
        preview.delete("1.0", tk.END)
        preview.insert("1.0", text)
        for row, line in enumerate(text.splitlines(), start=1):
            if re.fullmatch(r"https://app\.asana\.com/[^\s]+", line):
                preview.tag_add("asana_link", f"{row}.0", f"{row}.end")
        preview.configure(state=tk.DISABLED)
        self._daily_summary_result_frame.config(text=f"输出预览 · {target_date}" if target_date else "输出预览")
        self._daily_summary_copy_btn.configure(state=tk.NORMAL if text.strip() else tk.DISABLED)

    def _set_daily_summary_result(self, result: dict, panda_only: bool, target_date):
        self._set_daily_summary_preview(result.get("text", ""), target_date)
        detail = f"{result.get('task_count', 0)} 个任务 · {result.get('comment_count', 0)} 条当日评论"
        failures = 0
        if panda_only:
            failures = len(result.get("failed_tasks", []))
            task_count = result.get("task_count", 0)
            read_count = result.get("read_count", task_count)
            detail = f"已读取 {read_count}/{task_count} 个任务 · 匹配 {result.get('issue_count', 0)} 条 @panda 问题"
            if failures:
                detail += f" · {failures} 个任务读取失败"
            skipped = task_count - read_count - failures
            if skipped > 0:
                detail += f" · 跳过 {skipped} 个非包体任务"
        self._daily_summary_status.config(
            text=f"{result.get('section_name', '')} · {detail}",
            foreground="#ef6c00" if failures else "#2e7d32",
        )

    def _on_generate_daily_summary(self, *, panda_only: bool = False):
        if self._daily_summary_running:
            return
        try:
            target_date = datetime.strptime(
                self.daily_summary_date_var.get().strip(), "%Y-%m-%d"
            ).date()
        except ValueError:
            self._daily_summary_status.config(
                text="日期格式应为 YYYY-MM-DD", foreground="#e53935"
            )
            return
        project_gid = self.project_gid_var.get().strip()
        asana_pat = self.asana_pat_var.get().strip()
        if not project_gid or not asana_pat:
            self._set_daily_summary_preview("", target_date)
            self._daily_summary_status.config(
                text="请先在数据同步页填写项目 GID 和 Asana PAT",
                foreground="#e53935",
            )
            return

        self._daily_summary_running = True
        controls = (self._daily_summary_date_entry, self._daily_summary_generate_btn, self._daily_panda_issues_btn)
        for control in controls:
            control.configure(state=tk.DISABLED)
        self._set_daily_summary_preview("", target_date)
        self._daily_summary_status.config(text="正在读取 Asana 评论...", foreground="#ef6c00")

        generate = generate_daily_asana_panda_issues if panda_only else generate_daily_asana_summary

        def _finish(result=None, error=None):
            self._daily_summary_running = False
            for control in controls:
                control.configure(state=tk.NORMAL)
            if error is None:
                self._set_daily_summary_result(result, panda_only, target_date)
            else:
                self._daily_summary_status.config(text=f"生成失败：{error}", foreground="#e53935")

        def _run():
            try:
                result = generate(build_asana_client(asana_pat), project_gid, target_date)
            except Exception as exc:
                self._safe_after(0, _finish, None, str(exc))
            else:
                self._safe_after(0, _finish, result)

        threading.Thread(target=_run, daemon=True).start()

    def _copy_daily_summary(self):
        text = self.daily_summary_text.get("1.0", tk.END).strip()
        if not text:
            self._daily_summary_status.config(
                text="当前没有可复制的内容", foreground="#e53935"
            )
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        status = self._daily_summary_status.cget("text").removesuffix(" · 已复制")
        self._daily_summary_status.config(text=f"{status} · 已复制")

    # ── 自动化适配 Tab（不改变现有手动按钮） ────────────────────

    def _automation_access_allowed(self) -> bool:
        """Enforce the signed batch-automation permission at every UI entry."""
        pending = (app_data_dir() / 'admob_compatibility_pending.json').exists()
        if not pending and private_feature_enabled("batch_automation"):
            return True
        message = ('隔离设置恢复中或未确认，请先点击“恢复隔离设置”，再开始新适配'
                   if pending else '当前设备未启用批量自动化适配权限')
        if hasattr(self, "_precheck_status"):
            self._precheck_status.config(text=message, foreground="#e53935")
        if hasattr(self, "_automation_status"):
            self._automation_status.config(text=message, foreground="#e53935")
        if hasattr(self, "automation_log_text"):
            self._automation_log(message)
        return False

    def _build_automation_tab(self, parent: ttk.Frame):
        if self.__dict__.get('manual_replay_status_var') is None:
            self.manual_replay_status_var = tk.StringVar(master=parent, value='广告展示：尚未开始｜Asana：尚未同步')
        outer = ttk.Frame(parent, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        task_frame = ttk.LabelFrame(outer, text="当前 Asana 任务", padding=10)
        task_frame.pack(fill=tk.X, pady=(0, 8))
        first = ttk.Frame(task_frame)
        first.pack(fill=tk.X)
        ttk.Label(first, text="Task GID:").pack(side=tk.LEFT)
        ttk.Entry(first, textvariable=self.automation_task_gid_var, width=24).pack(
            side=tk.LEFT, padx=(4, 10)
        )
        ttk.Label(first, text="包名:").pack(side=tk.LEFT)
        ttk.Entry(first, textvariable=self.automation_package_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 10)
        )
        self._automation_use_task_btn = ttk.Button(
            first,
            text="从页面预检选中任务带入",
            command=self._automation_use_selected_precheck_task,
        )
        self._automation_use_task_btn.pack(side=tk.RIGHT)
        second = ttk.Frame(task_frame)
        second.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(second, text="UP2 appid:").pack(side=tk.LEFT)
        ttk.Entry(second, textvariable=self.automation_appid_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 12)
        )
        ttk.Label(second, text="回放监听:").pack(side=tk.LEFT)
        ttk.Spinbox(
            second,
            from_=10,
            to=600,
            width=5,
            textvariable=self.automation_replay_timeout_var,
        ).pack(side=tk.LEFT, padx=4)
        ttk.Label(second, text="秒（默认 300）", foreground="gray").pack(side=tk.LEFT)
        compatibility_row = ttk.Frame(task_frame)
        compatibility_row.pack(fill=tk.X, pady=(6, 0))
        ttk.Checkbutton(compatibility_row, text='允许本包一次隔离兼容对照（勾选仅授权，不立即修改）',
                        variable=self.admob_compatibility_var,
                        command=self._admob_compatibility_option_changed).pack(side=tk.LEFT)
        ttk.Button(compatibility_row, text='开始本包兼容回放',
                   command=self._on_start_admob_compatibility_replay).pack(side=tk.LEFT, padx=8)
        ttk.Button(compatibility_row, text='恢复隔离设置',
                   command=self._recover_admob_compatibility_on_startup).pack(side=tk.RIGHT)

        ttk.Label(task_frame, textvariable=self.admob_compatibility_status_var,
                  foreground='#7b1fa2', wraplength=850).pack(anchor=tk.W, pady=(5, 0))

        fields_frame = ttk.LabelFrame(outer, text="聚合参数校对", padding=8)
        fields_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 8))
        field_toolbar = ttk.Frame(fields_frame)
        field_toolbar.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(
            field_toolbar,
            text="提取当前聚合参数",
            command=self._automation_extract_fields,
        ).pack(side=tk.LEFT)
        ttk.Button(
            field_toolbar,
            text="自动回填 Asana",
            command=self._automation_fill_asana,
        ).pack(side=tk.LEFT, padx=6)
        ttk.Button(
            field_toolbar,
            text="接口提交后台",
            command=self._automation_submit_backend,
        ).pack(side=tk.LEFT)
        self._automation_field_status = ttk.Label(
            field_toolbar, text="尚未提取", foreground="gray"
        )
        self._automation_field_status.pack(side=tk.RIGHT)
        field_body = ttk.Frame(fields_frame)
        field_body.pack(fill=tk.BOTH, expand=True)
        self.automation_fields_text = tk.Text(
            field_body,
            height=4,
            wrap=tk.WORD,
            font=("Menlo", 10),
            bg="#f5f5f5",
            fg="#333333",
            state=tk.DISABLED,
        )
        field_scroll = ttk.Scrollbar(field_body, command=self.automation_fields_text.yview)
        self.automation_fields_text.configure(yscrollcommand=field_scroll.set)
        self.automation_fields_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        field_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        replay_status_row = ttk.Frame(fields_frame)
        replay_status_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(replay_status_row, textvariable=self.manual_replay_status_var,
                  wraplength=920).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._automation_retry_sync_btn = ttk.Button(replay_status_row, text='重试同步',
            command=self._on_retry_replay_sync, state=tk.DISABLED)

        control = ttk.LabelFrame(outer, text="自动化执行", padding=10)
        control.pack(fill=tk.X, pady=(0, 8))
        self._build_automation_recovery_notice(control)
        control_buttons = ttk.Frame(control)
        control_buttons.pack(fill=tk.X)
        self._automation_run_btn = ttk.Button(
            control_buttons,
            text="参数确认无误：回填 → 提交 → 回放",
            command=self._automation_run_post_detection,
        )
        self._automation_run_btn.pack(side=tk.LEFT)
        self._automation_batch_btn = ttk.Button(
            control_buttons,
            text="批量自动适配（含待处理/待人工）",
            command=self._automation_run_eligible_batch,
        )
        self._automation_batch_btn.pack(side=tk.LEFT, padx=6)
        self._automation_health_btn = ttk.Button(
            control_buttons,
            text="执行前设备体检",
            command=self._automation_run_device_health,
        )
        self._automation_health_btn.pack(side=tk.LEFT, padx=(0, 6))
        self._automation_replay_btn = ttk.Button(
            control_buttons,
            text="仅开始聚合回放检测",
            command=self._automation_start_replay,
        )
        self._automation_replay_btn.pack(side=tk.LEFT, padx=6)
        self._automation_stop_btn = ttk.Button(
            control_buttons,
            text="停止",
            command=self._automation_stop,
            state=tk.DISABLED,
        )
        self._automation_stop_btn.pack(side=tk.LEFT)
        self._automation_pause_btn = ttk.Button(
            control_buttons,
            text="暂停队列",
            command=self._automation_toggle_pause,
        )
        self._automation_pause_btn.pack(side=tk.LEFT, padx=(6, 0))
        status_row = ttk.Frame(control)
        status_row.pack(fill=tk.X, pady=(6, 0))
        self._automation_status = ttk.Label(
            status_row,
            text="就绪",
            foreground="gray",
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=1200,
        )
        self._automation_status.pack(side=tk.LEFT, fill=tk.X, expand=True)

        batch_progress_row = ttk.Frame(control)
        batch_progress_row.pack(fill=tk.X, pady=(6, 0))
        self._automation_batch_progress = ttk.Progressbar(
            batch_progress_row,
            mode="determinate",
            maximum=1,
            variable=self.automation_batch_progress_var,
            length=260,
        )
        self._automation_batch_progress.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(
            batch_progress_row,
            textvariable=self.automation_batch_progress_text_var,
            anchor=tk.W,
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(
            control,
            textvariable=self.automation_batch_stage_var,
            foreground="#455a64",
            anchor=tk.W,
            justify=tk.LEFT,
            wraplength=1200,
        ).pack(fill=tk.X, pady=(4, 0))

        ttk.Label(control, textvariable=self.process_watch_status_var,
                  foreground='#455a64', anchor=tk.W).pack(fill=tk.X, pady=(4, 0))

        recovery = ttk.Frame(outer)
        self._automation_recovery_row = recovery
        recovery.pack(fill=tk.X, pady=(0, 8))
        self._automation_checkpoint_status = ttk.Label(
            recovery, text="没有未完成的自动化队列", foreground="gray",
            wraplength=900, justify=tk.LEFT,
        )
        self._automation_checkpoint_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(
            recovery,
            text="查看近7天异常",
            command=self._automation_show_recent_diagnostics,
        ).pack(side=tk.RIGHT, padx=(0, 6))
        self._automation_continue_pending_btn = ttk.Button(
            recovery, text='继续未完成项', command=self._automation_continue_pending_batch,
            state=tk.DISABLED)
        self._automation_continue_pending_btn.pack(side=tk.RIGHT, padx=(0, 6))
        log_frame = ttk.LabelFrame(outer, text="自动化日志", padding=6)
        self._automation_log_frame = log_frame
        log_frame.pack(fill=tk.BOTH, expand=True)
        log_toolbar = ttk.Frame(log_frame)
        log_toolbar.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(log_toolbar, text="保存当前日志",
                   command=self._automation_save_current_log).pack(side=tk.LEFT)
        ttk.Button(log_toolbar, text="打开日志目录",
                   command=self._automation_open_log_directory).pack(side=tk.LEFT, padx=(6, 0))
        log_body = ttk.Frame(log_frame)
        log_body.pack(fill=tk.BOTH, expand=True)
        self.automation_log_text = tk.Text(
            log_body,
            height=16,
            width=1,
            wrap=tk.WORD,
            font=("Menlo", 10),
            bg="#1e1e1e",
            fg="#d4d4d4",
            state=tk.DISABLED,
        )
        log_scroll = ttk.Scrollbar(log_body, command=self.automation_log_text.yview)
        self.automation_log_text.configure(yscrollcommand=log_scroll.set)
        self.automation_log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _build_automation_recovery_notice(self, control):
        # Native ttk themes can ignore background colors; use Tk for the alert.
        banner = tk.Frame(control, bg='#fff1f0', highlightbackground='#c62828',
                          highlightthickness=2, padx=12, pady=8)
        self._automation_interruption_banner = banner
        heading = tk.Frame(banner, bg='#fff1f0')
        heading.pack(fill=tk.X)
        self._automation_interruption_title = tk.Label(
            heading, text='', bg='#fff1f0', fg='#b71c1c',
            font=('TkDefaultFont', 13, 'bold'), anchor=tk.W)
        self._automation_interruption_title.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._automation_resume_btn = ttk.Button(
            heading, text='恢复适配队列', command=self._automation_resume_checkpoint,
            state=tk.DISABLED)
        self._automation_resume_btn.pack(side=tk.RIGHT, padx=(10, 0))
        self._automation_interruption_detail = tk.Label(
            banner, text='', bg='#fff1f0', fg='#8e2424', anchor=tk.W,
            justify=tk.LEFT, wraplength=900)
        self._automation_interruption_detail.pack(fill=tk.X, pady=(4, 0))
        footer = tk.Frame(banner, bg='#fff1f0')
        footer.pack(fill=tk.X, pady=(6, 0))
        self._automation_interruption_guidance = tk.Label(
            footer, text='', bg='#fff1f0', fg='#5f3535', anchor=tk.W,
            justify=tk.LEFT, wraplength=750)
        self._automation_interruption_guidance.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._automation_discard_checkpoint_btn = ttk.Button(
            footer, text='放弃恢复记录', command=self._automation_discard_checkpoint,
            state=tk.DISABLED)
        self._automation_discard_checkpoint_btn.pack(side=tk.RIGHT, padx=(10, 0))
        ttk.Button(footer, text='查看近7天异常',
                   command=self._automation_show_recent_diagnostics).pack(side=tk.RIGHT)
        banner.bind('<Configure>', lambda event: (
            self._automation_interruption_detail.configure(wraplength=max(180, event.width - 28)),
            self._automation_interruption_guidance.configure(wraplength=max(100, event.width - 190))))

    def _automation_current_interruption_notice(self):
        return interruption_notice(self.__dict__.get('_automation_checkpoint'), running=bool(
            self.__dict__.get('_automation_running') or self.__dict__.get('_precheck_running')))

    def _automation_interruption_owns_progress(self):
        """An older checkpoint must not replace an unrelated batch's result."""
        operation = self.__dict__.get('_batch_operation')
        checkpoint = self.__dict__.get('_automation_checkpoint') or {}
        selected = self.__dict__.get('automation_task_gid_var')
        gid = str(selected.get() or '').strip() if selected is not None else ''
        if gid and gid not in {str(row.get('gid') or '') for row in checkpoint.get('tasks', [])}:
            return False
        if operation is None:
            return True
        saved = checkpoint.get('operation_progress') or {}
        if saved.get('id'):
            return saved['id'] == operation.id
        rows = operation.state()['rows']
        return any(row.get('package_name') in rows
                   and str(row.get('gid') or '') == rows[row['package_name']].get('gid')
                   for row in checkpoint.get('tasks', []))

    def _automation_log(self, message: str):
        if not hasattr(self, "automation_log_text"):
            return
        self.automation_log_text.configure(state=tk.NORMAL)
        self.automation_log_text.insert(
            tk.END, f"[{datetime.now().strftime('%H:%M:%S')}] {message}\n"
        )
        self.automation_log_text.see(tk.END)
        self.automation_log_text.configure(state=tk.DISABLED)

    def _automation_save_current_log(self):
        content = self.automation_log_text.get("1.0", "end-1c")
        if not content.strip():
            messagebox.showinfo("保存日志", "当前没有可保存的自动化日志。", parent=self.root)
            return
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="保存当前自动化日志", defaultextension=".txt",
            initialfile=f"APK-Tool-automation-{datetime.now():%Y%m%d-%H%M%S}.txt",
            filetypes=[("文本日志", "*.txt"), ("日志文件", "*.log")],
        )
        if not destination:
            return
        try:
            Path(destination).write_text(content, encoding="utf-8")
        except OSError as exc:
            messagebox.showerror("保存日志失败", str(exc), parent=self.root)
            return
        self.status_label.config(text=f"日志已保存：{destination}")

    def _automation_open_log_directory(self):
        directory = Path(AUTOMATION_REPORT_DIR).with_name("automation_logs")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(directory)
            else:
                opener = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(directory)])
        except OSError as exc:
            messagebox.showerror("打开日志目录失败", str(exc), parent=self.root)

    def _automation_set_status(self, text: str, color: str = "#616161"):
        notice = self._automation_current_interruption_notice()
        if notice and self._automation_interruption_owns_progress():
            text = f"适配已中断，等待恢复｜剩余 {notice['remaining']} 个任务｜{notice['reason']}"
            color = '#b71c1c'
        self._automation_status.config(text=text, foreground=color)

    def _batch_progress_begin(self, queue):
        from pending_batch import restore_recent_parameter_holds
        operation = BatchProgress()
        operation.add(queue)
        restore_recent_parameter_holds(operation, Path(app_data_dir()) / 'batch_operation_history', queue)
        self._batch_operation = operation
        self._automation_reset_batch_progress(operation.counts()["total"])
        self._batch_render_precheck_status(operation, replace_previous=True)
        return operation

    def _automation_pending_batch_tasks(self):
        from pending_batch import unfinished_tasks
        tasks = list((self.__dict__.get('_precheck_tasks') or {}).items())
        queue = unfinished_tasks(self.__dict__.get('_batch_operation'), tasks)
        return [(item, task) for item, task in queue
                if not self._precheck_task_is_blacklisted(item, task)]

    def _automation_restore_pending_batch(self):
        if (self.__dict__.get('_automation_running') or self.__dict__.get('_precheck_running')
                or resumable_summary(self.__dict__.get('_automation_checkpoint'))
                or self.__dict__.get('_batch_operation') is not None):
            return
        from pending_batch import load_latest_operation
        tasks = list((self.__dict__.get('_precheck_tasks') or {}).items())
        operation = load_latest_operation(Path(app_data_dir()) / 'batch_operation_history', tasks)
        if operation is not None:
            self._batch_operation = operation
            self._automation_update_batch_progress(stage=operation.end_stage())

    def _automation_continue_pending_batch(self):
        if (not self._automation_access_allowed() or self.__dict__.get('_closing')
                or self.__dict__.get('_automation_running') or self.__dict__.get('_precheck_running')):
            return False
        # An actual interrupted execution has its own safe resume boundary.
        if resumable_summary(self.__dict__.get('_automation_checkpoint')):
            self._automation_resume_checkpoint()
            return False
        self._automation_restore_pending_batch()
        queue = self._automation_pending_batch_tasks()
        if not queue:
            self._automation_refresh_checkpoint_ui()
            self._automation_set_status('当前列表没有可续接的本批未完成项，请先读取对应适配名单', '#ef6c00')
            return False
        operation = self._batch_operation
        gids = {str(task.gid) for _, task in queue}
        self._automation_log(f'用户继续本批未完成的{len(gids)}项：重新核对下载/安装，再续接适配；已结束任务不重跑')
        # The scoped precheck already pauses old download watchers, reconciles
        # installed packages and hands installs back to the adaptation queue.
        self._on_start_batch_precheck(start_automation_after=True,
            selected_gids=gids, operation=operation)
        self._automation_refresh_checkpoint_ui()
        return True

    def _batch_render_precheck_status(self, operation, *, force=False, prefix=None, replace_previous=False):
        """Update only our own queue hint on the GUI thread, preserving other messages."""
        if (self.__dict__.get('_batch_operation') is not operation
                or self.__dict__.get('_closing')):
            return
        label = self.__dict__.get('_precheck_status')
        if label is None:
            return
        previous = self.__dict__.get('_batch_precheck_hint') or {}
        current = label.cget('text')
        owned = previous.get('text') == current and bool(previous)
        if not force and (not owned or (previous.get('operation_id') != operation.id and not replace_previous)):
            return
        state = operation.state()
        statuses = {}
        tree = self.__dict__.get('precheck_task_tree')
        for item, task in (self.__dict__.get('_precheck_tasks') or {}).items():
            package = str(getattr(task, 'package_name', '') or '')
            row = state['rows'].get(package)
            if row is None or row.get('outcome') or tree is None or not tree.exists(item):
                continue
            values = tree.item(item, 'values')
            if isinstance(values, (tuple, list)) and len(values) >= 4:
                statuses[package] = str(values[3])
        stop = self.__dict__.get('_automation_stop_event')
        pause = self.__dict__.get('_automation_pause_event')
        hint = batch_status_hint(state, statuses,
            running=bool(self.__dict__.get('_automation_running')),
            stop_requested=bool(stop and stop.is_set()), pause_requested=bool(pause and pause.is_set()))
        if prefix is None:
            prefix = previous.get('prefix', '') if previous.get('operation_id') == operation.id else ''
        if (not operation.pending_rows()
                or any(row.get('stage') == '适配中' for row in state['rows'].values())):
            prefix = ''
        text = (prefix + '；' if prefix else '') + hint['text']
        label.config(text=text, foreground=hint['color'])
        self._batch_precheck_hint = {'operation_id': operation.id, 'text': text, 'prefix': prefix}

    def _batch_progress_publish(self, operation):
        if self.__dict__.get('_batch_operation') is not operation:
            return  # Late callbacks from another operation cannot change this view.
        self._automation_update_batch_progress()
        if operation.counts()['total']:
            self._automation_set_status(operation.summary(), '#616161')

    def _batch_reconcile_pending(self, operation, *, allow_continue=True):
        """GUI-thread hand-off: account for every remaining task, never widen scope."""
        if (self.__dict__.get('_batch_operation') is not operation
                or self.__dict__.get('_closing')
                or self.__dict__.get('_batch_reconciling')):
            return
        if self._precheck_running or self._automation_running:
            return
        if allow_continue and self._workflow_pause_requested():
            self._safe_after(1000, self._batch_reconcile_pending, operation)
            return
        self._batch_reconciling = True
        try:
            self._refresh_completed_background_downloads()
            pending = operation.pending_rows()
            if not pending:
                self._batch_save_operation(operation, [])
                self._automation_update_batch_progress(stage='全部处理完成')
                self._batch_render_precheck_status(operation)
                return
            pending_packages = {row['package_name'] for row in pending}
            continuations = self.__dict__.setdefault('_batch_continuation_attempts', {})
            eligible = [(item, task) for item, task in self._automation_eligible_precheck_tasks()
                        if task.package_name in pending_packages and operation.contains(task)
                        and continuations.get((operation.id, str(task.gid)), 0) < 1]
            eligible_packages = {task.package_name for _, task in eligible}
            by_package = {task.package_name: (item, task) for item, task in self._precheck_tasks.items()}
            details = []
            for row in pending:
                package = row['package_name']
                item, task = by_package.get(package, ('', None))
                values = self.precheck_task_tree.item(item, 'values') if item else ()
                status = str(values[3]) if len(values) >= 4 else '列表中未找到'
                details.append({**row, 'list_status': status,
                                'eligible': package in eligible_packages,
                                'continuation_attempts': continuations.get((operation.id, str(getattr(task, 'gid', ''))), 0)})
            text = '；'.join(f"{r['package_name']}（{r['list_status']}）" for r in details)
            self._automation_update_batch_progress(stage=operation.end_stage())
            self._automation_log('本批未完成：' + text)
            previous = self._precheck_status.cget('text') if not allow_continue else ''
            owned = self.__dict__.get('_batch_precheck_hint') or {}
            prefix = owned.get('prefix', '') if previous == owned.get('text') else previous
            self._batch_render_precheck_status(operation, force=True,
                prefix=prefix if isinstance(prefix, str) else '')
            self._batch_save_operation(operation, details)
            if allow_continue and eligible:
                gids = {str(task.gid) for _, task in eligible}
                for gid in gids:
                    continuations[(operation.id, gid)] = 1
                self._automation_log(f'续接本批仍符合执行条件的{len(gids)}项任务')
                self._automation_run_eligible_batch(task_gids=gids, operation=operation)
        finally:
            self._batch_reconciling = False
            self._automation_refresh_checkpoint_ui()

    def _batch_save_operation(self, operation, details):
        # Persist an explanation even when no active child checkpoint exists.
        if hasattr(self, 'automation_log_text'):
            directory = Path(app_data_dir()) / 'batch_operation_history'
            try:
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / (operation.id + '.json')
                temp = path.with_suffix('.tmp')
                temp.write_text(json.dumps({'updated_at': datetime.now().astimezone().isoformat(),
                    'operation_progress': operation.state(), 'pending': details}, ensure_ascii=False, indent=2))
                temp.replace(path)
            except OSError as exc:
                self._automation_log('批次未执行记录保存失败：' + str(exc))

    def _automation_update_batch_progress(self, **updates) -> None:
        """Render persistent batch position, counters, package, and stage."""
        state = getattr(self, "_automation_batch_progress_state", None)
        if state is None:
            return
        state.update({key: value for key, value in updates.items() if value is not None})
        notice = self._automation_current_interruption_notice()
        if notice and self._automation_interruption_owns_progress():
            state.update(package_name=notice['package_name'], stage='适配已中断，等待恢复')
        total = max(0, int(state.get("total") or 0))
        completed = min(total, max(0, int(state.get("completed") or 0)))
        position = min(total, max(0, int(state.get("position") or 0)))
        if hasattr(self, "_automation_batch_progress"):
            self._automation_batch_progress.configure(maximum=max(1, total))
        if hasattr(self, "automation_batch_progress_var"):
            self.automation_batch_progress_var.set(completed)
        operation = self.__dict__.get('_batch_operation')
        if operation is not None:
            self._batch_render_precheck_status(operation)
            counts = operation.counts()
            if hasattr(self, '_automation_batch_progress'):
                self._automation_batch_progress.configure(maximum=max(1, counts['total']))
            if hasattr(self, 'automation_batch_progress_var'):
                self.automation_batch_progress_var.set(counts['completed'])
            if hasattr(self, 'automation_batch_progress_text_var'):
                self.automation_batch_progress_text_var.set(operation.summary())
            if hasattr(self, 'automation_batch_stage_var'):
                self.automation_batch_stage_var.set(
                    f"当前子队列：{completed}/{total}｜当前第 {position}/{total} 款："
                    f"{state.get('package_name') or '—'}｜阶段：{state.get('stage') or '预检/等待安装'}")
            return
        if not total:
            if hasattr(self, "automation_batch_progress_text_var"):
                self.automation_batch_progress_text_var.set(
                    f"已保存的恢复队列：待处理 {notice['remaining']} 个任务"
                    if notice and self._automation_interruption_owns_progress() else "总体进度：未开始")
            if hasattr(self, "automation_batch_stage_var"):
                self.automation_batch_stage_var.set(
                    f"停在：{notice['package_name']}｜阶段：适配已中断，等待恢复"
                    if notice and self._automation_interruption_owns_progress() else "当前任务：—")
            return

        percent = int(completed * 100 / total)
        counters = (
            f"成功 {int(state.get('succeeded') or 0)}｜"
            f"闪退 {int(state.get('crashed') or 0)}｜"
            f"启动失败 {int(state.get('launch_failed') or 0)}｜"
            f"失败 {int(state.get('failed') or 0)}｜"
            f"待验证 {int(state.get('needs_review') or 0)}｜"
            f"其他 {int(state.get('other') or 0)}"
        )
        if hasattr(self, "automation_batch_progress_text_var"):
            self.automation_batch_progress_text_var.set(
                f"总体进度：已完成 {completed}/{total}（{percent}%）｜{counters}"
            )
        package_name = str(state.get("package_name") or "—")
        stage = str(state.get("stage") or "处理中")
        if hasattr(self, "automation_batch_stage_var"):
            self.automation_batch_stage_var.set(
                f"当前第 {position}/{total} 款：{package_name}｜阶段：{stage}"
            )

    def _automation_reset_batch_progress(
        self, total: int, *, completed: int = 0
    ) -> None:
        self._automation_batch_progress_state = {
            "position": min(max(0, completed + 1), max(0, total)),
            "total": max(0, total),
            "completed": max(0, completed),
            "package_name": "",
            "stage": "等待开始",
            "succeeded": 0,
            "crashed": 0,
            "launch_failed": 0,
            "failed": 0,
            "needs_review": 0,
            "other": 0,
        }
        self._automation_update_batch_progress()

    def _automation_set_batch_stage(self, stage: str) -> None:
        """Update the dedicated progress line without replacing status text."""
        timeline = getattr(self, '_automation_stage_timeline', None)
        if timeline is not None:
            previous = timeline.transition(stage)
            if previous:
                self._automation_report_event('stage_finished', details=previous)
        if not getattr(self, "_automation_batch_active", False):
            return
        stage_text = str(stage or "处理中")
        self._safe_after(
            0,
            lambda: self._automation_update_batch_progress(stage=stage_text),
        )

    def _automation_begin_report(self, mode: str) -> None:
        self.__dict__.pop('_automation_supplement_cadence', None)
        old_session = self.__dict__.pop('_automation_apk_read_session', None)
        if old_session is not None:
            old_session.close()
        self._automation_stop_log_archive()
        package_name = self.automation_package_var.get().strip()
        if not package_name:
            return
        self._automation_active_task_gid = self.automation_task_gid_var.get().strip()
        self._automation_active_package_name = package_name
        self._automation_active_appid = self.automation_appid_var.get().strip()
        self._automation_report_path = self._automation_report_store.begin_task(
            package_name=package_name,
            task_gid=self._automation_active_task_gid,
            appid=self._automation_active_appid,
            mode=mode,
        )
        self.__dict__.pop('_automation_detection_display_handoff', None)
        self.__dict__.pop('_automation_replay_candidate_receipt', None)
        self._automation_stage_timeline = StageTimeline()
        self._automation_archive_start_error = None
        self._automation_launch_attempts = []
        self._automation_launch_started_at = None
        self._automation_launch_diagnostic_cache = None
        self._automation_report_store.add_event(
            self._automation_report_path,
            "started",
            message="开始自动化适配",
            data={'loaded_rules_version': RULESET_VERSION},
        )
        self._process_watch_context = None
        if mode != 'manual_replay_check':
            self._process_watch_context = self._process_watch_begin(
                package_name, 'aggregation_' + mode, report=self._automation_report_path)

    def _process_watch_begin(self, package, source, *, report=''):
        watcher = self.__dict__.get('_process_watch')
        if watcher is None:
            return None
        try:
            return watcher.begin(package, source=source, report=report)
        except Exception:
            self._safe_after(0, self._automation_log, '进程监控：本轮登记失败，适配继续')
            return None

    def _process_watch_note(self, event, *, package=None, context=None, **details):
        watcher = self.__dict__.get('_process_watch')
        context = context or self.__dict__.get('_process_watch_context')
        if watcher and context and (package is None or package == context['package']):
            try:
                if event == 'cleanup_result' and details.get('verified') and context.get('serial'):
                    actual_serial = watcher.resolve_serial()
                    if actual_serial != context['serial']:
                        details.update(verified=False, device_identity_verified=False,
                                       observed_serial=actual_serial)
                watcher.note(context, event, **details)
            except Exception:
                pass

    def _automation_report_event(
        self,
        stage: str,
        message: str = "",
        *,
        status: str = "",
        details: dict | None = None,
    ) -> None:
        if not getattr(self, "_automation_report_path", ""):
            return
        try:
            fields = dict(self._automation_fields or {})
            event_data = {"diagnostic": field_snapshot(fields)}
            timeline = getattr(self, '_automation_stage_timeline', None)
            if timeline is not None:
                event_data['timing'] = timeline.snapshot()
            if status:
                event_data["status"] = status
            if details:
                event_data["details"] = details
            if stage in {"fields_detected", "backend_verified", "detection_result"}:
                event_data["fields"] = fields
            self._automation_report_store.add_event(
                self._automation_report_path,
                stage,
                message=message,
                data=event_data,
            )
        except OSError as exc:
            self._safe_after(0, self._automation_log, f"执行报告写入失败: {exc}")

    def _automation_start_log_archive(self, uid: str) -> None:
        if not getattr(self, "_automation_report_path", "") or getattr(self, "_automation_raw_log_archive", None):
            return
        APKToolApp._stop_manual_replay_archive(self)
        try:
            self._automation_raw_log_archive = RawLogArchive(
                get_adb_path(), uid, self._automation_report_path,
                self._automation_current_package_name(),
            )
            self._automation_archive_start_error = None
            self._automation_report_event("raw_log_archive_started", details=self._automation_raw_log_archive.snapshot())
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self._automation_archive_start_error = type(exc).__name__ + ': ' + safe_line(exc)
            self._automation_report_event("raw_log_archive_failed", message=str(exc))
            self._safe_after(0, self._automation_log, f"原始日志归档未启动：{exc}")

    def _automation_record_archive_events(self, recorder):
        events = recorder.pop_events()
        if not isinstance(events, list):
            return
        messages = {'raw_log_stream_ended': '原始日志采集流中断，开始限次恢复',
                    'raw_log_stream_recovered': '原始日志采集已恢复；中断区间仍标为缺失',
                    'raw_log_recovery_failed': '原始日志恢复未成功',
                    'raw_log_archive_error': '原始日志写入异常'}
        for event in events:
            stage, details = event['stage'], event['details']
            message = messages.get(stage, '原始日志状态更新')
            self._automation_report_event(stage, message=message, details=details)
            self._safe_after(0, self._automation_log, message + '：' + str(details.get('reason') or ''))

    def _automation_stop_log_archive(self) -> None:
        recorder = getattr(self, "_automation_raw_log_archive", None)
        if recorder is None:
            return
        self._automation_raw_log_archive = None
        details = recorder.stop()
        if hasattr(self, '_automation_record_archive_events'):
            self._automation_record_archive_events(recorder)
        self._automation_report_event("raw_log_archive_finished", details=details)
        lines = recorder.detection_lines()
        fields = getattr(self, '_automation_fields', {}) or {}
        if isinstance(lines, list) and 'max' in str(fields.get('最终判断') or '').casefold():
            found = extract_runtime_ad_unit_ids(lines, 'max')
            if found.get('conflicting_ids'):
                self._automation_report_event('late_ad_unit_evidence_conflict',
                    message='MAX 广告位类型冲突，已拒绝自动补充',
                    details={'platform':'MAX', 'conflicting_ids':found['conflicting_ids']})
            late = {}
            for field, kind in (('插屏聚合id', 'interstitial_ids'), ('激励视频聚合id', 'rewarded_ids')):
                existing = {s.strip() for s in re.split(r'[,，\s]+', fields.get(field, '')) if s.strip()}
                ids = [s for s in found[kind] if re.fullmatch(r'[a-fA-F0-9]{16}', s) and s not in existing]
                if ids:
                    late[field] = list(dict.fromkeys(ids))
            if late:
                self._automation_report_event('late_ad_unit_candidates',
                    message='本轮日志出现额外 MAX 广告位候选，未覆盖已提交参数或展示验证状态',
                    details={'platform':'MAX','candidates':late,'source':'target UID runtime log'})

    def _automation_finish_report(
        self, status: str, code: str, message: str
    ) -> None:
        self.__dict__.pop('_automation_supplement_cadence', None)
        old_session = self.__dict__.pop('_automation_apk_read_session', None)
        if old_session is not None:
            old_session.close()
        self._automation_stop_log_archive()
        if not self._automation_report_path:
            return
        timeline = getattr(self, '_automation_stage_timeline', None)
        if timeline is not None:
            self._automation_report_event('stage_finished', details=timeline.snapshot())
            self._automation_stage_timeline = None
        try:
            current = self._automation_report_store.load(self._automation_report_path)
            if current and current.get("status") == "running":
                self._automation_report_store.finish(
                    self._automation_report_path,
                    status=status,
                    result_code=code,
                    message=message,
                    data={"fields": dict(self._automation_fields or {})},
                )
                self._process_watch_note('workflow_finished')
                self._safe_after(
                    0,
                    self._automation_log,
                    f"结构化执行报告已保存: {self._automation_report_path}",
                )
                uploader = getattr(self, '_log_uploader', None)
                if uploader:
                    try:
                        uploader.enqueue(self._automation_report_path)
                    except Exception:
                        self._safe_after(0, self._automation_log, '日志上传入队失败；本地报告已保留，适配流程继续')
        except OSError as exc:
            self._safe_after(0, self._automation_log, f"执行报告保存失败: {exc}")

    def _automation_device_health_sync(self):
        report = run_device_health_check(
            adb_path=get_adb_path(),
            package_name=self._automation_current_package_name(),
            config_path=self.config_path_var.get().strip(),
            work_dir=self.work_dir_var.get().strip(),
        )
        for line in report.lines():
            self._safe_after(0, self._automation_log, f"设备体检 | {line}")
        summary = "设备体检通过" if report.ok else "设备体检未通过"
        self._safe_after(
            0,
            self._automation_set_status,
            summary,
            "#2e7d32" if report.ok else "#e53935",
        )
        return report

    def _automation_ensure_clash_vpn_sync(self):
        self._automation_set_batch_stage("检查 Clash VPN")

        def _vpn_progress(message: str) -> None:
            self._safe_after(0, self._automation_log, f"VPN | {message}")
            self._automation_set_batch_stage(f"VPN：{message}")

        result = ensure_clash_vpn_connected(
            stop_event=getattr(self, "_automation_stop_event", None),
            on_progress=_vpn_progress,
        )
        if not result.get("ok"):
            message = result.get("message", "Clash VPN 尚未就绪")
            code = result.get('code') or 'VPN_UNAVAILABLE'
            self._automation_report_event('automation_interruption', message=message,
                details={'phase': 'vpn_preparation', 'code': code})
            self._automation_stop_event.set()
            self._safe_after(0, self._automation_log, f"VPN | {message}；停止自动化，不写入包体失败结论")
            self._safe_after(0, self._automation_set_status, message, "#e53935")
            raise AutomationVPNUnavailable(message, code=code)

    def _automation_run_device_health(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        if self._automation_health_btn is not None:
            self._automation_health_btn.configure(state=tk.DISABLED)
        self._automation_set_status("正在执行设备体检...", "#ef6c00")

        def _run():
            try:
                self._automation_device_health_sync()
            except Exception as exc:
                self._safe_after(
                    0, self._automation_log, f"设备体检执行失败: {exc}"
                )
                self._safe_after(
                    0, self._automation_set_status, "设备体检执行失败", "#e53935"
                )
            finally:
                if self._automation_health_btn is not None:
                    self._safe_after(
                        0,
                        lambda: self._automation_health_btn.configure(state=tk.NORMAL),
                    )

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _automation_refresh_checkpoint_ui(self):
        if not hasattr(self, "_automation_checkpoint_status"):
            return
        summary = resumable_summary(self._automation_checkpoint,
            running=bool(self._automation_running))
        enabled = bool(summary) and not (
            self._automation_running or self.__dict__.get('_precheck_running'))
        pending = self._automation_pending_batch_tasks()
        pending_summary = ('本批仍有' + str(len(pending)) + '项未完成（可能仍在下载/安装），可点击“继续未完成项”'
                           if pending else '')
        self._automation_checkpoint_status.config(
            text=summary or pending_summary or "没有未完成的自动化队列",
            foreground="#ef6c00" if summary or pending_summary else "gray",
        )
        button = self.__dict__.get('_automation_continue_pending_btn')
        if button is not None:
            button.configure(state=tk.NORMAL if pending and not summary
                and not self._automation_running and not self.__dict__.get('_precheck_running') else tk.DISABLED,
                text=f'继续未完成项（{len(pending)}）' if pending else '继续未完成项')
        state = tk.NORMAL if enabled else tk.DISABLED
        self._automation_resume_btn.configure(state=state)
        self._automation_discard_checkpoint_btn.configure(state=state)
        notice = self._automation_current_interruption_notice()
        banner = self.__dict__.get('_automation_interruption_banner')
        if banner is not None:
            # Reserve room for recovery actions and logs at laptop window sizes.
            self.automation_fields_text.configure(height=3 if notice else 4)
            recovery = self._automation_recovery_row
            if notice:
                recovery.pack_forget()
            elif not recovery.winfo_manager():
                recovery.pack(fill=tk.X, pady=(0, 8), before=self._automation_log_frame)
            if notice:
                self._automation_interruption_title.configure(
                    text=f"!  {notice['title']} · 剩余 {notice['remaining']} 个任务")
                self._automation_interruption_detail.configure(text=(
                    f"中断原因：{notice['reason']}\n"
                    f"停在：{notice['package_name']}\n"
                    f"中断阶段：{notice['stage']}｜恢复队列剩余 {notice['remaining']} 个（含当前包）"))
                self._automation_interruption_guidance.configure(text=notice['guidance'])
                self._automation_resume_btn.configure(text=f"恢复适配队列（{notice['remaining']}）")
                if not banner.winfo_manager():
                    banner.pack(fill=tk.X, pady=(0, 10), before=banner.master.winfo_children()[1])
            else:
                banner.pack_forget()
        notebook = self.__dict__.get('_main_notebook')
        tab = self.__dict__.get('_automation_tab')
        if notebook is not None and tab is not None and str(tab) in notebook.tabs():
            notebook.tab(tab, text='自动化适配 · 已中断' if notice else '自动化适配')
        owns_progress = bool(notice and self._automation_interruption_owns_progress())
        previously_presented = self.__dict__.get('_automation_presented_interruption', False)
        self._automation_presented_interruption = owns_progress
        if owns_progress:
            self._automation_set_status('', '#b71c1c')
            self._automation_update_batch_progress()
        elif previously_presented and self._automation_running:
            self._automation_set_status('正在准备执行自动化…', '#ef6c00')
            self._automation_update_batch_progress(stage='准备执行')
        elif previously_presented and not self._automation_running and not self._automation_checkpoint:
            text = '恢复记录已清除；剩余任务未继续执行'
            self._automation_set_status(text)
            state = self.__dict__.get('_automation_batch_progress_state') or {}
            if state.get('stage') == '适配已中断，等待恢复':
                self._automation_update_batch_progress(stage=text)
        if notice:
            self._automation_show_queue_alert('interrupted', notice)
        else:
            self._automation_close_queue_alert(kind='interrupted')

    def _automation_paused_notice(self):
        pause = self.__dict__.get('_automation_pause_event')
        stop = self.__dict__.get('_automation_stop_event')
        if not (self.__dict__.get('_automation_running')
                and self.__dict__.get('_automation_batch_active')
                and pause is not None and pause.is_set()
                and not (stop and stop.is_set())):
            return None
        notice = interruption_notice(self.__dict__.get('_automation_checkpoint')) or {}
        return dict(notice, title='适配队列已暂停',
                    reason='已到达安全暂停点，队列不会切换到下一个包。',
                    guidance='点击“继续队列”才会继续；关闭弹窗会保持暂停。')

    def _automation_queue_alert_key(self, kind, notice):
        checkpoint = self.__dict__.get('_automation_checkpoint') or {}
        return (kind, checkpoint.get('created_at'),
                checkpoint.get('updated_at') if kind == 'interrupted' else None,
                notice.get('package_name'), notice.get('reason'),
                self.__dict__.get('_automation_pause_notice_generation', 0),
                self.__dict__.get('_automation_queue_run_generation', 0))

    def _automation_notify_queue_paused(self, generation=None):
        # Called on the GUI thread only after the worker reaches a safe boundary.
        if generation is not None and generation != self.__dict__.get('_automation_pause_notice_generation', 0):
            return
        notice = self._automation_paused_notice()
        if notice:
            self._automation_show_queue_alert('paused', notice)

    def _automation_show_queue_alert(self, kind, notice):
        root = self.__dict__.get('root')
        if root is None or self.__dict__.get('_closing') or not root.winfo_exists():
            return
        key = self._automation_queue_alert_key(kind, notice)
        seen = self.__dict__.setdefault('_automation_queue_alert_seen', {})
        if seen.get(kind) == key:
            return
        self._automation_close_queue_alert()
        self._automation_present_queue_alert(kind, notice, key)
        seen[kind] = key

    def _automation_present_queue_alert(self, kind, notice, key):
        # Non-modal: a notification must not block GUI callbacks or the worker.
        dialog = tk.Toplevel(self.root)
        dialog.title('适配暂停提醒' if kind == 'paused' else '适配中断提醒')
        dialog.transient(self.root)
        dialog.resizable(False, False)
        panel = ttk.Frame(dialog, padding=20)
        panel.pack(fill=tk.BOTH, expand=True)
        ttk.Label(panel, text=notice['title'], font=('TkDefaultFont', 15, 'bold'),
                  foreground='#b71c1c' if kind == 'interrupted' else '#a45400').pack(anchor=tk.W)
        remaining = notice.get('remaining', '未记录')
        text = (f"原因：{notice['reason']}\n\n"
                f"包名：{notice.get('package_name') or '未记录'}\n"
                f"阶段：{notice.get('stage') or '安全暂停点'}\n"
                f"当前恢复队列剩余：{remaining} 个（含当前包）")
        ttk.Label(panel, text=text, wraplength=510, justify=tk.LEFT).pack(fill=tk.X, pady=(12, 10))
        ttk.Label(panel, text=notice['guidance'], wraplength=510,
                  foreground='#616161', justify=tk.LEFT).pack(fill=tk.X)
        buttons = ttk.Frame(panel)
        buttons.pack(fill=tk.X, pady=(18, 0))
        ttk.Button(buttons, text='稍后处理', command=self._automation_close_queue_alert).pack(side=tk.LEFT)
        action = ttk.Button(buttons, text='继续队列' if kind == 'paused' else '恢复适配队列',
                            command=lambda: self._automation_queue_alert_action(kind, key))
        action.pack(side=tk.RIGHT)
        self._automation_queue_alert = {'dialog': dialog, 'kind': kind, 'key': key, 'action': action}
        dialog.protocol('WM_DELETE_WINDOW', self._automation_close_queue_alert)
        dialog.update_idletasks()
        width, height = dialog.winfo_reqwidth(), dialog.winfo_reqheight()
        x = max(0, min(self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2,
                       dialog.winfo_screenwidth() - width))
        y = max(30, min(self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2,
                        dialog.winfo_screenheight() - height))
        dialog.geometry(f'+{x}+{y}')
        if self.root.state() == 'iconic':
            self.root.deiconify()
        dialog.lift()
        dialog.attributes('-topmost', True)
        self._automation_queue_alert['raise_timer'] = dialog.after(
            1500, lambda: dialog.attributes('-topmost', False) if dialog.winfo_exists() else None)

    def _automation_close_queue_alert(self, *, kind=None):
        alert = self.__dict__.get('_automation_queue_alert')
        if not alert or (kind is not None and alert['kind'] != kind):
            return
        self._automation_queue_alert = None
        dialog = alert['dialog']
        if dialog.winfo_exists():
            if alert.get('raise_timer'):
                dialog.after_cancel(alert['raise_timer'])
            dialog.destroy()

    def _automation_queue_alert_action(self, kind, key):
        notice = (self._automation_paused_notice() if kind == 'paused'
                  else self._automation_current_interruption_notice())
        if not notice or self._automation_queue_alert_key(kind, notice) != key:
            self._automation_close_queue_alert()
            return  # A stale dialog cannot resume a different queue.
        self._automation_close_queue_alert()
        if kind == 'paused':
            self._automation_toggle_pause()
        else:
            self._automation_resume_checkpoint()

    def _automation_show_recent_diagnostics(self) -> None:
        """Show local execution anomalies without modifying any task state."""
        result = analyze_reports(load_reports(AUTOMATION_REPORT_DIR, days=7))
        self._automation_log(render_text(result))

    def _automation_save_checkpoint(
        self,
        stage: str,
        *,
        error: str = "",
    ) -> None:
        self._automation_report_event(stage, error)
        checkpoint = self._automation_checkpoint
        if not checkpoint:
            return
        checkpoint["status"] = "active"
        checkpoint["stage"] = stage
        checkpoint["current_fields"] = dict(self._automation_fields or {})
        checkpoint["replay_id_candidates"] = {
            key: list(values)
            for key, values in (self._automation_replay_id_candidates or {}).items()
        }
        checkpoint["last_error"] = str(error or "")
        operation = self.__dict__.get('_batch_operation')
        if operation is not None:
            checkpoint['operation_progress'] = operation.state()
        try:
            self._automation_checkpoint = self._automation_checkpoint_store.save(
                checkpoint
            )
        except OSError as exc:
            self._safe_after(
                0, self._automation_log, f"断点记录保存失败: {exc}"
            )
        self._safe_after(0, self._automation_refresh_checkpoint_ui)

    def _automation_finish_checkpoint_task(
        self,
        index: int,
        *,
        success: bool,
        message: str = "",
        outcome: str = "",
        finish_report: bool = True,
    ) -> None:
        terminal_outcome = outcome or ("success" if success else "failed")
        if finish_report:
            self._automation_finish_report(
                "success" if success else (
                    "needs_review" if outcome == "needs_review"
                    else "skipped" if outcome else "handled"
                ),
                (
                    "AUTOMATION_TASK_SUCCESS"
                    if success
                    else (
                        "BLACKLISTED_TASK_SKIPPED"
                        if outcome == "blacklisted"
                        else "UNSUPPORTED_ATTRIBUTION"
                        if outcome == "other_attribution"
                        else "UNSUPPORTED_AGGREGATION"
                        if outcome == "unsupported_aggregation"
                        else (self._automation_last_result_code or "NOT_ADAPTED")
                        if outcome == "not_adapted"
                        else (self._automation_last_result_code or "REPLAY_NOT_TRIGGERED")
                        if outcome == "needs_review"
                        else "TARGET_APP_NOT_INSTALLED"
                        if outcome == "requeued"
                        else "AUTOMATION_TASK_HANDLED"
                    )
                ),
                message or ("聚合适配成功" if success else "当前包体已处理"),
            )
        checkpoint = self._automation_checkpoint
        if not checkpoint:
            return
        operation = self.__dict__.get('_batch_operation')
        if operation is not None:
            checkpoint['operation_progress'] = operation.state()
        tasks = checkpoint.get("tasks") or []
        if 0 <= index < len(tasks):
            tasks[index]["result"] = terminal_outcome
            tasks[index]["message"] = str(message or "")
        unfinished_indexes = pending_task_indexes(checkpoint)
        if not unfinished_indexes:
            self._automation_checkpoint_store.clear()
            self._automation_checkpoint = None
        else:
            checkpoint["current_index"] = unfinished_indexes[0]
            checkpoint["stage"] = "queued"
            checkpoint["current_fields"] = {}
            checkpoint["replay_id_candidates"] = {}
            checkpoint["last_error"] = ""
            self._automation_checkpoint = self._automation_checkpoint_store.save(
                checkpoint
            )
        self._safe_after(0, self._automation_refresh_checkpoint_ui)

    def _automation_discard_checkpoint(self):
        if self._automation_running:
            return
        self._automation_checkpoint_store.clear()
        self._automation_checkpoint = None
        self._automation_refresh_checkpoint_ui()
        self._automation_log("已放弃上次自动化队列记录")

    @staticmethod
    def _automation_checkpoint_task(record: dict):
        return SimpleNamespace(
            gid=str(record.get("gid") or ""),
            package_name=str(record.get("package_name") or ""),
            up2_appid=str(record.get("up2_appid") or ""),
            gp_link=str(record.get("gp_link") or ""),
            notes=str(record.get("notes") or ""),
            completed=bool(record.get("completed", False)),
            workflow_status=str(record.get("workflow_status") or ""),
            workflow_terminal=bool(record.get("workflow_terminal", False)),
            precheck_status=str(record.get("precheck_status") or ""),
            final_business_status=str(record.get("final_business_status") or ""),
        )

    def _automation_checkpoint_item_id(self, record: dict) -> str:
        item_id = str(record.get("item_id") or "")
        if item_id and self.precheck_task_tree.exists(item_id):
            return item_id
        gid = str(record.get("gid") or "")
        for candidate, task in self._precheck_tasks.items():
            if str(getattr(task, "gid", "") or "") == gid:
                return candidate
        return ""

    def _automation_set_running(self, running: bool):
        if running:
            self._manual_replay_watch = None
        self._automation_close_queue_alert(kind='paused')
        if running and not self._automation_running:
            self._automation_queue_run_generation = self.__dict__.get('_automation_queue_run_generation', 0) + 1
        self._automation_running = running
        self._automation_run_btn.configure(state=tk.DISABLED if running else tk.NORMAL)
        if self._automation_batch_btn is not None:
            self._automation_batch_btn.configure(
                state=tk.DISABLED if running else tk.NORMAL
            )
        if self._automation_health_btn is not None:
            self._automation_health_btn.configure(
                state=tk.DISABLED if running else tk.NORMAL
            )
        if self._automation_replay_btn is not None:
            # A replay can be started regardless of whether the previous
            # detection/submit ended in success, failure, or a manual-review
            # state.  It is disabled only while this device is busy with a
            # current worker, preventing two logcat/replay sessions from
            # racing each other.
            self._automation_replay_btn.configure(
                state=tk.DISABLED if running else tk.NORMAL
            )
        if self._precheck_auto_adapt_btn is not None:
            self._precheck_auto_adapt_btn.configure(
                state=tk.DISABLED if running else tk.NORMAL
            )
        self._automation_stop_btn.configure(state=tk.NORMAL if running else tk.DISABLED)
        if running:
            self._automation_stop_event.clear()
            self._automation_stopped_batch = False
        else:
            self._automation_batch_active = False
            self._automation_batch_device_profile = {}
        self._refresh_workflow_pause_buttons()
        self._automation_refresh_checkpoint_ui()
        operation = self.__dict__.get('_batch_operation')
        if operation is not None:
            self._batch_render_precheck_status(operation,
                force=bool(running and self.__dict__.get('_automation_batch_active')))

    def _automation_use_selected_precheck_task(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            self._automation_set_status("自动化正在运行，请稍后再带入任务", "#ef6c00")
            return
        item_id, task = self._selected_precheck_task()
        if task is None:
            self._automation_set_status("请先在页面预检中选择任务", "#e53935")
            return
        self._automation_stop_active_logcat("带入新的页面预检任务")
        self._cached_uid = None
        self.uid_var.set("")
        self.uid_label.configure(foreground="gray")
        self._automation_clear_detected_fields()
        context_version = self._automation_context_version
        self._automation_precheck_item_id = item_id or ""
        self.automation_task_gid_var.set(str(getattr(task, "gid", "") or ""))
        self.automation_package_var.set(str(getattr(task, "package_name", "") or ""))
        self.automation_appid_var.set(str(getattr(task, "up2_appid", "") or ""))
        self._automation_task_notes = str(getattr(task, "notes", "") or "")
        package_name = self.automation_package_var.get().strip()
        appid = self.automation_appid_var.get().strip()
        # Selecting a task is an explicit context switch.  Refresh the worker
        # snapshot as well so a later manual submit/cleanup cannot reuse the
        # previous package merely because no new report has started yet.
        self._automation_active_task_gid = self.automation_task_gid_var.get().strip()
        self._automation_active_package_name = package_name
        self._automation_active_appid = appid
        try:
            config_path = self._write_automation_task_config(package_name, appid)
            self._sync_adb_tab_from_automation(
                package_name,
                appid,
                AUTOMATION_AGGREGATION_TASK_UUID,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self._automation_log(f"任务已带入，但写入 config 失败: {exc}")
            self._automation_set_status(f"写入 config 失败: {exc}", "#e53935")
            return
        self._automation_log(
            f"已带入并写入 config: {package_name} / {appid}"
        )
        self._automation_set_status("正在推送 config 并获取 UID...", "#ef6c00")
        self._device_task_loading = True
        self._automation_use_task_btn.configure(state=tk.DISABLED)

        def _finish_error(message: str) -> None:
            self._device_task_loading = False
            if context_version != self._automation_context_version:
                self._automation_use_task_btn.configure(state=tk.NORMAL)
                return
            self._automation_log(message)
            self._automation_set_status(message, "#e53935")
            self._automation_use_task_btn.configure(state=tk.NORMAL)

        def _finish_success(uid: str) -> None:
            self._device_task_loading = False
            if (
                context_version != self._automation_context_version
                or package_name != self._automation_current_package_name()
            ):
                self._automation_log(
                    f"已丢弃上一任务延迟返回的 UID: {package_name} / {uid}"
                )
                self._automation_use_task_btn.configure(state=tk.NORMAL)
                return
            self._set_uid(uid)
            self._console_line(f"[UID] {package_name}: {uid}", "done")
            self._start_logcat_stream(
                "ZGSDK.AutoDetector",
                require_uid=True,
            )
            if self._logcat_proc is None:
                message = f"Config 已推送，UID={uid}，但日志监听启动失败"
                self._automation_log(message)
                self._automation_set_status(message, "#e53935")
            else:
                message = f"任务已带入并推送，UID={uid}，正在监控"
                self._automation_log(message)
                self._automation_set_status(message, "#2e7d32")
            self._automation_use_task_btn.configure(state=tk.NORMAL)

        def _run():
            try:
                if not check_device():
                    raise RuntimeError("没有已连接的设备")
                self._automation_run_command_sync(
                    build_push_config_cmd(config_path),
                    timeout=30,
                    respect_control=False,
                )
                ok, uid = get_app_uid(package_name)
                if not ok:
                    raise RuntimeError(str(uid or "无法获取应用 UID"))
            except Exception as exc:
                self._safe_after(
                    0,
                    _finish_error,
                    f"任务已带入，但推送/UID 获取失败: {exc}",
                )
                return
            self._safe_after(0, _finish_success, uid)

        threading.Thread(target=_run, daemon=True).start()

    def _automation_clear_detected_fields(self, status_text: str = "尚未提取"):
        """Drop every detected value before another package is processed."""
        self._automation_context_version += 1
        self._automation_fields = {}
        self._automation_replay_id_candidates = {}
        self.automation_fields_text.configure(state=tk.NORMAL)
        self.automation_fields_text.delete("1.0", tk.END)
        self.automation_fields_text.configure(state=tk.DISABLED)
        self._automation_field_status.config(
            text=status_text,
            foreground="gray",
        )

    def _automation_render_fields(
        self,
        data: dict,
        context_version: int | None = None,
    ):
        if (
            context_version is not None
            and context_version != self._automation_context_version
        ):
            return
        text = format_aggregation_fields(data)
        if data.get('_multi_mediation_parameters'):
            units = data['_multi_mediation_parameters']
            text += '\n多聚合广告位（MAX 优先试播）'
            for platform, label in (('max', 'MAX'), ('topon', 'TopOn')):
                ad_units = units.get(platform) or {}
                text += (f"\n{label} 插屏：{ad_units.get('插屏聚合id') or '未找到'}"
                         f"｜激励：{ad_units.get('激励视频聚合id') or '未找到'}")
        assessment = build_aggregation_assessment(data)
        self.automation_fields_text.configure(state=tk.NORMAL)
        self.automation_fields_text.delete("1.0", tk.END)
        self.automation_fields_text.insert("1.0", text)
        self.automation_fields_text.configure(state=tk.DISABLED)
        confidence = assessment["confidence"]
        method = assessment["method"]
        policy = assessment["policy"]
        unsupported_attribution = (
            assessment.get("terminal_outcome") == "unsupported_attribution"
        )
        unsupported_aggregation = (
            assessment.get("terminal_outcome") == "unsupported_aggregation"
        )
        suspected_white_package = (
            assessment.get("terminal_outcome") == "suspected_white_package"
        )
        color = (
            "#ef6c00"
            if unsupported_attribution or unsupported_aggregation
            else "#2e7d32"
            if confidence == "高" and assessment["auto_submit"]
            else "#ef6c00"
            if assessment["auto_submit"]
            else "#e53935"
        )
        status_text = (
            f"疑似白包 · {method} · {policy}"
            if suspected_white_package
            else f"TradPlus暂不适配 · {method} · {policy}"
            if unsupported_aggregation
            else f"其他归因 · {method} · {policy}"
            if unsupported_attribution
            else f"{confidence}置信度 · {method} · {policy}"
        )
        self._automation_field_status.config(
            text=status_text,
            foreground=color,
        )

    def _automation_apply_manifest_attribution_fallback_sync(
        self,
        detection: dict,
    ) -> dict:
        """Resolve a missing dynamic attribution from the installed base.apk."""
        detection = dict(detection or {})
        if detection.get('code') in DETECTION_REVIEW_CODES:
            return detection
        if str(detection.get('code') or '').startswith(('APP_', 'LOGCAT_', 'ADB_', 'DEVICE_')) or detection.get('code') in {'AUTOMATION_STOPPED', 'AGGREGATION_RESTART_FAILED'}:
            return reconcile_detection_result(detection)
        from appsflyer_supplement import complete_af_key_lookup
        if detection.get('code') == 'AF_KEY_EMPTY' and self.__dict__.get('_cached_uid'):
            detection = complete_af_key_lookup(detection, get_adb_path(),
                self.__dict__.get('_cached_uid'), manifest_reader=dump_apk_android_manifest,
                session=self.__dict__.get('_automation_apk_read_session'),
                expected_package=self._automation_current_package_name())
        fields = detection.get("fields")
        if (
            not isinstance(fields, dict)
            or not fields.get("ok", True)
            or fields.get("_runtime_code")
            or not has_aggregation_type(fields)
            or has_explicit_attribution(fields)
        ):
            return detection

        package_name = self._automation_current_package_name()
        self._safe_after(
            0,
            self._automation_log,
            "动态日志未找到归因平台，开始读取 base.apk / AndroidManifest.xml",
        )
        manifest_options = {}
        if fields.get('_max_restart_revalidated'):
            manifest_options['serial'] = fields['_prewrite_detection_recovered']['device_serial']
        manifest_result = inspect_installed_package_attribution(
            package_name,
            adb_path=get_adb_path(),
            **manifest_options,
        )
        platforms = list(manifest_result.get("platforms") or [])
        if manifest_result.get("ok") and platforms:
            fields["归因平台"] = ", ".join(platforms)
            fields["_attribution_source"] = "AndroidManifest.xml 兜底"
            fields["_attribution_evidence"] = list(
                manifest_result.get("evidence") or []
            )
            self._safe_after(
                0,
                self._automation_log,
                f"Manifest 归因兜底命中: {fields['归因平台']}",
            )
        elif manifest_result.get("ok"):
            # Keep an explicit display value for the Asana description while
            # normalize_optional_parameter still treats it as missing for the
            # existing unsupported-attribution business rule.
            fields["归因平台"] = "未知"
            fields["_attribution_source"] = "AndroidManifest.xml 兜底"
            fields["_attribution_evidence"] = [
                "AndroidManifest.xml 未检测到已知归因 SDK"
            ]
            self._safe_after(
                0,
                self._automation_log,
                "Manifest 中仍未找到归因平台，按未知归因暂不适配",
            )
        else:
            fields["_attribution_manifest_error"] = str(
                manifest_result.get("message") or "Manifest 归因兜底失败"
            )
            self._safe_after(
                0,
                self._automation_log,
                f"Manifest 归因兜底未完成: {fields['_attribution_manifest_error']}",
            )

        detection["fields"] = fields
        issue = detection_field_issue(fields)
        if issue is None:
            detection.update(
                {
                    "ok": True,
                    "code": "MANIFEST_ATTRIBUTION_RECOVERED",
                    "message": "已从 AndroidManifest.xml 补齐归因平台",
                }
            )
        else:
            detection.update(
                {
                    "ok": False,
                    "code": issue[0],
                    "message": issue[1],
                }
            )
        return detection

    def _automation_recheck_before_failure_sync(self, detection):
        from terminal_detection import ELIGIBLE, INCOMPLETE_REPORT, confirm_detection_process, recover_before_failure
        if detection.get('code') not in ELIGIBLE or detection.get('ok'):
            return detection
        recorder = self.__dict__.get('_automation_raw_log_archive')
        uid = self.__dict__.get('_cached_uid')
        if recorder is None or not uid:
            return detection
        package = self._automation_current_package_name()
        if recorder.package != package or str(recorder.uid) != str(uid):
            return detection
        version = self.__dict__.get('_automation_context_version')
        stop = self.__dict__.get('_automation_stop_event')
        late_report = detection.get('code') == INCOMPLETE_REPORT
        snapshot = recorder.snapshot()
        lines = (recorder.reconciliation_lines() if isinstance(recorder, RawLogArchive) and not late_report
                 else recorder.detection_lines())
        recovered = recover_before_failure(detection, lines,
            package=package, uid=uid, serial=recorder.device_serial, archive=snapshot,
            adb=get_adb_path(), stopped=lambda: bool(stop and stop.is_set()))
        if (recovered is None or version != self.__dict__.get('_automation_context_version')
                or recorder is not self.__dict__.get('_automation_raw_log_archive')
                or (stop and stop.is_set())):
            return detection
        if late_report:
            proof = recovered['fields']['_prewrite_detection_recovered']
            with bound_adb_serial(recorder.device_serial):
                try:
                    fields = self._automation_extract_logcat_fields(uid=str(uid), force_supplements=True)
                except (OSError, subprocess.SubprocessError):
                    return detection
                if (not fields.get('ok') or not fields.get('_autodetector_report_complete')
                        or fields.get('_detector_pid') != proof['pid']
                        or fields.get('_detector_package') != package
                        or fields.get('_detector_round_started_at') != proof['round_started_at']
                        or fields.get('_runtime_code') or fields.get('_detection_environment_review')
                        or version != self.__dict__.get('_automation_context_version')
                        or recorder is not self.__dict__.get('_automation_raw_log_archive')
                        or (stop and stop.is_set())):
                    return detection
                fields['_prewrite_detection_recovered'] = proof
                if '_aggregation_detection_attempts' in recovered['fields']:
                    fields['_aggregation_detection_attempts'] = recovered['fields']['_aggregation_detection_attempts']
                issue = detection_field_issue(fields)
                recovered = dict(recovered, fields=fields, ok=issue is None,
                    code=issue[0] if issue else 'AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE',
                    message=issue[1] if issue else '回填前复核取得本轮完整聚合报告，参数校验已通过')
                recovered = self._automation_apply_manifest_attribution_fallback_sync(recovered)
            if not confirm_detection_process(proof['pid'], package, recorder.device_serial, adb=get_adb_path()):
                return detection
        elif recovered['fields'].get('_max_restart_revalidated'):
            with operation_budget(10):
                recovered = self._automation_apply_manifest_attribution_fallback_sync(recovered)
        else:
            recovered = self._automation_apply_manifest_attribution_fallback_sync(recovered)
        if (version != self.__dict__.get('_automation_context_version')
                or recorder is not self.__dict__.get('_automation_raw_log_archive')
                or stop and stop.is_set()):
            return detection
        if recovered['fields'].get('_max_restart_revalidated') and recovered.get('code') == 'AF_KEY_EMPTY':
            from appsflyer_supplement import complete_af_key_lookup
            with bound_adb_serial(recorder.device_serial):
                recovered = complete_af_key_lookup(recovered, get_adb_path(), uid,
                    manifest_reader=dump_apk_android_manifest,
                    session=self.__dict__.get('_automation_apk_read_session'), expected_package=package)
            if (version != self.__dict__.get('_automation_context_version')
                    or recorder is not self.__dict__.get('_automation_raw_log_archive')
                    or stop and stop.is_set()):
                return detection
        if recovered['fields'].get('_max_restart_revalidated'):
            from terminal_detection import confirm_restart_process
            if not confirm_restart_process(recovered['fields'], package, recorder.device_serial, adb=get_adb_path()):
                return detection
        if late_report or recovered['fields'].get('_max_restart_revalidated'):
            final_archive = recorder.snapshot()
            if (final_archive.get('status') != 'recording' or final_archive.get('had_interruptions')
                    or final_archive.get('gaps') or final_archive.get('uid') != str(uid)
                    or final_archive.get('device_serial') != recorder.device_serial):
                return detection
        if (version != self.__dict__.get('_automation_context_version')
                or recorder is not self.__dict__.get('_automation_raw_log_archive')
                or stop and stop.is_set()):
            return detection
        self._automation_report_event('prewrite_detection_recovered', details={
            **recovered['fields']['_prewrite_detection_recovered'], 'code': recovered['code']})
        self._safe_after(0, self._automation_log, '回填前已复核当前进程的聚合参数，撤销原缺失结论并重新校验归因及提交条件')
        return recovered

    def _automation_apply_suspected_white_package_rule_sync(
        self,
        detection: dict,
    ) -> dict:
        """Classify low-install packages whose mediation evidence is missing."""
        detection = dict(detection or {})
        detection = prepare_empty_setup_download_review(detection)
        recorder = getattr(self, '_automation_raw_log_archive', None)
        if should_check_network_dialog(detection) or detection.get('code') in {
                'DETECTION_REPORT_INCOMPLETE', 'DETECTION_STAGE_TIMEOUT'}:
            archive = recorder.snapshot() if recorder is not None else {}
            if not isinstance(archive, dict):
                archive = {}
            if (archive.get('had_interruptions') or archive.get('gaps') or archive.get('status') in {
                    'recovering', 'stream_ended', 'write_failed', 'finalize_failed', 'size_limit_reached'}
                    or getattr(self, '_automation_archive_start_error', None)):
                from detection_review_notes import archive_failure
                result = detection_review(detection.get('fields'), 'DETECTION_LOG_INCOMPLETE',
                    archive_failure(archive, getattr(self, '_automation_archive_start_error', None)))
                result['fields']['_raw_log_archive'] = archive
                self._automation_report_event('detection_log_incomplete', details=archive)
                return result
        if detection.get('code') == 'DETECTION_REPORT_INCOMPLETE':
            detection = self._automation_recheck_before_failure_sync(detection)
        if detection.get('code') in DETECTION_REVIEW_CODES:
            return detection
        report_key = getattr(self, '_automation_report_path', '') or str(getattr(self, '_automation_context_version', ''))
        if report_key and should_check_network_dialog(detection):
            if getattr(self, '_foreground_checked_for', None) != report_key:
                check = probe_foreground_state(
                    get_adb_path(), self._automation_current_package_name(),
                    stop_event=self._automation_stop_event,
                )
                self._foreground_checked_for = report_key
                self._foreground_check_result = check
                self._automation_report_event('foreground_state_check', details=check)
            else:
                check = self._foreground_check_result
            fields = dict(detection.get('fields') or {})
            fields['_foreground_state'] = check
            detection['fields'] = fields
            if check.get('status') == 'cancelled':
                return dict(detection, ok=False, code='AUTOMATION_STOPPED', message='用户已停止自动化')
            package = self._automation_current_package_name()
            if not check.get('confirmed') and permission_dialog_blocking(check):
                # Only the notification prompt blocks a page; dismiss it once
                # before spending a review round.
                check = self._automation_recover_permission_dialog_sync(package, check)
                self._foreground_check_result = check
                fields['_foreground_state'] = check
                detection['fields'] = fields
            if not check.get('confirmed'):
                # A market/guard app can take the foreground while the target
                # keeps running; that is not a launch failure, so reclaim focus
                # a bounded number of times before spending a review round.
                check = self._automation_restore_foreground_sync(package, check)
                self._foreground_check_result = check
                fields['_foreground_state'] = check
                detection['fields'] = fields
            if check.get('status') == 'cancelled':
                return dict(detection, ok=False, code='AUTOMATION_STOPPED', message='用户已停止自动化')
            if not check.get('confirmed'):
                return self._automation_enrich_launch_failure_sync(apply_foreground_review(detection, check))
        if report_key and should_check_network_dialog(detection) and getattr(self, '_network_dialog_checked_for', None) != report_key:
            self._network_dialog_checked_for = report_key
            package = self._automation_current_package_name()
            folder = os.path.join(os.path.dirname(__file__), 'diagnostics', 'network_dialogs', datetime.now().strftime('%Y-%m-%d'), os.path.basename(report_key) or package)
            check = probe_network_dialog(get_adb_path(), package, folder, stop_event=self._automation_stop_event)
            self._automation_report_event('network_dialog_check', details=check)
            if self._automation_stop_event.is_set():
                return dict(detection, ok=False, code='AUTOMATION_STOPPED', message='用户已停止自动化')
            if check.get('status') == 'google_login_review':
                return detection_review(detection.get('fields'), 'GOOGLE_LOGIN_REVIEW', check['note'])
            if check.get('status') in {'target_not_focused', 'focus_changed', 'focus_unavailable', 'focus_ambiguous'}:
                self._foreground_check_result = check
                return self._automation_enrich_launch_failure_sync(apply_foreground_review(detection, check))
            if check.get('confirmed'):
                fields = dict(detection.get('fields') or {})
                fields['_network_blocking_dialog'] = check
                return dict(detection, ok=False, code='NETWORK_BLOCKING_DIALOG', message=NETWORK_DIALOG_NOTE, fields=fields)
        if str(detection.get('code') or '').startswith(('APP_', 'LOGCAT_', 'ADB_', 'DEVICE_')) or detection.get('code') in {'AUTOMATION_STOPPED', 'AGGREGATION_RESTART_FAILED'}:
            return reconcile_detection_result(detection)
        fields = detection.get("fields")
        if (
            not isinstance(fields, dict)
            or not fields.get("ok", True)
            or fields.get("_runtime_code")
            or (has_aggregation_type(fields) and has_any_ad_unit_id(fields))
        ):
            return detection

        package_name = self._automation_current_package_name()
        self._safe_after(
            0,
            self._automation_log,
            "聚合类型或广告 ID 缺失，正在核对 Google Play 下载量",
        )
        proxy_var = getattr(self, "proxy_url_var", None)
        proxy_url = (
            proxy_var.get().strip() if proxy_var is not None else DEFAULT_PROXY_URL
        )
        installs_result = fetch_google_play_install_count(
            package_name, proxy_url=proxy_url
        )
        if not installs_result.get("ok"):
            recovered = self._automation_recheck_before_failure_sync(detection)
            if recovered is not detection:
                return recovered
            detection["_white_package_check_message"] = str(
                installs_result.get("message") or "Google Play 下载量未核实"
            )
            review_reason = (
                "Google Play 下载量读取失败"
                if installs_result.get("code") == "GOOGLE_PLAY_INSTALLS_QUERY_FAILED"
                else detection["_white_package_check_message"]
            )
            detection["message"] = (
                f"{detection.get('message', '聚合类型识别为空')}\n"
                f"白包复核：{review_reason}，未执行白包判定"
            )
            self._safe_after(
                0,
                self._automation_log,
                f"{installs_result.get('message', '下载量读取失败')}；保留原检测结论",
            )
            return finish_empty_setup_download_review(detection)

        fields["_google_play_installs"] = int(installs_result.get("installs") or 0)
        fields["_google_play_installs_text"] = str(
            installs_result.get("display") or ""
        ).strip()
        fields["_google_play_installs_source"] = "Google Play 官方页面"
        detection["fields"] = fields
        recovered = self._automation_recheck_before_failure_sync(detection)
        if recovered is not detection:
            return recovered
        issue = detection_field_issue(fields)
        if issue:
            detection.update({"ok": False, "code": issue[0], "message": issue[1]})
        if issue and issue[0] == "SUSPECTED_WHITE_PACKAGE":
            self._safe_after(
                0,
                self._automation_log,
                f"下载量为 {fields['_google_play_installs_text']}，疑似白包，暂不适配",
            )
        else:
            self._safe_after(
                0,
                self._automation_log,
                f"下载量为 {fields['_google_play_installs_text']}，未达到疑似白包条件",
            )
        return finish_empty_setup_download_review(detection)

    def _automation_complete_foreground_review_sync(self):
        fields = self._automation_fields or {}
        check = fields.get('_foreground_review_required') or {}
        result = apply_foreground_review({'fields': fields}, check)
        from detection_history import evidence_lines
        history = evidence_lines(fields)
        self._automation_comment_review(
            FOREGROUND_REVIEW_CODE,
            result['message'] + ('\n' + '\n'.join(history) if history else '')
            + '\n包名：' + self._automation_current_package_name(),
            specific_review_status(FOREGROUND_REVIEW_CODE, fields=fields),
        )
        return False

    def _automation_complete_detection_review_sync(self, result):
        from detection_review_notes import LOG_STATUS, SUPPLEMENT_STATUS, detector_stall_scope, detector_stall_signature
        stop = self.__dict__.get('_automation_stop_event')
        if result.get('code') == 'DETECTION_REPORT_INCOMPLETE' and stop is not None and stop.is_set():
            return False
        stalls = self.__dict__.get('_automation_detector_stalls')
        if self.__dict__.get('_automation_batch_active') and stalls is not None and result.get('code') == 'DETECTION_REPORT_INCOMPLETE':
            fields = result.get('fields') or {}
            scope = detector_stall_scope(self.__dict__.get('_automation_raw_log_archive'),
                                         self._automation_current_package_name(), self._cached_uid)
            if scope and (signature := detector_stall_signature(fields)):
                stalls[scope] = (signature, fields['_detector_progress']['pid'], time.monotonic())
                if len(stalls) > 128:
                    stalls.pop(next(iter(stalls)))
        status = {'DETECTION_STAGE_TIMEOUT':'检测超时待复检', 'GOOGLE_LOGIN_REVIEW':'Google登录待人工确认',
                  'DETECTION_REPORT_INCOMPLETE':'参数提取异常',
                  'DETECTION_LOG_INCOMPLETE':LOG_STATUS, 'DETECTION_SUPPLEMENT_FAILED':SUPPLEMENT_STATUS,
                  'DETECTION_SDK_ENVIRONMENT_REVIEW':'SDK环境待复检',
                  'INJECTION_NETWORK_REVIEW':'注入网络异常待复检',
                  'APP_LAUNCH_ENTRY_REVIEW':'启动入口待复检',
                  'DETECTION_RETRY_CHANGED':specific_review_status(
                      'DETECTION_RETRY_CHANGED', result.get('message'), result.get('fields'))}.get(
            result.get('code'), automation_failure_status(result.get('code'), result.get('message')))
        if result.get('code') == 'DETECTION_STAGE_TIMEOUT':
            summary, details = format_detection_timeout_evidence(result.get('fields') or {})
            if summary:
                self._automation_comment_review(
                    result['code'],
                    '\n'.join([result['message'], summary, *details,
                               '包名：' + self._automation_current_package_name()]),
                    status, display_status=f'{status} · {summary}',
                )
                return False
        if result.get('code') == 'DETECTION_RETRY_CHANGED':
            # Preserve parameter candidates in the normal task description;
            # the current backend fields remain untouched and fail validation.
            try:
                self._automation_fill_asana_sync(
                    allow_unsupported_attribution=True, allow_missing_aggregation=True,
                    terminal_note=result['message'])
            except Exception as exc:
                self._safe_after(0, self._automation_log, f'各轮检测证据回填 Asana 描述失败：{exc}')
            result = dict(result, message=result['message'] + '\n' + format_detection_review_evidence(self._automation_fields))
        if result.get('code') == ART_RUNTIME_REVIEW_CODE:
            self._automation_comment_review(result['code'],
                result['message'] + '\n包名：' + self._automation_current_package_name(),
                ART_RUNTIME_REVIEW_STATUS, write_comment=False)
            return False
        self._automation_comment_review(result['code'],
            result['message'] + '\n包名：' + self._automation_current_package_name(), status)
        return False

    def _automation_enrich_launch_failure_sync(self, detection):
        if detection.get('ok') or detection.get('code') not in {*LAUNCH_FAILURE_CODES, FOREGROUND_REVIEW_CODE}:
            return detection
        if detection.get('code') == FOREGROUND_REVIEW_CODE and not self.__dict__.get('_automation_launch_started_at'):
            return detection
        fields = dict(detection.get('fields') or {})
        if fields.get('_launch_diagnostics'):
            return detection
        package = self._automation_current_package_name()
        started = getattr(self, '_automation_launch_started_at', None)
        key = (getattr(self, '_automation_report_path', ''), package, started)
        cached = getattr(self, '_automation_launch_diagnostic_cache', None)
        if cached and cached[0] == key:
            details = cached[1]
        else:
            recorder = getattr(self, '_automation_raw_log_archive', None)
            try:
                details = collect_launch_failure_diagnostics(get_adb_path(), package,
                    started_at=started, attempts=getattr(self, '_automation_launch_attempts', []),
                    device_serial=getattr(recorder, 'device_serial', None) if recorder else None,
                    stop_event=self._automation_stop_event)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                details = {'status': 'unavailable', 'reason_code': 'UNKNOWN',
                           'reason': '启动诊断未完成，保留原启动结果', 'error_type': type(exc).__name__}
            self._automation_launch_diagnostic_cache = (key, details)
            self._automation_report_event('launch_failure_diagnostics', details=details)
        if details.get('status') == 'cancelled':
            raise RuntimeError('用户已停止自动化')
        fields['_launch_diagnostics'] = details
        message = str(detection.get('message') or '启动失败') + '\n启动诊断：' + format_launch_diagnostics(details)
        result = dict(detection, fields=fields, message=message)
        if details.get('device_code'):
            result['code'] = details['device_code']
            fields['_runtime_code'] = result['code']
        elif (details.get('time_verified') and (details.get('process_state') == 'not_observed'
              or str((details.get('crash_evidence') or {}).get('pid') or '') in
                 {str(pid) for pid in details.get('pids', [])})
              and (details.get('crash_evidence') or {}).get('crashed')):
            crash = details['crash_evidence']
            crash_code = 'INJECTION_NETWORK_REVIEW' if crash.get('injected_network_failure') else 'APP_CRASHED'
            result.update(code=crash_code, runtime=crash)
            result['message'] = ('注入网络线程崩溃，待复检' if crash.get('injected_network_failure')
                                 else '本轮日志确认目标应用崩溃：' + str(crash.get('reason') or '运行异常'))
            if crash.get('summary'):
                result['message'] += '\n关键崩溃日志：\n' + crash['summary']
            fields.pop('_foreground_review_required', None)
            fields.pop('_detection_environment_review', None)
            fields.update(_runtime_code=crash_code, _runtime_summary=crash.get('summary', ''),
                _runtime_reason=crash.get('reason', ''), _runtime_root_cause=crash.get('root_cause', ''),
                _runtime_rule_id=crash.get('rule_id', ''), _runtime_evidence_fingerprint=crash.get('evidence_fingerprint', ''))
        elif details.get('reason_code') == 'SYSTEM_FORCE_STOP':
            # Keep the existing business code; explain the observed stop rather
            # than calling a missing process a crash or an invalid package.
            result['message'] = format_launch_diagnostics(details) + '\n人工检查：核对停止操作来源后再测试。'
        elif details.get('reason_code') in {'NO_LAUNCHER', 'ACTIVITY_NOT_FOUND', 'PERMISSION_DENIED'}:
            result['code'] = 'APP_LAUNCH_ENTRY_REVIEW'
            fields['_runtime_code'] = result['code']
        from launch_recovery import apply_launch_diagnostics
        result = apply_launch_diagnostics(result, details)
        from detection_history import evidence_lines
        if fields.get('_launch_detection_history'):
            history = evidence_lines(result['fields'])
            if history:
                result['message'] += '\n' + '\n'.join(history)
        return result

    def _automation_handle_launch_device_failure_sync(self, detection):
        if detection.get('code') not in AUTOMATION_INFRASTRUCTURE_FAILURE_CODES or not (
                detection.get('fields') or {}).get('_launch_diagnostics'):
            return False
        self._automation_task_outcome = 'needs_review'
        self._automation_last_result_code = detection['code']
        self._automation_last_result_message = detection['message']
        self._automation_deferred_failure = None
        self._automation_stop_event.set()
        self._automation_finish_report('needs_review', detection['code'], detection['message'])
        self._safe_after(0, self._automation_log, detection['message'] + '\n设备异常，停止队列并保留包体结论')
        self._safe_after(0, self._automation_set_status, '设备异常，待恢复后复检', '#ef6c00')
        return True

    def _automation_handle_unconfirmed_launch_sync(self, result, *, submission=None, resume_clear=False):
        """Close a terminal launch failure before reporting the adaptation outcome."""
        code = 'APP_LAUNCH_NOT_CONFIRMED'
        if result.get('ok') or result.get('code') != code:
            return False
        if self._automation_stop_event.is_set():
            return True
        package = self._automation_current_package_name()
        detail = str(result.get('message') or '').strip()
        expected_record = None
        restore_record = None
        replay_displayed = any((result.get(kind) or {}).get('displayed')
                               for kind in ('interstitial', 'rewarded'))
        if submission and submission.get('ok') and not replay_displayed:
            from backend_write_guard import BackendWriteJournal
            from automation_adaptation import derive_backend_submit_url
            try:
                endpoint = derive_backend_submit_url(self.cp_adapt_api_url_var.get().strip())
                initial = submission.get('snapshot_path')
                last = self.__dict__.get('_automation_last_backend_receipt') or initial
                records = BackendWriteJournal().provisional_aggregation_record(
                    endpoint, package, initial, last)
                if records:
                    restore_record, expected_record = records
            except (OSError, ValueError):
                pass
        cleared = None
        if (expected_record is not None or resume_clear) and private_feature_enabled('backend_submission'):
            cleared = clear_backend_adaptation_via_api(
                package,
                api_url=self.cp_adapt_api_url_var.get().strip(),
                x_token=self.cp_adapt_x_token_var.get().strip(),
                token=self.cp_adapt_token_var.get().strip(),
                user_name=self.cp_adapt_assign_var.get().strip() or 'rain',
                note=LAUNCH_UNCONFIRMED_NOTE, aggregation_only=True,
                expected_record=expected_record, restore_record=restore_record, resume_only=resume_clear,
                stop_event=self._automation_stop_event,
                cache_context={'kind': 'launch_unconfirmed', 'appid': self._automation_current_appid(),
                               'provisional': True},
            )
        if cleared is not None:
            self._automation_report_event('backend_launch_failure_clear',
                status='success' if cleared.get('ok') else 'failed',
                details={'code': cleared.get('code'), 'snapshot_path': cleared.get('snapshot_path')})
        message = f'{LAUNCH_UNCONFIRMED_NOTE}\n包名：{package}'
        if detail and detail != LAUNCH_UNCONFIRMED_NOTE:
            message += '\n' + detail
        if (self.__dict__.get('_automation_batch_device_profile') or {}).get('is_g99'):
            message += '\nG99复核：未取得该包的崩溃堆栈，待人工复检。'
        runtime = result.get('runtime') or {}
        detected = result.get('fields') or {}
        reason = str(runtime.get('reason') or detected.get('_runtime_reason') or '').strip()
        summary = str(runtime.get('summary') or detected.get('_runtime_summary') or '').strip()
        if reason:
            message += '\n运行状态说明：' + reason
        if summary:
            message += '\n关键运行日志：\n' + summary
        if cleared and cleared.get('ok'):
            self._automation_fields = launch_unconfirmed_fields(cleared.get('backend_record') or {})
            self._automation_replay_id_candidates = {}
            self._safe_after(0, self._automation_render_fields,
                             self._automation_fields, self._automation_context_version)
            if self._automation_current_task_gid():
                try:
                    self._automation_fill_asana_sync(allow_missing_aggregation=True,
                        allow_unsupported_attribution=True, terminal_note=LAUNCH_UNCONFIRMED_NOTE)
                except Exception as exc:
                    message += '\nAsana 描述同步失败：' + str(exc)
        elif cleared is not None:
            message += '\n后台清空未确认：' + str(cleared.get('message') or '')
        self._automation_comment_review(code, message, '启动未确认，待人工复检',
                                        write_comment=bool(cleared and cleared.get('ok')))
        return True

    def _automation_extract_fields(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        self._automation_clear_detected_fields("正在提取当前应用参数...")
        context_version = self._automation_context_version
        self._automation_set_running(True)
        self._automation_set_status("正在提取参数...", "#ef6c00")
        self._automation_begin_report("single")

        def _run():
            try:
                self._safe_after(
                    0,
                    self._automation_log,
                    "[ADB 前置] 配置、推送、构建、UID 和 UID 日志过滤",
                )
                initial_fields = self._automation_prepare_detection_sync()
                runtime_monitor = PackageRuntimeMonitor(
                    self._automation_current_package_name(),
                    launch_started_at=self.__dict__.get('_automation_launch_started_at'),
                    auto_recover_anr=True,
                    on_event=lambda text: self._safe_after(
                        0, self._automation_log, f"ADB | {text}"
                    ),
                )
                result = detect_aggregation_with_one_retry(
                    self._automation_current_package_name(),
                    lambda: self._automation_extract_logcat_fields(),
                    first_fields=initial_fields,
                    stop_event=self._automation_stop_event,
                    on_progress=lambda text: self._safe_after(
                        0, self._automation_log, text
                    ),
                    runtime_check=runtime_monitor.poll,
                    runtime_reset=lambda: runtime_monitor.reset(
                        launch_started_at=self.__dict__.get('_automation_launch_started_at')),
                    before_restart=self._automation_reset_detection_log_window,
                    final_extract_fields=lambda: self._automation_extract_logcat_fields(final_only=True),
                    final_supplement_fields=lambda: self._automation_extract_logcat_fields(force_supplements=True),
                    initial_phase_budget=self.__dict__.pop('_automation_initial_detection_budget', None),
                )
                result = reconcile_detection_result(result)
                result = self._automation_enrich_launch_failure_sync(result)
                result = self._automation_apply_manifest_attribution_fallback_sync(
                    result
                )
                result = self._automation_apply_suspected_white_package_rule_sync(
                    result
                )
                data = result.get("fields") or {}
                if context_version != self._automation_context_version:
                    self._safe_after(
                        0,
                        self._automation_log,
                        "已丢弃上一应用延迟返回的聚合参数",
                    )
                    return
                self._automation_fields = data
                if data:
                    self._safe_after(
                        0,
                        self._automation_render_fields,
                        data,
                        context_version,
                    )
                if (result.get('code') == 'AGGREGATION_RESULT_INCOMPLETE'
                        and data.get('_admob_prefs_pending_validation')):
                    if APKToolApp._automation_maybe_multiplatform_sync(self, allow_admob_preferences=True) is not None:
                        return
                if result.get("ok"):
                    self._safe_after(
                        0, self._automation_log, result.get("message", "聚合参数提取完成")
                    )
                    assessment = build_aggregation_assessment(data)
                    if (
                        (
                            assessment.get("confidence") == "高"
                            or data.get("_aggregation_type_inferred")
                            or data.get("_max_aggregation_type_inferred")
                        )
                        and assessment.get("auto_submit")
                    ):
                        self._safe_after(
                            0,
                            self._automation_log,
                            (
                                "video/inter 已按规则推断为 IronSource，"
                                "自动继续回填 → 提交 → 回放"
                                if data.get("_aggregation_type_inferred")
                                else (
                                    "AppLovin SDK Key 与广告 ID 已临时推断为 MAX，"
                                    "自动继续回填 → 提交 → 回放"
                                    if data.get("_max_aggregation_type_inferred")
                                    else "高置信度且参数校验通过，自动继续回填 → 提交 → 回放"
                                )
                            ),
                        )
                        self._automation_execute_post_detection_sync()
                    else:
                        self._safe_after(
                            0, self._automation_set_status, "参数待校对", "#ef6c00"
                        )
                    return
                trial = self._automation_try_missing_af_key_replay_sync(result)
                if trial is not None:
                    return
                if self._automation_handle_launch_device_failure_sync(result):
                    return
                if self._automation_handle_unconfirmed_launch_sync(result):
                    return
                if result.get('code') in DETECTION_REVIEW_CODES:
                    self._automation_complete_detection_review_sync(result)
                    return
                if result.get('code') == FOREGROUND_REVIEW_CODE:
                    self._automation_complete_foreground_review_sync()
                    return
                if result.get('code') == 'NETWORK_BLOCKING_DIALOG':
                    self._automation_complete_network_dialog_sync()
                    return
                message = result.get("message", "聚合参数提取失败")
                if result.get("code") in {
                    "AGGREGATION_TYPE_EMPTY",
                    "AD_IDS_EMPTY",
                } and non_game_empty_backend_note(data):
                    self._automation_complete_non_game_empty_detection_sync(message)
                    return
                if result.get("code") == "UNSUPPORTED_ATTRIBUTION":
                    # A non-whitelisted or unknown attribution is still a
                    # valid aggregation detection result.  Persist all fields
                    # before ending this task, just like the batch path.
                    self._automation_complete_unsupported_attribution_sync(
                        message
                    )
                    return
                if result.get("code") == TRADPLUS_AD_IDS_EMPTY_CODE:
                    self._automation_complete_tradplus_empty_ids_sync()
                    return
                if result.get("code") == "UNSUPPORTED_AGGREGATION":
                    self._automation_complete_unsupported_aggregation_sync(
                        message
                    )
                    return
                if result.get("code") == "SUSPECTED_WHITE_PACKAGE":
                    self._automation_complete_suspected_white_package_sync(
                        message
                    )
                    return
                else:
                    self._automation_persist_detected_failure_fields_sync(
                        result.get("code", ""), message
                    )
                    self._automation_mark_failed(
                        message, code=result.get("code", "")
                    )
                if result.get("code") in {
                    "AGGREGATION_TYPE_EMPTY",
                    "AGGREGATION_RESULT_INCOMPLETE",
                    "AF_KEY_EMPTY",
                    "APPLOVIN_SDK_KEY_EMPTY",
                    "AD_IDS_EMPTY",
                    "UNSUPPORTED_ATTRIBUTION",
                    "APP_CRASHED",
                    "APP_EXITED_DURING_AUTOMATION",
                    "APP_LAUNCH_NOT_CONFIRMED",
                }:
                    package_name = self._automation_current_package_name()
                    runtime_evidence = result.get("runtime") or {}
                    runtime_fields = result.get("fields") or {}
                    runtime_summary = str(
                        runtime_evidence.get("summary")
                        or runtime_fields.get("_runtime_summary")
                        or ""
                    ).strip()
                    runtime_rule_id = str(
                        runtime_evidence.get("rule_id")
                        or runtime_fields.get("_runtime_rule_id")
                        or ""
                    ).strip()
                    runtime_fingerprint = str(
                        runtime_evidence.get("evidence_fingerprint")
                        or runtime_fields.get("_runtime_evidence_fingerprint")
                        or ""
                    ).strip()
                    runtime_unknown = str(
                        runtime_evidence.get("unknown_signature")
                        or runtime_fields.get("_runtime_unknown_signature")
                        or ""
                    ).strip()
                    runtime_reason = str(
                        runtime_evidence.get("root_cause")
                        or runtime_fields.get("_runtime_root_cause")
                        or runtime_evidence.get("reason")
                        or runtime_fields.get("_runtime_reason")
                        or ""
                    ).strip()
                    runtime_candidates = [
                        str(value or "").strip()
                        for value in (
                            runtime_fields.get("运行时候选广告ID")
                            or runtime_fields.get("AdMob运行时候选ID")
                            or []
                        )
                        if str(value or "").strip()
                    ]
                    runtime_metadata = ""
                    if runtime_reason:
                        label = (
                            "崩溃原因" if result.get("code") == "APP_CRASHED"
                            else "运行状态说明"
                        )
                        runtime_metadata += f"\n{label}：{runtime_reason}"
                    if runtime_rule_id:
                        runtime_metadata += f"\n规则编号：{runtime_rule_id}"
                    if runtime_fingerprint:
                        runtime_metadata += f"\n证据指纹：{runtime_fingerprint}"
                    if runtime_unknown:
                        runtime_metadata += f"\n未知异常模式：{runtime_unknown}"
                    if runtime_candidates:
                        runtime_metadata += (
                            "\n运行时候选广告ID："
                            + ", ".join(runtime_candidates)
                        )
                    self._automation_comment_failure(
                        result.get("code"),
                        f"{message}\n包名：{package_name}"
                        + (
                            f"\n{'关键崩溃日志' if result.get('code') == 'APP_CRASHED' else '关键运行日志'}：\n{runtime_summary}"
                            if runtime_summary else ""
                        )
                        + runtime_metadata,
                    )
            except AutomationVPNUnavailable as exc:
                self._automation_finish_report('interrupted', exc.code, str(exc))
            except Exception as exc:
                if self._automation_stop_event.is_set() or "用户已停止" in str(exc):
                    self._safe_after(
                        0, self._automation_log, "聚合参数提取已由用户停止"
                    )
                    self._safe_after(
                        0, self._automation_set_status, "自动化已停止", "#ef6c00"
                    )
                    self._automation_finish_report(
                        "interrupted",
                        "AUTOMATION_INTERRUPTED",
                        "聚合参数提取已由用户停止",
                    )
                elif isinstance(exc, AutomationTaskRequeued):
                    self._automation_requeue_missing_package(str(exc))
                else:
                    message = f"聚合参数提取失败: {exc}"
                    self._automation_mark_failed(message, code="AUTOMATION_PREPARE_FAILED")
                    self._automation_finish_report(
                        "failed", "AUTOMATION_PREPARE_FAILED", message
                    )
            finally:
                self._automation_cleanup_current_app_sync("聚合参数检查结束")
                self._safe_after(0, self._automation_set_running, False)

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _automation_asana_client(self):
        pat = self.asana_pat_var.get().strip()
        if not pat:
            raise ValueError("请先在数据同步页填写 Asana PAT")
        return build_asana_client(pat)

    def _automation_current_task_gid(self) -> str:
        """Return the immutable worker target, falling back before a run starts."""
        return (
            str(self._automation_active_task_gid or "").strip()
            or self.automation_task_gid_var.get().strip()
        )

    def _automation_current_package_name(self) -> str:
        """Return the immutable worker package, falling back before a run starts."""
        return (
            str(self._automation_active_package_name or "").strip()
            or self.automation_package_var.get().strip()
        )

    def _automation_current_appid(self) -> str:
        """Return the immutable worker appid, falling back before a run starts."""
        return (
            str(self._automation_active_appid or "").strip()
            or self.automation_appid_var.get().strip()
        )

    def _automation_fill_asana_sync(
        self,
        *,
        allow_unsupported_attribution: bool = False,
        allow_missing_aggregation: bool = False,
        terminal_note: str = "",
    ) -> str:
        self._automation_set_batch_stage("回填 Asana")
        if not private_feature_enabled("asana_write"):
            raise PermissionError("当前版本未启用 Asana 自动写入权限")
        if not self._automation_fields:
            raise ValueError("请先提取并校对聚合参数")
        if (
            not has_aggregation_type(self._automation_fields)
            and not allow_missing_aggregation
        ):
            raise ValueError("聚合类型识别为空，不能回填 Asana 描述")
        task_gid = self._automation_current_task_gid()
        client = self._automation_asana_client()
        try:
            merged = update_asana_aggregation_notes(
                client,
                task_gid,
                self._automation_task_notes,
                self._automation_fields,
                allow_unsupported_attribution=allow_unsupported_attribution,
                allow_missing_aggregation=allow_missing_aggregation,
                terminal_note=terminal_note,
            )
        except Exception:
            self._automation_report_event("asana_notes_written", status="failed")
            raise
        self._automation_task_notes = merged
        self._automation_report_event(
            "asana_notes_written", status="success",
            details={"allow_missing_aggregation": allow_missing_aggregation},
        )
        return merged

    def _automation_persist_detected_failure_fields_sync(
        self, code: str, message: str
    ) -> bool:
        """Keep usable detection evidence in Asana without backend submission."""
        if code not in {
            "AF_KEY_EMPTY",
            "APPLOVIN_SDK_KEY_EMPTY",
            "AD_IDS_EMPTY",
            "AGGREGATION_RESULT_INCOMPLETE",
            "AGGREGATION_TYPE_EMPTY",
        }:
            return False
        missing_aggregation = not has_aggregation_type(self._automation_fields)
        if missing_aggregation and code not in {
            "AGGREGATION_RESULT_INCOMPLETE",
            "AGGREGATION_TYPE_EMPTY",
        }:
            return False
        if not self._automation_fields:
            # A completed detection can have no extracted fields at all. Keep
            # the empty parameter block and conclusion in Asana in that case.
            self._automation_fields = {"最终判断": ""}
        try:
            if missing_aggregation:
                terminal_note = str(message or "聚合类型识别为空").splitlines()[0]
                review_evidence = format_detection_review_evidence(
                    self._automation_fields
                )
                if review_evidence:
                    terminal_note += "\n" + review_evidence
                self._automation_fill_asana_sync(
                    allow_unsupported_attribution=True,
                    allow_missing_aggregation=True,
                    terminal_note=terminal_note,
                )
            else:
                if code == "APPLOVIN_SDK_KEY_EMPTY":
                    self._automation_fill_asana_sync(terminal_note=message)
                else:
                    self._automation_fill_asana_sync()
        except Exception as exc:
            self._safe_after(
                0,
                self._automation_log,
                f"检测结果回填 Asana 描述失败：{exc}",
            )
            return False
        self._safe_after(
            0,
            self._automation_log,
            f"检测结果已回填至 Asana 描述；因{message}，未提交适配后台",
        )
        return True

    def _automation_fill_asana(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        self._automation_set_running(True)
        self._automation_set_status("正在回填 Asana...", "#ef6c00")

        def _run():
            try:
                self._automation_fill_asana_sync()
                self._safe_after(0, self._automation_log, "聚合参数已回填至 Asana 描述")
                self._safe_after(0, self._automation_set_status, "Asana 回填完成", "#2e7d32")
            except Exception as exc:
                self._safe_after(0, self._automation_log, f"Asana 回填失败: {exc}")
                self._safe_after(0, self._automation_set_status, "Asana 回填失败", "#e53935")
            finally:
                self._safe_after(0, self._automation_set_running, False)

        threading.Thread(target=_run, daemon=True).start()

    def _automation_submit_backend_sync(
        self, *, allow_unsupported_attribution: bool = False
    ) -> dict:
        self.__dict__.pop('_automation_replay_candidate_receipt', None)
        self._automation_set_batch_stage("提交适配后台")
        if not private_feature_enabled("backend_submission"):
            return {
                "ok": False,
                "code": "PERMISSION_DENIED",
                "message": "当前版本未启用适配后台自动提交权限",
            }
        if not self._automation_fields:
            raise ValueError("请先提取并校对聚合参数")
        last_result = {}
        attempts = 0
        report_scope = (self.__dict__.get('_automation_report_path'),
                        self.__dict__.get('_automation_context_version'))

        def _submit():
            nonlocal last_result, attempts
            attempts += 1
            trial_options = {}
            if self.__dict__.get('_automation_missing_af_key_trial_package') == self._automation_current_package_name():
                trial_options['allow_missing_af_key'] = True
            last_result = submit_backend_via_api(
                self._automation_fields,
                self._automation_current_package_name(),
                api_url=self.cp_adapt_api_url_var.get().strip(),
                x_token=self.cp_adapt_x_token_var.get().strip(),
                token=self.cp_adapt_token_var.get().strip(),
                user_name=self.cp_adapt_assign_var.get().strip() or "rain",
                stop_event=self._automation_stop_event,
                allow_unsupported_attribution=allow_unsupported_attribution,
                **trial_options,
            )
            if not last_result.get("ok") and is_transient_automation_error(
                last_result.get("message", "")
            ):
                raise RuntimeError(last_result.get("message") or "后台连接暂时失败")
            return last_result

        def _on_retry(next_attempt, total_attempts, exc, delay):
            message = (
                f"后台提交遇到瞬时网络错误：{exc}；"
                f"{delay:g} 秒后执行第 {next_attempt}/{total_attempts} 次尝试"
            )
            self._safe_after(0, self._automation_log, message)
            self._automation_report_event(
                "retry",
                status="retrying",
                message=message,
                details={"operation": "backend_submit", "attempt": next_attempt},
            )

        try:
            submitted = run_with_retry(
                _submit,
                attempts=3,
                delays=(2.0, 4.0),
                on_retry=_on_retry,
                stop_event=self._automation_stop_event,
            )
            self._automation_last_backend_receipt = submitted.get('snapshot_path') if submitted.get('ok') else None
            if attempts == 1 and self._automation_last_backend_receipt:
                # A prior attempt may have committed before a timeout. Its
                # retry receipt cannot establish the original configuration.
                self._automation_replay_candidate_receipt = (*report_scope, self._automation_last_backend_receipt)
            self._automation_report_event(
                "backend_submitted",
                status=("success" if submitted.get("ok")
                        else "skipped" if is_backend_package_missing(submitted.get("code"), submitted.get("message"))
                        else "failed"),
                details={"code": str(submitted.get("code") or "")[:80],
                         "snapshot_path": str(submitted.get("snapshot_path") or "")},
            )
            return submitted
        except RuntimeError:
            if last_result:
                self._automation_report_event(
                    "backend_submitted", status="failed",
                    details={"code": str(last_result.get("code") or "")[:80]},
                )
                return last_result
            raise

    def _automation_clear_inferred_backend_sync(
        self,
        note: str,
    ) -> dict:
        """Rollback the provisional video/inter submission after replay failure."""
        return clear_backend_adaptation_via_api(
            self._automation_current_package_name(),
            api_url=self.cp_adapt_api_url_var.get().strip(),
            x_token=self.cp_adapt_x_token_var.get().strip(),
            token=self.cp_adapt_token_var.get().strip(),
            user_name=self.cp_adapt_assign_var.get().strip() or "rain",
            note=note,
            stop_event=self._automation_stop_event,
            on_progress=lambda text: self._safe_after(0, self._automation_log, text),
            cache_context=({'kind': 'suspected_white', 'fields': dict(self._automation_fields),
                            'appid': self._automation_current_appid()}
                           if note == WHITE_PACKAGE_BACKEND_NOTE else None),
        )

    def _automation_resume_terminal_cache_sync(self):
        """Resume a saved terminal cache step before collecting device evidence."""
        if 'cp_adapt_api_url_var' not in self.__dict__:
            return None
        from backend_write_guard import BackendWriteJournal
        from automation_adaptation import derive_backend_submit_url
        try:
            endpoint = derive_backend_submit_url(self.cp_adapt_api_url_var.get().strip())
            pending = BackendWriteJournal().pending_cache(endpoint, self._automation_current_package_name())
        except (ValueError, OSError):
            return None
        if not pending:
            return None
        _, saved = pending
        context = saved.get('cache_context') or {}
        intent = saved.get('cache_intent') or {}
        if not isinstance(context, dict) or not isinstance(intent, dict):
            return None
        if (context.get('kind') == 'launch_unconfirmed'
                and context.get('provisional') is True
                and intent.get('note') == LAUNCH_UNCONFIRMED_NOTE
                and context.get('appid') == self._automation_current_appid()
                and intent.get('user_name') == (self.cp_adapt_assign_var.get().strip() or 'rain')):
            self._automation_handle_unconfirmed_launch_sync(
                {'code': 'APP_LAUNCH_NOT_CONFIRMED'}, resume_clear=True)
            return False
        if (context.get('kind') != 'suspected_white' or intent.get('note') != WHITE_PACKAGE_BACKEND_NOTE
                or context.get('appid') != self._automation_current_appid()
                or intent.get('user_name') != (self.cp_adapt_assign_var.get().strip() or 'rain')
                or not isinstance(context.get('fields'), dict)):
            return None
        self._automation_fields = dict(context['fields'])
        self._safe_after(0, self._automation_log,
            '发现上次未完成的终态缓存刷新；先回读校验后台，仅恢复剩余步骤，不重新提取参数')
        return self._automation_complete_suspected_white_package_sync('恢复上次暂不适配结论的缓存同步步骤')

    def _automation_handle_replay_type_change_sync(self, replay: dict) -> bool:
        """Replace provisional placements with authoritative platform-owned units."""
        detected_fields = dict(replay.get("detected_fields") or {})
        verdict = normalize_optional_parameter(detected_fields.get("最终判断"))
        assessment = build_aggregation_assessment(detected_fields)
        label = "LevelPlay" if "levelplay" in verdict.casefold() else "MAX"
        if (
            not is_authoritative_aggregation_upgrade(self._automation_fields, detected_fields)
            or assessment.get("confidence") != "高"
            or not assessment.get("auto_submit")
        ):
            return self._automation_handle_inferred_replay_failure_sync(replay)

        self._safe_after(
            0,
            self._automation_log,
            f"回放期间明确识别为 {label}；正在先清空临时 IronSource 参数",
        )
        cleared = self._automation_clear_inferred_backend_sync(
            note=f"回放检测到 {label}，清理临时 IronSource 参数"
        )
        self._safe_after(0, self._automation_log, cleared.get("message", ""))
        if not cleared.get("ok"):
            message = (
                f"检测到聚合类型变为 {label}，但清空旧 IronSource 参数失败；"
                "为避免混合配置，已停止自动化"
            )
            self._automation_mark_failed(message)
            self._automation_comment_failure(
                cleared.get("code", "AGGREGATION_TYPE_CHANGE_CLEAR_FAILED"),
                message + "\n" + cleared.get("message", ""),
            )
            return False

        detected_fields["_aggregation_type_changed_during_replay"] = True
        detected_fields.pop("_aggregation_type_inferred", None)
        self._automation_fields = detected_fields
        # The authoritative result owns a different set of ad-unit
        # candidates.  Never reuse the provisional IronSource candidate state.
        self._automation_replay_id_candidates = {}
        self._safe_after(
            0,
            self._automation_render_fields,
            detected_fields,
            self._automation_context_version,
        )
        self._safe_after(
            0,
            self._automation_log,
            f"旧 IronSource 参数已置空；改用回放期间检测到的 {label} 参数",
        )
        # Reuse the standard tail: replace Asana data, submit new platform fields,
        # clear/read back cache, then start a fresh platform-owned replay.
        return self._automation_execute_post_detection_sync()

    def _automation_handle_inferred_replay_failure_sync(
        self, replay: dict
    ) -> bool:
        """Remove unverified provisional data without rejecting the package."""
        if replay.get('code') in REPLAY_BUDGET_CODES:
            self._automation_handle_unverified_replay(replay)
            return False
        if replay.get('code') in ADMOB_ENV_CODES:
            self._automation_handle_replay_environment(replay)
            return False
        package_name = self._automation_current_package_name()
        replay_message = replay.get("message", "聚合广告回放失败")

        # ``video`` / ``inter`` are only provisional IronSource placeholders.
        # A replay without a verified display does not disprove mediation.
        # Restore the raw detection evidence before a possible manual review.
        terminal_fields = dict(self._automation_fields or {})
        if (
            is_inferred_aggregation_result(terminal_fields)
            and not replay.get("ok")
            and not any(
                (replay.get(ad_type) or {}).get("displayed")
                for ad_type in (INTERSTITIAL, REWARDED)
            )
            and replay.get("code") in {
                "REPLAY_NOT_TRIGGERED", "REPLAY_TIMEOUT",
                "REPLAY_ID_CANDIDATES_EXHAUSTED", "REPLAY_UNVERIFIED",
            }
        ):
            terminal_fields["_inferred_ironsource_failed_replay_code"] = replay["code"]
        terminal_fields["最终判断"] = ""
        terminal_fields["激励视频聚合id"] = ""
        terminal_fields["插屏聚合id"] = ""
        terminal_fields.pop("_aggregation_type_inferred", None)
        self._automation_fields = terminal_fields
        self._automation_replay_id_candidates = {}
        white_package_detection = (
            self._automation_apply_suspected_white_package_rule_sync(
                {
                    "ok": False,
                    "code": "AGGREGATION_TYPE_EMPTY",
                    "message": "聚合类型识别为空",
                    "fields": terminal_fields,
                }
            )
            if not self._automation_stop_event.is_set()
            else {}
        )
        if white_package_detection.get("code") == "SUSPECTED_WHITE_PACKAGE":
            self._automation_fields = white_package_detection["fields"]
            self._safe_after(
                0,
                self._automation_log,
                "临时 IronSource 尚未验证；低下载量且缺少证据，疑似白包，暂不适配",
            )
            result = self._automation_complete_suspected_white_package_sync(
                f"{white_package_detection.get('message', WHITE_PACKAGE_BACKEND_NOTE)}"
                f"\n临时 IronSource 回放结果：{replay_message}",
                clear_provisional=True,
            )
            if replay.get("code") == "LOGCAT_ENDED" and self._automation_batch_active:
                self._automation_stop_event.set()
            return result

        self._safe_after(
            0,
            self._automation_log,
            "推断 IronSource 回放未成功，正在清空刚提交的后台适配参数",
        )
        cleared = self._automation_clear_inferred_backend_sync(
            note=INFERRED_AGGREGATION_REVIEW_NOTE
        )
        self._safe_after(0, self._automation_log, cleared.get("message", ""))
        if not cleared.get("ok"):
            message = (
                f"临时参数清空失败，需要人工立即处理；包名：{package_name}；"
                f"回放：{replay_message}；后台：{cleared.get('message', '未知错误')}"
            )
            self._automation_mark_failed(message)
            self._automation_comment_failure(
                cleared.get("code", "INFERRED_AGGREGATION_CLEAR_FAILED"), message
            )
            if self._automation_batch_active:
                self._automation_stop_event.set()
            return False
        if replay.get("code") == "REPLAY_CANCELLED" and self._automation_stop_event.is_set():
            self._safe_after(0, self._automation_set_status, "自动化已停止", "#ef6c00")
            return False

        description_error = ""
        try:
            self._automation_fill_asana_sync(
                allow_missing_aggregation=True,
                terminal_note=INFERRED_AGGREGATION_REVIEW_NOTE,
            )
            self._safe_after(
                0,
                self._automation_log,
                "待复检结论已回填至 Asana 描述",
            )
        except Exception as exc:
            description_error = str(exc)
            self._safe_after(
                0,
                self._automation_log,
                f"Asana 待复检描述回填失败: {exc}",
            )

        comment_lines = [
            INFERRED_AGGREGATION_REVIEW_NOTE,
            f"包名：{package_name}",
            f"回放结果：{replay_message}",
            f"回放代码：{replay.get('code', '未知')}",
            f"后台清空：{cleared.get('message', '未返回结果')}",
        ]
        white_check_message = str(
            white_package_detection.get("_white_package_check_message") or ""
        ).strip()
        if white_check_message:
            comment_lines.append(f"疑似白包条件未核实：{white_check_message}")
        if description_error:
            comment_lines.append(f"Asana 描述回填失败：{description_error}")
        self._automation_comment_review(
            "INFERRED_REPLAY_UNVERIFIED",
            "\n".join(comment_lines),
            "聚合推断待复检",
        )
        if replay.get("code") == "LOGCAT_ENDED" and self._automation_batch_active:
            self._automation_stop_event.set()
        return False

    def _automation_handle_inferred_max_replay_failure_sync(
        self, replay: dict
    ) -> bool:
        """Clear unverified MAX submission while preserving real ad IDs."""
        if replay.get('code') in REPLAY_BUDGET_CODES:
            self._automation_handle_unverified_replay(replay)
            return False
        if replay.get('code') in ADMOB_ENV_CODES:
            self._automation_handle_replay_environment(replay)
            return False
        package_name = self._automation_current_package_name()
        replay_message = replay.get("message", "聚合广告回放失败")
        terminal_fields = dict(self._automation_fields or {})
        terminal_fields["最终判断"] = ""
        terminal_fields.pop("_max_aggregation_type_inferred", None)
        self._automation_fields = terminal_fields
        self._automation_replay_id_candidates = {}
        self._safe_after(
            0,
            self._automation_render_fields,
            terminal_fields,
            self._automation_context_version,
        )
        self._safe_after(
            0,
            self._automation_log,
            "临时 MAX 回放未成功，正在清空后台适配参数并恢复真实检测结果",
        )
        cleared = self._automation_clear_inferred_backend_sync(
            note=INFERRED_MAX_REVIEW_NOTE
        )
        self._safe_after(0, self._automation_log, cleared.get("message", ""))
        if not cleared.get("ok"):
            message = (
                f"临时 MAX 参数清空失败，需要人工立即处理；包名：{package_name}；"
                f"回放：{replay_message}；后台：{cleared.get('message', '未知错误')}"
            )
            self._automation_mark_failed(message)
            self._automation_comment_failure(
                cleared.get("code", "INFERRED_MAX_CLEAR_FAILED"), message
            )
            if self._automation_batch_active:
                self._automation_stop_event.set()
            return False
        if replay.get("code") == "REPLAY_CANCELLED" and self._automation_stop_event.is_set():
            self._safe_after(0, self._automation_set_status, "自动化已停止", "#ef6c00")
            return False

        description_error = ""
        try:
            self._automation_fill_asana_sync(
                allow_missing_aggregation=True,
                terminal_note=INFERRED_MAX_REVIEW_NOTE,
            )
        except Exception as exc:
            description_error = str(exc)
            self._safe_after(
                0,
                self._automation_log,
                f"Asana 临时 MAX 复原结果回填失败: {exc}",
            )

        comment_lines = [
            INFERRED_MAX_REVIEW_NOTE,
            f"包名：{package_name}",
            f"回放结果：{replay_message}",
            f"回放代码：{replay.get('code', '未知')}",
            f"后台清空：{cleared.get('message', '未返回结果')}",
        ]
        if description_error:
            comment_lines.append(f"Asana 描述回填失败：{description_error}")
        self._automation_comment_review(
            "MAX_INFERRED_REPLAY_UNVERIFIED",
            "\n".join(comment_lines),
            "MAX推断待复检",
        )
        if replay.get("code") == "LOGCAT_ENDED" and self._automation_batch_active:
            self._automation_stop_event.set()
        self._safe_after(
            0,
            self._automation_log,
            "临时 MAX 参数已清空；真实广告 ID 已保留，等待人工复检",
        )
        return False

    def _automation_comment_failure(self, code: str, message: str):
        code = str(code or TOOL_ERROR_CODE).strip().upper()
        message = str(message or "错误原因未记录，请检查本轮日志").strip()
        package_name = self.__dict__.get("_automation_active_package_name")
        if code == "APP_CRASHED" and package_name:
            recorder = getattr(self, "_automation_raw_log_archive", None)
            batch_profile = getattr(self, "_automation_batch_device_profile", None) or {}
            watch_context = getattr(self, "_process_watch_context", None) or {}
            cache_note = self._save_google_crash_apks(
                package_name,
                getattr(recorder, "device_serial", None) or batch_profile.get("serial") or watch_context.get("serial"),
            )
            if cache_note:
                self._safe_after(0, self._automation_log, cache_note)
                message += f"\n{cache_note}"
        if is_backend_package_missing(code, message):
            self._automation_task_outcome = 'not_adapted'
            self._automation_comment_business_outcome(BACKEND_PACKAGE_NOT_FOUND, message)
            self._safe_after(0, self._automation_set_status, PACKAGE_DELISTED_STATUS, '#ef6c00')
            if self._automation_precheck_item_id:
                self._safe_after(0, self._set_precheck_task_status,
                                 self._automation_precheck_item_id, PACKAGE_DELISTED_STATUS)
            return
        if code in TOOL_ERROR_CODES:
            self._automation_comment_review(
                TOOL_ERROR_CODE, message, automation_failure_status(TOOL_ERROR_CODE, message)
            )
            return
        self._automation_last_result_code = code
        self._automation_last_result_message = message
        if self._automation_batch_active and should_defer_automation_failure(
            code,
            self._automation_batch_attempt,
        ):
            self._automation_deferred_failure = {
                "code": code,
                "message": message,
            }
            self._automation_finish_report("deferred_retry", code, message)
            self._safe_after(
                0,
                self._automation_log,
                f"可恢复失败 {code}：先继续处理其他包体，稍后自动重试一次",
            )
            self._safe_after(
                0,
                self._automation_set_status,
                "等待延迟重试",
                "#ef6c00",
            )
            if self._automation_precheck_item_id:
                self._safe_after(
                    0,
                    self._set_precheck_task_status,
                    self._automation_precheck_item_id,
                    "等待重试",
                )
            return
        self._automation_mark_failed(message, code=code)
        self._automation_finish_report(
            "skipped" if code == "APPLOVIN_SDK_KEY_EMPTY" else "failed", code, message
        )
        task_gid = self._automation_current_task_gid()
        if not task_gid:
            return
        try:
            add_automation_comment_once(
                self._automation_asana_client(), task_gid, code, message
            )
            self._safe_after(0, self._automation_log, "失败原因已写入 Asana 评论")
        except Exception as exc:
            self._safe_after(0, self._automation_log, f"Asana 评论失败: {exc}")

    def _automation_comment_review(
        self, code: str, comment: str, status: str, *, write_comment: bool = True,
        display_status: str = '',
    ) -> None:
        """Save an inconclusive result without recording an adaptation failure."""
        code = str(code or "REPLAY_NOT_TRIGGERED").strip().upper()
        message = str(comment or status).strip()
        self._automation_task_outcome = "needs_review"
        self._automation_last_result_code = code
        self._automation_last_result_message = message
        self._automation_deferred_failure = None
        self._automation_finish_report("needs_review", code, message)
        self._safe_after(
            0, self._automation_set_status, display_status or status, "#ef6c00"
        )
        self._safe_after(0, self._automation_log, message)
        if self._automation_precheck_item_id:
            self._safe_after(
                0, self._set_precheck_task_status,
                self._automation_precheck_item_id, status,
            )
        task_gid = self._automation_current_task_gid() if write_comment else ''
        if not task_gid:
            return
        try:
            add_automation_comment_once(
                self._automation_asana_client(), task_gid, code, message
            )
        except Exception as exc:
            self._safe_after(0, self._automation_log, f"Asana 评论失败: {exc}")

    def _automation_comment_replay_review(self, comment: str) -> None:
        self._automation_comment_review(
            "REPLAY_NOT_TRIGGERED", comment, "广告未触发待验证"
        )

    def _automation_handle_unverified_replay(self, replay: dict) -> bool:
        """Retry a display timeout once in batch, then report it as reviewable."""
        raw_code = str(replay.get("code") or "").strip().upper()
        if raw_code not in {
            "REPLAY_TIMEOUT", "REPLAY_ID_CANDIDATES_EXHAUSTED",
            "REPLAY_NOT_TRIGGERED", "REPLAY_UNVERIFIED", *REPLAY_BUDGET_CODES,
        }:
            return False
        if self.__dict__.get('manual_replay_status_var') is not None:
            self._safe_after(0, self._render_replay_failure, replay)
        code = (
            "REPLAY_NOT_TRIGGERED"
            if raw_code == "REPLAY_NOT_TRIGGERED" else "REPLAY_UNVERIFIED"
        )
        review_result = dict(replay, code=code)
        comment = "\n".join(
            build_replay_failure_comment(
                self._automation_current_package_name(), review_result
            ).splitlines()[1:]
        )
        if raw_code in REPLAY_BUDGET_CODES:
            comment += '\n本轮停止原因：' + str(replay.get('message') or '回放预算已用尽')
        if (
            code == "REPLAY_UNVERIFIED"
            and raw_code not in REPLAY_BUDGET_CODES
            and self._automation_batch_active
            and should_defer_automation_failure(
                code, self._automation_batch_attempt
            )
        ):
            self._automation_comment_failure(code, comment)
        elif code == "REPLAY_NOT_TRIGGERED":
            self._automation_comment_replay_review(comment)
        else:
            self._automation_comment_review(
                code, comment, "广告展示待验证"
            )
        return True

    def _automation_handle_replay_environment(self, replay: dict) -> bool:
        """Keep replay transport/injection problems out of business failures."""
        code = str(replay.get("code") or "").strip().upper()
        if (self.__dict__.get('manual_replay_status_var') is not None
                and (code in REPLAY_ENVIRONMENT_FAILURE_CODES or code == 'REPLAY_CANCELLED')):
            self._safe_after(0, self._render_replay_failure, replay)
        if code == "REPLAY_CANCELLED":
            self._automation_last_result_code = code
            self._automation_last_result_message = "用户已停止广告回放"
            self._automation_stop_event.set()
            self._safe_after(0, self._automation_set_status, "自动化已停止", "#ef6c00")
            return True
        if code not in REPLAY_ENVIRONMENT_FAILURE_CODES:
            return False
        message = (
            f"回放环境异常，不能据此判断包体适配结果\n"
            f"包名：{self._automation_current_package_name()}\n"
            f"原因：{replay.get('message', code)}"
        )
        if replay.get('replay_environment') == 'single_package_compatibility':
            restored = (replay.get('admob_compatibility') or {}).get('restored')
            message = (f"兼容回放验证结果\n包名：{self._automation_current_package_name()}\n"
                       f"{replay.get('message', code)}\n"
                       + ('原隔离设置已回读确认恢复' if restored else '原隔离设置恢复未确认，需先恢复'))
        if code == 'REPLAY_CONFIGURATION_CHANGED':
            for item in replay.get('configuration_mismatch') or []:
                message += (f"\n{item['ad_type']}：监听 {', '.join(item['expected_ids'])}；"
                            f"本轮实际请求 {item['requested_id']}")
        activity = (replay.get('runtime') or {}).get('activity_unavailable')
        if code == 'REPLAY_ACTIVITY_UNAVAILABLE' and isinstance(activity, dict):
            message += (f"\n证据：本轮主进程 PID {(replay.get('runtime') or {}).get('pid', '')}，"
                        f"采集到 {activity.get('count', 0)} 次Activity为空；未观察到目标广告请求。"
                        "\n人工检查：确认目标应用界面已打开，并核查插件主进程Activity生命周期。")
        self._automation_comment_review(
            "REPLAY_ENVIRONMENT_REVIEW",
            f"故障代码：{code}\n{message}",
            "回放环境待复检",
        )
        if code in {"LOGCAT_ENDED", ADMOB_RESTORE_FAILED} and self._automation_batch_active:
            self._automation_stop_event.set()
            self._safe_after(0, self._automation_log,
                '隔离设置恢复未确认，已安全停止批量队列' if code == ADMOB_RESTORE_FAILED
                else 'Logcat 监听中断，已安全停止批量队列')
        return True

    def _automation_handle_execution_exception(self, exc: Exception) -> bool:
        """Do not attribute operator cancellation or device loss to an APK."""
        message = str(exc)
        if self._automation_stop_event.is_set() or "用户已停止自动化" in message:
            self._automation_last_result_code = "AUTOMATION_CANCELLED"
            self._automation_last_result_message = message
            self._automation_stop_event.set()
            self._safe_after(0, self._automation_set_status, "自动化已停止", "#ef6c00")
            return True
        from launch_recovery import device_error_code
        device_code = device_error_code(message)
        if device_code or message.startswith("设备体检未通过:"):
            self._automation_last_result_code = device_code or "DEVICE_ENVIRONMENT_FAILED"
            self._automation_last_result_message = message
            self._automation_stop_event.set()
            self._safe_after(0, self._automation_set_status, "设备异常，队列已停止", "#e53935")
            self._safe_after(0, self._automation_log, message)
            return True
        return False

    def _automation_comment_business_outcome(self, code: str, message: str):
        """Write a terminal business decision without reporting automation failure."""
        self._automation_last_result_code = str(code or "").strip().upper()
        self._automation_last_result_message = str(message or "").strip()
        self._automation_deferred_failure = None
        self._automation_finish_report("skipped", code, message)
        task_gid = self._automation_current_task_gid()
        if not task_gid:
            return
        try:
            add_automation_comment_once(
                self._automation_asana_client(), task_gid, code, message
            )
            self._safe_after(0, self._automation_log, "业务结论已写入 Asana 评论")
        except Exception as exc:
            self._safe_after(0, self._automation_log, f"Asana 评论失败: {exc}")

    def _automation_comment_success(self, result: dict):
        if not result.get('ok') or not any((result.get(k) or {}).get('displayed')
                                           for k in ('interstitial', 'rewarded')):
            self._safe_after(0, self._automation_log, '未确认真实广告展示，未生成成功记录或同步任务')
            return
        task_gid = self._automation_current_task_gid()
        package_name = self._automation_current_package_name()
        code = (
            "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
            if result.get("partial_success")
            else "AGGREGATION_REPLAY_SUCCESS"
        )
        self._automation_last_result_code = code
        self._automation_last_result_message = result.get(
            "message", "聚合广告回放成功"
        )
        self._automation_deferred_failure = None
        self._automation_finish_report(
            "success",
            code,
            result.get("message", "聚合广告回放成功"),
        )
        store = self.__dict__.get('_automation_report_store')
        path = self.__dict__.get('_automation_report_path')
        if store is not None and path:
            saved = store.load(path)
            if (not saved or saved.get('status') != 'success' or saved.get('result_code') != code
                    or saved.get('package_name') != package_name or saved.get('task_gid') != task_gid):
                self._safe_after(0, self._render_replay_sync_state,
                    dict(package=package_name, status='local_failed', result=result))
                return
        self._automation_write_sheet_outcome_sync(
            "success",
            result.get("message", "聚合广告回放成功"),
        )
        if not task_gid:
            self._safe_after(0, self._render_replay_sync_state,
                dict(package=package_name, status='no_task', result=result))
            return
        interstitial = result.get("interstitial") or {}
        rewarded = result.get("rewarded") or {}
        lines = ["聚合适配完成", f"包名：{package_name}"]
        fields = self.__dict__.get('_automation_fields') or {}
        if fields.get('_af_key_missing_replay_verified'):
            lines.append(missing_af_key_replay_success_note(fields))
        from replay_reporting import replay_progress_lines
        lines.extend(replay_timing_lines(result) + prior_display_lines(result) + replay_progress_lines(result))
        for label, state in (("插屏广告", interstitial), ("激励视频", rewarded)):
            if state.get("displayed"):
                outcome = "回放成功"
            elif not state.get("required"):
                outcome = "未配置"
            elif detail := replay_failure_detail(state):
                outcome = detail + "，未确认展示"
            elif state.get("request_observed") is False:
                outcome = "未观察到目标广告请求，未验证"
            else:
                outcome = "未确认展示，未验证"
            lines.append(f"{label}：{outcome}")
        if result.get("partial_success"):
            lines.append("判定：已有一种目标广告真实展示，按单类型成功规则计为聚合适配通过")
        if store is not None and path:
            job = None
            try:
                job = queue_replay_sync(store, path, code, '\n'.join(lines), result)
                self._safe_after(0, self._render_replay_sync_state, job)
                job = deliver_replay_sync(store, job, lambda gid, c, text:
                    add_automation_comment_once(self._automation_asana_client(), gid, c, text))
                self._safe_after(0, self._render_replay_sync_state, job)
                self._safe_after(0, self._automation_log,
                    '聚合适配成功已同步 Asana' if job['status'] == 'synced' else
                    '回放成功已保存在本地；Asana同步未完成，可点击“重试同步”')
            except (OSError, ValueError) as exc:
                self._safe_after(0, self._render_replay_sync_state,
                    dict(job, status='failed') if job is not None else
                    dict(package=package_name, status='local_failed', result=result))
                self._safe_after(0, self._automation_log, '回放成功；同步记录保存失败：'+str(exc))
            return
        try:
            created = add_automation_comment_once(
                self._automation_asana_client(),
                task_gid,
                code,
                "\n".join(lines),
            )
            self._safe_after(
                0,
                self._automation_log,
                "聚合适配成功已写入 Asana 评论"
                if created
                else "Asana 已存在聚合适配成功评论",
            )
        except Exception as exc:
            self._safe_after(0, self._automation_log, f"Asana 成功评论写入失败: {exc}")

    def _automation_confirm_cleanup_after_replay_sync(self) -> bool:
        """Do not publish a completed outcome while the tested app is alive."""
        if self._automation_cleanup_current_app_sync("回放成功，提交结论前"):
            return True
        package_name = self._automation_current_package_name()
        self._automation_comment_review(
            "PROCESS_CLEANUP_UNCONFIRMED",
            f"广告回放已成功，但未能确认检测应用进程停止；包名：{package_name}。"
            "请检查 ADB 连接及应用进程后继续处理。",
            "进程清理待确认",
        )
        if self._automation_batch_active:
            self._automation_stop_event.set()
        return False

    def _automation_write_sheet_outcome_sync(
        self,
        outcome: str,
        message: str = "",
    ) -> None:
        """Best-effort learning feedback; never fail the adaptation workflow."""
        sheet_id = self.sheet_id_var.get().strip()
        sheet_name = self.sheet_name_var.get().strip()
        sa_file = self.sa_file_var.get().strip()
        if not sheet_id or not sheet_name or not sa_file or not os.path.isfile(sa_file):
            self._safe_after(
                0,
                self._automation_log,
                "Sheet 结果回写已跳过：数据同步配置不完整",
            )
            return
        try:
            gs_service = _build_gs_service(
                sa_file=sa_file,
                proxy_url=self.proxy_url_var.get().strip() or None,
            )
            result = write_automation_outcome_to_sheet(
                gs_service,
                sheet_id,
                sheet_name,
                package_name=self._automation_current_package_name(),
                outcome=outcome,
                fields=dict(self._automation_fields or {}),
                message=message,
            )
            self._safe_after(0, self._automation_log, result.get("message", ""))
        except Exception as exc:
            self._safe_after(
                0,
                self._automation_log,
                f"Sheet 结果回写失败（不影响本次适配结论）: {exc}",
            )

    def _automation_mark_failed(self, message: str, *, code: str = ""):
        failure_status = automation_failure_status(code, message)
        self._safe_after(0, self._automation_set_status, failure_status, "#e53935")
        self._safe_after(0, self._automation_log, message)
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                failure_status,
            )

    def _automation_requeue_missing_package(self, message: str) -> None:
        """Return an uninstalled package to precheck without reporting failure."""
        package_name = self._automation_current_package_name()
        detail = str(message or "").strip()
        if not detail:
            detail = f"目标应用未安装: {package_name}"
        requeue_message = f"{detail}；已退回待处理，等待重新下载安装"
        self._automation_task_outcome = "requeued"
        self._automation_last_result_code = AutomationTaskRequeued.code
        self._automation_last_result_message = requeue_message
        self._automation_deferred_failure = None
        self._safe_after(
            0,
            self._automation_set_status,
            "应用未安装，已退回待处理",
            "#ef6c00",
        )
        self._safe_after(0, self._automation_log, requeue_message)
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                "待处理",
            )
        self._automation_finish_report(
            "requeued", AutomationTaskRequeued.code, requeue_message
        )

    def _automation_mark_not_adapted(self, message: str):
        self._automation_task_outcome = "other_attribution"
        self._safe_after(0, self._automation_set_status, "其他归因", "#ef6c00")
        self._safe_after(0, self._automation_log, message)
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                "其他归因",
            )

    def _automation_is_g99_confirmed_crash(self, detection: dict) -> bool:
        """Whether a batch result is a target-specific crash on the G99."""
        return bool(
            not ((detection or {}).get('runtime') or {}).get('injected_network_failure')
            and not ((detection or {}).get('fields') or {}).get('_injected_network_failure')
            and self._automation_batch_active
            and (self._automation_batch_device_profile or {}).get("is_g99")
            and str((detection or {}).get("code") or "").strip().upper()
            == "APP_CRASHED"
        )

    def _automation_complete_g99_crash_sync(self, detection: dict) -> bool:
        """Persist the second-device crash as a terminal not-adapted result."""
        package_name = self._automation_current_package_name()
        message = str(
            (detection or {}).get("message")
            or "包体在 G99 自动化检测过程中闪退"
        ).strip()
        runtime = dict((detection or {}).get("runtime") or {})
        fields = dict(
            (detection or {}).get("fields") or self._automation_fields or {}
        )
        summary = str(
            runtime.get("summary") or fields.get("_runtime_summary") or ""
        ).strip()
        rule_id = str(
            runtime.get("rule_id") or fields.get("_runtime_rule_id") or ""
        ).strip()
        reason = str(
            runtime.get("root_cause")
            or fields.get("_runtime_root_cause")
            or runtime.get("reason")
            or fields.get("_runtime_reason")
            or ""
        ).strip()
        fingerprint = str(
            runtime.get("evidence_fingerprint")
            or fields.get("_runtime_evidence_fingerprint")
            or ""
        ).strip()
        unknown_signature = str(
            runtime.get("unknown_signature")
            or fields.get("_runtime_unknown_signature")
            or ""
        ).strip()

        detail_lines = [
            G99_CRASH_TERMINAL_NOTE,
            f"包名：{package_name}",
            f"判定结果：{G99_CRASH_TERMINAL_NOTE}",
            f"闪退说明：{message}",
        ]
        if reason:
            detail_lines.append(f"崩溃原因：{reason}")
        if rule_id:
            detail_lines.append(f"规则编号：{rule_id}")
        if fingerprint:
            detail_lines.append(f"证据指纹：{fingerprint}")
        if unknown_signature:
            detail_lines.append(f"未知异常模式：{unknown_signature}")
        if summary:
            detail_lines.append(f"关键崩溃日志：\n{summary}")
        asana_detail = "\n".join(detail_lines)

        self._safe_after(
            0,
            self._automation_log,
            "[G99闪退 1/2] 回填闪退证据与暂不适配结论",
        )
        asana_error = ""
        try:
            self._automation_fill_asana_sync(
                allow_unsupported_attribution=True,
                allow_missing_aggregation=True,
                terminal_note=asana_detail,
            )
        except Exception as exc:
            asana_error = str(exc)
            self._safe_after(
                0,
                self._automation_log,
                f"G99 闪退证据回填 Asana 描述失败：{exc}",
            )
        self._automation_comment_business_outcome(
            G99_CRASH_RESULT_CODE, asana_detail
        )
        if self._automation_stop_event.is_set():
            return False

        self._safe_after(
            0,
            self._automation_log,
            "[G99闪退 2/2] 清空旧适配参数并提交闪退结论",
        )
        submit = self._automation_clear_inferred_backend_sync(
            note=G99_CRASH_TERMINAL_NOTE
        )
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if not submit.get("ok"):
            submit_message = submit.get("message", "G99 闪退结论提交失败")
            self._automation_mark_failed(submit_message)
            self._automation_comment_failure(
                submit.get("code", "G99_CRASH_SUBMIT_FAILED"), submit_message
            )
            return False
        if asana_error:
            failure_message = (
                "G99 闪退结论已提交后台，但 Asana 描述回填失败，"
                f"任务保留为未完成以便重试：{asana_error}"
            )
            self._automation_mark_failed(failure_message)
            self._automation_comment_failure(
                "G99_CRASH_ASANA_FAILED", failure_message
            )
            return False

        self._automation_task_outcome = "g99_crash_not_adapted"
        self._automation_last_result_code = G99_CRASH_RESULT_CODE
        self._automation_last_result_message = G99_CRASH_TERMINAL_NOTE
        self._safe_after(
            0,
            self._automation_set_status,
            G99_CRASH_TERMINAL_NOTE,
            "#ef6c00",
        )
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                "包体闪退",
            )
        self._automation_write_sheet_outcome_sync(
            "not_adapted", G99_CRASH_TERMINAL_NOTE
        )
        self._safe_after(
            0,
            self._automation_log,
            f"后台已提交“{G99_CRASH_TERMINAL_NOTE}”；跳过后续适配与广告回放",
        )
        return False

    def _automation_complete_suspected_white_package_sync(
        self, message: str, *, clear_provisional: bool = False
    ) -> bool:
        """Submit the suspected white-package outcome across backend and records."""
        package_name = self._automation_current_package_name()
        terminal_note = WHITE_PACKAGE_BACKEND_NOTE
        message = str(message or "").strip()
        if self._automation_stop_event.is_set():
            return False
        self._safe_after(
            0,
            self._automation_log,
            f"[疑似白包 1/2] 清空适配参数并提交备注“{WHITE_PACKAGE_BACKEND_NOTE}”",
        )
        submit = self._automation_clear_inferred_backend_sync(
            note=WHITE_PACKAGE_BACKEND_NOTE
        )
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if self._automation_stop_event.is_set():
            return False
        if (submit.get('cache_pending') and submit.get('backend_readback_verified')
                and not self._automation_stop_event.is_set()):
            message = (f'{terminal_note}\n现象：后台参数及备注已回读确认，A2缓存刷新重试后仍未完成。'
                       '\n人工检查：核对A2缓存服务；本包保留待补步骤，后续任务继续。'
                       f'\n包名：{package_name}')
            try:
                self._automation_fill_asana_sync(allow_unsupported_attribution=True,
                    allow_missing_aggregation=True, terminal_note=terminal_note)
            except Exception as exc:
                message += f'\nAsana描述同步未完成：{exc}'
            self._automation_comment_review('BACKEND_CLEAR_CACHE_PENDING', message,
                automation_failure_status('BACKEND_CLEAR_CACHE_PENDING', message))
            return False
        if not submit.get("ok"):
            submit_message = submit.get("message", "后台备注提交失败")
            self._automation_mark_failed(submit_message)
            self._automation_comment_failure(
                submit.get("code", "BACKEND_CLEAR_FAILED"), submit_message
            )
            if self._automation_batch_active:
                self._automation_stop_event.set()
            return False
        self._safe_after(
            0,
            self._automation_log,
            "[疑似白包 2/2] 回填检测依据与暂不适配结论",
        )
        asana_error = ""
        try:
            self._automation_fill_asana_sync(
                allow_unsupported_attribution=True,
                allow_missing_aggregation=True,
                terminal_note=terminal_note,
            )
        except Exception as exc:
            asana_error = str(exc)
            self._safe_after(
                0,
                self._automation_log,
                f"疑似白包检测结果回填 Asana 描述失败：{exc}",
            )
        evidence = message.removeprefix(terminal_note).strip()
        comment_message = (
            f"{terminal_note}\n"
            + (f"{evidence}\n" if evidence else "")
            + f"包名：{package_name}\n"
            f"后台：已提交“{WHITE_PACKAGE_BACKEND_NOTE}”并回读确认"
        )
        if asana_error:
            comment_message += f"\nAsana 描述回填失败，请人工补录：{asana_error}"
        self._automation_comment_business_outcome(
            "SUSPECTED_WHITE_PACKAGE", comment_message
        )
        self._automation_task_outcome = "not_adapted"
        self._safe_after(0, self._automation_set_status, terminal_note, "#ef6c00")
        if self._automation_precheck_item_id:
            self._safe_after(
                0, self._set_precheck_task_status,
                self._automation_precheck_item_id, terminal_note,
            )
        self._automation_write_sheet_outcome_sync("not_adapted", terminal_note)
        self._safe_after(0, self._automation_log, "疑似白包，暂不适配；已提交后台并回填")
        return False

    def _automation_complete_unsupported_attribution_sync(
        self, message: str
    ) -> bool:
        """Persist evidence to Asana, write only a backend note, skip replay."""
        package_name = self._automation_current_package_name()
        attribution = normalize_optional_parameter(
            self._automation_fields.get("归因平台")
        ) or "未知"
        terminal_note = f"归因为{attribution}，暂不适配"
        missing_aggregation = not has_aggregation_type(self._automation_fields)
        if missing_aggregation:
            terminal_note = f"{attribution}归因，且聚合类型识别为空，暂不适配"
        self._safe_after(
            0,
            self._automation_log,
            "[归因暂不适配 1/2] 回填 Asana 聚合参数描述",
        )
        if missing_aggregation:
            self._automation_fill_asana_sync(
                allow_unsupported_attribution=True,
                allow_missing_aggregation=True,
                terminal_note=terminal_note,
            )
        else:
            self._automation_fill_asana_sync(allow_unsupported_attribution=True)
        self._safe_after(
            0,
            self._automation_log,
            "非白名单归因的聚合检测结果已回填至 Asana 描述",
        )
        if self._automation_stop_event.is_set():
            return False
        self._safe_after(
            0,
            self._automation_log,
            "[归因暂不适配 2/2] 清空适配参数，仅提交备注并回读校验",
        )
        submit = self._automation_clear_inferred_backend_sync(
            note=terminal_note
        )
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if self._automation_stop_event.is_set():
            self._safe_after(
                0,
                self._automation_log,
                "已停止：后台步骤结束，不进入聚合回放",
            )
            return False
        if not submit.get("ok"):
            submit_message = submit.get("message", "后台自动提交失败")
            self._automation_mark_failed(submit_message)
            self._automation_comment_failure(
                submit.get("code", "BACKEND_SUBMIT_FAILED"), submit_message
            )
            return False
        self._automation_comment_business_outcome(
            "UNSUPPORTED_ATTRIBUTION",
            f"{message}\n包名：{package_name}",
        )
        self._automation_mark_not_adapted(message)
        self._automation_write_sheet_outcome_sync("not_adapted", terminal_note)
        self._safe_after(
            0,
            self._automation_log,
            f"后台已仅保留备注“{terminal_note}”并清除缓存；按规则跳过聚合回放",
        )
        return False

    def _automation_complete_network_dialog_sync(self) -> bool:
        if self._automation_stop_event.is_set():
            return False
        proof = (self._automation_fields or {}).get('_network_blocking_dialog') or {}
        if not proof.get('confirmed') or proof.get('package') != self._automation_current_package_name():
            return False
        submit = clear_backend_adaptation_via_api(
            self._automation_current_package_name(),
            api_url=self.cp_adapt_api_url_var.get().strip(),
            x_token=self.cp_adapt_x_token_var.get().strip(),
            token=self.cp_adapt_token_var.get().strip(),
            user_name=self.cp_adapt_assign_var.get().strip() or 'rain',
            note=NETWORK_DIALOG_NOTE, preserve_parameters=True,
        )
        if not submit.get('ok'):
            message = '网络弹窗已确认，但后台备注更新未确认：' + str(submit.get('message') or '')
            self._automation_mark_failed(message, code=submit.get('code', 'BACKEND_SUBMIT_FAILED'))
            self._automation_comment_failure(submit.get('code', 'BACKEND_SUBMIT_FAILED'), message)
            return False
        asana_error = ''
        try:
            self._automation_fill_asana_sync(allow_missing_aggregation=True, allow_unsupported_attribution=True, terminal_note=NETWORK_DIALOG_NOTE)
        except Exception as exc:
            asana_error = '\nAsana 描述回填失败：' + str(exc)
        self._automation_comment_business_outcome('NETWORK_BLOCKING_DIALOG',
            NETWORK_DIALOG_NOTE + '\n包名：' + self._automation_current_package_name() +
            '\n连续两次确认目标应用网络阻断弹窗；后台备注已回读确认。\n证据：' + str(proof.get('evidence_path') or '') + asana_error)
        self._automation_task_outcome = 'not_adapted'
        self._safe_after(0, self._automation_set_status, NETWORK_DIALOG_NOTE, '#ef6c00')
        if self._automation_precheck_item_id:
            self._safe_after(0, self._set_precheck_task_status, self._automation_precheck_item_id, NETWORK_DIALOG_NOTE)
        self._automation_write_sheet_outcome_sync('not_adapted', NETWORK_DIALOG_NOTE)
        return False

    def _automation_complete_non_game_empty_detection_sync(
        self, message: str
    ) -> bool:
        """Submit a verified high-install empty result or legacy non-game note."""
        package_name = self._automation_current_package_name()
        terminal_note = non_game_empty_backend_note(self._automation_fields)
        if not terminal_note:
            return False
        high_install_empty = bool(empty_aggregation_download_note(self._automation_fields))
        outcome_code = (
            "AGGREGATION_TYPE_EMPTY_NOT_ADAPTED"
            if high_install_empty else "NON_GAME_AGGREGATION_EMPTY"
        )
        self._safe_after(
            0,
            self._automation_log,
            "[空参数结论 1/2] 回填检测字段与终局结论",
        )
        self._automation_fill_asana_sync(
            allow_missing_aggregation=True,
            allow_unsupported_attribution=not has_explicit_attribution(self._automation_fields),
            terminal_note=terminal_note,
        )
        if self._automation_stop_event.is_set():
            return False
        self._safe_after(
            0,
            self._automation_log,
            f"[空参数结论 2/2] 清空适配参数并提交备注“{terminal_note}”",
        )
        submit = self._automation_clear_inferred_backend_sync(note=terminal_note)
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if not submit.get("ok"):
            submit_message = submit.get("message", "后台自动提交失败")
            self._automation_mark_failed(submit_message)
            self._automation_comment_failure(
                submit.get("code", "BACKEND_SUBMIT_FAILED"), submit_message
            )
            return False
        self._automation_comment_business_outcome(
            outcome_code,
            f"{terminal_note}\n检测结果：{message}\n后台：已提交同一备注并回读确认\n包名：{package_name}",
        )
        self._automation_task_outcome = "not_adapted"
        self._safe_after(
            0,
            self._automation_set_status,
            terminal_note if high_install_empty else "非游戏参数为空，暂不适配",
            "#ef6c00",
        )
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                "聚合类型识别为空，暂不适配" if high_install_empty else "非游戏参数为空",
            )
        self._automation_write_sheet_outcome_sync("not_adapted", terminal_note)
        self._safe_after(
            0,
            self._automation_log,
            f"后台已通过接口提交“{terminal_note}”；跳过广告回放",
        )
        return False

    def _automation_complete_tradplus_empty_ids_sync(self) -> bool:
        """Save the missing-placement conclusion without erasing older parameters."""
        if self._automation_stop_event.is_set():
            return False
        issue = detection_field_issue(self._automation_fields)
        if not issue or issue[0] != TRADPLUS_AD_IDS_EMPTY_CODE:
            return False
        note = TRADPLUS_AD_IDS_EMPTY_NOTE
        submit = clear_backend_adaptation_via_api(
            self._automation_current_package_name(),
            api_url=self.cp_adapt_api_url_var.get().strip(),
            x_token=self.cp_adapt_x_token_var.get().strip(),
            token=self.cp_adapt_token_var.get().strip(),
            user_name=self.cp_adapt_assign_var.get().strip() or 'rain',
            note=note, preserve_parameters=True,
        )
        if not submit.get('ok'):
            message = note + '；后台备注更新未确认：' + str(submit.get('message') or '')
            code = submit.get('code') or 'BACKEND_SUBMIT_FAILED'
            self._automation_mark_failed(message, code=code)
            self._automation_comment_failure(code, message)
            return False
        self._automation_fill_asana_sync(
            allow_missing_aggregation=True, terminal_note=note)
        self._automation_comment_business_outcome(
            TRADPLUS_AD_IDS_EMPTY_CODE,
            note + '\n包名：' + self._automation_current_package_name() +
            '\n后台：同一备注已回读确认；保留原参数，跳过回放')
        self._automation_task_outcome = 'not_adapted'
        self._safe_after(0, self._automation_set_status, note, '#ef6c00')
        if self._automation_precheck_item_id:
            self._safe_after(0, self._set_precheck_task_status,
                             self._automation_precheck_item_id, note)
        self._automation_write_sheet_outcome_sync('not_adapted', note)
        return False

    def _automation_complete_unsupported_aggregation_sync(
        self, message: str
    ) -> bool:
        """Persist a TradPlus terminal note, clear backend fields, skip replay."""
        package_name = self._automation_current_package_name()
        terminal_note = "TradPlus聚合，暂不适配"
        self._safe_after(
            0,
            self._automation_log,
            "[TradPlus暂不适配 1/2] 回填检测结果与暂不适配结论",
        )
        self._automation_fill_asana_sync(
            allow_unsupported_attribution=True,
            terminal_note=terminal_note,
        )
        self._automation_comment_business_outcome(
            "UNSUPPORTED_AGGREGATION",
            f"{message}\n包名：{package_name}",
        )
        if self._automation_stop_event.is_set():
            return False
        self._safe_after(
            0,
            self._automation_log,
            "[TradPlus暂不适配 2/2] 清空后台适配参数并回读校验",
        )
        cleared = self._automation_clear_inferred_backend_sync(note=terminal_note)
        self._safe_after(0, self._automation_log, cleared.get("message", ""))
        if not cleared.get("ok"):
            clear_message = cleared.get("message", "后台参数清空失败")
            self._automation_mark_failed(clear_message)
            self._automation_comment_failure(
                cleared.get("code", "BACKEND_CLEAR_FAILED"), clear_message
            )
            return False
        self._automation_task_outcome = "unsupported_aggregation"
        self._safe_after(
            0, self._automation_set_status, "TradPlus聚合，暂不适配", "#ef6c00"
        )
        if self._automation_precheck_item_id:
            self._safe_after(
                0,
                self._set_precheck_task_status,
                self._automation_precheck_item_id,
                "TradPlus暂不适配",
            )
        self._automation_write_sheet_outcome_sync("not_adapted", terminal_note)
        self._safe_after(
            0,
            self._automation_log,
            "TradPlus 聚合参数未提交；后台已清空并仅保留暂不适配备注，跳过回放",
        )
        return False

    def _automation_submit_backend(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        self._automation_set_running(True)
        self._automation_set_status("正在通过接口提交后台...", "#ef6c00")

        def _run():
            try:
                result = self._automation_submit_backend_sync()
                self._safe_after(0, self._automation_log, result.get("message", ""))
                if result.get("ok"):
                    self._safe_after(0, self._automation_set_status, "后台提交成功", "#2e7d32")
                else:
                    message = result.get("message", "后台自动提交失败")
                    self._automation_mark_failed(message)
                    self._automation_comment_failure(result.get("code", "BACKEND_SUBMIT_FAILED"), message)
            except Exception as exc:
                self._automation_mark_failed(f"后台自动提交失败: {exc}")
                self._automation_comment_failure("BACKEND_SUBMIT_FAILED", str(exc))
            finally:
                self._safe_after(0, self._automation_set_running, False)

        threading.Thread(target=_run, daemon=True).start()

    def _automation_prepare_replay_id_candidates(self) -> None:
        """Remember all IDs and select the first candidate for initial submit.

        Backend adaptation accepts one ID per ad type.  Keeping the complete
        candidate list outside ``_automation_fields`` also prevents the Asana
        description and backend payload from showing a comma-separated list
        that was never actually replayed.
        """
        normalize_detected_ad_unit_ids(self._automation_fields)
        candidates = {
            INTERSTITIAL: split_ad_unit_ids(
                self._automation_fields.get("插屏聚合id", "")
            ),
            REWARDED: split_ad_unit_ids(
                self._automation_fields.get("激励视频聚合id", "")
            ),
        }
        evidence = str(self._automation_fields.get('完整日志') or '').splitlines()
        recorder = self.__dict__.get('_automation_raw_log_archive')
        report_path = self.__dict__.get('_automation_report_path')
        if (isinstance(recorder, RawLogArchive) and report_path
                and recorder.package == self._automation_current_package_name()
                and recorder.path.parent.name == Path(report_path).parent.name
                and recorder.path.stem == Path(report_path).stem + '.logcat'):
            # Include the current detection's SDK callbacks rather than rank
            # candidates only from the short AutoDetector report text.
            evidence.extend(recorder.detection_lines())
        platform = ReplayExpectation.from_values('', '', self._automation_fields.get('最终判断', '')).platform_log_token
        candidates = {kind: prioritize_loaded_candidates(ids, kind, platform, evidence)
                      for kind, ids in candidates.items()}
        self._automation_replay_id_candidates = candidates
        if candidates[INTERSTITIAL]:
            self._automation_fields["插屏聚合id"] = candidates[INTERSTITIAL][0]
        if candidates[REWARDED]:
            self._automation_fields["激励视频聚合id"] = candidates[REWARDED][0]
        self._safe_after(
            0,
            self._automation_render_fields,
            self._automation_fields,
            self._automation_context_version,
        )

    def _admob_compatibility_state_changed(self, stage, details=None):
        var = self.__dict__.get('admob_compatibility_status_var')
        if var is not None:
            var.set(format_compatibility_state(stage, details))

    def _on_start_admob_compatibility_replay(self):
        if self._automation_running or not self._automation_access_allowed():
            return False
        package = self.automation_package_var.get().strip()
        fields = self.__dict__.get('_automation_fields') or {}
        expectation = ReplayExpectation.from_values(fields.get('插屏聚合id', ''),
            fields.get('激励视频聚合id', ''), fields.get('最终判断', ''))
        bound_package = str(self.__dict__.get('_automation_active_package_name') or '').strip()
        if (not package or bound_package and bound_package != package
                or expectation.platform_log_token != 'admob' or not expectation.required_types):
            self._admob_compatibility_state_changed('missing_fields')
            self._automation_log('兼容回放尚未开始：需要先提取并校对当前包的 AdMob 参数；隔离设置未修改')
            return False
        self.admob_compatibility_var.set(True)
        self._admob_compatibility_option_changed()
        self._automation_start_replay()
        return True

    def _reset_admob_compatibility_option(self):
        # Task setup writes the selected package again before replay. Keep
        # this package's explicit opt-in; only a real package switch revokes it.
        package = self.automation_package_var.get().strip()
        if package and package == self.__dict__.get('_admob_compatibility_package'):
            return
        self.admob_compatibility_var.set(False)
        self._admob_compatibility_package = ''
        self._admob_compatibility_state_changed('off')

    def _admob_compatibility_option_changed(self):
        package = self.automation_package_var.get().strip()
        self._admob_compatibility_package = package if self.admob_compatibility_var.get() else ''
        self._admob_compatibility_state_changed('armed' if package and self.admob_compatibility_var.get() else 'off')
        if not package:
            self.admob_compatibility_var.set(False)
            self._automation_set_status('请先选择要测试的包名', '#ef6c00')

    def _recover_admob_compatibility_on_startup(self):
        journal = app_data_dir() / 'admob_compatibility_pending.json'
        if not journal.exists():
            self._admob_compatibility_state_changed('no_pending')
            return
        self._admob_compatibility_state_changed('restoring')
        def recover():
            ok = recover_admob_compatibility(get_adb_path(), journal)
            self._safe_after(0, self._admob_compatibility_state_changed, 'recovery_restored' if ok else 'restore_failed')
            self._safe_after(0, self._automation_log,
                '已恢复上次中断的 AdMob 单包隔离设置' if ok else
                '上次 AdMob 隔离设置恢复未确认；请连接原设备，回放前将再次尝试恢复')
        threading.Thread(target=recover, daemon=True).start()

    def _automation_replay_sync(
        self,
        *,
        required_types: set[str] | None = None,
        timeout_seconds: int | None = None,
    ) -> dict:
        if self._workflow_pause_requested() and not self._automation_wait_if_paused():
            return {'ok': False, 'code': 'REPLAY_CANCELLED', 'message': '用户已停止广告回放'}
        journal = app_data_dir() / 'admob_compatibility_pending.json'
        if journal.exists() and not recover_admob_compatibility(get_adb_path(), journal):
            return {'ok': False, 'code': ADMOB_RESTORE_FAILED,
                    'message': '之前的隔离设置恢复未确认，请连接原设备后再回放'}
        if not self._automation_fields:
            raise ValueError("请先提取并校对聚合参数")
        missing_key = applovin_key_gate_issue(self._automation_fields)
        if missing_key:
            return {"ok": False, "code": missing_key[0], "message": missing_key[1]}
        self._automation_set_batch_stage("准备广告回放")
        self._automation_ensure_clash_vpn_sync()
        package_name = self._automation_current_package_name()
        timeout = validate_replay_timeout(
            self.automation_replay_timeout_var.get()
            if timeout_seconds is None
            else timeout_seconds
        )
        interstitial_ids = self._automation_fields.get("插屏聚合id", "")
        rewarded_ids = self._automation_fields.get("激励视频聚合id", "")
        if required_types is not None:
            if INTERSTITIAL not in required_types:
                interstitial_ids = ""
            if REWARDED not in required_types:
                rewarded_ids = ""
        expectation = ReplayExpectation.from_values(
            interstitial_ids,
            rewarded_ids,
            self._automation_fields.get("最终判断", ""),
        )
        ok, uid = get_app_uid(package_name)
        if not ok:
            raise RuntimeError(uid)
        self._safe_after(0, self._set_uid, uid)

        self._automation_start_log_archive(uid)

        def _higher_priority_aggregation_detected(fields: dict) -> bool:
            return is_authoritative_aggregation_upgrade(self._automation_fields, fields)

        current_verdict = normalize_optional_parameter(
            self._automation_fields.get("最终判断")
        ).casefold()
        # Observe later complete MAX/LevelPlay results on the same UID so
        # symbolic IronSource placements cannot mask authoritative new units.
        watch_type_change = bool(
            is_inferred_aggregation_result(self._automation_fields)
            or "ironsource" in current_verdict
            or "iron_source" in current_verdict
            or "levelplay" in current_verdict
        )

        def _replay_progress(message: str) -> None:
            message = str(message or "").strip()
            if not message:
                return
            self._safe_after(0, self._automation_set_status, message, "#ef6c00")
            self._automation_set_batch_stage(f"广告回放：{message}")
            self._automation_report_event("replay_progress", message)

        def compatibility_state(stage, details):
            self._automation_report_event('admob_compatibility_state', details={
                'state': stage, 'package': package_name, **details})
            def apply():
                if self.automation_package_var.get().strip() == package_name:
                    self._admob_compatibility_state_changed(stage, details)
            self._safe_after(0, apply)

        self._automation_report_event("replay_started", "重启应用并检测聚合回放")
        def replay():
            self._process_watch_note('launch_requested', package=package_name, operation='聚合回放')
            replay_started_at = time.time()
            live_result = run_ad_replay_check(
                package_name,
                uid,
                expectation,
                timeout_seconds=timeout,
                stop_event=self._automation_stop_event,
                on_line=lambda line: self._safe_after(0, self._automation_log, line),
                on_progress=_replay_progress,
                dismiss_interrupting_dialog=dismiss_safe_interrupting_dialog,
                trigger_rewarded_entry=trigger_visible_rewarded_ad,
                restore_foreground_focus=lambda: self._automation_restore_replay_foreground_sync(package_name),
                aggregation_change_detector=(
                    _higher_priority_aggregation_detected if watch_type_change else None
                ),
                aggregation_change_grace_seconds=90,
            )
            recorder = self.__dict__.get('_automation_raw_log_archive')
            if isinstance(recorder, RawLogArchive):
                from replay_archive_recheck import recheck_archive
                live_result = recheck_archive(live_result, recorder,
                    report_path=self.__dict__.get('_automation_report_path'),
                    package=package_name, appid=self._automation_current_appid(),
                    uid=uid, expectation=expectation, started_at=replay_started_at,
                    adb=get_adb_path(), stop_event=self._automation_stop_event)
                if live_result.get('archive_recheck'):
                    self._automation_report_event('replay_archive_recheck',
                        details=live_result['archive_recheck'])
                    if live_result['archive_recheck'].get('recovered'):
                        _replay_progress(live_result['message'])
            return live_result
        option = self.__dict__.get('admob_compatibility_var')
        if option is not None and option.get():
            self._safe_after(0, self._admob_compatibility_state_changed, 'baseline')
        result = replay()
        enabled = (bool(option.get()) and self.__dict__.get('_admob_compatibility_package') == package_name
                   and (current_replay_budget() is None or current_replay_budget().remaining >=
                        minimum_start_budget(result, expectation.required_types))) if option is not None else False
        if option is not None and option.get() and not enabled:
            compatibility_state('skipped', {'reason': 'package_or_budget'})
        result = run_admob_compatibility_trial(result, replay,
            enabled=enabled,
            adb=get_adb_path(), package=package_name, uid=uid, journal=journal,
            stop_event=self._automation_stop_event, on_progress=_replay_progress,
            on_state=compatibility_state)
        result.setdefault('replay_environment', 'normal')
        if (result.get('admob_compatibility') or {}).get('attempted') and option is not None:
            self._safe_after(0, option.set, False)
            self._admob_compatibility_package = ''
        if result.get('launch_diagnostics'):
            self._automation_report_event('replay_launch_diagnostics', details=result['launch_diagnostics'])
        if result.get('admob_environment') or result.get('admob_compatibility'):
            self._automation_report_event('admob_replay_environment', details={
                'environment': result.get('admob_environment') or {},
                'compatibility': result.get('admob_compatibility') or {}})
        return result

    def _automation_prior_display_evidence_sync(self):
        """Freeze only this report/package's already-captured observations."""
        recorder = self.__dict__.get('_automation_raw_log_archive')
        report_path = self.__dict__.get('_automation_report_path')
        if not isinstance(recorder, RawLogArchive) or not report_path:
            return []
        try:
            from pathlib import Path
            if (recorder.package != self._automation_current_package_name()
                    or recorder.path.name != Path(report_path).stem + '.logcat.log'
                    or recorder.path.parent.name != Path(report_path).parent.name):
                return []
            rows = prior_display_matches(recorder.display_observations(), self._automation_fields)
            if rows:
                self._automation_report_event('pre_replay_display_evidence', details={
                    'scope':'captured before formal replay; not a replay verdict', 'observations':rows})
            return rows
        except Exception:
            # Diagnostic metadata must never prevent or promote a replay.
            return []

    def _automation_replay_with_id_rotation_sync(self) -> dict:
        verification_started = time.monotonic()
        handoff = APKToolApp._automation_detection_display_sync(self, reuse=True)
        if handoff is not None:
            result = dict(handoff['result'], replay_timing={
                'total_elapsed_seconds': round(time.monotonic() - verification_started, 3),
                'rounds': []})
            self._automation_report_event('replay_attempt', status='success',
                details={**replay_snapshot(result, round_number=1),
                         'source': 'same_run_detection_display_handoff'})
            return result
        timeline = getattr(self, '_automation_stage_timeline', None)
        paused = timeline.paused_seconds if timeline else lambda: 0
        prior = APKToolApp._automation_prior_display_evidence_sync(self)
        rounds = []
        with rotation_budget(paused=paused) as budget:
            result = APKToolApp._automation_replay_with_id_rotation_bounded_sync(self, budget, round_records=rounds)
            result = dict(result, replay_timing={'total_elapsed_seconds': round(budget.elapsed, 3), 'rounds': rounds},
                          prior_display_evidence=prior)
            self._automation_report_event('replay_rotation_finished', details={
                **budget.snapshot(), 'max_rounds': REPLAY_MAX_ROUNDS,
                'code': result.get('code'), 'rotation': result.get('rotation') or {},
                'replay_timing': result['replay_timing'], 'prior_display_evidence': prior})
            return result

    def _automation_detection_display_sync(self, fields=None, *, reuse=False):
        """Read-only handoff; any uncertainty falls back to normal replay."""
        from automation_adaptation import build_backend_submission_payload, derive_backend_submit_url
        from detection_display_handoff import (handoff_identity, current_process_crashed,
                                               unchanged_backend_receipt)
        fields = fields if fields is not None else self.__dict__.get('_automation_fields') or {}
        recorder = self.__dict__.get('_automation_raw_log_archive')
        report = self.__dict__.get('_automation_report_path')
        stop = self.__dict__.get('_automation_stop_event')
        if (not isinstance(recorder, RawLogArchive) or not report or stop is None or stop.is_set()
                or (app_data_dir() / 'admob_compatibility_pending.json').exists()):
            return None
        option = self.__dict__.get('admob_compatibility_var')
        if option is not None and option.get():
            return None
        package = self._automation_current_package_name()
        appid = self._automation_current_appid()
        started = self.__dict__.get('_automation_launch_started_at')
        archive = recorder.snapshot()
        if (not isinstance(started, (int, float)) or started <= 0
                or recorder.package != package or not recorder.device_serial
                or recorder.path.name != Path(report).stem + '.logcat.log'
                or recorder.path.parent.name != Path(report).parent.name
                or archive.get('uid') != str(recorder.uid)
                or archive.get('device_serial') != recorder.device_serial
                or archive.get('status') != 'recording' or archive.get('had_interruptions')
                or archive.get('gaps')):
            return None
        identity = handoff_identity(fields, package)
        if identity is None or not prior_display_matches(recorder.display_observations(), fields):
            return None
        scope = (str(report), self.__dict__.get('_automation_context_version'), package, appid,
                 str(recorder.uid), recorder.device_serial, started, identity)
        previous = self.__dict__.get('_automation_detection_display_handoff')
        try:
            late_display = reuse and previous is None
            if reuse and previous is not None and previous['scope'] != scope:
                return None
            if late_display:
                receipt = self.__dict__.get('_automation_replay_candidate_receipt')
                if (not receipt or receipt[:2] != (report, scope[1])
                        or not unchanged_backend_receipt(receipt[2], fields=fields, package=package,
                            endpoint=derive_backend_submit_url(self.cp_adapt_api_url_var.get().strip()),
                            not_before=started)):
                    return None
            lines = recorder.detection_lines()
            if current_process_crashed(lines, package, fields['_detector_pid']):
                return None
            # The earlier handoff or the unchanged receipt confirms the
            # configuration before submission. Also verify the live backend.
            checked = verify_backend_for_replay_via_api(fields, package,
                api_url=self.cp_adapt_api_url_var.get().strip(),
                x_token=self.cp_adapt_x_token_var.get().strip(),
                token=self.cp_adapt_token_var.get().strip(),
                allow_missing_af_key=(detection_field_issue(fields) or ('',))[0] == 'AF_KEY_EMPTY',
                timeout_seconds=4)
            if not checked.get('ok') or stop.is_set():
                return None
            payload = build_backend_submission_payload(dict(fields), package)
            expectation = ReplayExpectation.from_values(payload.get('aggr_chaping_id'),
                payload.get('aggr_jilishipin_id'), fields.get('最终判断'))
            result = check_current_device_replay(get_adb_path(), package, appid, recorder.uid,
                expectation, not_before=started, expected_serial=recorder.device_serial,
                captured_lines=lines, stop_event=stop)
            if (not result or not result.get('ok') or stop.is_set()
                    or str((result.get('current_display_verification') or {}).get('pid'))
                       != str(fields['_detector_pid'])):
                return None
            if reuse and previous is not None and result['current_display_verification']['pid'] != previous['pid']:
                return None
            after = recorder.snapshot()
            if (self.__dict__.get('_automation_report_path') != report
                    or self.__dict__.get('_automation_context_version') != scope[1]
                    or self._automation_current_package_name() != package
                    or self._automation_current_appid() != appid
                    or self.__dict__.get('_automation_raw_log_archive') is not recorder
                    or recorder.uid != scope[4] or recorder.device_serial != scope[5]
                    or handoff_identity(fields, package) != identity
                    or late_display and self.__dict__.get('_automation_replay_candidate_receipt') != receipt
                    or after.get('status') != 'recording' or after.get('had_interruptions')
                    or after.get('gaps') or stop.is_set()
                    or current_process_crashed(recorder.detection_lines(), package, fields['_detector_pid'])):
                return None
            proof = {'verified': True, 'scope': scope,
                     'pid': result['current_display_verification']['pid'], 'result': result}
            if not reuse:
                self._automation_detection_display_handoff = proof
            else:
                self.__dict__.pop('_automation_detection_display_handoff', None)
                self.__dict__.pop('_automation_replay_candidate_receipt', None)
                result.update(detection_display_reused=True,
                    message='已复核本轮同进程目标广告真实展示，后台参数及设备配置一致，无需重复启动')
            self._automation_report_event('detection_display_reused' if reuse else 'detection_display_handoff',
                details={'pid': proof['pid'], 'code': result['code'],
                         'backend_verified': True, 'replay_accepted': reuse,
                         'unchanged_backend_receipt_used': late_display})
            return proof
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None

    def _automation_replay_with_id_rotation_bounded_sync(self, budget, *, round_records=None) -> dict:
        """Replay candidates, accepting the first real displayed format.

        Without any verified display, transient failures retry the same ID
        before trying another candidate. Once one format displays, preserve
        the other format's unverified evidence and accept aggregation.
        """
        if not self._automation_replay_id_candidates:
            self._automation_prepare_replay_id_candidates()
        candidates = self._automation_replay_id_candidates
        configured = {
            ad_type
            for ad_type in (INTERSTITIAL, REWARDED)
            if candidates.get(ad_type)
        }
        has_multiple_ids = any(
            len(candidates.get(item, ())) > 1 for item in configured
        )

        # The manual replay action is deliberately status-independent, but a
        # replay still needs at least one concrete ad-unit ID to match against
        # fresh logcat events.  Return a structured result instead of silently
        # ending the worker (which previously looked like a disabled button).
        if not configured:
            message = (
                "当前任务允许回放尝试，但尚未提取到插屏或激励视频聚合 ID，"
                "无法确认广告展示；请先补录广告 ID 后再次点击回放"
            )
            self._safe_after(0, self._automation_log, message)
            return {
                "ok": False,
                "code": "REPLAY_NO_AD_IDS",
                "message": message,
                "interstitial": {"required": False, "displayed": False},
                "rewarded": {"required": False, "displayed": False},
            }

        field_names = {
            INTERSTITIAL: "插屏聚合id",
            REWARDED: "激励视频聚合id",
        }
        labels = {INTERSTITIAL: "插屏", REWARDED: "激励视频"}
        indexes = {item: 0 for item in configured}
        locked: dict[str, dict] = {}
        exhausted: set[str] = set()
        transient_retries = {item: 0 for item in configured}
        request_observed: dict[str, bool | None] = {
            item: None for item in configured
        }
        replay_errors: dict[str, set[str]] = {
            item: set() for item in configured
        }
        last_result: dict = {}
        attempts = 0
        failed_ids = {kind: {'internal': set(), 'no_fill': set()} for kind in configured}
        attempted_ids = {kind: set() for kind in configured}
        last_states = {}
        max_load_diagnostics = []
        max_scheduler_blocks = []

        def review(reason, code=REPLAY_BUDGET_REVIEW):
            remaining = {kind: [unit for unit in candidates[kind] if unit not in attempted_ids[kind]]
                         for kind in configured}
            self._automation_fields['_replay_untried_candidates'] = remaining
            final = dict(last_result)
            for kind in configured:
                state = dict(locked.get(kind) or last_states.get(kind) or {})
                state.update(required=True, displayed=bool(state.get('displayed')))
                if request_observed[kind] is not None:
                    state['request_observed'] = request_observed[kind]
                if replay_errors[kind]:
                    state['errors'] = sorted(replay_errors[kind])
                final[kind] = state
            return dict(final, ok=False, code=code, message=reason,
                        rotation={'rounds': attempts, 'remaining_candidates': remaining,
                                  'attempted_counts': {kind: len(ids) for kind, ids in attempted_ids.items()},
                                  **budget.snapshot()})

        def _is_transient_failure(state: dict) -> bool:
            if replay_failure_kind(state) in {'no_fill', 'internal'}:
                return False
            errors = " ".join(str(item) for item in state.get("errors") or [])
            if "Error 508" in errors or "SDK 未正确初始化" in errors:
                return False
            return any(
                marker in errors
                for marker in (
                    "No Fill",
                    "广告加载或展示失败",
                    "广告加载超时",
                    "Not Ready",
                )
            )

        while not self._automation_stop_event.is_set():
            if self._workflow_pause_requested() and not self._automation_wait_if_paused():
                break
            pending = configured - set(locked) - exhausted
            if not pending:
                break
            if attempts >= REPLAY_MAX_ROUNDS or budget.remaining < minimum_start_budget(last_result, pending):
                return review('本次回放达到轮数上限或剩余预算不足以完成启动、首次触发及请求观察，保留参数待验证')
            attempts += 1
            for kind in pending:
                attempted_ids[kind].add(candidates[kind][indexes[kind]])
            # Reserve time for other candidates. The shared deadline also
            # applies to request grace and optional compatibility callbacks.
            round_timeout = max(10, min(max(MULTI_ID_ROUND_SECONDS,
                int(minimum_start_budget(last_result, pending)) + 1), int(budget.remaining)))
            round_started = budget.elapsed
            if attempts == 1:
                if has_multiple_ids:
                    result = self._automation_replay_sync(
                        timeout_seconds=round_timeout
                    )
                else:
                    result = self._automation_replay_sync()
            else:
                replay_kwargs = {"required_types": pending}
                if has_multiple_ids:
                    replay_kwargs["timeout_seconds"] = (
                        round_timeout
                    )
                result = self._automation_replay_sync(**replay_kwargs)
            # Environment restrictions and recovery errors outrank any
            # displayed flags. Keep the facts without promoting this run.
            terminal_code = str(result.get('code') or '')
            restricted = terminal_code in REPLAY_ENVIRONMENT_FAILURE_CODES or terminal_code in {
                'REPLAY_CANCELLED', 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY'}
            if restricted and result.get('ok'):
                result = dict(result, ok=False)
            if self._automation_stop_event.is_set() and terminal_code != ADMOB_RESTORE_FAILED:
                result = dict(result, ok=False, code='REPLAY_CANCELLED', message='用户已停止广告回放')
            result = accept_single_format_replay(result)
            if result.get('max_load_diagnostics'):
                max_load_diagnostics.extend(
                    dict(row, round=attempts) for row in result['max_load_diagnostics'])
                max_load_diagnostics = max_load_diagnostics[-16:]
            if max_load_diagnostics:
                result = dict(result, max_load_diagnostics=list(max_load_diagnostics))
            if result.get('max_scheduler_blocks'):
                max_scheduler_blocks.extend(dict(row, round=attempts) for row in result['max_scheduler_blocks'])
                max_scheduler_blocks = max_scheduler_blocks[-8:]
            if max_scheduler_blocks:
                result = dict(result, max_scheduler_blocks=list(max_scheduler_blocks))
            if round_records is not None:
                round_records.append({'round':attempts, 'code':result.get('code'),
                                      'listen_seconds':result.get('elapsed_seconds'),
                                      'execution_seconds':round(max(0, budget.elapsed-round_started), 3)})
            last_result = result
            if result.get('replay_not_started'):
                for kind in pending:
                    attempted_ids[kind].discard(candidates[kind][indexes[kind]])
            self._automation_report_event(
                "replay_attempt",
                status="success" if result.get("ok") else "failed",
                details=replay_snapshot(result, round_number=attempts),
            )

            for ad_type in configured:
                state = result.get(ad_type) or {}
                if state.get('required'):
                    last_states[ad_type] = dict(state)
                if "request_observed" in state:
                    request_observed[ad_type] = bool(
                        request_observed[ad_type]
                        or state["request_observed"]
                    )
                replay_errors[ad_type].update(state.get("errors") or [])

            if result.get('code') in REPLAY_ENVIRONMENT_FAILURE_CODES or result.get('code') in {
                'REPLAY_CANCELLED', 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY'}:
                return result
            if result.get('code') in REPLAY_BUDGET_CODES:
                return review(result.get('message') or '本次回放预算已用尽，待验证', result['code'])
            if result.get('code') == 'APP_LAUNCH_NOT_CONFIRMED' and locked:
                return {**result, **locked}
            if not result.get('ok') and result.get('code') not in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED'}:
                return result
            if result.get("action_success"):
                return result
            if result.get("code") == "AGGREGATION_REPLAY_PARTIAL_SUCCESS":
                return result

            for kind in pending:
                failure = replay_failure_kind(result.get(kind) or {})
                if failure:
                    failed_ids[kind][failure].add(candidates[kind][indexes[kind]])
                    if len(failed_ids[kind][failure]) >= 2:
                        return review('不同候选ID连续返回相同' + ('内部错误' if failure == 'internal' else '无填充')
                                      + '，暂停轮换，保留参数待复测', REPLAY_ROTATION_REVIEW)

            for ad_type in tuple(pending):
                state = dict(result.get(ad_type) or {})
                if state.get("displayed"):
                    locked[ad_type] = state
                    self._safe_after(
                        0,
                        self._automation_log,
                        f"{labels[ad_type]}广告 ID {candidates[ad_type][indexes[ad_type]]} "
                        "回放成功，后续保持不变",
                    )

            if configured <= set(locked):
                if attempts == 1 and not has_multiple_ids:
                    return result
                final = dict(result)
                final.update(
                    ok=True,
                    code="AGGREGATION_REPLAY_SUCCESS",
                    message=(
                        f"多 ID 轮换完成，已配置的聚合广告均回放成功（共 {attempts} 轮）"
                        if has_multiple_ids
                        else f"临时失败定向重试成功，已配置的聚合广告均回放成功（共 {attempts} 轮）"
                    ),
                )
                for ad_type, state in locked.items():
                    final[ad_type] = state
                return final

            changed: list[str] = []
            retrying: list[str] = []
            # Never publish the next ID unless another replay round can run.
            if attempts >= REPLAY_MAX_ROUNDS or budget.remaining < minimum_start_budget(
                    last_result, configured - set(locked) - exhausted):
                return review('本次回放达到轮数上限或剩余预算不足以完成启动、首次触发及请求观察，保留参数待验证')
            for ad_type in configured - set(locked) - exhausted:
                state = dict(result.get(ad_type) or {})
                if (
                    _is_transient_failure(state)
                    and transient_retries[ad_type]
                    < TRANSIENT_REPLAY_RETRY_LIMIT
                ):
                    transient_retries[ad_type] += 1
                    retrying.append(ad_type)
                    continue
                next_index = indexes[ad_type] + 1
                if next_index >= len(candidates[ad_type]):
                    exhausted.add(ad_type)
                    continue
                indexes[ad_type] = next_index
                selected = candidates[ad_type][next_index]
                self._automation_fields[field_names[ad_type]] = selected
                transient_retries[ad_type] = 0
                changed.append(f"{labels[ad_type]}={selected}")

            if retrying:
                self._safe_after(
                    0,
                    self._automation_log,
                    "本轮出现临时无填充/加载失败，仅重试未成功类型："
                    + "、".join(
                        f"{labels[item]}（第 {transient_retries[item]}/"
                        f"{TRANSIENT_REPLAY_RETRY_LIMIT} 次）"
                        for item in retrying
                    ),
                )

            if not changed and not retrying:
                if any(replay_failure_kind(result.get(kind) or {}) == 'no_fill' for kind in pending):
                    return dict(result, ok=False, code='REPLAY_UNVERIFIED',
                                message='本轮无填充且没有更多候选，保留参数延后复测')
                break
            if changed:
                self._safe_after(
                    0,
                    self._automation_log,
                    "本轮未成功的广告类型切换下一候选 ID："
                    + "，".join(changed),
                )
            self._safe_after(
                0,
                self._automation_render_fields,
                self._automation_fields,
                self._automation_context_version,
            )
            if changed:
                if self._workflow_pause_requested() and not self._automation_wait_if_paused():
                    break
                self._automation_fill_asana_sync()
                submit = self._automation_submit_backend_sync()
                self._safe_after(0, self._automation_log, submit.get("message", ""))
                if not submit.get("ok"):
                    return {
                        "ok": False,
                        "code": submit.get("code", "BACKEND_SUBMIT_FAILED"),
                        "message": "切换候选广告 ID 后，后台提交失败："
                        + submit.get("message", "未知错误"),
                    }

        if self._automation_stop_event.is_set():
            return dict(last_result, ok=False, code='REPLAY_CANCELLED', message='用户已停止广告回放')
        unverified = configured - set(locked)
        not_triggered = {
            item for item in unverified
            if request_observed[item] is False
        }
        final = dict(last_result)
        final.update(
            ok=False,
            code=(
                "REPLAY_NOT_TRIGGERED"
                if not_triggered else "REPLAY_ID_CANDIDATES_EXHAUSTED"
            ),
            message=(
                "未观察到目标广告请求；需要人工触发后验证："
                if not_triggered else
                "多 ID 已按顺序尝试完毕，仍有广告类型未确认展示："
            ) + "、".join(labels[item] for item in unverified),
        )
        for ad_type in configured:
            if ad_type in locked:
                final[ad_type] = locked[ad_type]
            else:
                state = dict(final.get(ad_type) or {})
                state.update(
                    required=True,
                    displayed=False,
                    expected_ids=[candidates[ad_type][indexes[ad_type]]],
                )
                if request_observed[ad_type] is not None:
                    state["request_observed"] = request_observed[ad_type]
                if replay_errors[ad_type]:
                    state["errors"] = sorted(replay_errors[ad_type])
                final[ad_type] = state
        return final

    def _automation_handle_replay_result(self, result: dict):
        for line in replay_timing_lines(result) + prior_display_lines(result):
            self._automation_log(line)
        if result.get("ok"):
            self._automation_log(result.get("message", "聚合广告回放成功"))
            label = replay_success_label(result)
            self._automation_set_status(label, "#2e7d32")
            if (result.get('manual_snapshot_sync') and not self.__dict__.get('_replay_sync_job')
                    and self.__dict__.get('manual_replay_status_var') is not None
                    and self.pkg_entry.get().strip() == self._automation_current_package_name()
                    and self.appid_entry.get().strip() == self._automation_current_appid()):
                self.manual_replay_status_var.set(
                    self._automation_current_package_name() + '：已核验并保存本次回放成功记录')
            if self._automation_precheck_item_id:
                self._set_precheck_task_status(
                    self._automation_precheck_item_id, label
                )
            return
        message = result.get("message", "聚合广告回放失败")
        if result.get("code") == "REPLAY_NO_AD_IDS":
            # This is not an adaptation failure.  The operator explicitly
            # requested a replay, but there is no target ad unit to verify;
            # leave the task outcome unchanged and make the next action clear.
            self._automation_set_status("回放待补充广告 ID", "#ef6c00")
            self._automation_log(message)
            self._automation_finish_report('needs_review', 'REPLAY_NO_AD_IDS', message)
            return
        if self._automation_handle_unverified_replay(result):
            return
        if self._automation_handle_replay_environment(result):
            return
        self._automation_mark_failed(message)
        comment = (
            "聚合广告回放失败，自动化适配终止，需要测试人员确认\n"
            f"包名：{self._automation_current_package_name()}\n"
            f"失败原因：{message}"
        )
        comment_code = result.get("code", "AD_REPLAY_FAILED")
        self._automation_comment_failure(comment_code, comment)

    def _automation_start_replay(self, *, snapshot_only=False, snapshot_options=None):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        package_name = self._automation_current_package_name()
        if not package_name:
            self._automation_set_status("请先带入包名后再回放", "#e53935")
            self._automation_log("回放未开始：当前任务没有包名")
            return
        # Do not inspect the prior task status here.  Manual replay is an
        # operator override and must be callable after any detection,
        # submission, or review outcome (while still preventing concurrent
        # workers through _automation_running).
        self._automation_log(
            f"手动回放已启动（忽略当前任务状态）：{package_name}"
        )
        # A finished report is immutable. Every explicit replay gets its own
        # report so a later success can supersede an earlier failed attempt.
        previous_path = self.__dict__.get('_automation_report_path', '')
        previous = self._automation_report_store.load(previous_path) if previous_path else None
        not_before = 0
        same_task = bool(previous and previous.get('package_name') == package_name
            and previous.get('task_gid', '') == self.automation_task_gid_var.get().strip()
            and previous.get('appid', '') == self.automation_appid_var.get().strip())
        if same_task:
            try:
                not_before = datetime.fromisoformat(previous.get('finished_at') or previous['started_at']).timestamp()
            except (ValueError, KeyError, TypeError):
                pass
        try:
            self._automation_begin_report('manual_replay_check' if snapshot_only else 'manual_replay')
        except OSError as exc:
            self._automation_set_status('无法保存本次回放报告：'+str(exc), '#e53935')
            return
        self._automation_report_event('manual_replay_requested', details={
            'supersedes_report':str(previous_path) if same_task else '',
            'current_display_checked_before_restart':True})
        self._automation_replay_id_candidates = {}
        self._automation_set_running(True)

        def _run():
            try:
                diagnostic = {}
                options = dict(snapshot_options or {})
                backend = options.pop('backend', None)
                snapshot_not_before = max(not_before, options.pop('not_before', 0))
                if backend is not None and read_manual_max_replay_fields(
                        package_name, self._automation_active_appid, **backend) != self._automation_fields:
                    diagnostic.update(code='UNCONFIRMED_PARAMETERS')
                    result = None
                else:
                    result = (self._automation_reconcile_current_replay_sync(snapshot_not_before, allow_loaded_anchor=True,
                                                                           diagnostics=diagnostic, **options)
                          if snapshot_only else self._automation_reconcile_current_replay_sync(not_before))
                if result is None:
                    if snapshot_only:
                        message = replay_check_failure_message(diagnostic)
                        self._automation_finish_report('needs_review', 'CURRENT_REPLAY_NOT_VERIFIED', message)
                        self._safe_after(0, self._automation_log, message)
                        self._safe_after(0, self._automation_set_status, message, '#ef6c00')
                        status = self.__dict__.get('manual_replay_status_var')
                        if status is not None:
                            self._safe_after(0, status.set, package_name + '：' + message)
                        return
                    result = self._automation_replay_with_id_rotation_sync()
                if self._automation_stop_event.is_set():
                    result = dict(result, ok=False, code='REPLAY_CANCELLED', message='用户已停止广告回放')
                if snapshot_only:
                    result = dict(result, manual_snapshot_sync=True)
                if result.get("code") == "AGGREGATION_TYPE_CHANGED_DURING_REPLAY":
                    self._automation_handle_replay_type_change_sync(result)
                elif result.get("ok"):
                    if not snapshot_only and not self._automation_confirm_cleanup_after_replay_sync():
                        return
                    if self._automation_stop_event.is_set():
                        self._safe_after(0, self._automation_handle_replay_result,
                            dict(result, ok=False, code='REPLAY_CANCELLED', message='用户已停止广告回放'))
                        return
                    self._automation_comment_success(result)
                    self._safe_after(0, self._automation_handle_replay_result, result)
                elif self._automation_fields.get("_max_aggregation_type_inferred"):
                    self._automation_handle_inferred_max_replay_failure_sync(result)
                elif self._automation_fields.get("_aggregation_type_inferred"):
                    self._automation_handle_inferred_replay_failure_sync(result)
                else:
                    self._safe_after(0, self._automation_handle_replay_result, result)
            except AutomationVPNUnavailable as exc:
                self._automation_finish_report('interrupted', exc.code, str(exc))
            except Exception as exc:
                if snapshot_only:
                    message = f'当前回放核验未完成（{type(exc).__name__}）；原任务状态保留'
                    self._automation_finish_report('needs_review', 'CURRENT_REPLAY_NOT_VERIFIED', message)
                    self._safe_after(0, self._automation_log, message)
                    return
                if self._automation_fields.get("_max_aggregation_type_inferred"):
                    self._automation_handle_inferred_max_replay_failure_sync(
                        {
                            "ok": False,
                            "code": "REPLAY_EXCEPTION",
                            "message": f"聚合回放检测异常：{exc}",
                        }
                    )
                elif self._automation_fields.get("_aggregation_type_inferred"):
                    self._automation_handle_inferred_replay_failure_sync(
                        {
                            "ok": False,
                            "code": "REPLAY_EXCEPTION",
                            "message": f"聚合回放检测异常：{exc}",
                        }
                    )
                else:
                    self._automation_mark_failed(f"聚合回放检测失败: {exc}")
                    self._automation_comment_failure("AD_REPLAY_FAILED", str(exc))
            finally:
                if not snapshot_only:
                    self._automation_cleanup_current_app_sync("聚合回放检查结束")
                self._safe_after(0, self._automation_set_running, False)

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _automation_reconcile_current_replay_sync(self, not_before, *, allow_loaded_anchor=False,
                                                 diagnostics=None, **capture):
        fields = self._automation_fields
        if (is_inferred_aggregation_result(fields) or applovin_key_gate_issue(fields)
                or self._automation_stop_event.is_set()):
            if diagnostics is not None:
                diagnostics.update(code='CANCELLED' if self._automation_stop_event.is_set() else
                                   'UNCONFIRMED_PARAMETERS')
            return None
        package = self._automation_current_package_name()
        ok, uid = get_app_uid(package)
        if not ok:
            if diagnostics is not None:
                diagnostics.update(code='DEVICE_UNCONFIRMED')
            return None
        expectation = ReplayExpectation.from_values(fields.get('插屏聚合id',''), fields.get('激励视频聚合id',''), fields.get('最终判断',''))
        if not expectation.required_types:
            if diagnostics is not None:
                diagnostics.update(code='NO_AD_IDS')
            return None
        result = check_current_device_replay(get_adb_path(), package,
            self.__dict__.get('_automation_active_appid', ''), uid, expectation,
            not_before=not_before, stop_event=self._automation_stop_event,
            allow_loaded_anchor=allow_loaded_anchor, diagnostics=diagnostics, **capture)
        if result is not None and not self._automation_stop_event.is_set():
            self._automation_report_event('current_replay_verified', details=result)
            self._safe_after(0, self._automation_log, result['message'])
            return result
        return None

    def _automation_try_missing_af_key_replay_sync(self, detection):
        """None means ineligible; otherwise finish this single package's trial."""
        if detection.get('code') != 'AF_KEY_EMPTY':
            return None
        package = self._automation_current_package_name()
        fields = self._automation_fields
        if (detection_field_issue(fields) or ('',))[0] != 'AF_KEY_EMPTY':
            return None
        if validate_backend_fields(fields, package, allow_missing_af_key=True):
            return None
        if self._automation_stop_event.is_set():
            return False
        previous = self.__dict__.get('_automation_missing_af_key_trial_package', '')
        self._automation_missing_af_key_trial_package = package
        fields.pop('_af_key_missing_replay_verified', None)
        try:
            self._automation_ensure_clash_vpn_sync()
            self._automation_prepare_replay_id_candidates()
            self._automation_report_event('missing_af_key_trial', '仅缺af_key，先提交并验证真实展示')
            self._safe_after(0, self._automation_set_status, 'af_key为空，先提交并验证聚合回放', '#ef6c00')
            submit = self._automation_submit_backend_sync()
            if not submit.get('ok'):
                self._automation_mark_failed(submit.get('message', '后台提交未确认'),
                                             code=submit.get('code', 'BACKEND_SUBMIT_FAILED'))
                self._automation_comment_failure(submit.get('code', 'BACKEND_SUBMIT_FAILED'),
                                                  submit.get('message', '后台提交未确认，未执行回放'))
                return False
            if self._automation_stop_event.is_set() or not self._automation_wait_if_paused():
                return False
            self._automation_save_checkpoint('backend_verified')
            try:
                replay = self._automation_replay_with_id_rotation_sync()
            except AutomationVPNUnavailable:
                raise
            except Exception as exc:
                self._automation_comment_review('REPLAY_EXCEPTION',
                    'af_key为空，回放程序异常，尚未验证展示：'+str(exc), '回放待复检')
                return False
            self._automation_report_event('missing_af_key_replay_result', details={
                'code':replay.get('code'), 'displayed_formats':[
                    kind for kind in ('interstitial','rewarded')
                    if (replay.get(kind) or {}).get('displayed')]})
            if self._automation_stop_event.is_set():
                self._automation_handle_replay_environment({'code':'REPLAY_CANCELLED'})
                return False
            if replay.get('code') == 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY':
                return self._automation_handle_replay_type_change_sync(replay)
            if self._automation_handle_unconfirmed_launch_sync(replay, submission=submit):
                return False
            if replay.get('ok') and any((replay.get(k) or {}).get('displayed') for k in ('interstitial','rewarded')):
                if not self._automation_confirm_cleanup_after_replay_sync():
                    return False
                fields['_af_key_missing_replay_verified'] = True
                self._automation_fill_asana_sync(terminal_note=missing_af_key_replay_success_note(fields))
                self._automation_comment_success(replay)
                self._safe_after(0, self._automation_set_status, replay_success_label(replay), '#2e7d32')
                if self._automation_precheck_item_id:
                    self._safe_after(0, self._set_precheck_task_status, self._automation_precheck_item_id, replay_success_label(replay))
                return True
            if self._automation_handle_replay_environment(replay):
                return False
            if replay.get('code') in REPLAY_BUDGET_CODES:
                self._automation_handle_unverified_replay(replay)
                return False
            if self._automation_stop_event.is_set():
                return False
            note = 'af_key为空，聚合回放未成功，暂不适配'
            # Preserve existing parameters and manual notes. A missing key
            # does not authorize destructive rollback of somebody else's IDs.
            saved = clear_backend_adaptation_via_api(package,
                api_url=self.cp_adapt_api_url_var.get().strip(),
                x_token=self.cp_adapt_x_token_var.get().strip(), token=self.cp_adapt_token_var.get().strip(),
                user_name=self.cp_adapt_assign_var.get().strip() or 'rain',
                note=note, preserve_parameters=True)
            if not saved.get('ok'):
                self._automation_comment_review(saved.get('code', 'BACKEND_SUBMIT_FAILED'),
                    note+'；后台备注回写未确认：'+str(saved.get('message') or ''), '后台回写待确认')
                return False
            self._automation_fill_asana_sync(terminal_note=note)
            message = note+'\n原回放结果：'+str(replay.get('code') or '')+'；'+str(replay.get('message') or '')
            self._automation_mark_failed(message, code='AF_KEY_EMPTY')
            self._automation_comment_failure('AF_KEY_EMPTY', message)
            return False
        finally:
            self._automation_missing_af_key_trial_package = previous

    def _automation_execute_post_detection_sync(self) -> bool:
        """Run the common fill/submit/replay tail for validated fields."""
        multi = APKToolApp._automation_maybe_multiplatform_sync(self)
        if multi is not None:
            return multi
        self._automation_ensure_clash_vpn_sync()
        issue = detection_field_issue(self._automation_fields)
        if issue and issue[0] == 'APP_LAUNCH_NOT_CONFIRMED':
            self._automation_handle_unconfirmed_launch_sync({'code': issue[0], 'message': issue[1]})
            return False
        trial = self._automation_try_missing_af_key_replay_sync({'code':issue[0] if issue else ''})
        if trial is not None:
            return trial
        if issue and issue[0] == "APPLOVIN_SDK_KEY_EMPTY":
            self._automation_persist_detected_failure_fields_sync(*issue)
            self._automation_mark_failed(issue[1], code=issue[0])
            self._automation_comment_failure(
                issue[0], f"{issue[1]}\n包名：{self._automation_current_package_name()}"
            )
            return False
        if issue and issue[0] == TRADPLUS_AD_IDS_EMPTY_CODE:
            return self._automation_complete_tradplus_empty_ids_sync()
        if issue and issue[0] == "UNSUPPORTED_AGGREGATION":
            return self._automation_complete_unsupported_aggregation_sync(
                issue[1]
            )
        if self._automation_stop_event.is_set():
            self._safe_after(
                0, self._automation_log, "已停止：不再回填 Asana 或提交后台"
            )
            self._safe_after(
                0, self._automation_set_status, "自动化已停止", "#ef6c00"
            )
            return False
        self._automation_save_checkpoint("fields_detected")
        self._automation_prepare_replay_id_candidates()
        self._safe_after(0, self._automation_log, "[1/3] 回填 Asana 描述")
        self._automation_fill_asana_sync()
        if self._automation_stop_event.is_set():
            return False
        self._safe_after(0, self._automation_log, "[2/3] 接口提交适配后台")
        submit = self._automation_submit_backend_sync()
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if self._automation_stop_event.is_set():
            self._safe_after(
                0,
                self._automation_log,
                "已停止：后台步骤结束后不再进入聚合回放",
            )
            self._safe_after(
                0, self._automation_set_status, "自动化已停止", "#ef6c00"
            )
            return False
        if not submit.get("ok"):
            message = submit.get("message", "后台自动提交失败")
            self._automation_mark_failed(message)
            self._automation_comment_failure(
                submit.get("code", "BACKEND_SUBMIT_FAILED"), message
            )
            return False
        self._automation_save_checkpoint("backend_verified")
        self._safe_after(0, self._automation_log, "[3/3] 重启应用并检测聚合回放")
        try:
            replay = self._automation_replay_with_id_rotation_sync()
        except AutomationVPNUnavailable:
            raise
        except Exception as exc:
            if self._automation_fields.get("_max_aggregation_type_inferred"):
                return self._automation_handle_inferred_max_replay_failure_sync(
                    {
                        "ok": False,
                        "code": "REPLAY_EXCEPTION",
                        "message": f"聚合回放检测异常：{exc}",
                    }
                )
            if self._automation_fields.get("_aggregation_type_inferred"):
                return self._automation_handle_inferred_replay_failure_sync(
                    {
                        "ok": False,
                        "code": "REPLAY_EXCEPTION",
                        "message": f"聚合回放检测异常：{exc}",
                    }
                )
            raise
        if replay.get("code") == "AGGREGATION_TYPE_CHANGED_DURING_REPLAY":
            return self._automation_handle_replay_type_change_sync(replay)
        if self._automation_handle_unconfirmed_launch_sync(replay, submission=submit):
            return False
        if replay.get("ok"):
            if not self._automation_confirm_cleanup_after_replay_sync():
                return False
            self._automation_comment_success(replay)
        elif self._automation_fields.get("_max_aggregation_type_inferred"):
            return self._automation_handle_inferred_max_replay_failure_sync(replay)
        elif self._automation_fields.get("_aggregation_type_inferred"):
            return self._automation_handle_inferred_replay_failure_sync(replay)
        self._safe_after(0, self._automation_handle_replay_result, replay)
        return bool(replay.get("ok"))

    def _automation_run_post_detection(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        package_name = self._automation_current_package_name()
        if package_name and any(
            getattr(task, "package_name", "") == package_name
            and self._precheck_task_is_blacklisted(item_id, task)
            for item_id, task in self._precheck_tasks.items()
        ):
            self._automation_set_status("该包已加黑，跳过二次检查和适配", "#ef6c00")
            return False
        context_version = self._automation_context_version
        self._automation_set_running(True)
        self._automation_set_status("开始自动化后半程...", "#ef6c00")

        def _run():
            try:
                field_issue = detection_field_issue(self._automation_fields)
                if field_issue:
                    if self._automation_fields.get("_detection_retry_exhausted") or self._automation_fields.get("_aggregation_retry_exhausted"):
                        detection = {
                            "ok": False,
                            "code": field_issue[0],
                            "message": field_issue[1],
                            "fields": self._automation_fields,
                        }
                    else:
                        first_fields = self._automation_fields or self._automation_prepare_detection_sync()
                        runtime_monitor = PackageRuntimeMonitor(
                            self._automation_current_package_name(),
                            launch_started_at=self.__dict__.get('_automation_launch_started_at'),
                            auto_recover_anr=True,
                            on_event=lambda text: self._safe_after(
                                0, self._automation_log, f"ADB | {text}"
                            ),
                        )
                        detection = detect_aggregation_with_one_retry(
                            self._automation_current_package_name(),
                            lambda: self._automation_extract_logcat_fields(),
                            first_fields=first_fields,
                            stop_event=self._automation_stop_event,
                            on_progress=lambda text: self._safe_after(
                                0, self._automation_log, text
                            ),
                            runtime_check=runtime_monitor.poll,
                            runtime_reset=lambda: runtime_monitor.reset(
                                launch_started_at=self.__dict__.get('_automation_launch_started_at')),
                            before_restart=self._automation_reset_detection_log_window,
                            final_extract_fields=lambda: self._automation_extract_logcat_fields(final_only=True),
                            final_supplement_fields=lambda: self._automation_extract_logcat_fields(force_supplements=True),
                            initial_phase_budget=self.__dict__.pop('_automation_initial_detection_budget', None) or ElapsedBudget(90),
                        )
                        detection = reconcile_detection_result(detection)
                    detection = self._automation_enrich_launch_failure_sync(detection)
                    detection = self._automation_apply_manifest_attribution_fallback_sync(
                        detection
                    )
                    detection = self._automation_apply_suspected_white_package_rule_sync(
                        detection
                    )
                    if context_version != self._automation_context_version:
                        self._safe_after(
                            0,
                            self._automation_log,
                            "已丢弃上一应用延迟返回的聚合参数",
                        )
                        return
                    detection = APKToolApp._automation_probe_multiplatform_sync(self, detection)
                    if context_version != self._automation_context_version:
                        return
                    self._automation_fields = detection.get("fields") or {}
                    result = APKToolApp._automation_maybe_multiplatform_sync(
                        self, allow_admob_preferences=detection.get('code') == 'AGGREGATION_RESULT_INCOMPLETE')
                    if result is not None:
                        return
                    if self._automation_fields:
                        self._safe_after(
                            0,
                            self._automation_render_fields,
                            self._automation_fields,
                            context_version,
                        )
                    if not detection.get("ok"):
                        trial = self._automation_try_missing_af_key_replay_sync(detection)
                        if trial is not None:
                            return
                        if self._automation_handle_launch_device_failure_sync(detection):
                            return
                        if self._automation_handle_unconfirmed_launch_sync(detection):
                            return
                        if detection.get('code') in DETECTION_REVIEW_CODES:
                            self._automation_complete_detection_review_sync(detection)
                            return
                        if detection.get('code') == FOREGROUND_REVIEW_CODE:
                            self._automation_complete_foreground_review_sync()
                            return
                        if detection.get('code') == 'NETWORK_BLOCKING_DIALOG':
                            self._automation_complete_network_dialog_sync()
                            return
                        message = detection.get("message", "聚合参数提取失败")
                        if detection.get("code") in {
                            "AGGREGATION_TYPE_EMPTY",
                            "AD_IDS_EMPTY",
                        } and non_game_empty_backend_note(self._automation_fields):
                            self._automation_complete_non_game_empty_detection_sync(
                                message
                            )
                            return
                        if detection.get("code") == "UNSUPPORTED_ATTRIBUTION":
                            self._automation_complete_unsupported_attribution_sync(
                                message
                            )
                            return
                        if detection.get("code") == TRADPLUS_AD_IDS_EMPTY_CODE:
                            self._automation_complete_tradplus_empty_ids_sync()
                            return
                        if detection.get("code") == "UNSUPPORTED_AGGREGATION":
                            self._automation_complete_unsupported_aggregation_sync(
                                message
                            )
                            return
                        if detection.get("code") == "SUSPECTED_WHITE_PACKAGE":
                            self._automation_complete_suspected_white_package_sync(
                                message
                            )
                            return
                        else:
                            self._automation_persist_detected_failure_fields_sync(
                                detection.get("code", ""), message
                            )
                            self._automation_mark_failed(
                                message, code=detection.get("code", "")
                            )
                        if detection.get("code") in {
                            "AGGREGATION_TYPE_EMPTY",
                            "AGGREGATION_RESULT_INCOMPLETE",
                            "AF_KEY_EMPTY",
                            "APPLOVIN_SDK_KEY_EMPTY",
                            "AD_IDS_EMPTY",
                            "UNSUPPORTED_ATTRIBUTION",
                            "APP_CRASHED",
                            "APP_EXITED_DURING_AUTOMATION",
                        }:
                            runtime_summary = str(
                                (detection.get("runtime") or {}).get("summary")
                                or (detection.get("fields") or {}).get("_runtime_summary")
                                or ""
                            ).strip()
                            self._automation_comment_failure(
                                detection.get("code"),
                                f"{message}\n"
                                f"包名：{self._automation_current_package_name()}"
                                + (
                                    "\n" + format_detection_review_evidence(self._automation_fields)
                                    if detection.get("code") in {
                                        "AGGREGATION_TYPE_EMPTY",
                                        "AGGREGATION_RESULT_INCOMPLETE",
                                        "AD_IDS_EMPTY",
                                        "AF_KEY_EMPTY",
                                        "APPLOVIN_SDK_KEY_EMPTY",
                                    }
                                    else ""
                                )
                                + (f"\n关键崩溃日志：\n{runtime_summary}" if runtime_summary else ""),
                            )
                        return
                self._automation_execute_post_detection_sync()
            except AutomationTaskRequeued as exc:
                self._automation_requeue_missing_package(str(exc))
            except AutomationVPNUnavailable as exc:
                self._automation_finish_report('interrupted', exc.code, str(exc))
            except Exception as exc:
                if not self._automation_handle_execution_exception(exc):
                    timeline = getattr(self, '_automation_stage_timeline', None)
                    message = execution_error_message(exc, getattr(timeline, 'phase', ''))
                    self._automation_comment_failure(TOOL_ERROR_CODE, message)
            finally:
                self._automation_cleanup_current_app_sync("自动化适配结束")
                self._safe_after(0, self._automation_set_running, False)

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _automation_eligible_precheck_tasks(self, device_profile=None):
        """Return non-terminal tasks eligible on the connected device.

        Pending and manual-review tasks are allowed into the automatic
        adaptation queue. Download-review rows use the selected third-party
        policy on ordinary devices as well as G99.

        A G99 is the fallback adaptation device for packages that could not be
        installed or launched reliably on the Google phone.  Those historical
        statuses must therefore be allowed into its queue; the batch worker
        will verify/install the package through the selected policy before ADB detection.
        """
        eligible_statuses = {
            "待处理",
            "待人工检查",
            "待人工",
            "启动正常",
            "启动待复检",
            "日志采集异常", "参数补查失败", "检测报告未完成", "参数提取异常",
            "安装完成",
            "已安装",
        } | THIRD_PARTY_RETRY_STATUSES
        profile = device_profile or get_connected_device_profile()
        if profile.get("is_g99"):
            eligible_statuses.update({
                "安装失败",
                "启动失败",
                "包体闪退",
            })
        queue = []
        for item_id in self.precheck_task_tree.get_children():
            task = self._precheck_tasks.get(item_id)
            if (
                task is None or getattr(task, "completed", False)
                or getattr(task, 'workflow_status', '') == PACKAGE_DELISTED_STATUS
                or self._precheck_task_is_blacklisted(item_id, task)
            ):
                continue
            values = self.precheck_task_tree.item(item_id, "values")
            status = str(values[3] if len(values) >= 4 else "").strip()
            if status in eligible_statuses or is_execution_error_status(status) or (
                status == '有广告' and is_package_installed(task.package_name)
            ) or (
                profile.get("is_g99") and status == "全网无包"
                and has_google_crash_apks(task.package_name)
            ):
                queue.append((item_id, task))
        return queue

    def _automation_prepare_g99_task_sync(self, item_id, task, device_profile):
        """Ensure a queue item that supports auto-install has a package.

        The historic G99 recovery statuses still force a clean reinstall.
        All third-party downloads use the selected provider/fallback policy.
        Ordinary devices must inspect and try Google Play before that policy.
        """
        if self._precheck_task_is_blacklisted(item_id, task):
            self._automation_task_outcome = "blacklisted"
            self._safe_after(0, self._automation_log, "该包已加黑，跳过下载和二次检测")
            return False
        is_g99 = bool((device_profile or {}).get("is_g99"))
        package_name = str(getattr(task, "package_name", "") or "").strip()
        values = self.precheck_task_tree.item(item_id, "values")
        source_status = str(values[3] if len(values) >= 4 else "").strip()
        if not package_name:
            if not is_g99:
                raise AutomationTaskRequeued("任务缺少包名")
            message = "G99 自动适配失败：任务缺少包名"
            self._automation_mark_failed(message)
            self._automation_comment_failure("G99_PACKAGE_MISSING", message)
            return False

        force_reinstall = is_g99 and (
            source_status in {"安装失败", "启动失败", "包体闪退", "待人工检查", "待人工"}
            or (source_status == "全网无包" and has_google_crash_apks(package_name))
        )
        self._automation_set_batch_stage("检查包体安装状态")
        installed = is_package_installed(package_name)
        if installed and not force_reinstall:
            return True
        ordinary_auto_install_statuses = {"待处理", "待人工检查", "待人工", "日志采集异常", "参数补查失败", "检测报告未完成", "参数提取异常"} | THIRD_PARTY_RETRY_STATUSES
        if (not is_g99 and source_status not in ordinary_auto_install_statuses
                and not is_execution_error_status(source_status)):
            return True

        device_label = "G99" if is_g99 else "待处理任务"
        provider = DOWNLOAD_MODES[getattr(self, "_third_party_download_mode", "fallback")]

        def _progress(message):
            self._safe_after(
                0, self._automation_log, f"{device_label} | {message}"
            )
            self._automation_set_batch_stage(f"{device_label}下载/安装：{message}")

        install_result = None
        play_unavailable = is_g99
        if not is_g99:
            self._safe_after(0, self._automation_log, f"优先检查 Google Play：{package_name}")
            self._automation_set_batch_stage("Google Play 页面预检")
            result = self._run_precheck_with_unknown_retry(
                getattr(task, "gp_link", "") or package_name,
                device_profile=device_profile,
            )
            if self._automation_stop_event.is_set():
                return False
            play_unavailable = bool(result.get('play_download_unavailable')) or result.get('code') in {
                'GOOGLE_NO_PACKAGE','DEVICE_UNSUPPORTED','COUNTRY_UNSUPPORTED'}
            if not should_install_after_precheck(result):
                self._safe_after(0, self._remember_precheck_blacklist, item_id, result)
                result = self._submit_precheck_blacklist(result)
                if self._automation_complete_precheck_backend_review_sync(result):
                    return False
                code = result.get("code", "UNKNOWN")
                self._automation_comment_review(
                    code,
                    f"Google Play 预检未通过，未进入下载安装\n包名：{package_name}\n"
                    f"原因：{result.get('detail') or result.get('title') or code}",
                    precheck_task_status(result),
                )
                if code in {"IAP_ONLY", "JAPANESE_PACKAGE"}:
                    self._automation_task_outcome = "blacklisted"
                return False
            if result.get("code") not in {"APKCOMBO_AVAILABLE", "APKPURE_AVAILABLE", "THIRD_PARTY_DOWNLOAD"}:
                self._automation_set_batch_stage("Google Play 下载/安装")
                install_result = install_google_play_app(
                    package_name,
                    on_progress=lambda message: self._safe_after(
                        0, self._automation_log, f"Google Play | {message}"
                    ),
                    cancelled=self._automation_stop_event.is_set,
                )
                if not install_result.get("ok"):
                    play_unavailable = play_unavailable or install_result.get('code') in {
                        'GOOGLE_NO_PACKAGE','DEVICE_UNSUPPORTED','COUNTRY_UNSUPPORTED'}
                    self._safe_after(
                        0, self._automation_log,
                        f"Google Play 下载未成功，进入第三方兜底：{install_result.get('message', '')}",
                    )
            else:
                self._safe_after(
                    0, self._automation_log,
                    f"Google Play 无法下载，进入第三方兜底：{result.get('detail') or result.get('title') or result.get('code')}",
                )
        if self._automation_stop_event.is_set():
            return False
        if install_result is None or not install_result.get("ok"):
            self._safe_after(
                0,
                self._automation_log,
                (
                    f"G99 任务状态为“{source_status}”，正在准备覆盖安装 {package_name}"
                    if force_reinstall
                    else f"{device_label}未安装 {package_name}，正在准备安装"
                ),
            )
            install_result = self._download_third_party_package(
                package_name, on_progress=_progress, force_reinstall=force_reinstall,
                cancelled=self._automation_stop_event.is_set,
                automatic=True,
            )
        if install_result.get("ok"):
            self._safe_after(
                0, self._set_precheck_task_status, item_id, "安装完成"
            )
            self._safe_after(
                0,
                self._automation_log,
                f"{device_label}已安装 {package_name}，继续自动化适配",
            )
            return True

        terminal = resolve_download_outcome({'package_name':package_name,'install_result':install_result},
                                            play_unavailable=play_unavailable)
        if terminal.get('code') == 'ALL_NETWORK_NO_PACKAGE' and not self._automation_stop_event.is_set():
            # Missing downloads are a temporary adaptation issue, not a Block decision.
            detail = terminal['detail']
            self._automation_comment_business_outcome('ALL_NETWORK_NO_PACKAGE', detail)
            self._safe_after(0, self._set_precheck_task_status, item_id, precheck_task_status(terminal))
            self._automation_task_outcome = 'not_adapted'
            self._automation_last_result_code = 'ALL_NETWORK_NO_PACKAGE'
            self._automation_last_result_message = detail
            return False
        message = str(
            install_result.get("message") or f"{provider} 自动下载安装失败"
        )
        if not self._automation_stop_event.is_set():
            self._automation_comment_review(
                "THIRD_PARTY_CHECK_FAILED",
                f"第三方下载安装未成功，暂未进入聚合检测\n包名：{package_name}\n策略：{provider}\n原因：{message}",
                "第三方下载待确认",
            )
        return False

    def _automation_apply_task_context(self, item_id: str, task):
        self._automation_clear_detected_fields()
        self._automation_task_outcome = ""
        self._automation_last_result_code = ""
        self._automation_last_result_message = ""
        self._automation_deferred_failure = None
        self._automation_precheck_item_id = item_id
        self.automation_task_gid_var.set(str(getattr(task, "gid", "") or ""))
        self.automation_package_var.set(
            str(getattr(task, "package_name", "") or "")
        )
        self.automation_appid_var.set(str(getattr(task, "up2_appid", "") or ""))
        self._automation_task_notes = str(getattr(task, "notes", "") or "")
        self._select_precheck_item(item_id)

    def _automation_switch_task_sync(self, item_id: str, task, *, defer_report=False):
        # A page-level UID listener belongs to the previous package.  Stop it
        # before changing the task context so no A-process output can race with
        # the setup and UID switch for package B.
        self._automation_stop_active_logcat("切换到下一个包体")
        self._cached_uid = None
        self._safe_after(0, self.uid_var.set, "")
        if threading.current_thread() is threading.main_thread():
            self._automation_apply_task_context(item_id, task)
        else:
            applied = threading.Event()

            def _apply():
                try:
                    self._automation_apply_task_context(item_id, task)
                finally:
                    applied.set()

            self._safe_after(0, _apply)
            if not applied.wait(timeout=10):
                raise RuntimeError("切换自动化任务超时")
        if defer_report:
            self._automation_stop_log_archive()
            self._automation_report_path = ''
            self._automation_stage_timeline = None
            self._process_watch_context = None
            self._automation_active_task_gid = str(getattr(task, 'gid', '') or '')
            self._automation_active_package_name = str(getattr(task, 'package_name', '') or '')
            self._automation_active_appid = str(getattr(task, 'up2_appid', '') or '')
        else:
            self._automation_begin_report("batch")

    def _automation_run_command_sync(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        timeout: int = 180,
        respect_control: bool = True,
        env: dict | None = None,
        log=None,
    ) -> str:
        if respect_control and not self._automation_wait_if_paused():
            raise RuntimeError("用户已停止自动化")
        from adb_pusher import _bound_device_serial
        cmd = bind_command(cmd, _bound_device_serial.get() or selected_serial())
        audit = CommandAudit(cmd, serial=_bound_device_serial.get() or (env or {}).get('ANDROID_SERIAL', ''),
                             resolver=lambda command: resolve_command_serial(command, subprocess.run))
        cmd = audit.command
        display = self._cmd_display(cmd)
        log = log or (lambda line: self._safe_after(0, self._automation_log, line))
        log(f"$ {display}")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            audit.finish(error_type=type(exc).__name__)
            raise RuntimeError(f"无法执行命令：{display}：{exc}") from exc

        output_lines = []
        pending = ''
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        started = time.monotonic()
        selector = selectors.DefaultSelector()
        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
            selector.register(proc.stdout, selectors.EVENT_READ)
        def append_output(text, *, final=False):
            nonlocal pending
            pending += text
            while '\n' in pending or len(pending) >= 16384 or (final and pending):
                if '\n' in pending and pending.index('\n') < 16384:
                    clean, pending = pending.split('\n', 1)
                else:
                    clean, pending = pending[:16384], pending[16384:]
                clean = clean.rstrip()
                output_lines.append(clean)
                log(f"ADB | {clean}")
        try:
            while proc.poll() is None or selector.get_map():
                if respect_control and self._automation_stop_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise RuntimeError("用户已停止自动化")
                if timeout and time.monotonic() - started >= timeout:
                    proc.kill()
                    proc.wait()
                    raise RuntimeError(f"命令超时：{display}")
                ready = selector.select(timeout=0.5)
                if not ready and proc.poll() is not None:
                    break
                for key, _mask in ready:
                    try:
                        chunk = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    append_output(decoder.decode(chunk))
            append_output(decoder.decode(b'', final=True), final=True)
            # stdout may close before the process exits; keep its wait bounded.
            if proc.poll() is None:
                remaining = max(0.1, timeout - (time.monotonic() - started)) if timeout else 180
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
                    raise RuntimeError(f"命令超时：{display}")
        finally:
            selector.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            if proc.stdout is not None:
                proc.stdout.close()
            audit.finish(proc.returncode, host_command_pid=proc.pid)

        output = "\n".join(output_lines).strip()
        if proc.returncode != 0:
            raise RuntimeError(
                f"命令失败 (exit={proc.returncode})：{output or display}"
            )
        return output

    def _automation_run_command_with_retry_sync(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        timeout: int = 180,
        attempts: int = 3,
        operation_name: str = "ADB 命令",
        respect_control: bool = True,
    ) -> str:
        """Retry bounded ADB operations only for transient failures."""

        def _on_retry(next_attempt, total_attempts, exc, delay):
            message = (
                f"{operation_name}遇到瞬时错误：{exc}；"
                f"{delay:g} 秒后执行第 {next_attempt}/{total_attempts} 次尝试"
            )
            self._safe_after(0, self._automation_log, message)
            self._automation_report_event(
                "retry",
                status="retrying",
                message=message,
                details={
                    "operation": operation_name,
                    "attempt": next_attempt,
                    "total_attempts": total_attempts,
                },
            )

        timeline = getattr(self, '_automation_stage_timeline', None)
        timer = ElapsedBudget(timeout * attempts + 3,
                              paused=timeline.paused_seconds if timeline and respect_control else lambda: 0)
        outcome = 'failed'
        def attempt():
            with operation_context('gui.automatic_adaptation', operation_name,
                                   self.__dict__.get('_automation_report_path', '')):
                return self._automation_run_command_sync(cmd, cwd=cwd, timeout=timeout,
                                                         respect_control=respect_control)
        try:
            result = run_with_retry(
                attempt,
                attempts=attempts, delays=(1.0, 2.0),
                should_retry=is_transient_automation_error, on_retry=_on_retry,
                stop_event=self._automation_stop_event if respect_control else None,
            )
            outcome = 'success'
            return result
        finally:
            self._automation_report_event('operation_timing', status=outcome,
                details={'operation': operation_name, **timer.snapshot()})

    def _automation_art_runtime_fields(self, recorder, uid, lines, fields=None):
        from detection_review_notes import detector_art_lock_abort, detector_stall_scope
        package = self.__dict__.get('_automation_active_package_name')
        if not detector_stall_scope(recorder, package, uid):
            return None
        evidence = detector_art_lock_abort(lines, package)
        if not evidence:
            return None
        from adb_pusher import parse_autodetector_fields
        # Preserve partial parameters from the exact detector process.
        if (not fields or fields.get('_detector_pid') != evidence['pid']
                or fields.get('_detector_round_started_at') != evidence['round_started_at']):
            fields = parse_autodetector_fields(lines)
        evidence['device_serial'] = recorder.device_serial
        message = (f"目标进程 PID {evidence['pid']} 触发 ART 锁顺序致命断言"
                   "（Check failed: !bad_mutexes_held），当前设备运行环境待复检")
        fields = dict(fields, ok=False, error=message, _runtime_code=ART_RUNTIME_REVIEW_CODE,
                      _art_runtime_abort=evidence)
        self._automation_report_event('detector_art_runtime_abort', status='needs_review', details=evidence)
        return detection_review(fields, ART_RUNTIME_REVIEW_CODE, message)['fields']

    def _automation_extract_logcat_fields(
        self,
        seen_lines: set[str] | None = None,
        uid: str | None = None,
        *,
        final_only: bool = False,
        force_supplements: bool = False,
    ):
        seen_lines = seen_lines if seen_lines is not None else set()

        def _line(line: str):
            clean = line.strip()
            if not clean or clean in seen_lines:
                return
            seen_lines.add(clean)
            self._safe_after(0, self._automation_log, f"ADB | {clean}")

        uid = uid or self._cached_uid or self.uid_var.get().strip()
        recorder = getattr(self, '_automation_raw_log_archive', None)
        if recorder is not None:
            self._automation_record_archive_events(recorder)
        extra = recorder.detection_lines() if recorder is not None and recorder.uid == str(uid) else []
        options = {}
        if self.__dict__.get('_automation_report_path'):
            session = self.__dict__.get('_automation_apk_read_session')
            if session is None:
                session = self._automation_apk_read_session = ApkReadSession()
            options['supplement_session'] = session
        if final_only:
            options.update(include_device_supplements=False, attempts=1, timeout_seconds=4)
        elif force_supplements:
            # The caller owns the shared final-read deadline and retry policy.
            options.update(attempts=1, timeout_seconds=4, optional_af_budget_seconds=3)
        serial = None
        if recorder is not None and recorder.uid == str(uid):
            archive = recorder.snapshot()
            if (recorder.package == self.__dict__.get('_automation_active_package_name')
                    and self.__dict__.get('_automation_report_path')):
                serial = recorder.device_serial
                if archive.get('last_stream_reason') == 'PACKAGE_UID_CHANGED':
                    from detection_review_notes import archive_failure
                    result = detection_review({}, 'DETECTION_LOG_INCOMPLETE', archive_failure(archive))
                    return dict(result['fields'], ok=False, error=result['message'],
                                _runtime_code=result['code'], _raw_log_archive=archive)
        if (serial and archive.get('status') == 'recording' and not archive.get('had_interruptions')
                and not final_only and not force_supplements):
            cadence = self.__dict__.setdefault('_automation_supplement_cadence', SupplementCadence())
            scope = (str(self._automation_report_path), serial, recorder.package, str(uid))
            options['supplement_gate'] = lambda fields, lines: cadence.should_read(fields, lines, scope=scope)
        with bound_adb_serial(serial) if serial else nullcontext():
            if serial and (review := APKToolApp._automation_art_runtime_fields(self, recorder, uid, extra)):
                return review
            # Reuse the outer final-read timer; standalone reads use the same
            # 12-second allowance instead of silently shortening it to ten.
            with operation_budget(12, reuse_parent=True) if force_supplements else nullcontext():
                fields = extract_logcat_fields(uid=uid or None, on_line=_line, captured_lines=extra, **options)
            if serial and (review := APKToolApp._automation_art_runtime_fields(
                    self, recorder, uid, recorder.detection_lines(), fields)):
                return review
        if fields.get('_supplement_cadence_deferred'):
            self._automation_report_event('device_supplements_deferred',
                details={'reason': 'incomplete_round_poll', 'interval_seconds': 30})
        if fields.get('_device_supplement_timings'):
            self._automation_report_event('device_supplements', details={
                'steps': fields['_device_supplement_timings']})
        return fields

    def _automation_reset_detection_log_window(self):
        self.__dict__.pop('_automation_supplement_cadence', None)
        self._automation_launch_started_at = time.time()
        recorder = getattr(self, '_automation_raw_log_archive', None)
        if recorder is not None:
            recorder.reset_detection_window()

    def _automation_stop_active_logcat(self, reason: str = ""):
        """Stop any page-level logcat process before switching package/UID."""
        proc = self._logcat_proc
        if proc is None:
            return
        stop_logcat_stream(proc)
        self._logcat_proc = None
        self._logcat_thread = None
        previous_pattern = self._active_pattern
        self._active_pattern = None
        # ``_safe_after`` forwards positional arguments only.  Use a closure
        # here so this cleanup is also safe when called from the batch worker.
        self._safe_after(
            0,
            lambda: self.monitor_label.config(text="当前未监听", foreground="gray"),
        )
        self._safe_after(
            0,
            self._automation_log,
            f"已停止旧 UID 监听{f'（{reason}）' if reason else ''}: {previous_pattern or 'logcat'}",
        )

    def _automation_cleanup_current_app_sync(self, reason: str = "") -> bool:
        """Stop logcat and force-stop the current package after its result is final."""
        self._automation_set_batch_stage("清理当前应用进程")
        package_name = self._automation_current_package_name()
        self._automation_stop_active_logcat(reason or "当前包体检查结束")
        if not package_name:
            return False
        last_error = ""
        for stop_attempt in range(2):
            try:
                with operation_context('gui.automatic_cleanup', reason or '当前包体检查结束',
                                       self.__dict__.get('_automation_report_path', '')):
                    self._automation_run_command_sync(
                        build_force_stop_cmd(package_name),
                        timeout=15,
                        respect_control=False,
                    )
                for poll in range(3):
                    processes = self._automation_package_processes_sync(package_name)
                    if not processes:
                        self._process_watch_note('cleanup_result', package=package_name, verified=True)
                        self._automation_report_event(
                            "process_cleanup", status="success",
                            details={"force_stop_attempts": stop_attempt + 1},
                        )
                        self._safe_after(
                            0, self._automation_log,
                            f"ADB | 已停止并确认应用进程退出: {package_name}",
                        )
                        return True
                    last_error = "仍在运行：" + ", ".join(processes)
                    if poll < 2:
                        time.sleep(0.4)
            except Exception as exc:
                last_error = str(exc)
            if stop_attempt == 0:
                time.sleep(0.5)
        self._automation_report_event(
            "process_cleanup", status="failed",
            details={"reason": last_error[:160]},
        )
        self._process_watch_note('cleanup_result', package=package_name, verified=False)
        self._safe_after(
            0, self._automation_log,
            f"ADB | 停止应用进程未获确认: {package_name}；{last_error}",
        )
        return False

    @staticmethod
    def _automation_package_processes_sync(package_name: str) -> list[str]:
        """Read all app processes quietly; a failed ADB query is not success."""
        result = subprocess.run(
            [get_adb_path(), "shell", "ps", "-A"],
            capture_output=True, text=True, timeout=8,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "ADB 进程列表读取失败").strip()
            raise RuntimeError(detail[:240])
        return matching_package_processes(result.stdout, package_name)

    def _write_automation_task_config(
        self,
        package_name: str,
        appid: str,
    ) -> str:
        """Write one automation task into the shared manual ADB config."""
        package_name = str(package_name or "").strip()
        appid = str(appid or "").strip()
        if not package_name or not appid:
            raise ValueError("当前任务缺少包名或 UP2 appid")

        config_path = self.config_path_var.get().strip()
        if not os.path.isfile(config_path):
            raise ValueError(f"配置文件不存在: {config_path}")
        with open(config_path, "r", encoding="utf-8") as file:
            config = json.load(file)
        if not isinstance(config, dict):
            raise ValueError("配置文件格式错误：根节点必须是对象")
        if not isinstance(config.get("data"), list) or not config["data"]:
            config["data"] = [{}]
        if not isinstance(config["data"][0], dict):
            raise ValueError("配置文件格式错误：data[0] 必须是对象")
        config["data"][0].update(
            {
                "packageName": package_name,
                "appId": appid,
                "taskUUID": AUTOMATION_AGGREGATION_TASK_UUID,
            }
        )
        with open(config_path, "w", encoding="utf-8") as file:
            json.dump(config, file, indent=2, ensure_ascii=False)
        return config_path

    def _automation_launch_with_record_sync(self, package_name, operation_name, *, explicit=False):
        started = time.time()
        self._process_watch_note('launch_requested', package=package_name, operation=operation_name)
        self._automation_launch_started_at = started
        error = False
        output = ''
        try:
            if explicit:
                launch = launch_app_with_fallback(package_name, timeout=15, explicit_only=True)
                output = launch.get('output', '')
                if not launch.get('ok'):
                    raise RuntimeError('显式Activity启动未确认：' + output)
                return output
            output = self._automation_run_command_with_retry_sync(
                build_open_app_cmd(package_name), timeout=20, attempts=3, operation_name=operation_name)
            return output
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            error, output = True, str(exc)
            raise
        finally:
            attempt = summarize_launch_attempt(output, started_at=started, ended_at=time.time(), error=error)
            if explicit:
                attempt['method'] = 'explicit_activity'
            self._automation_launch_attempts = [*getattr(self, '_automation_launch_attempts', []), attempt][-8:]
            self._automation_report_event('launch_command_result', details=attempt)

    def _automation_failed_launch_fields_sync(self, error):
        if self._automation_stop_event.is_set():
            raise RuntimeError('用户已停止自动化')
        from launch_recovery import device_error_code
        code = device_error_code(error)
        if code:
            return {'ok': False, 'error': 'ADB连接异常，启动检查已停止：' + safe_line(error),
                    '_runtime_code': code, '_launch_diagnostics': {'status': 'device_unavailable', 'device_code': code}}
        result = self._automation_enrich_launch_failure_sync({
            'ok': False, 'code': 'APP_LAUNCH_NOT_CONFIRMED',
            'message': '启动命令未完成：' + safe_line(error), 'fields': {}})
        return dict(result['fields'], ok=False, error=result['message'], _runtime_code=result['code'])

    def _automation_recover_launch_sync(self, package_name, details, *, inspect_dialog=True):
        from adb_pusher import bound_adb_serial
        from launch_recovery import can_retry_explicit
        if not can_retry_explicit(details):
            raise ValueError('启动恢复条件未确认')
        # Keep every recovery side effect on the device that supplied the
        # diagnosis, even if another phone becomes the only connected device.
        with bound_adb_serial(details['device_serial']):
            if inspect_dialog:
                dismiss_safe_interrupting_dialog()
            self._automation_run_command_with_retry_sync(
                build_force_stop_cmd(package_name), timeout=15, attempts=2,
                operation_name='首次启动恢复-停止应用')
            self._automation_reset_detection_log_window()
            clear_logcat_buffer()
            self._automation_launch_with_record_sync(package_name, '首次启动恢复-显式Activity', explicit=True)

    def _automation_recover_permission_dialog_sync(self, package, check):
        """Dismiss only the notification prompt that blocks the detection gate.

        Storage, camera and other prompts are left untouched because denying
        them can change the app's test behaviour. Recovery is attempted once and
        always followed by a fresh foreground probe.
        """
        from adb_pusher import retry_owned_notification_permission
        stop_event = getattr(self, '_automation_stop_event', None)
        recovery = retry_owned_notification_permission(
            package, getattr(self, '_cached_uid', ''), stop_event=stop_event)
        self._automation_report_event('permission_dialog_recovery', details=recovery)
        if not recovery.get('dismissed') or (stop_event is not None and stop_event.is_set()):
            return check
        current = probe_foreground_state(get_adb_path(), package, stop_event=stop_event)
        self._automation_report_event('permission_dialog_recheck', details=current)
        return current

    def _automation_restore_foreground_sync(self, package, check):
        """Reclaim a live target whose foreground was taken by another app.

        Third-party market/guard apps (or a ROM script) can bring themselves to
        the front every minute while the target keeps running; that is neither a
        crash nor a launch failure. Reopen the target a bounded number of times
        and keep the already-collected detection once focus returns.
        """
        if not needs_foreground_recovery(check):
            return check
        log = getattr(self, '_automation_log', None)
        if log:
            self._safe_after(0, log, '目标应用仍在运行但前台被其他应用占用，尝试拉回前台（最多 2 次）')
        occupier = foreground_occupier(check)
        stop_event = getattr(self, '_automation_stop_event', None)

        def open_target():
            # Reopen only: never force-stop, clear data or tap a foreign UI.
            self._automation_run_command_with_retry_sync(
                build_open_app_cmd(package), timeout=8, attempts=1,
                operation_name='前台恢复-拉回目标应用')

        def on_attempt(attempt, status, current, error):
            details = {'attempt': attempt, 'status': status, 'occupier': occupier,
                       'foreground': foreground_occupier(current)}
            if error is not None:
                details['error'] = safe_line(str(error))[:200]
            self._automation_report_event('foreground_recovery', details=details)
            if status == 'recovered' and log:
                self._safe_after(0, log, '前台已拉回目标应用，继续本轮检测')

        def probe():
            return probe_foreground_state(
                get_adb_path(), package, stop_event=stop_event)

        return restore_foreground(
            check, open_target=open_target, probe=probe,
            on_attempt=on_attempt, stop_event=stop_event)

    def _automation_restore_replay_foreground_sync(self, package):
        """Keep a replayed app in front when another app jumps in ahead of it.

        A live target whose foreground was stolen cannot show the injected ad,
        so the round would otherwise end as an unexplained timeout. Reopening is
        bounded and never taps a foreign UI.
        """
        def run_on_device(command, **kwargs):
            return subprocess.run([*_adb_prefix(command[0]), *command[1:]], **kwargs)

        check = probe_foreground_state(
            get_adb_path(), package, runner=run_on_device,
            stop_event=getattr(self, '_automation_stop_event', None))
        samples = (check.get('samples') or [])[-2:]
        activity = ''
        if check.get('confirmed') and len(samples) == 2:
            first, second = (sample.get('activity') for sample in samples)
            if first and first == second:
                activity = first
        self._automation_report_event('replay_foreground_check', details={
            'status': check.get('status'), 'confirmed': bool(check.get('confirmed')),
            'occupier': foreground_occupier(check), 'activity': activity})
        if not needs_foreground_recovery(check):
            return {'activity': activity} if activity else {}
        recovered = self._automation_restore_foreground_sync(package, check)
        if recovered.get('confirmed'):
            return {'recovered': True,
                    'message': '前台被其他应用占用，已拉回目标应用继续监听'}
        return {'recovered': False,
                'message': '前台被其他应用占用，拉回未确认；本轮结论可能受环境干扰'}

    def _automation_check_early_foreground_sync(self, package, fields, guard, elapsed):
        if not guard.due(elapsed, has_evidence=(
                has_aggregation_type(fields) or has_any_ad_unit_id(fields))):
            return None
        check_started = time.monotonic()
        check = probe_foreground_state(
            get_adb_path(), package, stop_event=self._automation_stop_event)
        self._automation_report_event('early_foreground_check', details=check)
        if self._automation_stop_event.is_set() or check.get('status') == 'cancelled':
            raise RuntimeError('用户已停止自动化')
        action = guard.observe(check, elapsed)
        if action == 'reopen':
            self._safe_after(0, self._automation_log,
                             f'ADB | 暂无有效聚合参数且目标应用未在前台，尝试返回应用（第{guard.reopen_attempts}/2次）')
            try:
                # Reopen only: never force-stop, clear data or tap a foreign UI.
                self._automation_run_command_with_retry_sync(
                    build_open_app_cmd(package), timeout=operation_timeout(8), attempts=1,
                    operation_name='前台恢复-返回目标应用')
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                if self._automation_stop_event.is_set():
                    raise RuntimeError('用户已停止自动化') from exc
                self._automation_report_event('early_foreground_reopen', status='failed',
                                              details={'error': safe_line(str(exc))})
            guard.next_check += time.monotonic() - check_started
        elif action == 'review':
            from permission_recovery import CONTROLLERS
            samples = check.get('samples') or []
            if (not guard.permission_recovery_attempted and samples
                    and all(s.get('package') in CONTROLLERS for s in samples)):
                guard.permission_recovery_attempted = True
                from adb_pusher import retry_owned_notification_permission
                recovery = retry_owned_notification_permission(
                    package, getattr(self, '_cached_uid', ''), stop_event=self._automation_stop_event)
                self._automation_report_event('permission_dialog_recovery', details=recovery)
                if self._automation_stop_event.is_set():
                    raise RuntimeError('用户已停止自动化')
                current = probe_foreground_state(get_adb_path(), package, stop_event=self._automation_stop_event)
                self._automation_report_event('permission_dialog_recheck', details=current)
                if self._automation_stop_event.is_set() or current.get('status') == 'cancelled':
                    raise RuntimeError('用户已停止自动化')
                if current.get('confirmed'):
                    guard.finished = False
                    guard.next_check = elapsed + (time.monotonic() - check_started) + 15
                    return None
                check = dict(current, permission_recovery=recovery)
            result = apply_foreground_review({'fields': fields}, check)
            result = self._automation_enrich_launch_failure_sync(result)
            return dict(result['fields'], ok=False, error=result['message'], _runtime_code=result['code'])
        return None

    def _automation_prepare_detection_sync(self) -> dict:
        """Run the independent ADB preparation pipeline for the current task."""
        self.__dict__.pop('_automation_initial_detection_budget', None)
        self._automation_stop_active_logcat("切换包体前")
        # Do not let a previous task's UID be used as a fallback while B is
        # being prepared.  The UID is populated again only after B is installed
        # and queried with get_app_uid().
        self._cached_uid = None
        self._safe_after(0, self.uid_var.set, "")
        package_name = self._automation_current_package_name()
        appid = self._automation_current_appid()
        config_path = self.config_path_var.get().strip()
        work_dir = self.work_dir_var.get().strip()
        if not package_name or not appid:
            raise ValueError("当前任务缺少包名或 UP2 appid")
        self._automation_set_batch_stage("执行设备体检")
        self._safe_after(0, self._automation_log, "[设备体检] 检查执行环境")
        health_report = self._automation_device_health_sync()
        if not health_report.ok:
            network_guard = next((check for check in health_report.checks
                                  if check.name == '注入联网条件' and check.level == 'error'), None)
            if network_guard is not None and not any(check.level == 'error' and check.name != '注入联网条件'
                                                     for check in health_report.checks):
                return {'ok': False, '_runtime_code': 'INJECTION_NETWORK_REVIEW',
                        'error': network_guard.message, '_injection_preflight_blocked': True}
            missing_app = next(
                (
                    check
                    for check in health_report.checks
                    if check.level == "error"
                    and check.name == "目标应用"
                    and str(check.message).startswith("未安装")
                ),
                None,
            )
            if missing_app is not None:
                raise AutomationTaskRequeued(missing_app.message)
            errors = [
                check.message
                for check in health_report.checks
                if check.level == "error"
            ]
            raise RuntimeError("设备体检未通过: " + "；".join(errors))

        self._automation_ensure_clash_vpn_sync()
        bitness_ok, bitness = get_app_bitness(package_name)
        self._safe_after(
            0,
            self._automation_log,
            f"ADB | 应用位数: {bitness}",
        )

        self._automation_set_batch_stage("ADB 1/6：写入当前包体配置")
        self._safe_after(0, self._automation_log, "[ADB 1/6] 写入当前包体配置")
        self._write_automation_task_config(package_name, appid)
        # The automation tab and the manual ADB tab intentionally keep
        # separate widgets, but they operate on the same config.json.  Refresh
        # the ADB tab after automation writes the current task so opening that
        # tab never shows package A while package B is being detected.
        self._safe_after(
            0,
            self._sync_adb_tab_from_automation,
            package_name,
            appid,
            AUTOMATION_AGGREGATION_TASK_UUID,
        )
        self._safe_after(
            0,
            self._set_app_bitness,
            bitness,
            bitness_ok,
        )
        self._safe_after(
            0,
            self._automation_log,
            (
                f"ADB | packageName={package_name} appId={appid} "
                f"taskUUID={AUTOMATION_AGGREGATION_TASK_UUID}"
            ),
        )

        self._automation_set_batch_stage("ADB 2/6：推送 config.json")
        self._safe_after(0, self._automation_log, "[ADB 2/6] 推送 config.json")
        self._automation_run_command_with_retry_sync(
            build_push_config_cmd(config_path),
            timeout=45,
            attempts=3,
            operation_name="推送 config.json",
        )
        if self._automation_stop_event.is_set():
            raise RuntimeError("用户已停止自动化")

        self._automation_set_batch_stage("ADB 3/6：执行 zygote_build")
        self._safe_after(0, self._automation_log, "[ADB 3/6] 执行 zygote_build")
        self._automation_run_command_with_retry_sync(
            build_zygote_build_cmd(work_dir),
            cwd=work_dir,
            timeout=180,
            attempts=2,
            operation_name="zygote_build",
        )
        if self._automation_stop_event.is_set():
            raise RuntimeError("用户已停止自动化")

        self._automation_set_batch_stage("ADB 4/6：获取应用 UID")
        self._safe_after(0, self._automation_log, "[ADB 4/6] 获取应用 UID")
        ok, uid = get_app_uid(package_name)
        if not ok:
            raise RuntimeError(uid)
        self._cached_uid = uid
        self._safe_after(0, self._set_uid, uid)
        self._safe_after(0, self._automation_log, f"ADB | UID={uid}")

        self._automation_set_batch_stage("ADB 5/6：清理日志并启动应用")
        self._safe_after(0, self._automation_log, "[ADB 5/6] 清理旧日志并启动应用")
        clear_logcat_buffer()
        self._automation_start_log_archive(uid)
        try:
            self._automation_launch_with_record_sync(package_name, '启动应用')
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            return self._automation_failed_launch_fields_sync(exc)
        runtime_monitor = PackageRuntimeMonitor(
            package_name,
            launch_started_at=self.__dict__.get('_automation_launch_started_at'),
            auto_recover_anr=True,
            on_event=lambda text: self._safe_after(
                0, self._automation_log, f"ADB | {text}"
            ),
        )
        runtime_bitness_ok, runtime_bitness = get_app_bitness(package_name)
        self._safe_after(
            0,
            self._set_app_bitness,
            runtime_bitness,
            runtime_bitness_ok,
        )
        self._safe_after(
            0,
            self._automation_log,
            f"ADB | 启动后应用位数: {runtime_bitness}",
        )

        self._automation_set_batch_stage("ADB 6/6：监听检测日志（首轮预算 90 秒）")
        self._safe_after(
            0,
            self._automation_log,
            "[ADB 6/6] 监听 ZGSDK.AutoDetector 并提取聚合参数",
        )
        seen_lines: set[str] = set()
        from detection_history import DetectionHistory
        from copy import deepcopy
        launch_history = DetectionHistory(package_name)
        latest_fields: dict = {}
        last_good_fields: dict = {}
        last_logcat_error = ""
        timeline = getattr(self, '_automation_stage_timeline', None)
        budget_options = {'clock': time.monotonic, 'paused': timeline.paused_seconds if timeline else lambda: 0}
        initial_budget = ElapsedBudget(90, **budget_options)
        self._automation_initial_detection_budget = initial_budget
        minimum_wait_seconds = 60
        static_wait_seconds = 60
        last_log_signature = ""
        last_log_change = 0
        last_detector_marker = None
        last_detector_advance = None
        last_detector_step = None
        last_detector_step_at = None
        extended_for_progress = False
        next_status_second = 90
        last_dialog_check = -3.0
        notification_dialog_dismissed = False
        onboarding_actions = 0
        ui_inspection_failed = False
        launch_recovery_attempted = False
        early_foreground = EarlyForegroundGuard()
        from detection_review_notes import detector_stall_scope, detector_stall_signature
        stalls = self.__dict__.get('_automation_detector_stalls') if self.__dict__.get('_automation_batch_active') else None
        recorder = self.__dict__.get('_automation_raw_log_archive')
        stall_scope = detector_stall_scope(recorder, package_name, uid) if stalls else None
        previous_stall = stalls.pop(stall_scope, None) if stall_scope else None
        if previous_stall and time.monotonic() - previous_stall[2] > 3600:
            previous_stall = None
        while initial_budget.remaining > 0:
            if self._automation_stop_event.is_set():
                raise RuntimeError("用户已停止自动化")
            if not self._automation_wait_if_paused():
                raise RuntimeError("用户已停止自动化")
            elapsed = initial_budget.elapsed
            if (
                not extended_for_progress
                and not notification_dialog_dismissed
                and initial_budget.remaining > 18
                and elapsed - last_dialog_check >= 3.0
            ):
                last_dialog_check = elapsed
                with operation_budget(initial_budget.remaining - 12):
                    dialog_result = dismiss_safe_interrupting_dialog()
                if dialog_result.get("dismissed"):
                    onboarding_actions += 1
                    # Notification/privacy can precede the real login gate.
                    # Keep checking until guest entry or a bounded action cap.
                    notification_dialog_dismissed = bool(
                        dialog_result.get("guest_entry") or onboarding_actions >= 6
                    )
                    self._automation_report_event("first_run_action", details={
                        "code": dialog_result.get("code"),
                        "guest_entry": bool(dialog_result.get("guest_entry")),
                        "action_count": onboarding_actions,
                    })
                    self._safe_after(
                        0,
                        self._automation_log,
                        f"ADB | {dialog_result.get('message')}",
                    )
                elif dialog_result.get("code") == "UI_READ_FAILED":
                    ui_inspection_failed = True
                    notification_dialog_dismissed = True
                    warning = str(
                        dialog_result.get("message")
                        or "UI 层级读取失败，已跳过首启弹窗检查"
                    )
                    self._safe_after(0, self._automation_log, f"ADB | {warning}")
                    self._automation_set_batch_stage(
                        "首启弹窗检查不可用，继续监听检测日志"
                    )
            log_only = extended_for_progress or initial_budget.remaining <= 12
            with operation_budget(min(4, initial_budget.remaining) if log_only else initial_budget.remaining - 12):
                snapshot = self._automation_extract_logcat_fields(seen_lines, uid=uid, final_only=log_only)
            if snapshot.get('_supplement_timeout_stage') and not snapshot.get('_runtime_code'):
                snapshot = dict(snapshot, ok=True)
            launch_history.observe(snapshot, 'initial_launch_detection')
            snapshot = dict(snapshot, _launch_detection_history=deepcopy(launch_history.snapshots))
            if snapshot.get('_detection_environment_code') == ART_RUNTIME_REVIEW_CODE:
                return snapshot
            runtime = {'ok': True}
            if not log_only or initial_budget.remaining > 4:
                runtime_limit = max(0, initial_budget.remaining - 4)
                if extended_for_progress:
                    runtime_limit = min(runtime_limit, 4)
                with operation_budget(runtime_limit) as runtime_budget:
                    runtime = runtime_monitor.poll()
                if ((extended_for_progress or initial_budget.remaining <= 4) and runtime_budget.remaining <= 0
                        and runtime.get('code') in {'APP_LAUNCH_NOT_CONFIRMED', 'APP_EXITED_DURING_AUTOMATION'}):
                    runtime = {'ok': True}
            if not runtime.get("ok", True):
                # First-run permission/licence screens can briefly take over
                # before the app process becomes observable.  If there is no
                # crash evidence, settle the dialog and relaunch once instead
                # of permanently classifying an adaptable package as failed.
                if (
                    runtime.get("code") == "APP_LAUNCH_NOT_CONFIRMED"
                    and not launch_recovery_attempted
                ):
                    launch_recovery_attempted = True
                    from launch_recovery import can_retry_explicit
                    inspected = self._automation_enrich_launch_failure_sync({
                        'ok': False, 'code': runtime['code'], 'message': runtime['message'], 'fields': snapshot})
                    details = (inspected.get('fields') or {}).get('_launch_diagnostics') or {}
                    if not can_retry_explicit(details):
                        return dict(inspected['fields'], ok=False, error=inspected['message'], _runtime_code=inspected['code'])
                    self._automation_set_batch_stage("首次启动恢复：处理弹窗并重新启动")
                    self._safe_after(
                        0,
                        self._automation_log,
                        (
                            "ADB | 首次启动未捕获到目标进程，未发现崩溃证据；"
                            "核对设备及入口后，改用真实Activity启动复检"
                        ),
                    )
                    try:
                        self._automation_recover_launch_sync(package_name, details, inspect_dialog=not ui_inspection_failed)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                        failed = self._automation_failed_launch_fields_sync(exc)
                        failed['_launch_detection_history'] = deepcopy(launch_history.snapshots)
                        return failed
                    launch_history.attempt += 1
                    runtime_monitor.reset(launch_started_at=self.__dict__.get('_automation_launch_started_at'))
                    seen_lines.clear()
                    latest_fields = {}
                    last_good_fields = {}
                    last_log_signature = ""
                    initial_budget = ElapsedBudget(90, **budget_options)
                    self._automation_initial_detection_budget = initial_budget
                    last_log_change = 0
                    last_detector_marker = None
                    last_detector_advance = None
                    last_detector_step = None
                    last_detector_step_at = None
                    extended_for_progress = False
                    next_status_second = 90
                    early_foreground = EarlyForegroundGuard()
                    continue
                summary = str(runtime.get("summary") or "").strip()
                message = runtime.get("message", "应用在检测过程中异常退出")
                if summary:
                    evidence_label = (
                        "崩溃证据" if runtime.get("code") == "APP_CRASHED"
                        else "运行记录"
                    )
                    self._safe_after(
                        0, self._automation_log, f"ADB | {evidence_label}: {summary}"
                    )
                return {
                    '_launch_detection_history': deepcopy(launch_history.snapshots),
                    "ok": False,
                    "error": message,
                    "_runtime_code": runtime.get(
                        "code", "APP_EXITED_DURING_AUTOMATION"
                    ),
                    "_runtime_summary": summary,
                    "_runtime_reason": runtime.get("reason", ""),
                    "_runtime_root_cause": runtime.get("root_cause", ""),
                    "_runtime_rule_id": runtime.get("rule_id", ""),
                    "_runtime_evidence_fingerprint": runtime.get(
                        "evidence_fingerprint", ""
                    ),
                    "_runtime_unknown_signature": runtime.get(
                        "unknown_signature", ""
                    ),
                }
            sdk_issue = detection_field_issue(snapshot) if snapshot.get('ok', True) else None
            if sdk_issue and sdk_issue[0] == 'DETECTION_SDK_ENVIRONMENT_REVIEW':
                return snapshot
            if initial_budget.elapsed > initial_budget.limit + 5 and not has_finished_detection_snapshot(snapshot):
                incomplete = sdk_issue and sdk_issue[0] == 'DETECTION_REPORT_INCOMPLETE'
                review = detection_review(snapshot if snapshot.get('ok', True) else last_good_fields,
                    sdk_issue[0] if incomplete else 'DETECTION_STAGE_TIMEOUT',
                    sdk_issue[1] if incomplete else '首次检测实际耗时超过预算，保留已识别参数，待复检',
                    timing=initial_budget.snapshot())
                return dict(review['fields'], ok=False, error=review['message'], _runtime_code=review['code'])
            if not snapshot.get("ok", True):
                if snapshot.get("_transient"):
                    error = str(snapshot.get("error") or "Logcat 暂时无法读取")
                    if error != last_logcat_error:
                        last_logcat_error = error
                        self._safe_after(
                            0,
                            self._automation_log,
                            f"ADB | {error}，设备状态={snapshot.get('_adb_state', 'unknown')}，继续等待",
                        )
                    latest_fields = snapshot
                    if initial_budget.remaining <= 4:
                        break
                    time.sleep(min(2, initial_budget.remaining - 4))
                    continue
                return snapshot
            latest_fields = snapshot
            last_good_fields = snapshot
            issue = detection_field_issue(latest_fields)
            if (issue is None or (snapshot.get('_autodetector_report_complete')
                    and snapshot.get('_device_supplements_deferred'))) or (
                issue is not None
                and (
                    issue[0] == "UNSUPPORTED_AGGREGATION"
                    or (
                        issue[0] == "UNSUPPORTED_ATTRIBUTION"
                        and has_explicit_attribution(latest_fields)
                    )
                )
            ):
                return latest_fields
            if not extended_for_progress and initial_budget.remaining > 18:
                with operation_budget(initial_budget.remaining - 12):
                    foreground_review = self._automation_check_early_foreground_sync(
                        package_name, latest_fields, early_foreground, initial_budget.elapsed)
                if foreground_review is not None:
                    return foreground_review
            elapsed = initial_budget.elapsed
            detector = latest_fields.get('_detector_progress') or {}
            marker = (detector.get('pid'), detector.get('at'))
            current_process_progress = all(marker) and marker[0] == latest_fields.get('_detector_pid')
            if current_process_progress and marker != last_detector_marker:
                last_detector_marker = marker
                last_detector_advance = elapsed
                step = {key: detector[key] for key in (
                    'pid', 'phase', 'static_step', 'static_step_state', 'pending') if key in detector}
                if step != last_detector_step:
                    transition = dict(detector)
                    if last_detector_step and last_detector_step['pid'] == marker[0]:
                        transition['previous_step'] = last_detector_step
                        transition['previous_step_observed_seconds'] = round(elapsed - last_detector_step_at, 3)
                    self._automation_report_event('detector_progress', details=transition)
                    last_detector_step = step
                    last_detector_step_at = elapsed
            scanning_apk = (current_process_progress and detector.get('phase') == 'static_analysis'
                            and detector.get('static_step')
                            and latest_fields.get('_autodetector_report_complete') is False)
            quiet_window_seconds = static_wait_seconds if scanning_apk else 25
            # A long static scan can be quiet between milestones.
            progress_window_seconds = static_wait_seconds if scanning_apk else 10
            if (not extended_for_progress and initial_budget.remaining <= 8
                    and latest_fields.get('_autodetector_report_complete') is False
                    and (scanning_apk or detector.get('phase') in {'runtime_detection', 'report_output'})
                    and current_process_progress and last_detector_advance is not None
                    and elapsed - last_detector_advance <= progress_window_seconds):
                extra_seconds = static_wait_seconds if scanning_apk else 20
                initial_budget.limit += extra_seconds
                extended_for_progress = True
                next_status_second = int(initial_budget.remaining)
                self._automation_report_event('detector_progress_extension', details={
                    'phase': detector['phase'], 'pending': detector.get('pending'),
                    'static_step': detector.get('static_step'), 'pid': marker[0],
                    'extra_seconds': extra_seconds, **initial_budget.snapshot()})
                self._safe_after(0, self._automation_log, f'已观察到本轮检测进度，延长日志观察最多 {extra_seconds} 秒')
            signature = (latest_fields.get('完整日志') or '',
                         (latest_fields.get('_detector_progress') or {}).get('at', ''))
            if any(signature) and signature != last_log_signature:
                last_log_signature = signature
                last_log_change = elapsed
            # Give the detector at least 60 seconds before treating silence as a stall.
            if (
                elapsed >= minimum_wait_seconds
                and elapsed - last_log_change >= quiet_window_seconds
            ):
                current_progress = last_good_fields.get('_detector_progress') or {}
                if (previous_stall and detector_stall_signature(last_good_fields) == previous_stall[0]
                        and current_progress.get('pid') != previous_stall[1]
                        and detector_stall_scope(recorder, package_name, uid) == stall_scope):
                    last_good_fields = dict(last_good_fields, _detector_short_settle=True)
                    self._automation_report_event('detector_stall_repeated', details={
                        **current_progress, 'quiet_seconds': round(elapsed - last_log_change, 3)})
                break
            remaining = int(initial_budget.remaining)
            if remaining <= next_status_second:
                self._automation_set_batch_stage(
                    f"ADB 6/6：监听检测日志（剩余约 {remaining} 秒）"
                )
                self._safe_after(
                    0,
                    self._automation_log,
                    f"ADB | 等待检测日志，剩余约 {remaining} 秒",
                )
                next_status_second -= 10
            if initial_budget.remaining <= 4:
                break
            time.sleep(min(5, initial_budget.remaining - 4))
        return last_good_fields or latest_fields or dict(detection_review({}, 'DETECTION_STAGE_TIMEOUT',
            '首次检测时间预算已用尽，待复检', timing=initial_budget.snapshot())['fields'],
            ok=False, error='首次检测时间预算已用尽，待复检', _runtime_code='DETECTION_STAGE_TIMEOUT')

    def _sync_adb_tab_from_automation(
        self, package_name: str, appid: str, task_uuid: str
    ) -> None:
        """Show the latest automation config in the existing manual ADB tab."""
        self.pkg_entry.delete(0, tk.END)
        self.pkg_entry.insert(0, package_name)
        self.appid_entry.delete(0, tk.END)
        self.appid_entry.insert(0, appid)
        self.app_bitness_var.set("(未检测)")
        self.app_bitness_label.configure(foreground="gray")
        if task_uuid in self.task_uuid_combo["values"]:
            self.task_uuid_var.set(task_uuid)
        else:
            self.task_uuid_var.set(AUTOMATION_AGGREGATION_TASK_UUID)
        self.status_label.config(text="ADB 指令页已同步当前聚合检测配置")

    def _automation_probe_multiplatform_sync(self, detection):
        """Only expand mixed MAX/TopOn evidence from the current owned APK."""
        fields = detection.get('fields') or {}
        if (fields.get('_multi_mediation_parameters') or not fields.get('_autodetector_report_complete')
                or not fields.get('ok', True) or any(fields.get(k) for k in (
                    '_runtime_code', '_foreground_review_required', '_detection_environment_review',
                    '_network_blocking_dialog', '_aggregation_evidence_conflict'))):
            return detection
        verdict = normalize_optional_parameter(fields.get('最终判断'))
        if has_aggregation_type(fields) and not re.match(r'^(?:MAX|TopOn|AnyThink)聚合', verdict, re.I):
            return detection
        from automation_adaptation import get_applovin_sdk_key
        report_log = fields.get('完整日志') or ''
        top_on = (fields.get('_topon_sdk_candidate') or fields.get('_topon_config_candidate')
                  or re.match(r'^(?:TopOn|AnyThink)聚合', verdict, re.I)
                  or re.search(r'检测到的SDK:\s*\[[^\]\n]*\b(?:TopOn|ThinkUp|AnyThink)\b',
                               report_log, re.I))
        max_hint = (get_applovin_sdk_key(fields) or re.match(r'^MAX聚合', verdict, re.I)
                    or re.search(r'检测到的SDK:\s*\[[^\]\n]*\b(?:AppLovin|MAX)\b', report_log, re.I))
        if not top_on or not max_hint:
            return detection
        archive = self.__dict__.get('_automation_raw_log_archive')
        package = self._automation_current_package_name()
        if (not isinstance(archive, RawLogArchive) or archive.package != package or not archive.device_serial
                or archive.uid != str(self.__dict__.get('_cached_uid') or '')
                or fields.get('_detector_package') not in {None, '', package}):
            return detection
        status = archive.snapshot()
        if status.get('status') != 'recording' or status.get('had_interruptions') or status.get('gaps'):
            return detection
        from multi_mediation import detect_installed_platforms, PLATFORMS
        from zipfile import BadZipFile
        session = self.__dict__.get('_automation_apk_read_session')
        if session is None:
            session = self._automation_apk_read_session = ApkReadSession()
        try:
            params, identity = detect_installed_platforms(get_adb_path(), archive.device_serial, archive.uid, package,
                manifest_reader=dump_apk_android_manifest, session=session, runner=subprocess.run)
        except (OSError, ValueError, subprocess.SubprocessError, BadZipFile) as exc:
            self._automation_report_event('platform_candidates', status='skipped',
                                          details={'reason': type(exc).__name__})
            return detection
        if set(params) != set(PLATFORMS):
            return detection
        self._automation_report_event('platform_candidates', status='success',
            details={'platforms': list(PLATFORMS),
                     'typed_unit_counts': {key: len(value) for key, value in params.items()}})
        return dict(detection, fields=dict(fields, _multi_mediation_parameters=params,
            _multi_mediation_scope={'package': package, 'uid': archive.uid, 'serial': archive.device_serial,
                                    'apk_identity': identity}))

    def _automation_maybe_multiplatform_sync(self, *, allow_admob_preferences=False):
        """Run guarded configuration trials for the current package."""
        from multi_mediation import admob_preferences_trial, read_installation_identity, trial_candidates
        from multi_platform_workflow import PlatformTrialBackend, run_platform_trials

        fields = self.__dict__.get('_automation_fields') or {}
        known = fields.get('_multi_mediation_parameters') or {}
        if not known and not allow_admob_preferences and fields.get('_admob_prefs_pending_validation'):
            return None
        setting = self.__dict__.get('cp_adapt_api_url_var')
        if (setting is None or not setting.get().strip()
                or not private_feature_enabled('backend_submission')):
            return None
        package = self._automation_current_package_name()
        if not package:
            return None
        try:
            backend = PlatformTrialBackend(package, api_url=setting.get().strip(),
                x_token=self.cp_adapt_x_token_var.get().strip(), token=self.cp_adapt_token_var.get().strip(),
                user_name=self.cp_adapt_assign_var.get().strip() or 'rain')
        except ValueError:
            return None
        candidates = trial_candidates(fields, package) if known else []
        scope = fields.get('_multi_mediation_scope') or {}
        if not known and fields.get('_admob_prefs_pending_validation'):
            known, admob_candidates = admob_preferences_trial(fields, package)
            scope = {}
            archive = self.__dict__.get('_automation_raw_log_archive')
            if admob_candidates and isinstance(archive, RawLogArchive) and archive.package == package:
                snapshot = archive.snapshot()
                if (snapshot.get('status') == 'recording' and not snapshot.get('had_interruptions')
                        and not snapshot.get('gaps') and archive.uid == str(self.__dict__.get('_cached_uid') or '')):
                    try:
                        identity, _ = read_installation_identity(
                            get_adb_path(), archive.device_serial, archive.uid, package,
                            runner=subprocess.run, deadline=time.monotonic() + 5)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                    else:
                        candidates = admob_candidates
                        scope = {'package': package, 'serial': archive.device_serial,
                                 'uid': archive.uid, 'apk_identity': list(identity)}
        if not candidates and not backend.path.exists():
            return None
        context_version = self._automation_context_version
        task_gid = self._automation_current_task_gid()

        def same_context():
            return (self._automation_context_version == context_version
                    and self._automation_current_package_name() == package
                    and self._automation_current_task_gid() == task_gid)

        if not (scope.get('package') == package and re.fullmatch(r'[A-Za-z0-9_.:-]+', scope.get('serial', ''))
                and str(scope.get('uid', '')).isdigit()):
            candidates = []
        round_numbers = {row[0]: index for index, row in enumerate(candidates, 1)}

        timeline = self.__dict__.get('_automation_stage_timeline')
        timeout = {}
        with rotation_budget(paused=timeline.paused_seconds if timeline else lambda: 0) as budget:
            def admit(platform, pos):
                if not same_context():
                    raise ValueError('适配任务已切换')
                if not self._automation_wait_if_paused():
                    return False
                self._automation_ensure_clash_vpn_sync()
                current, _ = read_installation_identity(get_adb_path(), scope['serial'], scope['uid'], package,
                    runner=subprocess.run, deadline=time.monotonic() + 5)
                if list(current) != scope.get('apk_identity'):
                    raise ValueError('目标设备、UID 或包体版本已变化')
                requested = validate_replay_timeout(self.automation_replay_timeout_var.get())
                # Reserve time for a fair fallback when both sets are eligible.
                limit = 180 if pos == 0 and len(candidates) > 1 else requested
                timeout[platform] = min(requested, limit, int(budget.remaining))
                return timeout[platform] >= min(requested, int(minimum_start_budget()))

            def replay(platform, candidate):
                if not same_context():
                    raise ValueError('适配任务已切换')
                self._automation_fields = candidate
                self._automation_replay_id_candidates = {}
                with bound_adb_serial(scope['serial']):
                    result = accept_single_format_replay(
                        self._automation_replay_sync(timeout_seconds=timeout[platform]))
                self._automation_report_event('replay_attempt', status='success' if result.get('ok') else 'failed',
                    details={**replay_snapshot(result, round_number=round_numbers[platform]),
                             'platform': platform})
                return result

            def cleanup():
                with bound_adb_serial(scope['serial']):
                    return same_context() and self._automation_confirm_cleanup_after_replay_sync()

            def report(stage, platform, result):
                status = 'success' if result.get('ok') else 'failed'
                details = {'platform': platform, 'code': result.get('code', ''),
                           'displayed_formats': [kind for kind in ('interstitial', 'rewarded')
                                                 if (result.get(kind) or {}).get('displayed')]}
                self._automation_report_event(stage, status=status, details=details)
                if stage == 'platform_trial_submit':
                    self._automation_report_event('backend_submitted', status=status,
                        details={**details, 'snapshot_path': str(result.get('snapshot_path') or '')})
                    if result.get('ok'):
                        self._automation_report_event('backend_verified', status='success', details=details)

            self._automation_save_checkpoint('fields_detected')
            result = run_platform_trials(backend, known, candidates, stop_event=self._automation_stop_event,
                                         replay=replay, admit=admit, cleanup=cleanup, report=report)
        if not same_context():
            return False
        if result.get('ok') and result.get('winning_fields'):
            self._automation_fields = dict(result.pop('winning_fields'))
            if self._automation_fields.pop('_admob_prefs_trial', False):
                self._automation_fields['最终判断'] = 'AdMob聚合（回放验证）'
            if result.get('missing_af_key_replay_verified'):
                self._automation_fields['_af_key_missing_replay_verified'] = True
            self._automation_fill_asana_sync()
            self._automation_comment_success(result)
            self._safe_after(0, self._automation_render_fields, self._automation_fields, context_version)
            self._safe_after(0, self._automation_set_status, replay_success_label(result), '#2e7d32')
            if self._automation_precheck_item_id:
                self._safe_after(0, self._set_precheck_task_status, self._automation_precheck_item_id, replay_success_label(result))
            return True
        self._automation_fields = fields
        code = result.get('code') or 'REPLAY_UNVERIFIED'
        message = result.get('message') or '聚合试播未确认展示'
        if is_backend_package_missing(code, message):
            self._automation_comment_failure(code, message)
        elif result.get('review') or not self._automation_stop_event.is_set():
            self._automation_comment_review(code, message + '\n包名：' + package,
                automation_failure_status(code, message) if result.get('review') else '回放待复检')
        return False

    def _automation_recover_max_debugger_sync(self, detection):
        code = detection.get('code')
        fields = detection.get('fields') or {}
        partial_max_check = detection.get('ok')
        ad_unit_fields = (
            ('aggr_chaping_id', '插屏聚合id', 'interstitial_ids'),
            ('aggr_jilishipin_id', '激励视频聚合id', 'rewarded_ids'),
        )
        missing_fields = [item for item in ad_unit_fields if not split_ad_unit_ids(fields.get(item[1]))]
        if not partial_max_check and (code not in {
                'AD_IDS_EMPTY', 'AGGREGATION_RESULT_INCOMPLETE', 'DETECTION_REPORT_INCOMPLETE'}
                or (not fields.get('ok', True) and code != 'DETECTION_REPORT_INCOMPLETE')
                or has_any_ad_unit_id(fields)):
            return detection
        if ((fields.get('_detection_environment_review')
             and fields.get('_detection_environment_code') != 'DETECTION_REPORT_INCOMPLETE')
                or any(fields.get(flag) for flag in ('_foreground_review_required', '_aggregation_evidence_conflict',
                                                     '_network_blocking_dialog'))):
            return detection
        verdict = normalize_optional_parameter(fields.get('最终判断'))
        is_max = bool(re.match(r'^MAX聚合', verdict, re.I))
        max_confirmed = is_max and not any(word in verdict for word in ('推断', '候选', '疑似', '待确认', '待验证'))
        if partial_max_check and (not max_confirmed or len(missing_fields) != 1):
            return detection
        if ((has_aggregation_type(fields) and not is_max) or fields.get('_max_non_max_evidence')
                or fields.get('_admob_provider_hint') or fields.get('_topon_init_call_detected')):
            return detection
        from max_preferences import _existing_applovin_key
        if not max_confirmed and not _existing_applovin_key(fields):
            return detection
        package = self._automation_current_package_name()
        recorder = self.__dict__.get('_automation_raw_log_archive')
        serial = getattr(recorder, 'device_serial', '')
        if (not serial or recorder.package != package
                or recorder.uid != str(self.__dict__.get('_cached_uid') or '')
                or fields.get('_detector_package') not in {None, package}):
            self._automation_report_event('max_debugger_share', status='skipped',
                                          details={'code': 'MAX_DEBUGGER_DEVICE_SCOPE_UNVERIFIED'})
            return detection
        if self._automation_stop_event.is_set():
            return detection
        context_version = self.__dict__.get('_automation_context_version')
        backend_ad_unit = ''
        if partial_max_check:
            backend_field, detected_field, capture_field = missing_fields[0]
            api_url = self.cp_adapt_api_url_var.get().strip()
            x_token = self.cp_adapt_x_token_var.get().strip()
            token = self.cp_adapt_token_var.get().strip()
            if not all((api_url, x_token, token)):
                return detection
            try:
                record = read_backend_package_for_adaptation(
                    package, api_url=api_url, x_token=x_token, token=token, timeout_seconds=8,
                )
            except (RequestException, ValueError):
                self._automation_report_event('max_debugger_share', status='skipped',
                                              details={'code': 'MAX_DEBUGGER_BACKEND_LOOKUP_FAILED'})
                return detection
            if (not record or normalize_optional_parameter(record.get('aggr_platform')).lower() != 'max'
                    or normalize_optional_parameter(record.get('block_ps'))
                    or context_version != self.__dict__.get('_automation_context_version')
                    or self._automation_stop_event.is_set()):
                return detection
            backend_ad_unit = normalize_optional_parameter(record.get(backend_field))
            if not backend_ad_unit:
                return detection
        try:
            with bound_adb_serial(serial), operation_budget(30, reuse_parent=True):
                captured = capture_max_debugger_ad_units(
                    expected_package=package, timeout_seconds=30, stop_event=self._automation_stop_event,
                    on_progress=lambda text: self._safe_after(0, self._automation_log, f'MAX Debugger | {text}'))
        except (OSError, subprocess.SubprocessError) as exc:
            captured = {'ok': False, 'code': 'MAX_DEBUGGER_DEVICE_READ_FAILED', 'error_type': type(exc).__name__}
        rewarded = captured.get('rewarded_ids') or []
        interstitial = captured.get('interstitial_ids') or []
        self._automation_report_event('max_debugger_share',
            status='success' if captured.get('ok') else 'skipped',
            details={'code': captured.get('code', ''), 'interstitial_count': len(interstitial),
                     'rewarded_count': len(rewarded)})
        if (not captured.get('ok') or context_version != self.__dict__.get('_automation_context_version')
                or self._automation_stop_event.is_set()):
            return detection
        if partial_max_check:
            if backend_ad_unit not in (captured.get(capture_field) or []):
                self._automation_report_event('max_debugger_backend_ad_unit', status='skipped',
                                              details={'field': backend_field, 'code': 'MAX_DEBUGGER_NO_MATCH'})
                return detection
            recovered = {**fields, detected_field: backend_ad_unit}
            if detection_field_issue(recovered):
                return detection
            recovered['_max_debugger_recovered_backend_ad_units'] = {backend_field: backend_ad_unit}
            self._automation_report_event('max_debugger_backend_ad_unit', status='success',
                                          details={'field': backend_field})
            return dict(detection, fields=recovered, code='MAX_DEBUGGER_FIELDS_RECOVERED',
                        message=f'MAX Debugger 已核实后台已有的{detected_field}')
        fields = dict(fields, _max_debugger_share={'interstitial_count': len(interstitial),
                                                  'rewarded_count': len(rewarded)})
        if not max_confirmed:
            fields['MAX Share 插屏候选ID'] = ', '.join(interstitial)
            fields['MAX Share 激励候选ID'] = ', '.join(rewarded)
            return dict(detection, fields=fields,
                        message=detection['message'] + '\n已读取 MAX Share 广告位候选，主要聚合仍需核验。')
        fields.update(插屏聚合id=', '.join(interstitial), 激励视频聚合id=', '.join(rewarded),
                      广告ID识别来源='max_debugger_share')
        issue = detection_field_issue(fields)
        return (dict(detection, fields=fields, ok=False, code=issue[0], message=issue[1]) if issue
                else dict(detection, fields=fields, ok=True, code='MAX_DEBUGGER_FIELDS_RECOVERED',
                          message=captured['message']))

    def _automation_process_current_task_sync(self) -> bool:
        context_version = self._automation_context_version
        package_name = self._automation_current_package_name()
        recovered = APKToolApp._automation_resume_terminal_cache_sync(self)
        if recovered is not None:
            return recovered
        self._automation_save_checkpoint("detecting")
        initial_fields = self._automation_prepare_detection_sync()

        def _detection_progress(text: str) -> None:
            self._safe_after(0, self._automation_log, text)
            self._automation_set_batch_stage(f"校验聚合参数：{text}")

        runtime_monitor = PackageRuntimeMonitor(
            package_name,
            launch_started_at=self.__dict__.get('_automation_launch_started_at'),
            auto_recover_anr=True,
            on_event=lambda text: self._safe_after(
                0, self._automation_log, f"ADB | {text}"
            ),
        )
        detection = detect_aggregation_with_one_retry(
            package_name,
            lambda: self._automation_extract_logcat_fields(),
            first_fields=initial_fields,
            stop_event=self._automation_stop_event,
            on_progress=_detection_progress,
            runtime_check=runtime_monitor.poll,
            runtime_reset=lambda: runtime_monitor.reset(
                launch_started_at=self.__dict__.get('_automation_launch_started_at')),
            before_restart=self._automation_reset_detection_log_window,
            final_extract_fields=lambda: self._automation_extract_logcat_fields(final_only=True),
            final_supplement_fields=lambda: self._automation_extract_logcat_fields(force_supplements=True),
            detection_display_handoff=lambda fields: APKToolApp._automation_detection_display_sync(self, fields),
            initial_phase_budget=self.__dict__.pop('_automation_initial_detection_budget', None),
        )
        detection = reconcile_detection_result(detection)
        detection = self._automation_enrich_launch_failure_sync(detection)
        detection = self._automation_apply_manifest_attribution_fallback_sync(
            detection
        )
        if context_version != self._automation_context_version:
            self._safe_after(
                0,
                self._automation_log,
                "已丢弃上一应用延迟返回的聚合参数",
            )
            return False
        detection = APKToolApp._automation_probe_multiplatform_sync(self, detection)
        if context_version != self._automation_context_version:
            return False
        self._automation_fields = detection.get('fields') or {}
        multi = APKToolApp._automation_maybe_multiplatform_sync(self)
        if multi is not None:
            return multi
        detection = self._automation_recover_max_debugger_sync(detection)
        if context_version != self._automation_context_version or self._automation_stop_event.is_set():
            return False
        self._automation_fields = detection.get("fields") or {}
        if detection.get('ok'):
            APKToolApp._automation_detection_display_sync(self, self._automation_fields)
        incomplete_report = detection.get('code') == 'DETECTION_REPORT_INCOMPLETE'
        if incomplete_report:
            detection = self._automation_apply_suspected_white_package_rule_sync(detection)
            if context_version != self._automation_context_version or self._automation_stop_event.is_set():
                return False
            self._automation_fields = detection.get("fields") or {}
            if self._automation_fields.get('_prewrite_detection_recovered'):
                detection = APKToolApp._automation_probe_multiplatform_sync(self, detection)
                if context_version != self._automation_context_version or self._automation_stop_event.is_set():
                    return False
                self._automation_fields = detection.get("fields") or {}
                if detection.get('ok'):
                    APKToolApp._automation_detection_display_sync(self, self._automation_fields)
        self._automation_report_event(
            "detection_result",
            status="success" if detection.get("ok") else "failed",
            details={
                "code": str(detection.get("code") or "")[:80],
                "attempts": int(detection.get("attempts") or 0),
            },
        )
        if self._automation_fields:
            self._safe_after(
                0,
                self._automation_render_fields,
                self._automation_fields,
                context_version,
            )
        if not incomplete_report:
            detection = self._automation_apply_suspected_white_package_rule_sync(detection)
        self._automation_fields = detection.get("fields") or self._automation_fields
        if (detection.get('code') == 'AGGREGATION_RESULT_INCOMPLETE'
                and self._automation_fields.get('_admob_prefs_pending_validation')):
            trial = APKToolApp._automation_maybe_multiplatform_sync(self, allow_admob_preferences=True)
            if trial is not None:
                return trial
        if self._automation_fields:
            self._safe_after(
                0,
                self._automation_render_fields,
                self._automation_fields,
                context_version,
            )
        if not detection.get("ok"):
            trial = self._automation_try_missing_af_key_replay_sync(detection)
            if trial is not None:
                return trial
            if self._automation_handle_launch_device_failure_sync(detection):
                return False
            if self._automation_handle_unconfirmed_launch_sync(detection):
                return False
            if detection.get('code') in DETECTION_REVIEW_CODES:
                return self._automation_complete_detection_review_sync(detection)
            if detection.get('code') == FOREGROUND_REVIEW_CODE:
                return self._automation_complete_foreground_review_sync()
            if detection.get('code') == 'NETWORK_BLOCKING_DIALOG':
                return self._automation_complete_network_dialog_sync()
            message = detection.get("message", "聚合参数提取失败")
            failure_code = detection.get(
                "code", "AGGREGATION_DETECTION_FAILED"
            )
            if failure_code in AUTOMATION_INFRASTRUCTURE_FAILURE_CODES:
                self._safe_after(
                    0,
                    self._automation_log,
                    f"ADB | {message}；批量队列安全停止，不写入 Asana 业务结论",
                )
                self._safe_after(
                    0,
                    self._automation_set_status,
                    "ADB/Logcat 异常，队列已停止",
                    "#e53935",
                )
                self._automation_stop_event.set()
                return False
            if self._automation_is_g99_confirmed_crash(detection):
                return self._automation_complete_g99_crash_sync(detection)
            if (
                (self._automation_batch_device_profile or {}).get("is_g99")
                and failure_code in {
                    "APP_LAUNCH_NOT_CONFIRMED",
                    "APP_EXITED_DURING_AUTOMATION",
                }
            ):
                message += (
                    "\nG99复核：未取得该包的崩溃堆栈，"
                    "不执行“闪退，g99也闪退”终局。"
                )
            if failure_code in {
                "AGGREGATION_TYPE_EMPTY",
                "AD_IDS_EMPTY",
            } and non_game_empty_backend_note(self._automation_fields):
                return self._automation_complete_non_game_empty_detection_sync(
                    message
                )
            if detection.get("code") == "UNSUPPORTED_ATTRIBUTION":
                return self._automation_complete_unsupported_attribution_sync(
                    message
                )
            if detection.get("code") == TRADPLUS_AD_IDS_EMPTY_CODE:
                return self._automation_complete_tradplus_empty_ids_sync()
            if detection.get("code") == "UNSUPPORTED_AGGREGATION":
                return self._automation_complete_unsupported_aggregation_sync(
                    message
                )
            if detection.get("code") == "SUSPECTED_WHITE_PACKAGE":
                return self._automation_complete_suspected_white_package_sync(
                    message
                )
            else:
                self._automation_persist_detected_failure_fields_sync(
                    failure_code, message
                )
                self._automation_mark_failed(message, code=failure_code)
            runtime_evidence = detection.get("runtime") or {}
            runtime_fields = detection.get("fields") or {}
            runtime_summary = str(
                runtime_evidence.get("summary")
                or runtime_fields.get("_runtime_summary")
                or ""
            ).strip()
            runtime_metadata = ""
            runtime_rule_id = str(
                runtime_evidence.get("rule_id")
                or runtime_fields.get("_runtime_rule_id")
                or ""
            ).strip()
            runtime_fingerprint = str(
                runtime_evidence.get("evidence_fingerprint")
                or runtime_fields.get("_runtime_evidence_fingerprint")
                or ""
            ).strip()
            runtime_unknown = str(
                runtime_evidence.get("unknown_signature")
                or runtime_fields.get("_runtime_unknown_signature")
                or ""
            ).strip()
            runtime_reason = str(
                runtime_evidence.get("root_cause")
                or runtime_fields.get("_runtime_root_cause")
                or runtime_evidence.get("reason")
                or runtime_fields.get("_runtime_reason")
                or ""
            ).strip()
            runtime_candidates = [
                str(value or "").strip()
                for value in (
                    runtime_fields.get("运行时候选广告ID")
                    or runtime_fields.get("AdMob运行时候选ID")
                    or []
                )
                if str(value or "").strip()
            ]
            if runtime_reason:
                label = "崩溃原因" if failure_code == "APP_CRASHED" else "运行状态说明"
                runtime_metadata += f"\n{label}：{runtime_reason}"
            if runtime_rule_id:
                runtime_metadata += f"\n规则编号：{runtime_rule_id}"
            if runtime_fingerprint:
                runtime_metadata += f"\n证据指纹：{runtime_fingerprint}"
            if runtime_unknown:
                runtime_metadata += f"\n未知异常模式：{runtime_unknown}"
            if runtime_candidates:
                runtime_metadata += (
                    "\n运行时候选广告ID：" + ", ".join(runtime_candidates)
                )
            self._automation_comment_failure(
                failure_code,
                f"{message}\n包名：{package_name}"
                + (
                    "\n" + format_detection_review_evidence(self._automation_fields)
                    if failure_code in {
                        "AGGREGATION_TYPE_EMPTY",
                        "AGGREGATION_RESULT_INCOMPLETE",
                        "AD_IDS_EMPTY",
                        "AF_KEY_EMPTY",
                        "APPLOVIN_SDK_KEY_EMPTY",
                    }
                    else ""
                )
                + (
                    f"\n{'关键崩溃日志' if failure_code == 'APP_CRASHED' else '关键运行日志'}：\n{runtime_summary}"
                    if runtime_summary else ""
                )
                + runtime_metadata,
            )
            return False

        if not self._automation_wait_if_paused():
            return False
        self._automation_save_checkpoint("fields_detected")
        self._automation_prepare_replay_id_candidates()
        self._safe_after(0, self._automation_log, "[1/3] 回填 Asana 描述")
        self._automation_fill_asana_sync()
        if self._automation_stop_event.is_set():
            return False
        if not self._automation_wait_if_paused():
            return False
        self._safe_after(0, self._automation_log, "[2/3] 接口提交适配后台")
        submit = self._automation_submit_backend_sync()
        self._safe_after(0, self._automation_log, submit.get("message", ""))
        if self._automation_stop_event.is_set():
            self._safe_after(
                0,
                self._automation_log,
                "已停止：后台步骤结束后不再进入聚合回放",
            )
            self._safe_after(0, self._automation_set_status, "自动化已停止", "#ef6c00")
            return False
        if not submit.get("ok"):
            message = submit.get("message", "后台自动提交失败")
            self._automation_mark_failed(message)
            self._automation_comment_failure(
                submit.get("code", "BACKEND_SUBMIT_FAILED"), message
            )
            return False
        self._automation_save_checkpoint("backend_verified")
        if self._automation_stop_event.is_set():
            return False
        if not self._automation_wait_if_paused():
            return False
        self._safe_after(0, self._automation_log, "[3/3] 重启应用并检测聚合回放")
        try:
            replay = self._automation_replay_with_id_rotation_sync()
        except Exception as exc:
            if self._automation_fields.get("_max_aggregation_type_inferred"):
                return self._automation_handle_inferred_max_replay_failure_sync(
                    {
                        "ok": False,
                        "code": "REPLAY_EXCEPTION",
                        "message": f"聚合回放检测异常：{exc}",
                    }
                )
            if self._automation_fields.get("_aggregation_type_inferred"):
                return self._automation_handle_inferred_replay_failure_sync(
                    {
                        "ok": False,
                        "code": "REPLAY_EXCEPTION",
                        "message": f"聚合回放检测异常：{exc}",
                    }
                )
            raise
        if replay.get("code") == "AGGREGATION_TYPE_CHANGED_DURING_REPLAY":
            return self._automation_handle_replay_type_change_sync(replay)
        if self._automation_handle_unconfirmed_launch_sync(replay, submission=submit):
            return False
        if replay.get("ok"):
            if not self._automation_confirm_cleanup_after_replay_sync():
                return False
            self._automation_comment_success(replay)
            self._safe_after(
                0, self._automation_log, replay.get("message", "聚合广告回放成功")
            )
            label = replay_success_label(replay)
            self._safe_after(0, self._automation_set_status, label, "#2e7d32")
            if self._automation_precheck_item_id:
                self._safe_after(
                    0,
                    self._set_precheck_task_status,
                    self._automation_precheck_item_id,
                    label,
                )
            return True

        if self._automation_fields.get("_max_aggregation_type_inferred"):
            return self._automation_handle_inferred_max_replay_failure_sync(replay)
        if self._automation_fields.get("_aggregation_type_inferred"):
            return self._automation_handle_inferred_replay_failure_sync(replay)

        message = replay.get("message", "聚合广告回放失败")
        if self._automation_handle_unverified_replay(replay):
            return False
        if self._automation_handle_replay_environment(replay):
            return False
        self._automation_mark_failed(message)
        comment = (
            "聚合广告回放失败，自动化适配终止，需要测试人员确认\n"
            f"包名：{package_name}\n失败原因：{message}"
        )
        runtime_summary = str(
            (replay.get("runtime") or {}).get("summary") or ""
        ).strip()
        if runtime_summary:
            comment += f"\n关键运行时日志：\n{runtime_summary}"
        code = replay.get("code", "AD_REPLAY_FAILED")
        self._automation_comment_failure(code, comment)
        return False

    def _automation_run_eligible_batch(self, *, task_gids=None, operation=None):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return False
        existing_checkpoint = self._automation_checkpoint_store.load()
        checkpoint_summary = resumable_summary(existing_checkpoint)
        if checkpoint_summary and self._automation_checkpoint_matches_current_list(
            existing_checkpoint
        ):
            self._automation_checkpoint = existing_checkpoint
            self._automation_refresh_checkpoint_ui()
            self._automation_set_status(
                "存在未完成队列，请先恢复或放弃恢复记录", "#e53935"
            )
            self._precheck_status.config(
                text=(
                    "自动适配未启动：存在与当前任务相关的未完成队列，"
                    "请到“自动化适配”页恢复或放弃恢复记录"
                ),
                foreground="#e53935",
            )
            self._automation_log(
                f"未启动新队列：{checkpoint_summary}；避免覆盖有效断点"
            )
            return False
        if checkpoint_summary:
            # A checkpoint from another workday/list must not silently block
            # today's combined precheck -> adaptation workflow.  Keep valid
            # checkpoints only when at least one remaining task is still in
            # the currently loaded Asana list.
            self._automation_checkpoint_store.clear()
            self._automation_checkpoint = None
            self._automation_refresh_checkpoint_ui()
            self._automation_log(
                f"已自动清理与当前任务列表无关的旧断点：{checkpoint_summary}"
            )
        device_profile = get_connected_device_profile()
        queue = self._automation_eligible_precheck_tasks(device_profile)
        if task_gids is not None:
            # Eligibility was already checked for this device above. A scope
            # limits task identity, not statuses; otherwise G99 recovery and
            # download-review tasks disappear at this second filter.
            queue = [
                (item_id, task) for item_id, task in queue
                if str(task.gid) in task_gids
            ]
        if operation is not None:
            queue = [(item, task) for item, task in queue if operation.contains(task)]
        if not queue:
            if operation is not None:
                self._batch_progress_publish(operation)
                self._batch_reconcile_pending(operation, allow_continue=False)
                return False
            self._automation_set_status("预检列表中没有可自动适配的任务", "#e53935")
            self._automation_log(
                "批量队列为空：普通设备处理已安装合格、待处理和待人工任务；"
                "G99 还可处理安装失败、启动失败和包体闪退任务"
            )
            return False
        try:
            replay_timeout = validate_replay_timeout(
                self.automation_replay_timeout_var.get()
            )
        except ValueError as exc:
            self._automation_set_status(str(exc), "#e53935")
            return False
        self._automation_checkpoint = new_batch_checkpoint(
            queue, replay_timeout_seconds=replay_timeout
        )
        self._automation_checkpoint = self._automation_checkpoint_store.save(
            self._automation_checkpoint
        )
        self._automation_start_batch_queue(
            queue,
            start_index=0,
            resume_stage="queued",
            device_profile=device_profile,
            operation=operation,
        )
        return True

    def _automation_checkpoint_matches_current_list(self, checkpoint) -> bool:
        """Whether a resumable checkpoint still belongs to the loaded list.

        GIDs are authoritative.  Package names are a fallback for older or
        manually-created Asana rows that do not expose a GID.  With no loaded
        list we keep the checkpoint conservatively instead of deleting a
        potentially valid recovery record.
        """
        current_gids = {
            str(getattr(task, "gid", "") or "").strip()
            for task in self._precheck_tasks.values()
            if str(getattr(task, "gid", "") or "").strip()
        }
        current_packages = {
            str(getattr(task, "package_name", "") or "").strip().lower()
            for task in self._precheck_tasks.values()
            if str(getattr(task, "package_name", "") or "").strip()
        }
        if not current_gids and not current_packages:
            return True

        pending_indexes = set(pending_task_indexes(checkpoint or {}))
        remaining = [
            record
            for index, record in enumerate((checkpoint or {}).get("tasks") or [])
            if index in pending_indexes
        ]
        checkpoint_gids = {
            str(record.get("gid") or "").strip()
            for record in remaining
            if isinstance(record, dict) and str(record.get("gid") or "").strip()
        }
        checkpoint_packages = {
            str(record.get("package_name") or "").strip().lower()
            for record in remaining
            if isinstance(record, dict)
            and str(record.get("package_name") or "").strip()
        }
        return bool(
            (current_gids & checkpoint_gids)
            or (current_packages & checkpoint_packages)
        )

    def _automation_resume_checkpoint(self):
        if not self._automation_access_allowed():
            return False
        if self._automation_running:
            return
        checkpoint = self._automation_checkpoint_store.load()
        summary = resumable_summary(checkpoint)
        if not checkpoint or not summary:
            self._automation_checkpoint = None
            self._automation_refresh_checkpoint_ui()
            self._automation_set_status("没有可恢复的自动化队列", "#e53935")
            return
        self._automation_checkpoint = checkpoint
        start_index = int(checkpoint.get("current_index", 0))
        pending_indexes = pending_task_indexes(checkpoint)
        if start_index not in pending_indexes:
            start_index = pending_indexes[0]
        ordered_indexes = [start_index] + [
            index for index in pending_indexes if index != start_index
        ]
        queue = []
        for index in ordered_indexes:
            record = checkpoint["tasks"][index]
            queue.append(
                (
                    self._automation_checkpoint_item_id(record),
                    self._automation_checkpoint_task(record),
                )
            )
        self.automation_replay_timeout_var.set(
            str(
                checkpoint.get("replay_timeout_seconds")
                or DEFAULT_REPLAY_TIMEOUT_SECONDS
            )
        )
        self._automation_log(summary)
        self._automation_log(
            "恢复策略：已识别参数会从回填继续；后台已生效时会重新校验后回放；"
            "ADB 或检测中断会从当前包体前置步骤重跑"
        )
        started = self._automation_start_batch_queue(
            queue,
            start_index=start_index,
            resume_stage=str(checkpoint.get("stage") or "queued"),
            checkpoint_indices=ordered_indexes,
        )
        if started is not False and self._workflow_pause_requested():
            self._automation_pause_event.clear()
            self._refresh_workflow_pause_buttons()

    def _automation_start_batch_queue(
        self,
        queue,
        *,
        start_index: int,
        resume_stage: str,
        device_profile=None,
        checkpoint_indices: list[int] | None = None,
        operation=None,
    ):
        if not self._automation_access_allowed():
            return False
        device_profile = device_profile or get_connected_device_profile()
        if operation is None:
            saved = (self._automation_checkpoint or {}).get('operation_progress')
            operation = BatchProgress(saved)
            records = (self._automation_checkpoint or {}).get('tasks') or []
            operation.add([(r.get('item_id', ''), SimpleNamespace(**r)) for r in records] or queue)
            if not saved:
                from pending_batch import restore_recent_parameter_holds
                restore_recent_parameter_holds(operation, Path(app_data_dir()) / 'batch_operation_history', queue)
                for record in records:
                    result = str(record.get('result') or '')
                    if result and result != 'pending':
                        operation.record(SimpleNamespace(**record),
                            adaptation_outcome(result == 'success', result, ''), '适配已结束')
        operation.queue(queue)
        self._batch_operation = operation
        if self._automation_checkpoint:
            self._automation_checkpoint['operation_progress'] = operation.state()
        self._automation_batch_active = True
        self._automation_batch_device_profile = dict(device_profile or {})
        self._batch_download_failures = {}
        self._automation_set_running(True)
        total_count = len((self._automation_checkpoint or {}).get("tasks") or queue)
        initial_completed = (
            max(0, total_count - len(queue))
            if checkpoint_indices is not None
            else max(0, start_index)
        )
        self._automation_reset_batch_progress(total_count, completed=initial_completed)
        self._automation_set_status(
            f"批量自动适配 {initial_completed}/{total_count}", "#ef6c00"
        )
        checkpoint_tasks = (self._automation_checkpoint or {}).get("tasks") or []

        plan = BatchQueuePlan(
            queue=queue, start_index=start_index, resume_stage=resume_stage,
            device_profile=device_profile, checkpoint_indices=checkpoint_indices,
            total_count=total_count, initial_completed=initial_completed,
            checkpoint_tasks=checkpoint_tasks, operation=operation,
        )
        services = BatchQueueServices(
            clock=time.monotonic, retry_delay_seconds=deferred_retry_delay_seconds,
            retry_due_at=deferred_retry_due_at, is_package_installed=is_package_installed,
            requeued_error=AutomationTaskRequeued, vpn_error=AutomationVPNUnavailable,
            g99_crash_code=G99_CRASH_RESULT_CODE, g99_crash_note=G99_CRASH_TERMINAL_NOTE,
            installed_version_code=get_installed_version_code,
        )

        def _run():
            run_batch_queue(self, plan, services)

        threading.Thread(target=lambda: run_device_workflow(self, _run), daemon=True).start()

    def _automation_wait_for_deferred_retry(self, due_at: float) -> bool:
        return wait_for_deferred_retry(self, due_at, clock=time.monotonic)

    def _automation_wait_if_paused(self) -> bool:
        return wait_if_paused(self, sleep=time.sleep)

    def _workflow_pause_requested(self) -> bool:
        pause = self.__dict__.get('_automation_pause_event')
        return pause is not None and pause.is_set()

    def _wait_for_precheck_resume(self) -> bool:
        while self._workflow_pause_requested():
            if self._precheck_cancel_requested or self.__dict__.get('_closing'):
                return False
            time.sleep(0.2)
        return not (self._precheck_cancel_requested or self.__dict__.get('_closing'))

    def _refresh_workflow_pause_buttons(self):
        paused = self._workflow_pause_requested()
        stopping = self._automation_running and self._automation_stop_event.is_set()
        for name in ('_automation_pause_btn', '_precheck_pause_btn'):
            button = self.__dict__.get(name)
            if button is not None:
                button.configure(text="继续队列" if paused else "暂停队列",
                                 state=tk.DISABLED if stopping else tk.NORMAL)

    def _automation_toggle_pause(self):
        if self._automation_running and self._automation_stop_event.is_set():
            return
        if self._workflow_pause_requested():
            if (not self._automation_running and self._automation_stop_event.is_set()
                    and self.__dict__.get('_automation_stopped_batch')
                    and resumable_summary(self.__dict__.get('_automation_checkpoint'))):
                self._automation_resume_checkpoint()
                return
            self._automation_close_queue_alert(kind='paused')
            self._automation_pause_event.clear()
            message = "已继续自动适配和预检"
            stage = "继续当前任务"
        else:
            self._automation_pause_notice_generation = self.__dict__.get('_automation_pause_notice_generation', 0) + 1
            self._automation_pause_event.set()
            message = "已请求暂停自动适配和预检，当前步骤将安全收尾"
            stage = "等待当前安全步骤后暂停"
        self._refresh_workflow_pause_buttons()
        self._automation_set_status(message, "#ef6c00")
        self._automation_set_batch_stage(stage)
        self._automation_log(message)
        precheck_status = self.__dict__.get('_precheck_status')
        if precheck_status is not None:
            precheck_status.config(text=message, foreground="#ef6c00")

    def _automation_stop(self):
        self._automation_close_queue_alert(kind='paused')
        self._automation_stopped_batch = self._automation_batch_active
        self._automation_pause_event.set()
        self._automation_stop_event.set()
        self._refresh_workflow_pause_buttons()
        self._automation_set_status("正在停止...", "#ef6c00")
        self._automation_set_batch_stage("正在安全停止")
        self._automation_log("已请求停止适配，后台预检保持暂停，直到继续队列")

    # ── 自动化脚本事件 ────────────────────────────────────────────

    def _on_normalize_action_delays(self):
        if getattr(self, "_action_script_setup_running", False):
            return
        raw = self.action_script_text.get("1.0", tk.END).strip()
        result = self._normalize_action_script_editor(raw)
        if result is None:
            return
        _, msg = result
        self.action_script_status.config(text=msg, foreground="#81c784")
        self.status_label.config(text=msg)
        if self.task_uuid_var.get() == "rec_window_test_snow":
            self._start_action_script_replay_setup(msg)

    def _normalize_action_script_editor(self, raw):
        try:
            following_delay_seconds = float(self.following_action_delay_var.get().strip())
        except ValueError:
            msg = "其余动作 delay 必须是数字"
            self.action_script_status.config(text=msg, foreground="#ef5350")
            self.status_label.config(text=msg)
            return
        if not math.isfinite(following_delay_seconds * 1000) or following_delay_seconds <= 0:
            msg = "其余动作 delay 必须是大于 0 的有限数值"
            self.action_script_status.config(text=msg, foreground="#ef5350")
            self.status_label.config(text=msg)
            return

        following_delay_ms = int(round(following_delay_seconds * 1000))
        try:
            normalized, stats = normalize_action_script_text(
                raw,
                min_delay_ms=following_delay_ms,
            )
        except json.JSONDecodeError as e:
            msg = f"JSON 格式错误: 第 {e.lineno} 行第 {e.colno} 列"
            self.action_script_status.config(text=msg, foreground="#ef5350")
            self.status_label.config(text=msg)
            return
        except Exception as e:
            msg = f"调整失败: {e}"
            self.action_script_status.config(text=msg, foreground="#ef5350")
            self.status_label.config(text=msg)
            return

        if normalized != raw:
            self.action_script_text.delete("1.0", tk.END)
            self.action_script_text.insert("1.0", normalized)
        msg = (
            f"已调整 {stats['updated_count']} / {stats['delay_count']} 个 delay "
            f"(首个 >= {stats['first_delay_ms']}ms，其余 >= {stats['min_delay_ms']}ms)"
        )
        return normalized, msg

    def _start_action_script_replay_setup(self, normalized_message):
        def status(text, color="#1976d2"):
            self.action_script_status.config(text=text, foreground=color)
            self.status_label.config(text=text)

        if self._precheck_running or self._automation_running or self._has_running_command_proc():
            status("delay 已调整。请等当前设备任务结束后再执行回放准备", "#ef6c00")
            return
        package = self.pkg_entry.get().strip()
        app_id = self.appid_entry.get().strip()
        config = self.config_path_var.get().strip()
        work = self.work_dir_var.get().strip()
        self._stop_manual_replay_watch()
        self._stop_manual_replay_archive(package)
        self._action_script_setup_running = True
        status("delay 已调整，准备回放配置…")

        def log(line):
            self._safe_after(0, self._console_line, line)

        def progress(step):
            log(f"[调整 delay] {step}")
            self._safe_after(0, status, step)

        def run(cmd, **kwargs):
            if self._closing:
                raise RuntimeError("工具已关闭")
            return self._automation_run_command_sync(cmd, respect_control=False, log=log, **kwargs)

        def finish(error):
            self._action_script_setup_running = False
            if error:
                self._console_line(error, "error")
                status(error, "#ef5350")
                return
            if (self.pkg_entry.get().strip() == package and self.appid_entry.get().strip() == app_id
                    and self.config_path_var.get().strip() == config
                    and self.task_uuid_var.get() == "rec_window_test_snow"):
                self.task_uuid_var.set("test_snow")
            status(f"{normalized_message}；test_snow 配置已推送并完成 zygote_build", "#81c784")

        def worker():
            error = ""
            try:
                with self._device_execution().try_hold() as acquired:
                    if not acquired:
                        raise RuntimeError("delay 已调整，但设备正忙，请稍后再执行回放准备")
                    with operation_context("gui.action_script_replay_setup", "调整 delay 后准备 test_snow"):
                        prepare_action_script_replay(package, app_id, config, work, run=run, progress=progress)
            except RuntimeError as exc:
                error = str(exc)
            self._safe_after(0, finish, error)

        threading.Thread(target=worker, daemon=True).start()

    def _on_copy_action_script(self):
        raw = self.action_script_text.get("1.0", tk.END).strip()
        if not raw:
            self.action_script_status.config(text="没有可复制的脚本", foreground="#ef5350")
            self.status_label.config(text="没有可复制的脚本")
            return
        result = self._normalize_action_script_editor(raw)
        if result is None:
            return
        normalized, summary = result
        self.root.clipboard_clear()
        msg = f"已复制到剪贴板；{summary}"
        self.root.clipboard_append(normalized)
        self.action_script_status.config(text=msg, foreground="#81c784")
        self.status_label.config(text=msg)

    def _on_clear_action_script(self):
        self.action_script_text.delete("1.0", tk.END)
        self.action_script_status.config(text="已清空", foreground="gray")
        self.status_label.config(text="自动化脚本已清空")

    # ── 控制台输出 ────────────────────────────────────────────────

    def _console_cmd(self, text: str):
        """输出命令提示符"""
        self.output_text.configure(state=tk.NORMAL)
        self.output_text.insert(tk.END, f"$ {text}\n", "cmd")
        self._console_line_count += 1
        self._trim_console_if_needed()
        self.output_text.see(tk.END)
        self.output_text.configure(state=tk.DISABLED)

    def _console_line(self, text: str, tag="logline"):
        """实时追加一行"""
        self.output_text.configure(state=tk.NORMAL)
        self.output_text.insert(tk.END, text + "\n", tag)
        self._console_line_count += 1
        self._trim_console_if_needed()
        self.output_text.see(tk.END)
        self.output_text.configure(state=tk.DISABLED)

    def _console_done(self, returncode: int):
        tag = "done" if returncode == 0 else "error"
        msg = f"[完成, exit={returncode}]\n"
        self.output_text.configure(state=tk.NORMAL)
        self.output_text.insert(tk.END, msg, tag)
        self._console_line_count += 1
        self._trim_console_if_needed()
        self.output_text.see(tk.END)
        self.output_text.configure(state=tk.DISABLED)

    def _on_clear_output(self):
        self.output_text.configure(state=tk.NORMAL)
        self.output_text.delete("1.0", tk.END)
        self._console_line_count = 0
        self.output_text.configure(state=tk.DISABLED)

    def _trim_console_if_needed(self):
        """限制控制台文本体积，避免长时间 logcat 后 Tk Text 变慢。"""
        if self._console_line_count <= self._console_max_lines:
            return
        try:
            total_lines = int(self.output_text.index("end-1c").split(".")[0])
        except (tk.TclError, ValueError):
            return
        if total_lines <= self._console_max_lines:
            self._console_line_count = total_lines
            return
        delete_to = max(1, total_lines - self._console_max_lines + 1)
        self.output_text.delete("1.0", f"{delete_to}.0")
        self._console_line_count = self._console_max_lines

    # ── 通用命令执行 ──────────────────────────────────────────────

    def _set_buttons_state(self, enabled: bool, token: int | None = None,
                           auto_restore_ms: int = 45000):
        if token is not None and token != self._command_state_token:
            return
        self._running_command = not enabled
        state = tk.NORMAL if enabled else tk.DISABLED
        for btn in self._op_buttons:
            btn.configure(state=state)
        self._set_stop_command_state(not enabled and self._has_running_command_proc())

        if self._button_restore_after_id:
            try:
                self.root.after_cancel(self._button_restore_after_id)
            except tk.TclError:
                pass
            finally:
                self._after_ids.discard(self._button_restore_after_id)
                self._button_restore_after_id = None

        if not enabled:
            self._command_state_token += 1
            token = self._command_state_token
            self._button_restore_after_id = self._safe_after(
                auto_restore_ms,
                lambda t=token: self._set_buttons_state(True, token=t),
            )
        return self._command_state_token

    def _has_running_command_proc(self) -> bool:
        proc = self._current_command_proc
        return proc is not None and proc.poll() is None

    def _set_stop_command_state(self, enabled: bool):
        stop_btn = getattr(self, "_stop_command_btn", None)
        if stop_btn is not None:
            stop_btn.configure(state=tk.NORMAL if enabled else tk.DISABLED)

    def _cmd_display(self, cmd: list[str]) -> str:
        """将命令转为可读显示，adb 用简写"""
        result = " ".join(cmd)
        adb_path = get_adb_path()
        if adb_path:
            result = result.replace(adb_path, "adb")
        return result

    def _run_command(
        self,
        cmd: list[str],
        cwd=None,
        timeout: int = 45,
        disable_buttons: bool = True,
        on_success=None,
        on_failure=None,
    ):
        """在控制台中显示命令并流式执行"""
        if getattr(self, "_action_script_setup_running", False):
            self.status_label.config(text="正在准备 test_snow，请等待当前流程结束")
            return
        self._console_cmd(self._cmd_display(cmd))
        token = None
        if disable_buttons:
            token = self._set_buttons_state(
                False,
                auto_restore_ms=(timeout + 5) * 1000 if timeout else 60000,
            )
        self.status_label.config(text="执行中...")
        self.root.update_idletasks()

        def on_line(line: str):
            self._safe_after(0, self._console_line, line)

        cmd_proc: dict[str, subprocess.Popen | None] = {"proc": None}

        def on_proc(proc: subprocess.Popen):
            cmd_proc["proc"] = proc
            self._current_command_proc = proc
            self._safe_after(0, self._set_stop_command_state, True)

        def on_done(returncode: int):
            self._safe_after(0, self._console_done, returncode)
            if self._current_command_proc is cmd_proc["proc"]:
                self._current_command_proc = None
            if disable_buttons:
                self._safe_after(0, self._set_buttons_state, True, token)
            else:
                self._safe_after(0, self._set_stop_command_state, False)
            self._safe_after(0, lambda: self.status_label.config(
                text="执行成功" if returncode == 0 else f"执行失败 (exit={returncode})"
            ))
            if returncode == 0 and on_success is not None:
                self._safe_after(0, on_success)
            elif returncode != 0 and on_failure is not None:
                self._safe_after(0, on_failure)

        run_stream(cmd, on_line, on_done, cwd=cwd, timeout=timeout, on_proc=on_proc)

    def _on_stop_current_command(self):
        proc = self._current_command_proc
        if proc is None or proc.poll() is not None:
            self._console_line("[停止] 当前没有正在执行的命令", "done")
            self._set_stop_command_state(False)
            return

        self._console_line("[停止] 正在终止当前命令...", "cmd")
        try:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            self._console_line("[停止] 已终止当前命令", "done")
        except Exception as e:
            self._console_line(f"[停止失败] {e}", "error")
        finally:
            self._current_command_proc = None
            self._set_buttons_state(True)
            self.status_label.config(text="已停止当前命令")

    def _maybe_auto_uid(self):
        """如果没有缓存 UID，尝试自动获取"""
        if self._cached_uid:
            return True
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            return False
        ok, uid = get_app_uid(pkg)
        if ok:
            self._cached_uid = uid
            self.uid_var.set(uid)
            self.uid_label.configure(foreground="black")
            return True
        return False

    # ── APK 工具事件 ──────────────────────────────────────────────

    def _on_generate_qr(self):
        url = self.url_entry.get().strip()
        if not url:
            self.status_label.config(text="请输入 URL")
            return
        try:
            img = generate_qr(url)
            img = img.resize((400, 400))
            self._qr_image = ImageTk.PhotoImage(img)
            self.qr_label.config(image=self._qr_image)
            self.status_label.config(text="二维码生成成功")
        except Exception as e:
            self.status_label.config(text=f"生成失败: {e}")

    def _on_parse_fill_url(self):
        url = self.url_entry.get().strip()
        if not url:
            self.status_label.config(text="请输入要解析的 URL")
            return
        data = parse_fill_url(url)
        if not data:
            self.status_label.config(text="URL 中没有可回填的包名、AppId 或 GP 链接")
            return
        self._apply_fill_data(data)

    def _on_push_apk(self):
        path = self.url_entry.get().strip()
        if not path:
            self.status_label.config(text="请输入 APK 路径或 Google Play 地址")
            return

        if path.startswith("http://") or path.startswith("https://"):
            if is_apk_download_url(path):
                self._start_download_install(path)
                return
            self._open_url_on_device(path)
            return

        if not os.path.isfile(path) and not os.path.isdir(path):
            self.status_label.config(text="文件或目录不存在，请检查路径")
            return

        self.status_label.config(text="正在检查设备...")
        self.root.update_idletasks()

        def _run_install():
            if not check_device():
                self._safe_after(0, lambda: self.status_label.config(text="没有已连接的设备"))
                return
            self._safe_after(0, lambda: self.status_label.config(text="正在安装..."))
            ok, msg = push_apk_with_acceptance(
                path,
                on_progress=lambda progress: self._safe_after(
                    0, lambda: self.status_label.config(text=progress)
                ),
            )
            self._safe_after(0, lambda: self.status_label.config(text=msg))
            if ok:
                self._safe_after(0, lambda: self._console_line(f"[安装成功] {msg}", "done"))
            else:
                self._safe_after(0, lambda: self._console_line(f"[安装失败] {msg}", "error"))

        threading.Thread(target=_run_install, daemon=True).start()

    def _start_download_install(self, url: str):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        self._set_buttons_state(False)
        self.status_label.config(text="正在下载...")
        self.root.update_idletasks()
        threading.Thread(
            target=self._do_apkcombo_download, args=(url,), daemon=True
        ).start()

    def _open_url_on_device(self, url: str):
        adb = get_adb_path()
        if not adb:
            self.status_label.config(text="未找到 ADB 工具，请点击「设置ADB」指定路径")
            return
        self.status_label.config(text="正在打开手机上的应用页面...")
        self.root.update_idletasks()

        def _run_open():
            pkg = extract_google_play_package(url)
            if pkg:
                cmd = [
                    adb, "shell", "am", "start",
                    "-a", "android.intent.action.VIEW",
                    "-d", f"market://details?id={pkg}",
                    "-p", "com.android.vending",
                ]
            else:
                cmd = [
                    adb, "shell", "am", "start",
                    "-a", "android.intent.action.VIEW",
                    "-d", url,
                ]
            try:
                subprocess.run(
                    cmd,
                    capture_output=True, text=True, timeout=15
                )
                self._safe_after(0, lambda: self.status_label.config(
                    text="已在手机上打开页面，请在手机上完成下载安装"
                ))
            except subprocess.TimeoutExpired:
                self._safe_after(0, lambda: self.status_label.config(text="操作超时，请重试"))

        threading.Thread(target=_run_open, daemon=True).start()

    def _on_browse(self):
        path = filedialog.askopenfilename(
            title="选择 APK 文件",
            filetypes=[("APK/XAPK files", "*.apk *.xapk"), ("APK files", "*.apk"), ("XAPK files", "*.xapk"), ("All files", "*.*")]
        )
        if path:
            self._set_install_path(path)

    def _on_browse_apk_dir(self):
        path = filedialog.askdirectory(title="选择 APK 拆分目录")
        if path:
            self._set_install_path(path)

    def _set_install_path(self, path: str):
        self.url_entry.delete(0, tk.END)
        self.url_entry.insert(0, path)

    def _on_set_adb(self):
        path = filedialog.askopenfilename(
            title="选择 adb 可执行文件",
            filetypes=[("adb", "adb"), ("All files", "*")]
        )
        if path:
            set_adb_path(path)
            self._update_adb_status()

    def _on_apkpure_download(self):
        import urllib.parse
        import webbrowser

        package_name = resolve_google_play_package(self.url_entry.get().strip())
        if not package_name:
            self.status_label.config(text="请输入 Google Play 地址或应用包名")
            return
        search_url = "https://apkpure.com/search?" + urllib.parse.urlencode(
            {"q": package_name}
        )
        if webbrowser.open(search_url):
            self.status_label.config(text="已打开 APKPure 搜索页，请在浏览器中选择并下载 APK/XAPK")
        else:
            self.status_label.config(text="无法打开浏览器，请手动访问：" + search_url)

    def _on_apkcombo_download(self):
        url = self.url_entry.get().strip()
        if not url:
            self.status_label.config(text="请输入 APKCombo 下载链接")
            return

        if os.path.isfile(url) or os.path.isdir(url):
            self._on_push_apk()
            return

        # 如果是直链(.apk/.xapk) → 直接下载安装
        if url.startswith("http://") or url.startswith("https://"):
            apkcombo_url = build_apkcombo_search_url(url)
            if apkcombo_url and not is_apk_download_url(url):
                import webbrowser
                webbrowser.open(apkcombo_url)
                self.status_label.config(
                    text="已打开 APKCombo 搜索结果页"
                )
                return
            self._start_download_install(url)
            return

        self.status_label.config(text="无法识别链接格式，请粘贴本地 APK/XAPK 路径、下载直链或 Google Play 地址")

    def _do_apkcombo_download(self, url):
        ok, msg = download_and_install(
            url,
            on_progress=lambda pct, text: self._safe_after(
                0, lambda: self.status_label.config(text=text)
            )
        )
        self._safe_after(0, lambda: self.status_label.config(
            text=f"安装{'成功' if ok else '失败'}: {msg}"
        ))
        self._safe_after(0, lambda: self._set_buttons_state(True))
        if ok:
            self._safe_after(0, lambda: self._console_line(f"[安装成功] {msg}", ""))

    def _on_apkpure_search(self):
        pkg = self.apkpure_pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return

        self.status_label.config(text="正在 APKPure 中搜索...")
        self.root.update_idletasks()

        adb = get_adb_path()
        # 在手机端串联执行：打开 APKPure → 等加载 → 触发搜索 → 输入包名 → 回车
        script = (
            f"monkey -p com.apkpure.aegon -c android.intent.category.LAUNCHER 1; "
            f"sleep 2; "
            f"input keyevent 84; "
            f"sleep 0.5; "
            f"input text {pkg}; "
            f"sleep 0.3; "
            f"input keyevent 66"
        )
        cmd = [adb, "shell", script]
        self._run_command(cmd)

    # ── ADB 指令事件 ──────────────────────────────────────────────

    def _remember_path_setting(self, key: str, value: str):
        self._settings[key] = value
        try:
            save_gui_settings(self._settings)
        except OSError as e:
            self.status_label.config(text=f"路径记忆保存失败: {e}")

    def _on_fill_parent_task_gid_from_url(self):
        try:
            task_gid = extract_asana_task_gid(self.parent_task_url_var.get())
        except ValueError as exc:
            self.parent_task_url_status_label.config(
                text=str(exc), foreground="#ef5350"
            )
            return

        self.parent_task_gid_var.set(task_gid)
        self.use_configured_parent_var.set(True)
        # Persist immediately so the next sync uses the new parent even if the
        # user clicks the sync action before the normal debounced save fires.
        self._save_sync_settings()
        self.parent_task_url_status_label.config(
            text=f"已填充并保存父任务 GID：{task_gid}", foreground="#2e7d32"
        )

    def _remember_cleanup_keep_packages(self):
        self._settings["cleanup_keep_packages"] = self._cleanup_keep_packages_text()
        try:
            save_gui_settings(self._settings)
        except OSError as e:
            self.status_label.config(text=f"清理白名单保存失败: {e}")

    def _sync_settings_map(self) -> dict[str, tk.StringVar]:
        return {
            "sync_sheet_id": self.sheet_id_var,
            "sync_sheet_name": self.sheet_name_var,
            "sync_project_gid": self.project_gid_var,
            "sync_asana_pat": self.asana_pat_var,
            "sync_sa_file": self.sa_file_var,
            "sync_proxy_url": self.proxy_url_var,
            "sync_parent_task_gid": self.parent_task_gid_var,
            "sync_use_configured_parent": self.use_configured_parent_var,
            "sync_cp_adapt_api_url": self.cp_adapt_api_url_var,
            "sync_cp_adapt_x_token": self.cp_adapt_x_token_var,
            "sync_cp_adapt_token": self.cp_adapt_token_var,
            "sync_cp_adapt_assign": self.cp_adapt_assign_var,
        }

    def _setup_sync_settings_memory(self):
        for var in self._sync_settings_map().values():
            var.trace_add("write", lambda *_args: self._schedule_sync_settings_save())

    def _schedule_sync_settings_save(self):
        if self._sync_settings_after_id:
            try:
                self.root.after_cancel(self._sync_settings_after_id)
            except tk.TclError:
                pass
        self._sync_settings_after_id = self._safe_after(300, self._save_sync_settings)

    def _save_sync_settings(self):
        self._sync_settings_after_id = None
        for key, var in self._sync_settings_map().items():
            self._settings[key] = var.get()
        try:
            save_gui_settings(self._settings)
        except OSError as e:
            if hasattr(self, "status_label"):
                self.status_label.config(text=f"同步配置记忆保存失败: {e}")

    def _on_load_config(self):
        config_path = self.config_path_var.get().strip()
        if not os.path.isfile(config_path):
            self.status_label.config(text=f"配置文件不存在: {config_path}")
            return
        try:
            with open(config_path, "r") as f:
                data = json.load(f)
            packages = data.get("data", [])
            if packages:
                item = packages[0]
                self.pkg_entry.delete(0, tk.END)
                self.pkg_entry.insert(0, item.get("packageName", ""))
                self.appid_entry.delete(0, tk.END)
                self.appid_entry.insert(0, item.get("appId", ""))
                uuid = item.get("taskUUID", "")
                if uuid in self.task_uuid_combo["values"]:
                    self.task_uuid_var.set(uuid)
                else:
                    self.task_uuid_var.set("mediation_test_snow")
                self.status_label.config(text="已读取配置")
            else:
                self.status_label.config(text="配置文件中没有 data 字段")
        except Exception as e:
            self.status_label.config(text=f"读取配置失败: {e}")

    def _on_save_config(self):
        if getattr(self, "_action_script_setup_running", False):
            self.status_label.config(text="正在准备 test_snow，请等待当前流程结束")
            return
        pkg = self.pkg_entry.get().strip()
        appid = self.appid_entry.get().strip()
        if not pkg:
            self.status_label.config(text="包名不能为空，写入已取消")
            return
        if not appid:
            self.status_label.config(text="AppId 不能为空，写入已取消")
            return
        config_path = self.config_path_var.get().strip()
        if not os.path.isfile(config_path):
            self.status_label.config(text=f"配置文件不存在: {config_path}")
            return
        try:
            with open(config_path, "r") as f:
                data = json.load(f)
            if not data.get("data"):
                data["data"] = [{}]
            item = data["data"][0]
            item["packageName"] = self.pkg_entry.get().strip()
            item["appId"] = self.appid_entry.get().strip()
            item["taskUUID"] = self.task_uuid_var.get()
            with open(config_path, "w") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self._console_cmd("# 配置已写入")
            self._console_line(
                f"  packageName={item['packageName']}  appId={item['appId']}  taskUUID={item['taskUUID']}",
                "done"
            )
            self.status_label.config(text="配置已写入")
        except Exception as e:
            self.status_label.config(text=f"写入配置失败: {e}")

    def _on_browse_config(self):
        path = filedialog.askopenfilename(
            title="选择 config.json",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if path:
            self.config_path_var.set(path)
            self._remember_path_setting("config_path", path)

    def _on_browse_work_dir(self):
        path = filedialog.askdirectory(title="选择工作目录 (包含 zygote_build.sh)")
        if path:
            self.work_dir_var.set(path)
            self._remember_path_setting("work_dir", path)

    def _on_cd_work_dir(self):
        """cd 到工作目录 —— 设定工作上下文"""
        work_dir = self.work_dir_var.get().strip()
        if not os.path.isdir(work_dir):
            self.status_label.config(text=f"目录不存在: {work_dir}")
            self._console_line(f"cd: 目录不存在: {work_dir}", "error")
            return
        # 显示 cd 命令并确认
        self._console_cmd(f"cd {work_dir}")
        self._console_line(f"(当前工作目录已设定为: {work_dir})", "done")
        self.status_label.config(text=f"工作目录: {work_dir}")
        self._remember_path_setting("work_dir", work_dir)
        # 尝试自动读取该目录下的 config.json
        cfg = os.path.join(work_dir, "config.json")
        if os.path.isfile(cfg):
            self.config_path_var.set(cfg)
            self._remember_path_setting("config_path", cfg)

    def _on_push_config(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        config_path = self.config_path_var.get().strip()
        if not os.path.isfile(config_path):
            self.status_label.config(text=f"文件不存在: {config_path}")
            return
        cmd = build_push_config_cmd(config_path)
        self._run_command(cmd)

    def _on_fix_zygotehole_permissions(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        cmd = build_fix_zygotehole_permissions_cmd()
        self._run_command(cmd)

    def _on_zygote_build(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        work_dir = self.work_dir_var.get().strip()
        script_path = os.path.join(work_dir, "zygote_build.sh")
        if not os.path.isfile(script_path):
            self.status_label.config(text=f"脚本不存在: {script_path}")
            return
        cmd = build_zygote_build_cmd(work_dir)
        self._run_command(cmd, cwd=work_dir, timeout=180)

    def _on_get_uid(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return

        token = self._set_buttons_state(False, auto_restore_ms=50000)
        self._console_cmd(f"查询 UID: {pkg}")
        self.status_label.config(text="查询 UID...")
        self.root.update_idletasks()

        def _run():
            ok, msg = get_app_uid(pkg)

            def _finish():
                if ok:
                    self._set_uid(msg)
                    self._console_line(f"[UID] {pkg}: {msg}", "done")
                    self.status_label.config(text=f"UID: {msg}")
                else:
                    self._console_line(f"[UID 查询失败] {msg}", "error")
                    self.status_label.config(text=msg)
                self._set_buttons_state(True, token)

            # Normal execution runs in a worker and must marshal back to Tk.
            # Synchronous thread adapters (used by embedders/tests) already run
            # on Tk's main thread, where deferring would leave the 50s safety
            # timer pending unnecessarily.
            if threading.current_thread() is threading.main_thread():
                _finish()
            else:
                self._safe_after(0, _finish)

        threading.Thread(target=_run, daemon=True).start()

    def _on_get_app_bitness(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        package_name = self.pkg_entry.get().strip()
        if not package_name:
            self.status_label.config(text="请输入包名")
            return

        self.app_bitness_var.set("检测中...")
        self.app_bitness_label.configure(foreground="#ef6c00")
        self.status_label.config(text="正在检测应用位数...")

        def _run():
            ok, message = get_app_bitness(package_name)

            def _finish():
                self._set_app_bitness(message, ok)
                self.status_label.config(
                    text=(f"应用位数: {message}" if ok else message)
                )
                self._console_line(
                    f"[应用位数] {package_name}: {message}",
                    "done" if ok else "error",
                )

            if threading.current_thread() is threading.main_thread():
                _finish()
            else:
                self._safe_after(0, _finish)

        threading.Thread(target=_run, daemon=True).start()

    def _set_app_bitness(self, message: str, ok: bool = True):
        self.app_bitness_var.set(str(message or "(未检测)"))
        self.app_bitness_label.configure(
            foreground="black" if ok else "#e53935"
        )

    def _set_uid(self, uid: str):
        self._cached_uid = uid
        self.uid_var.set(uid)
        self.uid_label.configure(foreground="black")
        self.status_label.config(text=f"UID: {uid}")

    def _set_cleanup_preview(self, lines: list[tuple[str, str]]):
        preview_text = getattr(self, "cleanup_preview_text", None)
        if preview_text is None:
            return
        preview_text.configure(state=tk.NORMAL)
        preview_text.delete("1.0", tk.END)
        for text, tag in lines:
            preview_text.insert(tk.END, text + "\n", tag)
        preview_text.configure(state=tk.DISABLED)

    def _render_cleanup_preview(self, installed, keep, targets):
        self._reset_cleanup_progress()
        keep_set = sorted(set(keep))
        target_count = len(targets)
        self.cleanup_preview_var.set(
            f"预览完成：第三方包 {len(installed)} 个，保留 {len(keep_set)} 个，将卸载 {target_count} 个"
        )

        lines: list[tuple[str, str]] = []
        if target_count == 0:
            lines.append(("没有需要卸载的第三方包", "done"))
        else:
            lines.append(("将卸载:", "target"))
            lines.extend((pkg, "target") for pkg in targets)

        if keep_set:
            lines.append(("", ""))
            lines.append(("保留:", "keep"))
            lines.extend((pkg, "keep") for pkg in keep_set)

        self._set_cleanup_preview(lines)

    def _reset_cleanup_progress(self, total: int = 0):
        progress = getattr(self, "cleanup_progress", None)
        if progress is not None:
            progress.configure(maximum=max(1, total))
        self.cleanup_progress_var.set(0)
        self.cleanup_progress_text_var.set(
            f"卸载进度：0/{total}" if total else "卸载进度：未开始"
        )

    def _update_cleanup_progress(
        self,
        completed: int,
        total: int,
        package_name: str,
        succeeded: int,
        failed: int,
    ):
        self.cleanup_progress_var.set(completed)
        self.cleanup_progress_text_var.set(
            f"卸载进度：{completed}/{total}（成功 {succeeded}，失败 {failed}）"
        )
        self.cleanup_preview_var.set(
            f"正在卸载 {completed}/{total}：{package_name}"
        )

    def _run_cleanup_uninstall(self, targets: list[str], scan_token: int):
        if not private_feature_enabled("bulk_device_cleanup"):
            self.status_label.config(text="当前版本未启用批量清理设备应用权限")
            return False
        # 扫描阶段的 90 秒安全恢复计时不适合大批量卸载，按包数量重新计时。
        self._set_buttons_state(True, scan_token)
        token = self._set_buttons_state(
            False,
            auto_restore_ms=max(120000, len(targets) * 35000),
        )
        self._reset_cleanup_progress(len(targets))
        self.status_label.config(text=f"正在卸载 0/{len(targets)}...")

        def _run():
            succeeded = 0
            failures: list[tuple[str, str]] = []
            attempted = 0
            aborted_reason = ""

            ready, health_message = check_package_manager_ready()
            if not ready:
                aborted_reason = health_message
            else:
                for index, package_name in enumerate(targets, start=1):
                    if index > 1:
                        completed_batch = (index - 1) % CLEANUP_UNINSTALL_BATCH_SIZE == 0
                        if completed_batch:
                            time.sleep(CLEANUP_UNINSTALL_BATCH_COOLDOWN_SECONDS)
                            ready, health_message = check_package_manager_ready()
                            if not ready:
                                aborted_reason = health_message
                                break
                        else:
                            time.sleep(CLEANUP_UNINSTALL_INTERVAL_SECONDS)

                    ok, message = uninstall_third_party_package(package_name)
                    attempted = index
                    if ok:
                        succeeded += 1
                    else:
                        failures.append((package_name, message))
                    self._safe_after(
                        0,
                        self._console_line,
                        f"[卸载 {'成功' if ok else '失败'}] {package_name}"
                        + ("" if ok else f"：{message}"),
                        "done" if ok else "error",
                    )
                    self._safe_after(
                        0,
                        self._update_cleanup_progress,
                        attempted,
                        len(targets),
                        package_name,
                        succeeded,
                        len(failures),
                    )

                    if not ok and is_package_manager_fatal_error(message):
                        aborted_reason = message
                        break

            def _finish():
                failed = len(failures)
                remaining = len(targets) - attempted
                if aborted_reason:
                    summary = (
                        f"清理已保护性停止：已处理 {attempted}/{len(targets)}"
                        f"（成功 {succeeded}，失败 {failed}），剩余 {remaining} 个未执行"
                    )
                else:
                    summary = (
                        f"卸载完成：成功 {succeeded} 个，失败 {failed} 个"
                    )
                self.cleanup_preview_var.set(summary)
                if aborted_reason:
                    self.cleanup_progress_text_var.set(
                        f"清理已停止：{attempted}/{len(targets)}"
                        f"（成功 {succeeded}，失败 {failed}）"
                    )
                else:
                    self.cleanup_progress_text_var.set(
                        f"卸载完成：{len(targets)}/{len(targets)}"
                        f"（成功 {succeeded}，失败 {failed}）"
                    )
                lines: list[tuple[str, str]] = [
                    (summary, "done" if not failures and not aborted_reason else "error")
                ]
                if aborted_reason:
                    lines.extend([
                        ("", ""),
                        (f"停止原因: {aborted_reason}", "error"),
                        ("为避免 system_server Watchdog 重启，未继续执行剩余卸载。", "error"),
                    ])
                if failures:
                    lines.append(("", ""))
                    lines.append(("卸载失败:", "error"))
                    lines.extend(
                        (f"{package_name}: {message}", "error")
                        for package_name, message in failures
                    )
                self._set_cleanup_preview(lines)
                self._set_buttons_state(True, token)
                self.status_label.config(text=summary)

            self._safe_after(0, _finish)

        threading.Thread(target=_run, daemon=True).start()

    def _on_clear_cache(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return
        self._stop_manual_replay_archive(pkg)
        cmd = build_clear_cache_cmd(pkg)
        with operation_context('gui.manual_clear_data', 'ADB按钮：清除应用数据并停止'):
            self._run_command(cmd, timeout=8, disable_buttons=False)

    def _on_force_stop(self):
        self._stop_manual_replay_watch()
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return
        self._stop_manual_replay_archive(pkg)
        cmd = build_force_stop_cmd(pkg)
        with operation_context('gui.manual_force_stop', 'ADB按钮：强制停止'):
            self._run_command(cmd, timeout=8, disable_buttons=False)

    def _on_cancel_zygotehole_injection(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return
        if not messagebox.askyesno(
            "确认取消注入",
            f"将从设备注入配置中删除 {pkg}，保留其他游戏配置，并强制停止该游戏。是否继续？",
        ):
            self.status_label.config(text="已取消操作")
            return

        token = self._set_buttons_state(False, auto_restore_ms=35000)
        self._console_cmd(f"取消当前游戏注入: {pkg}")
        self.status_label.config(text="正在取消注入...")
        self.root.update_idletasks()

        def _run():
            ok, msg = cancel_zygotehole_injection(pkg)

            def _finish():
                self._console_line(
                    f"[取消注入] {msg}",
                    "done" if ok else "error",
                )
                self.status_label.config(text=msg)
                self._set_buttons_state(True, token)

            self._safe_after(0, _finish)

        threading.Thread(target=_run, daemon=True).start()

    def _on_open_app(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请输入包名")
            return
        cmd = build_open_app_cmd(pkg)
        appid = self.appid_entry.get().strip()
        mode = self.task_uuid_var.get()
        version = self.__dict__.get('_automation_context_version', 0)
        if mode == 'mediation_test_snow':
            self._open_app_with_manual_replay_archive(cmd, pkg, appid, version)
            return
        self._stop_manual_replay_archive()
        with operation_context('gui.manual_launch', 'ADB按钮：打开应用'):
            self._run_command(cmd, timeout=10, disable_buttons=False)

    def _open_app_with_manual_replay_archive(self, cmd, package, appid, version):
        if (self.__dict__.get('_automation_running') or self.__dict__.get('_precheck_running')
                or self.__dict__.get('_action_script_setup_running')
                or self._has_running_command_proc()
                or (self.__dict__.get('_manual_replay_archive_run') or {}).get('preparing')):
            self.status_label.config(text='设备任务正在执行，等待结束后再启动手动回放')
            return
        previous = self.__dict__.pop('_manual_replay_archive_run', None)
        self._stop_manual_replay_watch()
        run = {'package': package, 'appid': appid, 'preparing': True}
        self._manual_replay_archive_run = run
        self.status_label.config(text='正在准备手动回放日志归档…')

        def current():
            return (not self.__dict__.get('_closing')
                    and self.__dict__.get('_manual_replay_archive_run') is run)

        def finish(command, error):
            if not current():
                return
            if (self.pkg_entry.get().strip() != package or self.appid_entry.get().strip() != appid
                    or self.task_uuid_var.get() != 'mediation_test_snow'
                    or self.__dict__.get('_automation_context_version', 0) != version
                    or self.__dict__.get('_automation_running') or self.__dict__.get('_precheck_running')
                    or self.__dict__.get('_action_script_setup_running') or self._has_running_command_proc()):
                self._stop_manual_replay_archive()
                return
            run['preparing'] = False
            recorder = run.get('recorder')
            path = str(recorder.path) if recorder else ''
            if error:
                self._console_line(f'[手动回放日志] 无法启动归档：{error}', 'error')
            elif recorder:
                self._console_line(f"[手动回放日志] 正在归档：{recorder.snapshot()['path']}", 'cmd')
                self._safe_after(1000, self._check_manual_replay_archive, run)
            launched_at = time.time()

            def observe():
                if (current() and self.pkg_entry.get().strip() == package
                        and self.appid_entry.get().strip() == appid
                        and self.task_uuid_var.get() == 'mediation_test_snow'
                        and self.__dict__.get('_automation_context_version', 0) == version):
                    self._start_manual_replay_watch(package, not_before=launched_at)
                    if not recorder:
                        self._stop_manual_replay_archive()

            def failed():
                if current():
                    self._stop_manual_replay_archive()

            with operation_context('gui.manual_launch', 'ADB按钮：打开应用', report=path):
                self._run_command(command, timeout=10, disable_buttons=False,
                                  on_success=observe, on_failure=failed)

        def prepare():
            command = cmd
            error = ''
            try:
                if previous:
                    self._finalize_manual_replay_archive(previous)
                if not current():
                    return
                serial = cmd[2] if cmd[1:2] == ['-s'] else resolve_command_serial(cmd, subprocess.run)
                if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown', 'offline'}:
                    raise ValueError('无法确认手动回放设备')
                command = bind_command(cmd, serial)
                with bound_adb_serial(serial):
                    ok, uid = get_app_uid(package)
                if not ok:
                    raise ValueError(uid)
                recorder = RawLogArchive.for_manual_replay(
                    cmd[0], uid, Path(AUTOMATION_REPORT_DIR), package, device_serial=serial)
                run['recorder'] = recorder
                run['deadline'] = time.monotonic() + timeout
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                error = str(exc)
            if current():
                self._safe_after(0, finish, command, error)
            else:
                self._finalize_manual_replay_archive(run)

        try:
            timeout = validate_replay_timeout(self.automation_replay_timeout_var.get())
        except ValueError:
            timeout = DEFAULT_REPLAY_TIMEOUT_SECONDS
        threading.Thread(target=prepare, daemon=True).start()

    def _check_manual_replay_archive(self, run):
        recorder = run.get('recorder')
        if recorder is None or self.__dict__.get('_manual_replay_archive_run') is not run:
            return
        if time.monotonic() >= run['deadline'] or not recorder.thread.is_alive():
            self._stop_manual_replay_archive()
        else:
            self._safe_after(1000, self._check_manual_replay_archive, run)

    def _stop_manual_replay_archive(self, package=None):
        run = self.__dict__.get('_manual_replay_archive_run')
        if run is not None and (package is None or run['package'] == package):
            self.__dict__.pop('_manual_replay_archive_run', None)
            APKToolApp._finalize_manual_replay_archive(self, run)

    def _finalize_manual_replay_archive(self, run):
        recorder = run.pop('recorder', None)
        if recorder is None:
            return
        result = recorder.stop()
        incomplete = (result['status'] != 'stopped' or result['had_interruptions'] or not result['bytes'])
        label = '归档不完整' if incomplete else '已保存'
        self._safe_after(0, self._console_line, f"[手动回放日志] {label}：{result['path']}",
                         'error' if incomplete else 'done')

    def _on_clear_play_store(self):
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return
        cmd = build_clear_cache_cmd("com.android.vending")
        with operation_context('gui.manual_clear_play_store_data', 'ADB按钮：清除 Play Store 数据'):
            self._run_command(cmd, timeout=8, disable_buttons=False)

    def _cleanup_keep_packages(self) -> list[str]:
        raw = self._cleanup_keep_packages_text()
        packages = [
            item.strip()
            for item in re.split(r"[\s,，;；]+", raw)
            if item.strip()
        ]
        current_pkg = self.pkg_entry.get().strip()
        if current_pkg:
            packages.append(current_pkg)
        # The MAX Mediation Debugger share receiver is part of the automation
        # toolchain and must survive third-party package cleanup even when an
        # older saved keep-list predates the helper app.
        packages.append("com.apktool.sharereceiver")
        return sorted(set(packages))

    def _cleanup_keep_packages_text(self) -> str:
        entry = getattr(self, "cleanup_keep_entry", None)
        if entry is not None:
            return entry.get("1.0", "end-1c")
        return self.cleanup_keep_packages_var.get()

    def _on_cleanup_keep_text_changed(self, _event=None):
        if self._syncing_cleanup_keep_text:
            return
        self._syncing_cleanup_keep_text = True
        try:
            self.cleanup_keep_packages_var.set(self._cleanup_keep_packages_text())
        finally:
            self._syncing_cleanup_keep_text = False

    def _on_cleanup_keep_var_changed(self, *_args):
        if self._syncing_cleanup_keep_text:
            return
        entry = getattr(self, "cleanup_keep_entry", None)
        if entry is None:
            return
        value = self.cleanup_keep_packages_var.get()
        current = entry.get("1.0", "end-1c")
        if current == value:
            return
        self._syncing_cleanup_keep_text = True
        try:
            entry.delete("1.0", tk.END)
            entry.insert("1.0", value)
        finally:
            self._syncing_cleanup_keep_text = False

    def _load_third_party_cleanup_plan(self, on_done):
        if not private_feature_enabled("bulk_device_cleanup"):
            self.status_label.config(text="当前版本未启用批量清理设备应用权限")
            return False
        keep = self._cleanup_keep_packages()
        self._remember_cleanup_keep_packages()
        self.status_label.config(text="正在扫描第三方应用...")
        self.cleanup_preview_var.set("正在扫描第三方应用...")
        self._set_cleanup_preview([("adb shell pm list packages -3", "keep")])
        self._console_cmd("adb shell pm list packages -3")
        token = self._set_buttons_state(False, auto_restore_ms=90000)

        def _run():
            try:
                installed = list_third_party_packages()
                targets = packages_to_uninstall(installed, keep)
                self._safe_after(0, on_done, installed, keep, targets, token)
            except Exception as e:
                self._safe_after(0, self._console_line, f"[扫描失败] {e}", "error")
                self._safe_after(0, lambda err=e: self.cleanup_preview_var.set(f"扫描失败: {err}"))
                self._safe_after(0, self._set_cleanup_preview, [(f"[扫描失败] {e}", "error")])
                self._safe_after(0, self._set_buttons_state, True, token)
                self._safe_after(0, lambda: self.status_label.config(text=f"扫描失败: {e}"))

        threading.Thread(target=_run, daemon=True).start()

    def _on_preview_third_party_cleanup(self):
        if not private_feature_enabled("bulk_device_cleanup"):
            self.status_label.config(text="当前版本未启用批量清理设备应用权限")
            return False
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return

        def _show_preview(installed, keep, targets, token):
            self._render_cleanup_preview(installed, keep, targets)
            self._console_line(
                f"[清理预览] 第三方包 {len(installed)} 个，保留 {len(set(keep))} 个，将卸载 {len(targets)} 个",
                "done",
            )
            if keep:
                self._console_line("[保留] " + ", ".join(sorted(set(keep))), "logline")
            for pkg in targets:
                self._console_line(f"[将卸载] {pkg}", "logline")
            self._set_buttons_state(True, token)
            self.status_label.config(text=f"预览完成：将卸载 {len(targets)} 个第三方包")

        self._load_third_party_cleanup_plan(_show_preview)

    def _on_cleanup_third_party_packages(self):
        if not private_feature_enabled("bulk_device_cleanup"):
            self.status_label.config(text="当前版本未启用批量清理设备应用权限")
            return False
        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return

        def _confirm_and_run(installed, keep, targets, token):
            self._render_cleanup_preview(installed, keep, targets)
            if not targets:
                self._console_line(
                    f"[清理] 第三方包 {len(installed)} 个，没有需要卸载的包",
                    "done",
                )
                self._set_buttons_state(True, token)
                self.status_label.config(text="没有需要清理的第三方包")
                return

            preview = "\n".join(targets[:30])
            if len(targets) > 30:
                preview += f"\n... 还有 {len(targets) - 30} 个"
            ok = messagebox.askyesno(
                "确认清理第三方包",
                (
                    f"将卸载 {len(targets)} 个第三方包，保留 {len(set(keep))} 个。\n\n"
                    f"{preview}\n\n确认继续？"
                ),
            )
            if not ok:
                self._console_line("[清理取消] 未卸载任何应用", "done")
                self._set_buttons_state(True, token)
                self.status_label.config(text="已取消第三方包清理")
                return

            self._console_line(
                f"[开始清理] 卸载 {len(targets)} 个第三方包；保留: {', '.join(sorted(set(keep))) or '(无)'}",
                "cmd",
            )
            self._run_cleanup_uninstall(targets, token)

        self._load_third_party_cleanup_plan(_confirm_and_run)

    # ── Logcat 流式监听 ───────────────────────────────────────────

    def _on_uid_filter_logcat(self):
        """按 UID 过滤 ZGSDK.AutoDetector — 核心功能"""
        self._start_logcat_stream("ZGSDK.AutoDetector", auto_uid=True)

    def _on_start_logcat(self, pattern: str):
        """通用 logcat 过滤（需要 UID）"""
        self._start_logcat_stream(pattern, require_uid=True)

    def _on_start_logcat_no_uid(self, pattern: str):
        """无需 UID 的 logcat 过滤（崩溃日志等系统级标签）"""
        self._start_logcat_stream(pattern, require_uid=False)

    def _start_logcat_stream(self, pattern: str, auto_uid: bool = False,
                             require_uid: bool = True):
        if self._has_active_logcat():
            self.status_label.config(
                text=f"正在监听 {self._active_pattern}，请先点击「停止监听」"
            )
            return

        if not check_device():
            self.status_label.config(text="没有已连接的设备")
            return

        # 决定是否需要 UID
        if require_uid:
            if auto_uid or not self._cached_uid:
                if not self._maybe_auto_uid():
                    self.status_label.config(text="无法获取 UID，请先点击「获取应用 UID」")
                    return
            uid = self._cached_uid
        else:
            uid = None

        self._active_pattern = pattern

        try:
            serial = resolve_command_serial([get_adb_path()], subprocess.run) if uid and get_adb_path() else ''
        except (OSError, ValueError, subprocess.SubprocessError):
            serial = ''
        capture = None
        if uid and re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) and serial not in {'unknown', 'offline'}:
            capture = dict(package=self.pkg_entry.get().strip(), uid=str(uid), serial=serial,
                           lines=deque(maxlen=1024))
        self._manual_replay_capture = capture
        try:
            with bound_adb_serial(capture['serial']) if capture else nullcontext():
                proc = self._logcat_proc = start_logcat_stream(pattern, uid)
        except FileNotFoundError:
            self.status_label.config(text="未找到 ADB 工具")
            return

        # 显示命令
        uid_part = f" --uid={uid}" if uid else ""
        self._console_cmd(f"adb logcat{uid_part} | grep {pattern}")

        self.monitor_label.config(
            text=(f"参数监听中（不判回放）: {pattern}" if pattern == 'ZGSDK.AutoDetector'
                  else f"监听中: {pattern}") + (f" (uid={self._cached_uid})" if self._cached_uid else ""),
            foreground="red"
        )
        self.status_label.config(text=f"开始监听 {pattern} ...")

        def _read_stream():
            try:
                for line in proc.stdout:
                    if self._logcat_proc is not proc:
                        break
                    if capture is not None and len(line) <= 4096 and any(tag in line for tag in (
                            'ZGSDK.mediationEvent:', 'ZGSDK.scheduledAds:', 'HealthEventsReporter')):
                        capture['lines'].append(line.rstrip())
                    if pattern in line:
                        self._safe_after(0, self._console_line, line.rstrip())
            except Exception:
                pass
            finally:
                self._safe_after(0, self._finish_logcat_stream, proc)

        self._logcat_thread = threading.Thread(target=_read_stream, daemon=True)
        self._logcat_thread.start()

    def _has_active_logcat(self):
        proc = self.__dict__.get('_logcat_proc')
        if proc is None:
            return False
        if proc.poll() is None:
            return True
        self._finish_logcat_stream(proc)
        return False

    def _finish_logcat_stream(self, proc, stopped=False):
        if self._logcat_proc is not proc:
            return
        self._logcat_proc = None
        self._logcat_thread = None
        pattern = self._active_pattern
        self._active_pattern = None

        self.monitor_label.config(text="当前未监听", foreground="gray")
        message = '已停止监听' if stopped else '日志监听已结束'
        self.status_label.config(text=f'{message} {pattern}')
        self._console_line(f'[{message}: {pattern}]', 'done')

    def _on_stop_logcat(self):
        proc = self._logcat_proc
        if proc is None:
            self.status_label.config(text="当前未在监听")
            return
        stop_logcat_stream(proc)
        self._finish_logcat_stream(proc, stopped=True)

    # ── 字段提取 ──────────────────────────────────────────────────

    def _render_replay_sync_state(self, job):
        if self.__dict__.get('_closing'):
            return
        self._replay_sync_job = job
        status = self.__dict__.get('manual_replay_status_var')
        if status is not None:
            status.set(job['package'] + '：' + replay_status_text(job['result'], job['status']))
        for name in ('_replay_retry_sync_btn', '_automation_retry_sync_btn'):
            button = self.__dict__.get(name)
            if button is not None:
                if job.get('status') in {'pending', 'failed'}:
                    button.configure(state=tk.NORMAL)
                    button.pack(side=tk.RIGHT, padx=6)
                else:
                    button.pack_forget()

    def _render_replay_failure(self, result):
        if self.__dict__.get('_closing'):
            return
        self._replay_sync_job = None
        status = self.__dict__.get('manual_replay_status_var')
        if status is not None:
            status.set(self._automation_current_package_name()+'：'+replay_failure_text(result))
        for name in ('_replay_retry_sync_btn', '_automation_retry_sync_btn'):
            button = self.__dict__.get(name)
            if button is not None:
                button.pack_forget()

    def _on_retry_replay_sync(self, *, load_current=False):
        if self.__dict__.get('_replay_sync_retry_running'):
            return
        if self._automation_running:
            status = self.__dict__.get('manual_replay_status_var')
            if status is not None:
                status.set('自动适配正在运行，请在当前流程结束后重试同步；无需重新播放广告')
            return
        job = self.__dict__.get('_replay_sync_job')
        if load_current:
            job = current_replay_sync(self._automation_report_store,
                self.pkg_entry.get().strip(), self.appid_entry.get().strip())
            if job is not None:
                self._render_replay_sync_state(job)
        if not job or job.get('status') not in {'pending', 'failed'}:
            if job and job.get('status') == 'synced':
                self._render_replay_sync_state(job)
                return
            status = self.__dict__.get('manual_replay_status_var')
            if status is not None:
                status.set('当前任务没有待同步的成功结果')
            return
        self._replay_sync_retry_running = True
        def finish(result):
            self._replay_sync_retry_running = False
            latest = self.__dict__.get('_replay_sync_job') or {}
            if self.__dict__.get('_closing') or latest.get('fingerprint') != job.get('fingerprint'):
                return
            self._render_replay_sync_state(result)
        def worker():
            try:
                result = deliver_replay_sync(self._automation_report_store, job,
                    lambda gid, code, text: add_automation_comment_once(
                        self._automation_asana_client(), gid, code, text))
            except (OSError, ValueError):
                result = dict(job, status='failed')
            self._safe_after(0, finish, result)
        threading.Thread(target=worker, daemon=True).start()

    def _stop_manual_replay_watch(self, message=None):
        self._manual_replay_watch = None
        status = self.__dict__.get('manual_replay_status_var')
        if message and status is not None:
            status.set(message)

    def _manual_replay_watch_is_current(self, watch):
        return bool(not self.__dict__.get('_closing') and not self._automation_running
            and self.__dict__.get('_manual_replay_watch') is watch
            and self.pkg_entry.get().strip() == watch['package']
            and self.appid_entry.get().strip() == watch['appid']
            and self.task_uuid_var.get() == 'mediation_test_snow'
            and self.__dict__.get('_automation_context_version', 0) == watch['version'])

    def _start_manual_replay_watch(self, package_name=None, *, not_before=0):
        package = self.pkg_entry.get().strip()
        if (self.__dict__.get('_closing') or self._automation_running
                or self.task_uuid_var.get() != 'mediation_test_snow'
                or package_name is not None and package_name != package):
            return
        appid = self.appid_entry.get().strip()
        if not not_before:
            job = current_replay_sync(self._automation_report_store, package, appid)
            if job is not None:
                self._render_replay_sync_state(job)
                return
        old = self.__dict__.get('_manual_replay_watch')
        if old and self._manual_replay_watch_is_current(old):
            return  # Repeated extraction must not extend the time limit.
        watch = dict(package=package, appid=appid,
            version=self.__dict__.get('_automation_context_version', 0),
            deadline=time.monotonic()+300, started=time.monotonic(), not_before=not_before)
        self._manual_replay_watch = watch
        self._tick_manual_replay_watch(watch)

    def _tick_manual_replay_watch(self, watch):
        if not self._manual_replay_watch_is_current(watch):
            if self.__dict__.get('_manual_replay_watch') is watch:
                self._stop_manual_replay_watch()
            return
        if time.monotonic() >= watch['deadline']:
            reason = replay_check_failure_message(watch.get('diagnostic'))
            self._stop_manual_replay_watch(watch['package']+'：本轮自动核验已结束；'+reason)
            return
        if self.__dict__.get('_manual_replay_check_running'):
            self._safe_after(5000, self._tick_manual_replay_watch, watch)
            return
        self._on_verify_adb_replay(sync=True, package_name=watch['package'], watch=watch)

    def _schedule_manual_replay_watch(self, watch, diagnostic):
        watch['diagnostic'] = diagnostic
        terminal = {'INVALID_TASK', 'NO_RECENT_TASK', 'REPORT_UNREADABLE', 'REPORT_CONFLICT',
                    'TASK_EXPIRED', 'APPID_CHANGED', 'TASK_RUNNING', 'NOT_REPLAY_TASK',
                    'UNCONFIRMED_PARAMETERS', 'NO_AD_IDS', 'CONFIG_MISMATCH', 'UID_MISMATCH',
                    'DEVICE_CHANGED', 'CLOCK_MISMATCH', 'PROCESS_AMBIGUOUS', 'IDENTITY_CHANGED'}
        if (diagnostic.get('code') in terminal or diagnostic.get('code') == 'PROCESS_NOT_RUNNING'
                and time.monotonic()-watch['started'] >= 25):
            self._stop_manual_replay_watch()
            return
        self._safe_after(5000, self._tick_manual_replay_watch, watch)

    def _on_verify_adb_replay(self, sync=False, package_name=None, *, watch=None):
        """Verify one snapshot, optionally as part of a bounded current-task watch."""
        status = self.__dict__.get('manual_replay_status_var')
        if self.__dict__.get('_manual_replay_check_running') or self._automation_running:
            if sync and status is not None:
                status.set('正在核验，请稍候' if self.__dict__.get('_manual_replay_check_running') else
                           '自动适配正在运行，本次未核验；请等待当前流程结束后再点击')
            return
        if sync and not self._automation_access_allowed():
            return
        package = self.pkg_entry.get().strip()
        appid = self.appid_entry.get().strip()
        if package_name is not None and package != package_name:
            return
        if self.task_uuid_var.get() != 'mediation_test_snow':
            if status is not None:
                status.set('当前为动作录制/回放模式，不核验聚合适配结果')
            return
        self._manual_replay_check_running = True
        version = self.__dict__.get('_automation_context_version', 0)
        allow_backend_recovery = bool(sync and watch is None)
        credentials = {}
        bound_gid = ''
        if allow_backend_recovery:
            bound_gids = {str(task.gid) for task in (self.__dict__.get('_precheck_tasks') or {}).values()
                          if task.package_name == package and task.up2_appid == appid}
            if len(bound_gids) == 1:
                bound_gid = next(iter(bound_gids))
            for key, name in (('api_url', 'cp_adapt_api_url_var'), ('x_token', 'cp_adapt_x_token_var'),
                              ('token', 'cp_adapt_token_var'), ('asana_pat', 'asana_pat_var')):
                var = self.__dict__.get(name)
                credentials[key] = var.get().strip() if var is not None else ''
        if status is not None:
            status.set(package + '：正在核对近期展示证据，不重启应用…')

        def complete(context, result, busy=False, diagnostic=None):
            self._manual_replay_check_running = False
            if watch is not None and not self._manual_replay_watch_is_current(watch):
                if self.__dict__.get('_manual_replay_watch') is watch:
                    self._stop_manual_replay_watch()
                return
            if watch is not None and time.monotonic() >= watch['deadline']:
                self._stop_manual_replay_watch(package+'：自动核验时间已到，原任务结果未更改')
                return
            if (self.__dict__.get('_closing') or self._automation_running
                    or self.pkg_entry.get().strip() != package
                    or self.appid_entry.get().strip() != appid
                    or self.task_uuid_var.get() != 'mediation_test_snow'
                    or self.__dict__.get('_automation_context_version', 0) != version):
                return
            latest = current_task_context(self._automation_report_store, package, appid,
                allow_backend_recovery=allow_backend_recovery, bound_task_gid=bound_gid)
            if context and (not latest or latest['path'] != context['path']
                            or latest['task_gid'] != context['task_gid']
                            or latest['updated_at'] != context['updated_at']):
                if watch is not None:
                    self._stop_manual_replay_watch(package+'：任务记录已变化，已结束旧任务核验')
                return
            message = (display_check_message(result).replace('点击“核验并同步回放结果”更新任务', '正在保存并同步结果')
                       if result and result.get('ok') else
                       replay_check_failure_message(diagnostic))
            if busy:
                message = '当前设备流程繁忙，本次跳过核验；原任务结果未更改'
            if status is not None:
                status.set(package + '：' + message)
            if result and result.get('ok'):
                self._console_line('[回放补验] ' + message, 'done')
                if sync:
                    self._manual_replay_watch = None
                    self._apply_verified_adb_replay_context(context)
            elif sync and watch is None:
                self._console_line('[回放补验] ' + message, 'error')
            if watch is not None and self.__dict__.get('_manual_replay_watch') is watch:
                self._schedule_manual_replay_watch(watch, diagnostic or {})

        def worker():
            context = result = None
            busy = False
            diagnostic = {}
            try:
                with execution_for(self).try_hold() as acquired:
                    busy = not acquired
                    if acquired:
                        context = current_task_context(self._automation_report_store, package, appid,
                            diagnostics=diagnostic, allow_backend_recovery=allow_backend_recovery,
                            bound_task_gid=bound_gid)
                        if context and context.get('backend_recovery'):
                            backend = {k: credentials[k] for k in ('api_url', 'x_token', 'token')}
                            fields = read_manual_max_replay_fields(package, appid, **backend)
                            pat = credentials['asana_pat']
                            if fields and pat:
                                client = build_asana_client(pat)
                                raw_task = client.tasks.get_task(context['task_gid'],
                                    opt_fields=['gid', 'name', 'notes', 'completed'])
                                remote = parse_asana_precheck_task(raw_task)
                                if (remote.completed or (remote.gid, remote.package_name, remote.up2_appid)
                                        != (context['task_gid'], package, appid)):
                                    diagnostic.update(code='IDENTITY_CHANGED')
                                    self._safe_after(0, complete, context, None, False, diagnostic)
                                    return
                                stories = client.stories.get_stories_for_task(
                                    context['task_gid'], opt_fields=['text', 'resource_subtype', 'type', 'created_at'])
                                if stories is None or classify_precheck_workflow_status(list(stories))[0].startswith('已加黑'):
                                    fields = None
                            if not fields or not pat:
                                diagnostic.update(code='UNCONFIRMED_PARAMETERS')
                                self._safe_after(0, complete, context, None, False, diagnostic)
                                return
                            context.update(fields=fields, backend=backend,
                                expectation=ReplayExpectation.from_values(fields['插屏聚合id'],
                                    fields['激励视频聚合id'], fields['最终判断']))
                        if context:
                            if watch is not None:
                                if watch.get('report_path') not in (None, context['path']):
                                    diagnostic.update(code='IDENTITY_CHANGED')
                                    self._safe_after(0, complete, context, None, False, diagnostic)
                                    return
                                watch['report_path'] = context['path']
                                context['not_before'] = max(context['not_before'], watch.get('not_before', 0))
                            ok, uid = get_app_uid(package)
                            if ok:
                                archive_run = self.__dict__.get('_manual_replay_archive_run') or {}
                                recorder = archive_run.get('recorder')
                                capture = self.__dict__.get('_manual_replay_capture')
                                options = {}
                                if (recorder and archive_run['appid'] == appid
                                        and (recorder.package, recorder.uid) == (package, str(uid))):
                                    options = dict(captured_lines=recorder.replay_lines(),
                                                   expected_serial=recorder.device_serial,
                                                   merge_captured=True)
                                    context['capture'] = options
                                elif capture and (capture['package'], capture['uid']) == (package, str(uid)):
                                    lines = tuple(capture['lines'].copy())
                                    if lines:
                                        options = dict(captured_lines=lines, expected_serial=capture['serial'],
                                                       merge_captured=True)
                                        context['capture'] = options
                                result = check_current_device_replay(get_adb_path(), package,
                                    appid, uid, context['expectation'],
                                    not_before=context['not_before'], allow_loaded_anchor=True,
                                    diagnostics=diagnostic, **options)
                            else:
                                diagnostic.update(code='DEVICE_UNCONFIRMED')
            except Exception:
                # A failed optional read is not a failed adaptation result.
                result = None
                diagnostic.update(code='READ_FAILED')
            self._safe_after(0, complete, context, result, busy, diagnostic)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_verified_adb_replay_context(self, context):
        """Bind an explicit sync to its own task; normal replay rechecks evidence."""
        package, appid, gid = context['package'], context['appid'], context['task_gid']
        self.automation_package_var.set(package)
        self.automation_appid_var.set(appid)
        self.automation_task_gid_var.set(gid)
        self._automation_active_package_name = package
        self._automation_active_appid = appid
        self._automation_active_task_gid = gid
        self._automation_report_path = context['path']
        self._automation_fields = deepcopy(context['fields'])
        self._automation_context_version += 1
        self._automation_precheck_item_id = ''
        for item_id, task in self._precheck_tasks.items():
            if (str(getattr(task, 'gid', '')) == gid
                    and getattr(task, 'package_name', '') == package
                    and getattr(task, 'up2_appid', '') == appid):
                self._automation_precheck_item_id = item_id
                break
        self._automation_log('从 ADB 手动复测核验同步：核对现有展示，保留应用和手动监听')
        options = dict(context.get('capture') or {})
        if context.get('backend'):
            options['backend'] = context['backend']
        if options:
            options['not_before'] = context.get('not_before', 0)
        self._automation_start_replay(snapshot_only=True, **({'snapshot_options': options} if options else {}))

    def _on_extract_fields(self, *, deep=True, package_name=None):
        """Read logs, then automatically supplement incomplete results by default."""
        if self._manual_fields_extract_running:
            return
        current_package = self.pkg_entry.get().strip()
        if package_name is not None and package_name != current_package:
            self.status_label.config(text="应用已切换，请重新提取当前应用")
            return
        package_name = current_package
        self._manual_fields_extract_running = True
        if self.__dict__.get('manual_replay_status_var') is not None:
            self.manual_replay_status_var.set(package_name + '：正在提取参数，当前回放尚未核验')
        token = self._set_buttons_state(False, auto_restore_ms=50000 if deep else 20000)
        self.status_label.config(text="正在深度补查聚合参数..." if deep else "正在读取聚合日志...")
        self._console_cmd("adb logcat -d | grep ZGSDK.AutoDetector (字段提取)")

        def _progress(message):
            self._safe_after(0, lambda: self.status_label.config(text=message))

        def _complete(result):
            self._manual_fields_extract_running = False
            self._set_buttons_state(True, token)
            if self.pkg_entry.get().strip() != package_name:
                self.status_label.config(text="应用已切换，已丢弃上一应用的提取结果")
                return
            self._show_fields_popup(result)
            if not result.get("ok"):
                self._console_line(f"[提取失败] {result.get('error', '未知错误')}", "error")
            else:
                sdk_count = len(result.get("SDK列表", []))
                elapsed = result.get('_manual_extraction', {}).get('elapsed_seconds', 0)
                self._console_line(
                    f"[提取完成] {elapsed:.1f} 秒 | SDK:{sdk_count}个 | 判断:{aggregation_verdict_display(result)}", "done")
                # Separate optional read so parameter extraction/popups do not
                # wait for device verification or write any task outcomes.
                if self.__dict__.get('manual_replay_status_var') is not None:
                    self._safe_after(0, lambda: self._start_manual_replay_watch(package_name))

        def _run():
            started = time.monotonic()
            uid = None
            try:
                with operation_budget(45 if deep else 15), ApkReadSession() as read_session:
                    _progress("正在检查设备连接...")
                    if not check_device():
                        result = {"ok": False, "error": "没有已连接的设备"}
                    else:
                        if package_name:
                            _progress("正在确认应用 UID...")
                            uid_ok, value = get_app_uid(package_name)
                            if not uid_ok or not str(value).isdigit():
                                raise ValueError("UID_LOOKUP_FAILED")
                            uid = str(value)
                        result = extract_logcat_fields(
                            uid=uid, include_device_supplements=deep,
                            attempts=1, timeout_seconds=10 if deep else 8,
                            on_progress=_progress,
                            supplement_session=read_session if deep else None,
                        )
            except subprocess.TimeoutExpired:
                result = {"ok": False, "error": "提取超时，请检查设备连接后重试"}
            except ValueError as exc:
                result = {"ok": False, "error": "无法确认目标应用 UID，请确认包名和安装状态" if str(exc) == "UID_LOOKUP_FAILED" else "提取数据异常"}
            except Exception as exc:
                result = {"ok": False, "error": f"提取失败（{type(exc).__name__}），请重试"}
            result['_manual_extraction'] = {
                'mode': 'deep' if deep else 'log_first', 'package': package_name,
                'elapsed_seconds': round(time.monotonic() - started, 3),
            }
            self._safe_after(0, lambda: _complete(result))

        threading.Thread(target=_run, daemon=True).start()

    def _show_fields_popup(self, data: dict):
        """弹窗展示提取的字段，支持一键复制"""
        if not data.get("ok"):
            self.status_label.config(text=data.get("error", "提取失败"))
            self._console_line(f"[错误] {data.get('error')}", "error")
            return

        self.status_label.config(text="聚合参数提取完成")

        # 创建弹窗
        popup = tk.Toplevel(self.root)
        popup.title("🔍 聚合参数提取结果")
        popup.geometry("920x720")
        popup.minsize(760, 620)
        popup.resizable(True, True)
        popup.configure(bg="#ffffff")
        popup.transient(self.root)
        popup.grab_set()

        # 字段表格（用 Label + Frame 模拟）
        sdk_list = data.get("SDK列表", [])
        fields = [
            ("最终判断", aggregation_verdict_display(data)),
            ("初始Activity", data.get("初始Activity", "")),
            ("应用类型", data.get("应用类型", "")),
            ("激励视频聚合id", data.get("激励视频聚合id", "")),
            ("插屏聚合id", data.get("插屏聚合id", "")),
            ("归因平台", data.get("归因平台", "")),
        ]
        from admob_preferences import admob_preference_candidate_rows
        fields.extend(admob_preference_candidate_rows(data))
        from firebase_ad_config import parameter_evidence_rows
        fields.extend(parameter_evidence_rows(data))
        if data.get('_levelplay_unity_pending_validation'):
            from levelplay_config import levelplay_submission_note
            fields.append(('LevelPlay广告位说明', levelplay_submission_note(data)))
        from af_key_validation import key_display_note
        if key_display_note(data):
            fields.append(('af_key说明', key_display_note(data)))

        from detection_history import evidence_lines as detection_history_lines
        fields.extend(('复检历史候选', line) for line in detection_history_lines(data))

        for field in ("TradPlus APP ID", "TradPlus SDK版本"):
            if data.get(field):
                fields.append((field, data[field]))
        if data.get("_topon_init_call_detected"):
            fields.append(("聚合初始化线索", "检测到 ThinkUp/TopOn 初始化调用，参数待验证"))
        if data.get("_admob_assets_pending_validation"):
            fields.append(("广告ID来源", "APK 内置 AdMob 配置候选，需确认并回放验证"))
        if data.get("_max_prefs_read"):
            fields.append(("MAX配置补查", data["_max_prefs_read"]))
        if data.get("_tradplus_apk_probe"):
            fields.append(("TradPlus包体补查", data["_tradplus_apk_probe"]))
        if data.get('TopOn加载方式'):
            fields.append(('TopOn加载方式', data['TopOn加载方式']))
        if data.get("_tradplus_explicit_evidence"):
            fields.append(("TradPlus字段线索", data["_tradplus_explicit_evidence"]))
            for field, ids in data.get("_tradplus_explicit_candidates", {}).items():
                if ids:
                    fields.append(("候选" + field, ", ".join(ids)))
        if data.get('_tradplus_splash_ids'):
            fields.append(('TradPlus开屏广告ID（不回填插屏/激励）', ', '.join(data['_tradplus_splash_ids'])))
        if data.get('_tradplus_untyped_candidates'):
            fields.append(('TradPlus候选ID（类型待确认）', ', '.join(data['_tradplus_untyped_candidates'])))
        if data.get("_topon_sdk_candidate"):
            fields.append(("SDK集成线索", "新版 TopOn com.secmtp.sdk；主要平台仍需配置/回放确认"))
        if data.get("_topon_presets_pending_validation"):
            fields.append(("广告ID来源", "TopOn APK预置策略候选，需核对当前策略"))
        if data.get("_tradplus_config_candidate"):
            fields.append(("聚合配置线索", "TradPlus 组件及配置状态存在，主要平台与广告位待验证"))

        content_frame = ttk.Frame(popup)
        content_frame.pack(fill=tk.BOTH, expand=True)
        if data.get('_manual_extraction') and self.__dict__.get('manual_replay_status_var') is not None:
            ttk.Label(content_frame, textvariable=self.manual_replay_status_var,
                      wraplength=820).pack(anchor=tk.W, padx=16, pady=(6, 0))
        if data.get('_device_supplements_deferred'):
            ttk.Label(content_frame, text="已读取日志；缺失项可点击“深度补查”继续检查。",
                      foreground="#ef6c00").pack(anchor=tk.W, padx=16, pady=(6, 0))

        canvas = tk.Canvas(content_frame, bg="#ffffff", highlightthickness=0)
        scrollbar = ttk.Scrollbar(content_frame, orient="vertical", command=canvas.yview)
        scroll_frame = ttk.Frame(canvas)
        canvas_window = canvas.create_window((0, 0), window=scroll_frame, anchor="nw")

        scroll_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(canvas_window, width=e.width)
        )
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=16, pady=(12, 8))
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        def _add_row(parent, label, value, copy_text=None):
            row_frame = ttk.Frame(parent)
            row_frame.pack(fill=tk.X, pady=3)
            lbl = ttk.Label(row_frame, text=label, width=16, anchor=tk.E)
            lbl.pack(side=tk.LEFT, padx=(0, 8))
            if value:
                val_label = tk.Label(row_frame, text=value, anchor=tk.W,
                                     font=("Menlo", 11), fg="#333333", bg="#ffffff",
                                     wraplength=620, justify=tk.LEFT)
                val_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
                if copy_text:
                    ttk.Button(row_frame, text="复制",
                               command=lambda v=copy_text: self._copy_to_clipboard(v)
                               ).pack(side=tk.RIGHT, padx=(8, 0))
            else:
                tk.Label(row_frame, text="未提取到", anchor=tk.W,
                         font=("Menlo", 11), fg="#e53935", bg="#ffffff"
                         ).pack(side=tk.LEFT, fill=tk.X, expand=True)

        for label, value in fields:
            _add_row(scroll_frame, label, value, value if value else None)

        # SDK 列表
        if sdk_list:
            ttk.Separator(scroll_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=6)
            for sdk in sdk_list:
                label = f"{sdk['名称']} SDK Key"
                key_val = sdk.get("key", "")
                copy_val = f"{sdk['名称']} SDK Key:{key_val}" if key_val else ""
                _add_row(scroll_frame, label, key_val, copy_val if key_val else None)

        # 原始日志
        raw_frame = ttk.LabelFrame(scroll_frame, text="原始日志", padding=5)
        raw_frame.pack(fill=tk.BOTH, expand=True, pady=(12, 0))

        raw_text = tk.Text(
            raw_frame, wrap=tk.WORD, font=("Menlo", 10),
            bg="#f5f5f5", fg="#555555", height=8, state=tk.NORMAL
        )
        raw_text.insert("1.0", data.get("完整日志", "(暂无原始日志)"))
        raw_text.configure(state=tk.DISABLED)
        raw_text.pack(fill=tk.BOTH, expand=True)

        # 底部按钮
        btn_frame = ttk.Frame(popup, padding=(16, 8, 16, 12))
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X)

        ttk.Button(
            btn_frame, text="📋 一键复制全部",
            command=lambda: self._copy_all_fields(data)
        ).pack(side=tk.LEFT, padx=2)

        ttk.Button(
            btn_frame, text="🔗 跳转后台",
            command=lambda: self._open_backend_url(data)
        ).pack(side=tk.LEFT, padx=2)

        if data.get('_manual_extraction'):
            def sync_current_replay():
                package = (data.get('_manual_extraction') or {}).get('package')
                self._on_verify_adb_replay(sync=True, package_name=package)
            more = ttk.Menubutton(btn_frame, text='更多操作')
            menu = tk.Menu(more, tearoff=False)
            menu.add_command(label='重新核对当前日志', command=sync_current_replay)
            more.configure(menu=menu)
            more.pack(side=tk.LEFT, padx=6)

        if data.get('_device_supplements_deferred'):
            def _deep_probe():
                popup.destroy()
                self._on_extract_fields(deep=True, package_name=(data.get('_manual_extraction') or {}).get('package'))
            ttk.Button(btn_frame, text="深度补查", command=_deep_probe).pack(side=tk.LEFT, padx=2)

        ttk.Button(
            btn_frame, text="关闭",
            command=popup.destroy
        ).pack(side=tk.RIGHT, padx=2)

    def _copy_to_clipboard(self, text: str):
        """复制到剪贴板"""
        if self._closing or not self._root_exists():
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()

    def _copy_all_fields(self, data: dict):
        """复制全部字段（格式化，含 SDK 名称前缀）"""
        lines = [
            f"最终判断:{aggregation_verdict_display(data)}",
            f"初始Activity:{data.get('初始Activity', '')}",
        ]
        from admob_preferences import admob_preference_candidate_rows
        lines.extend(f'{label}:{value}' for label, value in admob_preference_candidate_rows(data))
        from firebase_ad_config import parameter_evidence_rows
        lines.extend(label+':'+value for label, value in parameter_evidence_rows(data))
        if data.get('_levelplay_unity_pending_validation'):
            from levelplay_config import levelplay_submission_note
            lines.append('LevelPlay广告位说明:' + levelplay_submission_note(data))
        from af_key_validation import key_display_note
        if key_display_note(data):
            lines.append('af_key说明:'+key_display_note(data))
        if data.get("_topon_init_call_detected"):
            lines.append("聚合初始化线索:检测到 ThinkUp/TopOn 初始化调用，参数待验证")
        if data.get("_admob_assets_pending_validation"):
            lines.append("广告ID来源:APK 内置 AdMob 配置候选，需确认并回放验证")
        if data.get("_max_prefs_read"):
            lines.append("MAX配置补查:" + str(data["_max_prefs_read"]))
        if data.get("_tradplus_apk_probe"):
            lines.append("TradPlus包体补查:" + str(data["_tradplus_apk_probe"]))
        if data.get('TopOn加载方式'):
            lines.append('TopOn加载方式:' + str(data['TopOn加载方式']))
        if data.get("_tradplus_explicit_evidence"):
            lines.append("TradPlus字段线索:" + str(data["_tradplus_explicit_evidence"]))
            for field, ids in data.get("_tradplus_explicit_candidates", {}).items():
                if ids:
                    lines.append("TradPlus候选" + field + ":" + ", ".join(ids))
        if data.get('_tradplus_splash_ids'):
            lines.append('TradPlus开屏广告ID（不回填插屏/激励）:' + ', '.join(data['_tradplus_splash_ids']))
        if data.get('_tradplus_untyped_candidates'):
            lines.append('TradPlus候选ID（类型待确认）:' + ', '.join(data['_tradplus_untyped_candidates']))
        if data.get("_topon_sdk_candidate"):
            lines.append("SDK集成线索:新版 TopOn com.secmtp.sdk；主要平台仍需配置/回放确认")
        if data.get("_topon_presets_pending_validation"):
            lines.append("广告ID来源:TopOn APK预置策略候选，需核对当前策略")
        if data.get("_tradplus_config_candidate"):
            lines.append("聚合配置线索:TradPlus 组件及配置状态存在，主要平台与广告位待验证")
        for sdk in data.get("SDK列表", []):
            name = sdk.get("名称", "未知")
            key = sdk.get("key", "")
            lines.append(f"{name} SDK Key:{key}")
        lines += [
            f"应用类型:{data.get('应用类型', '')}",
            f"激励视频聚合id:{data.get('激励视频聚合id', '')}",
            f"插屏聚合id:{data.get('插屏聚合id', '')}",
            f"归因平台:{data.get('归因平台', '')}",
        ]
        for field in ("TradPlus APP ID", "TradPlus SDK版本"):
            if data.get(field):
                lines.append(f"{field}:{data[field]}")
        text = "\n".join(lines)
        self._copy_to_clipboard(text)

    def _open_backend_url(self, data: dict):
        """构造后台 URL 并在浏览器打开，自动填写适配信息"""
        import webbrowser
        if not private_feature_enabled("backend_submission"):
            self.status_label.config(text="当前版本未启用适配后台自动提交权限")
            return False
        pkg = self.pkg_entry.get().strip()
        if not pkg:
            self.status_label.config(text="请先在「配置」中填写包名")
            return
        detected_package = (data.get('_detector_package') or
                            (data.get('_manual_extraction') or {}).get('package'))
        if detected_package and detected_package != pkg:
            self.status_label.config(text="提取结果属于其他包名，请重新提取当前应用")
            return
        unsupported_aggregation = aggregation_gate_issue(data) or applovin_key_gate_issue(data)
        if unsupported_aggregation:
            self.status_label.config(
                text=unsupported_aggregation[1] + "，禁止打开提交页面"
            )
            return
        url = build_backend_url(data, pkg)
        if not url.startswith(("http://", "https://")):
            self.status_label.config(text="请先设置后台网页地址 CP_ADAPT_WEB_ORIGIN")
            return False
        webbrowser.open(url)
        from af_key_validation import key_display_note
        note = key_display_note(data)
        self.status_label.config(text=("已打开后台；af_key" + note if note else
                                       "已在浏览器打开后台页面，请确认信息后提交"))
