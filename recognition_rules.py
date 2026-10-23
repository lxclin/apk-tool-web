"""Non-sensitive rule identity stored with future local detection reports."""
from functools import lru_cache
import hashlib
from pathlib import Path

RULESET_VERSION = '2026-10-23-concrete-detection-failure-v32'


@lru_cache(maxsize=1)
def rule_identity():
    root = Path(__file__).resolve().parent
    names = ('recognition_rules.py', 'adb_pusher.py', 'automation_adaptation.py', 'max_preferences.py',
             'tradplus_fields.py', 'admob_preferences.py', 'admob_assets.py',
             'topon_config.py', 'max_log_events.py', 'apk_mediation_probe.py',
             'ad_unit_validation.py', 'mediation_events.py', 'ad_replay.py',
             'foreground_state.py', 'network_dialog.py', 'gui.py',
             'automation_log_archive.py', 'automation_timing.py', 'launch_diagnostics.py',
             'crash_rules.py', 'crash_rules.json', 'workflow_engine.py', 'web_precheck.py',
             'auto_asana/main.py')
    names = (*names, 'review_notes.py', 'daily_summary.py', 'replay_reporting.py', 'tradplus_runtime.py', 'apk_read_session.py', 'admob_environment.py',
             'apkcombo_transport.py', 'apkpure_recovery.py', 'aptoide_recovery.py',
             'device_health.py', 'automation_report.py', 'replay_rotation_policy.py', 'process_watch.py')
    try:
        digest = hashlib.sha256()
        for name in names:
            digest.update(name.encode())
            digest.update((root/name).read_bytes())
        fingerprint = digest.hexdigest()
    except OSError:
        fingerprint = 'source-unavailable'
    return {'version': RULESET_VERSION, 'disk_source_sha256': fingerprint}
