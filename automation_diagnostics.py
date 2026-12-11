"""Local, read-only diagnostics for per-package automation reports.

Run ``python3 automation_diagnostics.py --days 7`` from the project root.
The report deliberately distinguishes execution attempts from package outcomes;
Asana and manual decisions are outside this local data source.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
from typing import Any
from af_key_validation import usable_af_key, key_assessment
from adaptation_metrics import metrics_by_version
from chain_acceptance import summarize_chains
from automation_errors import is_backend_package_missing


EMPTY_VALUES = {"", "未找到", "暂未找到", "none", "null", "unknown"}
FINAL_STATUSES = {"success", "failed", "skipped", "needs_review", "requeued"}
FIELD_RETRY_CODES = {"AF_KEY_EMPTY", "AD_IDS_EMPTY", "AGGREGATION_TYPE_EMPTY"}


def _present(value: Any) -> bool:
    return str(value or "").strip().casefold() not in EMPTY_VALUES


def _ids(value: Any) -> tuple[str, ...]:
    if isinstance(value, (tuple, list)):
        parts = value
    else:
        parts = str(value or "").replace("，", ",").split(",")
    return tuple(part.strip() for part in parts if _present(part))


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def field_snapshot(fields: dict[str, Any] | None) -> dict[str, Any]:
    """Small, key-free state for timeline events and diagnostic comparisons."""
    fields = fields or {}
    return {
        "aggregation": str(fields.get("最终判断") or "").strip()[:100],
        "attribution": str(fields.get("归因平台") or "").strip()[:100],
        "interstitial_count": len(_ids(fields.get("插屏聚合id"))),
        "rewarded_count": len(_ids(fields.get("激励视频聚合id"))),
        "af_key_present": bool(usable_af_key(fields)),
        "af_key_check": key_assessment(fields),
        "detection_attempts": _safe_int(fields.get("_aggregation_detection_attempts")),
        "detector_progress": {key: fields['_detector_progress'][key]
                              for key in ('phase', 'at', 'pending', 'pid', 'static_step',
                                          'static_step_state', 'static_elapsed_seconds', 'static_step_elapsed_seconds')
                              if key in (fields.get('_detector_progress') or {})},
        "detection_retry_exhausted": bool(fields.get("_detection_retry_exhausted")),
        "runtime_code": str(fields.get("_runtime_code") or "")[:80],
        "runtime_rule": str(fields.get("_runtime_rule_id") or "")[:80],
        "foreground_status": str((fields.get('_foreground_state') or {}).get('status') or '')[:80],
        "foreground_review_required": bool(fields.get('_foreground_review_required')),
        "topon_load_mode": dict(Counter(
            row['status'] for row in fields.get('_topon_load_mode', [])
            if row.get('status') in {'rejected_call_pending_result', 'confirmed_failed_call'})),
        "topon_mode_owner_verified": bool(fields.get('_topon_load_mode_current_verified')),
        "launch_failure_reason": str((fields.get('_launch_diagnostics') or {}).get('reason_code') or '')[:80],
        "launch_diagnostics_status": str((fields.get('_launch_diagnostics') or {}).get('status') or '')[:80],
        "recognition_rules": dict(fields.get('_recognition_rules') or {}),
        "ad_id_source": str(fields.get('广告ID识别来源') or '')[:80],
        "detection_history_count": len(fields.get('_detection_round_history') or []),
        "detection_retry_changed": bool(fields.get('_detection_retry_regression')),
        "candidate_pending_validation": any(fields.get(key) for key in (
            '_firebase_config_pending_validation', '_host_admob_pending_validation',
            '_max_prefs_pending_validation', '_tradplus_explicit_pending_validation',
            '_admob_prefs_pending_validation', '_admob_assets_pending_validation',
            '_topon_presets_pending_validation')),
    }


def replay_snapshot(result: dict[str, Any] | None, *, round_number: int) -> dict[str, Any]:
    """Keep replay evidence without raw ad IDs or SDK logs."""
    result = result or {}
    summary = {
        "round": round_number,
        "code": str(result.get("code") or "")[:80],
        "ok": bool(result.get("ok")),
    }
    if result.get('replay_environment') in {'normal', 'single_package_compatibility'}:
        summary['replay_environment'] = result['replay_environment']
    for flag in ('compatibility_success', 'normal_environment_verified'):
        if flag in result:
            summary[flag] = bool(result[flag])
    if result.get('configuration_mismatch'):
        summary['configuration_mismatch'] = [
            {'ad_type': item.get('ad_type'), 'pid': item.get('pid'),
             'complete_config': bool(item.get('complete_config'))}
            for item in result['configuration_mismatch'][:2] if isinstance(item, dict)]
    if isinstance(result.get('live_log_diagnostics'), dict):
        summary['live_log_diagnostics'] = dict(result['live_log_diagnostics'])
    if isinstance(result.get('replay_startup_timing'), dict):
        timing = result['replay_startup_timing']
        summary['replay_startup_timing'] = {key: timing[key] for key in (
            'pid', 'source', 'first_trigger_seconds_by_type') if key in timing}
    if isinstance(result.get('archive_recheck'), dict):
        summary['archive_recheck'] = dict(result['archive_recheck'])
    if result.get('log_reader_error'):
        summary['log_reader_error'] = result['log_reader_error']
    if result.get('elapsed_seconds') is not None:
        summary['listen_seconds'] = result['elapsed_seconds']
    if isinstance(result.get('current_display_verification'), dict):
        evidence = result['current_display_verification']
        summary['current_display_verification'] = {k:evidence[k] for k in ('pid','source') if k in evidence}
    if isinstance(result.get('early_single_format_no_progress'), dict):
        end = result['early_single_format_no_progress']
        summary['early_single_format_no_progress'] = {k:end[k] for k in (
            'pid','verified_format','unrequested_format','reason','observed_seconds','idle_seconds',
            'minimum_observation_seconds','minimum_idle_seconds','close_service_error_count',
            'current_main_pid_verified') if k in end}
    if isinstance(result.get('close_service_diagnostics'), list):
        summary['close_service_diagnostics'] = [{k:row[k] for k in (
            'pid','ad_type','http_statuses','error_count','error_span_seconds','source') if k in row}
            for row in result['close_service_diagnostics'][:4] if isinstance(row,dict)]
    activity = (result.get('runtime') or {}).get('activity_unavailable')
    mode = (result.get('runtime') or {}).get('load_mode_incompatibility')
    if isinstance(mode, dict):
        summary['load_mode_incompatibility'] = {k:mode[k] for k in
            ('pid', 'platform', 'ad_type', 'reason') if k in mode}
    if isinstance(activity, dict):
        summary['activity_unavailable'] = {
            'pid': str((result.get('runtime') or {}).get('pid') or ''),
            'sample_count': activity.get('count'),
            'first_at': activity.get('first'), 'last_at': activity.get('last'),
        }
    for key, allowed in (
        ('admob_environment', ('confirmed', 'status')),
        ('initialization_recovery', ('pid', 'window_seconds', 'init_callback_observed', 'fresh_request_observed')),
        ('admob_compatibility', ('attempted', 'restored', 'baseline_code', 'trial_code', 'verified_formats', 'observed_formats', 'compatibility_success')),
    ):
        if isinstance(result.get(key), dict):
            summary[key] = {k: result[key][k] for k in allowed if k in result[key]}
    attribution = result.get('admob_module_attribution')
    if isinstance(attribution, dict) and attribution.get('suspected_isolation'):
        summary['admob_module_attribution'] = {
            'pid': str(attribution.get('pid') or ''),
            'suspected_isolation': True,
            'module_load_failed': bool(attribution.get('module_load_failed')),
            'trial_executed': bool(attribution.get('trial_executed')),
            'error_codes': [str(item.get('error_code')) for item in
                            (attribution.get('target_failures') or [])[:4]
                            if isinstance(item, dict)],
        }
    if result.get('max_load_diagnostics'):
        # Compact progress snapshots deliberately omit ad IDs and SDK keys.
        # The full diagnostic remains in the replay result/raw UID archive.
        summary['max_load_diagnostics'] = [
            {key: value for key, value in row.items() if key != 'ad_unit_id'}
            for row in result['max_load_diagnostics'][-16:]]
    if result.get('max_scheduler_blocks'):
        summary['max_scheduler_blocks'] = result['max_scheduler_blocks'][-8:]
    for ad_type in ("interstitial", "rewarded"):
        state = result.get(ad_type) or {}
        summary[ad_type] = {
            "required": bool(state.get("required")),
            "request_observed": bool(state.get("request_observed")),
            "displayed": bool(state.get("displayed")),
            "error_count": len(state.get("errors") or []),
        }
        for key in ('last_load_seconds', 'display_after_request_seconds', 'last_failure_status', 'last_failure_reason',
                    'last_failure_code', 'last_failure_platform', 'request_in_flight', 'load_timeout_source',
                    'load_callback_diagnosis'):
            if state.get(key) is not None and state.get(key) != '':
                summary[ad_type][key] = state[key]
    return summary


def _field_signature(fields: dict[str, Any] | None) -> tuple[Any, ...]:
    """Compare evidence exactly in memory; never print IDs or keys."""
    fields = fields or {}
    snap = field_snapshot(fields)
    return (
        snap["aggregation"],
        snap["attribution"],
        _ids(fields.get("插屏聚合id")),
        _ids(fields.get("激励视频聚合id")),
        snap["af_key_present"],
        snap["af_key_check"]["status"],
        snap["runtime_code"],
    )


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def load_reports(directory: str | Path, *, days: int = 7, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now().astimezone()
    cutoff = now - timedelta(days=max(1, days))
    reports = []
    for path in Path(directory).glob("*/*.json"):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(report, dict) or not report.get("package_name"):
            continue
        started = _parse_time(report.get("started_at"))
        if started is None or started.astimezone(now.tzinfo) < cutoff:
            continue
        report["_report_path"] = str(path)
        reports.append(report)
    return sorted(reports, key=lambda item: (item.get("started_at", ""), item.get("report_id", "")))


def package_attempt_histories(reports: list[dict]) -> list[dict]:
    """Preserve device/attempt facts; a later permission blocker cannot erase a crash.

    Missing or conflicting device identities stay unverified, rather than being
    compared as if they were the same phone. No raw keys, IDs or log lines leave
    this summary; historical classifications are labelled as recorded evidence.
    """
    grouped = defaultdict(list)
    for report in reports:
        fields = report.get('fields') or {}
        diag = fields.get('_launch_diagnostics') or {}
        devices = {str(value) for value in (report.get('device_serial'), diag.get('device_serial')) if value}
        for event in report.get('events') or []:
            if event.get('stage') in {'raw_log_archive_started', 'raw_log_archive_finished'}:
                serial = ((event.get('data') or {}).get('details') or {}).get('device_serial')
                if serial:
                    devices.add(str(serial))
        serial = next(iter(devices)) if len(devices) == 1 else ''
        identity = 'consistent_in_report' if serial else 'conflicting' if devices else 'unknown'
        # Keep unknown/mixed attempts separate, never imply cross-attempt device identity.
        group = (str(report.get('package_name') or ''), serial, identity,
                 '' if serial else str(report.get('report_id') or report.get('started_at') or id(report)))
        crash = diag.get('crash_evidence') or {}
        displayed = set()
        for event in report.get('events') or []:
            if event.get('stage') == 'replay_attempt':
                details = (event.get('data') or {}).get('details') or {}
                displayed.update(kind for kind in ('interstitial', 'rewarded')
                                 if (details.get(kind) or {}).get('displayed') is True)
        grouped[group].append({
            'report_id': str(report.get('report_id') or ''),
            'started_at': str(report.get('started_at') or ''),
            'loaded_rules_version': str(report.get('loaded_rules_version') or 'unknown'),
            'status': str(report.get('status') or 'unknown'),
            'result_code': str(report.get('result_code') or ''),
            'crash_recorded': report.get('result_code') == 'APP_CRASHED' or crash.get('crashed') is True,
            'crash_rule': str(crash.get('rule_id') or ''),
            'foreground_review': bool(fields.get('_foreground_review_required')),
            'observed_display_formats': sorted(displayed),
            'report_path': str(report.get('_report_path') or ''),
        })
    result = []
    for (package, serial, identity, _), attempts in sorted(grouped.items()):
        attempts.sort(key=lambda item: (item['started_at'], item['report_id']))
        changed = len({(a['result_code'], a['foreground_review'], a['crash_recorded']) for a in attempts}) > 1
        result.append({'package_name': package, 'device_serial': serial,
                       'device_identity': identity, 'attempts': attempts,
                       'crash_recorded_in_history': any(a['crash_recorded'] for a in attempts),
                       'display_recorded_in_history': any(a['observed_display_formats'] for a in attempts),
                       'observations_changed': changed})
    return result


def analyze_reports(reports: list[dict], *, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now().astimezone()
    by_package: dict[str, list[dict]] = defaultdict(list)
    for report in reports:
        by_package[str(report.get("package_name") or "")].append(report)
    findings: list[dict[str, Any]] = []

    def add(package: str, code: str, severity: str, evidence: list[dict], detail: str) -> None:
        findings.append({
            "package_name": package,
            "code": code,
            "severity": severity,
            "detail": detail,
            "report_paths": [item.get("_report_path", "") for item in evidence],
        })

    for package, history in by_package.items():
        history.sort(key=lambda item: (item.get("started_at", ""), item.get("report_id", "")))
        latest = history[-1]
        for previous, current in zip(history, history[1:]):
            if (
                previous.get("status") == "deferred_retry"
                and current.get("status") in FINAL_STATUSES
                and previous.get("result_code") in FIELD_RETRY_CODES
                and previous.get("result_code") == current.get("result_code")
                and _field_signature(previous.get("fields")) == _field_signature(current.get("fields"))
            ):
                add(package, "RETRY_NO_PROGRESS", "high", [previous, current],
                    f"延迟重试后仍为 {current['result_code']}，关键检测字段没有变化")
        earlier_provisional = [item for item in history[:-1] if item.get("status") in {"skipped", "needs_review"}]
        if latest.get("status") == "success" and earlier_provisional:
            add(package, "PROVISIONAL_RESULT_REVERSED", "medium",
                [earlier_provisional[-1], latest], "早期暂不适配或待复检结论后来被回放成功覆盖")
        for item in history:
            events = item.get('events') or []
            replay_launch_evidence = any(
                event.get('stage') == 'replay_launch_diagnostics'
                and ((event.get('data') or {}).get('details') or {}).get('queries')
                and ((event.get('data') or {}).get('details') or {}).get('launch_attempts')
                for event in events)
            if item.get('result_code') in {'APP_LAUNCH_NOT_CONFIRMED', 'AGGREGATION_RESTART_FAILED'} and not (
                    (item.get('fields') or {}).get('_launch_diagnostics') or replay_launch_evidence):
                add(package, 'LAUNCH_FAILURE_WITHOUT_SYSTEM_EVIDENCE', 'medium', [item],
                    '启动失败报告缺少启动命令、入口与本轮目标系统记录，现有 UID 日志不足以定位原因')
            interrupted = [event for event in events if event.get('stage') == 'raw_log_stream_ended'
                           or (event.get('stage') == 'raw_log_archive_finished' and (
                               ((event.get('data') or {}).get('details') or {}).get('had_interruptions')
                               or ((event.get('data') or {}).get('details') or {}).get('status') in {
                                   'stream_ended', 'write_failed', 'finalize_failed'}))]
            if interrupted:
                add(package, 'RAW_LOG_INTERRUPTED', 'high', [item],
                    '原始日志采集中断或写入失败；即使恢复仍有缺失区间，不作为完整样本')
            overruns = [event for event in events if event.get('stage') == 'operation_timing'
                        and _safe_int(((event.get('data') or {}).get('details') or {}).get('elapsed_seconds'))
                        > _safe_int(((event.get('data') or {}).get('details') or {}).get('budget_seconds')) + 5]
            if overruns or item.get('result_code') == 'DETECTION_STAGE_TIMEOUT':
                add(package, 'STAGE_TIME_BUDGET_EXCEEDED', 'high', [item],
                    '有操作实际耗时超过目标预算，需结合阶段与暂停事件检查设备/API 等待')
            timings = [(event.get('data') or {}).get('timing') or {} for event in events]
            if any(_safe_int(t.get('wall_monotonic_gap_seconds')) >= 30 for t in timings):
                add(package, 'WALL_CLOCK_GAP', 'medium', [item],
                    '墙钟与单调时钟间隔明显不同，需核对电脑休眠或时钟调整，不能直接归为程序卡死')
            if item.get("status") == "running":
                updated = _parse_time(item.get("updated_at"))
                if updated and now - updated.astimezone(now.tzinfo) > timedelta(minutes=15):
                    add(package, "REPORT_NO_HEARTBEAT", "high", [item],
                        "运行中报告超过 15 分钟没有新事件，需核对进程与断点")
            replay_events = [event for event in item.get("events") or []
                             if event.get("stage") == "replay_started"]
            if len(replay_events) >= 3:
                add(package, "MANY_REPLAY_ROUNDS", "medium", [item],
                    f"单次执行启动了 {len(replay_events)} 轮回放，建议检查候选 ID 和超时")
            cp_missing = is_backend_package_missing(item.get("result_code"), item.get("message"))
            failures = [event for event in item.get("events") or []
                        if event.get("stage") in {"asana_notes_written", "backend_submitted"}
                        and (event.get("data") or {}).get("status") == "failed"
                        and not (cp_missing and event.get("stage") == "backend_submitted"
                                 and is_backend_package_missing(
                                     ((event.get("data") or {}).get("details") or {}).get("code"),
                                     item.get("message")))]
            if failures:
                add(package, "PERSISTENCE_STEP_FAILED", "high", [item],
                    "Asana 或后台写入失败，需核对最终任务状态")
            service_failures = [row for event in events if event.get('stage') == 'replay_attempt'
                for row in (((event.get('data') or {}).get('details') or {}).get('close_service_diagnostics') or [])
                if isinstance(row,dict) and _safe_int(row.get('error_count')) > 0
                and row.get('source') == 'close_coordinate_http_response_during_complete_display'
                and any(isinstance(code,int) and 500 <= code < 600 for code in (row.get('http_statuses') or []))]
            if service_failures:
                add(package, 'CLOSE_COORDINATE_SERVICE_ERROR', 'medium', [item],
                    '已展示广告关联进程中，关闭坐标接口返回5xx；需检查插件请求与服务链路，不据此判定包体崩溃或广告ID错误')
            cleanup_failures = [event for event in item.get("events") or []
                                if event.get("stage") == "process_cleanup"
                                and (event.get("data") or {}).get("status") == "failed"]
            if cleanup_failures:
                device_unavailable = item.get('result_code') in {
                    'CLASH_VPN_DEVICE_UNAVAILABLE', 'ADB_DEVICE_DISCONNECTED',
                    'ADB_DEVICE_UNAVAILABLE', 'DEVICE_DISCONNECTED'}
                if device_unavailable:
                    add(package, 'DEVICE_UNAVAILABLE', 'high', [item],
                        '设备不可用导致队列中断，收尾时也未能确认进程退出；恢复原设备后复检')
                else:
                    add(package, "PROCESS_CLEANUP_FAILED", "high", [item],
                        "适配后未能确认目标应用进程退出，需检查设备与后续任务")

    findings.sort(key=lambda item: ({"high": 0, "medium": 1, "low": 2}[item["severity"]], item["package_name"], item["code"]))
    latest_counts = Counter(history[-1].get("status", "unknown") for history in by_package.values())
    return {
        "attempts": len(reports),
        "packages": len(by_package),
        "latest_local_statuses": dict(sorted(latest_counts.items())),
        "findings": findings,
        "version_metrics": metrics_by_version(reports),
        "chain_acceptance": summarize_chains(reports),
        "package_attempt_histories": package_attempt_histories(reports),
        "version_metrics_note": "按实际加载版本和执行模式分组；进行中单列，重复执行不当作不同包。样本、设备和人工干预不同，不能直接换算规则提升比例。",
        "scope_note": "仅基于本地自动执行报告；人工处理和 Asana 后续结论需另行核对",
    }


def render_text(result: dict[str, Any]) -> str:
    counts = "、".join(f"{key} {value}" for key, value in result["latest_local_statuses"].items())
    lines = [
        f"自动适配异常诊断：{result['packages']} 个包 / {result['attempts']} 次执行",
        f"最新本地执行状态：{counts or '无'}",
        result["scope_note"],
        f"异常线索：{len(result['findings'])} 条",
    ]
    for finding in result["findings"]:
        lines.append(
            f"[{finding['severity']}] {finding['package_name']} "
            f"{finding['code']}：{finding['detail']}"
        )
        for path in finding["report_paths"]:
            if path:
                lines.append(f"  证据：{path}")
    changed_histories = [row for row in result.get('package_attempt_histories', []) if row['observations_changed']]
    if changed_histories:
        lines.append('同设备多次记录对照（历史崩溃记录不被后来弹窗状态覆盖；未重新鉴定旧日志）：')
        for row in changed_histories[:20]:
            latest = row['attempts'][-1]
            lines.append(f"{row['package_name']} / {row['device_serial']}：{len(row['attempts'])}次；"
                         f"最新{latest['result_code']}；历史记录过崩溃{'是' if row['crash_recorded_in_history'] else '否'}")
            historical = sorted({kind for attempt in row['attempts'][:-1] for kind in attempt.get('observed_display_formats', [])})
            if historical:
                labels = '、'.join({'interstitial':'插屏','rewarded':'激励视频'}[kind] for kind in historical)
                lines.append('  此前记录过' + labels + '展示；不代表最新一轮展示成功')
        if len(changed_histories) > 20:
            lines.append(f'另有{len(changed_histories)-20}组，详见JSON报告')
    if result.get('version_metrics'):
        lines.append(result['version_metrics_note'])
        for row in result['version_metrics']:
            lines.append(f"{row['loaded_rules_version']} / {row['mode']}："
                f"{row['packages']}包、{row['attempts']}次执行（进行中{row['running_attempts']}）；"
                f"自动聚合通过{row['aggregation_success_attempts']}次；"
                f"补查{row['supplement_passes']}次、命令{row['supplement_commands']}条、"
                f"步骤耗时{row['supplement_step_seconds']}秒；延后读取{row['deferred_polls']}次；"
                f"归档纠正{row['reports_with_archive_recovery']}份报告")
    acceptance = result.get('chain_acceptance') or {}
    if acceptance.get('reports'):
        lines.append('适配链路记录核对：')
        lines.append(acceptance['note'])
        for group in acceptance['versions']:
            def describe(name):
                counts = group[name]
                return '、'.join(f'{label}{counts.get(key, 0)}' for key, label in (
                    ('consistent', '一致'), ('issue', '异常'), ('unknown', '证据不足'),
                    ('pending', '进行中'), ('not_applicable', '不适用')))
            lines.append(f"{group['loaded_rules_version']} / {group['mode']}："
                         f"回放记录（{describe('replay')}）；提交回执（{describe('backend')}）")
        labels = {
            'REPLAY_RESULT_CONTRADICTION': '最终结论与本次回放结果记录冲突',
            'REPLAY_SUCCESS_WITHOUT_DISPLAY_RECORD': '判成功但对应广告类型缺少展示记录',
            'BACKEND_RECEIPT_PACKAGE_MISMATCH': '提交回执包名与本次任务不一致',
            'BACKEND_RECEIPT_OUTSIDE_ATTEMPT': '提交回执时间不属于本次执行',
            'BACKEND_RECEIPT_NOT_VERIFIED': '提交成功但回执未确认回读',
            'BACKEND_READBACK_MISMATCH': '提交参数与后台回读不一致',
            'BACKEND_AF_KEY_INVALID': '已提交的AF Key格式或内容无效',
            'BACKEND_AF_KEY_UNTRUSTED': 'AF Key仍未确认来源却有非空提交',
            'BACKEND_AD_ID_MISSING': '检测记录已有广告位但提交为空',
        }
        for row in acceptance['reports']:
            for name in ('replay', 'backend'):
                for issue in row[name]['issues']:
                    fields = '；字段：' + ', '.join(issue['fields']) if issue.get('fields') else ''
                    lines.append(f"{row['package_name']}：{labels[issue['code']]}{fields}")
                    if row.get('report_path'):
                        lines.append(f"  证据：{row['report_path']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="分析近期自动适配执行报告中的异常线索")
    parser.add_argument("--reports", default=str(Path(__file__).with_name("automation_reports")))
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    args = parser.parse_args(argv)
    result = analyze_reports(load_reports(args.reports, days=args.days))
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
