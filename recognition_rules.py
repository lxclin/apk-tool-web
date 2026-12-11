"""Shared detector log markers and the rule identity stored with reports."""
from functools import lru_cache
import hashlib
from pathlib import Path
import re

RULESET_VERSION = '2026-12-09-device-selection-v109'
AUTODETECTOR_ROUND_START = re.compile(r'ZGSDK\.AutoDetector:\s*开始(?:自动化)?聚合平台检测')


@lru_cache(maxsize=1)
def rule_identity():
    root = Path(__file__).resolve().parent
    names = ('recognition_rules.py', 'device_selection.py', 'adaptation_metrics.py', 'automation_diagnostics.py', 'supplement_cadence.py', 'replay_archive_recheck.py', 'mediation_ownership.py', 'host_admob_evidence.py', 'firebase_ad_config.py', 'batch_queue.py', 'device_execution.py', 'terminal_detection.py', 'initial_activity.py', 'af_key_validation.py', 'appsflyer_dex.py', 'appsflyer_supplement.py', 'selected_retry.py', 'adb_pusher.py', 'automation_adaptation.py', 'max_preferences.py',
             'tradplus_fields.py', 'admob_preferences.py', 'admob_assets.py',
             'topon_config.py', 'max_log_events.py', 'apk_mediation_probe.py',
             'ad_unit_validation.py', 'mediation_events.py', 'ad_replay.py', 'max_replay_diagnostics.py', 'device_file_read.py',
             'foreground_state.py', 'network_dialog.py', 'gui.py',
             'automation_log_archive.py', 'automation_timing.py', 'launch_diagnostics.py',
             'crash_rules.py', 'crash_rules.json', 'workflow_engine.py', 'web_precheck.py',
             'auto_asana/main.py')
    names = (*names, 'pending_batch.py', 'detection_history.py', 'automation_checkpoint.py', 'tradplus_config.py', 'topon_apk.py', 'replay_setup_guard.py', 'device_operation_audit.py', 'backend_cache.py', 'backend_write_guard.py', 'replay_configuration.py', 'max_restart_evidence.py', 'chain_acceptance.py', 'replay_callbacks.py', 'replay_reconciliation.py', 'review_notes.py', 'daily_summary.py', 'replay_reporting.py', 'tradplus_runtime.py', 'apk_read_session.py', 'admob_environment.py',
             'apkcombo_transport.py', 'apkpure_recovery.py', 'aptoide_recovery.py',
             'device_health.py', 'automation_report.py', 'replay_rotation_policy.py', 'process_watch.py', 'batch_progress.py', 'replay_activity.py', 'sdk_runtime_guard.py', 'manual_replay_review.py', 'tradplus_apk.py', 'tradplus_native.py', 'permission_recovery.py', 'replay_progress_guard.py')
    names = (*names, 'max_bucket_config.py', 'apk_string_resources.py', 'appsflyer_wrappers.py', 'appsflyer_string_decoder.py', 'appsflyer_unity.py', 'launch_recovery.py', 'detection_review_notes.py', 'replay_result_sync.py', 'automation_errors.py', 'detection_display_handoff.py', 'levelplay_config.py', 'mediation_config.py', 'multi_mediation.py', 'multi_platform_workflow.py')
    try:
        digest = hashlib.sha256()
        for name in names:
            digest.update(name.encode())
            digest.update((root/name).read_bytes())
        fingerprint = digest.hexdigest()
    except OSError:
        fingerprint = 'source-unavailable'
    return {'version': RULESET_VERSION, 'disk_source_sha256': fingerprint}
