"""Failure-only reconciliation against a healthy archive of this replay run."""
from pathlib import Path
import subprocess
import time

from replay_reconciliation import check_current_device_replay
from replay_reporting import DisplayObservations
from replay_rotation_policy import current_budget

ELIGIBLE = {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED', 'REPLAY_UNVERIFIED'}


def recheck_archive(result, recorder, *, report_path, package, appid, uid,
                    expectation, started_at, adb, stop_event, runner=None):
    """Verify complete display chains for this round, including one-format success.

    Device identity/config/UID and the current main PID are checked before and
    after evidence evaluation. The capture must stay healthy throughout. This
    does not launch apps, alter settings, submit fields or write task results.
    """
    if (result.get('ok') or result.get('code') not in ELIGIBLE
            or result.get('replay_not_started') or result.get('admob_compatibility')
            or stop_event.is_set() or not recorder or not report_path):
        return result
    if result.get('platform_confirmation_pending'):
        return result
    # The normal business rule already accepts this live observation. Do not
    # overwrite it with a different subset found by the archive reader.
    if (result.get('code') in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED'}
            and any((result.get(kind) or {}).get('required')
                    and (result.get(kind) or {}).get('displayed')
                    for kind in expectation.required_types)):
        return result
    audit = {'checked': False, 'original_code': result.get('code'), 'recovered': False}
    try:
        def healthy():
            meta = recorder.snapshot()
            return (recorder.package == package and recorder.uid == str(uid)
                    and recorder.path == Path(report_path).absolute().parent.parent.parent/
                    'automation_logs'/Path(report_path).parent.name/(Path(report_path).stem+'.logcat.log')
                    and meta.get('uid') == str(uid)
                    and meta.get('device_serial') == recorder.device_serial
                    and meta.get('status') == 'recording' and not meta.get('had_interruptions')
                    and not meta.get('gaps'))
        if not healthy() or not 0 < started_at <= time.time():
            audit['reason'] = 'archive_identity_or_health_unconfirmed'
            return dict(result, archive_recheck=audit)
        lines = recorder.replay_lines()
        audit.update(checked=True, captured_lines=len(lines))
        collector = DisplayObservations()
        for line in lines:
            collector.feed(line)
        platform = {'level': 'levelplay', 'iron': 'ironsource'}.get(
            expectation.platform_log_token, expectation.platform_log_token)
        platforms = {'levelplay', 'ironsource'} if platform in {'levelplay', 'ironsource'} else {platform}
        by_pid = {}
        for row in collector.snapshot():
            if (row['platform'] in platforms and row['ad_type'] in expectation.required_types
                    and row['ad_unit_id'] in expectation.ids_for(row['ad_type'])):
                by_pid.setdefault(row['pid'], set()).add(row['ad_type'])
        if not by_pid:
            audit['reason'] = 'no_complete_required_display_chains'
            return dict(result, archive_recheck=audit)
        budget = current_budget()
        remaining = min(8, budget.remaining) if budget is not None else 8
        if remaining < 1:
            audit['reason'] = 'replay_budget_exhausted'
            return dict(result, archive_recheck=audit)
        verified = check_current_device_replay(adb, package, appid, uid, expectation,
            not_before=started_at, stop_event=stop_event, runner=runner or subprocess.run,
            captured_lines=lines, expected_serial=recorder.device_serial, budget_seconds=remaining)
        if (not verified or not verified.get('ok')
                or verified.get('code') not in {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}
                or stop_event.is_set() or not healthy()):
            audit['reason'] = 'complete_current_round_display_not_verified'
            return dict(result, archive_recheck=audit)
        confirmed = [kind for kind in expectation.required_types if (verified.get(kind) or {}).get('displayed')]
        missing = [kind for kind in expectation.required_types if kind not in confirmed]
        if not confirmed:
            audit['reason'] = 'no_verified_target_display'
            return dict(result, archive_recheck=audit)
        audit.update(recovered=True, verified_types=confirmed, unverified_types=missing)
        names = {'interstitial': '插屏广告', 'rewarded': '激励视频'}
        message = ('本轮归档复核确认' + '、'.join(names[kind] for kind in confirmed) + '真实展示')
        message += ('；' + '、'.join(names[kind] for kind in missing) + '未确认展示'
                    if missing else '，已纠正实时监听遗漏')
        updated = {**result, **verified, 'archive_recheck': audit, 'message': message}
        # Preserve live diagnostics/timing, while successful states come only
        # from complete matched chains, never error text or later timeouts.
        for kind in expectation.required_types:
            if kind in confirmed:
                updated[kind] = dict(verified[kind], request_in_flight=False)
            else:
                live_state = result.get(kind) or {}
                archive_state = verified.get(kind) or {}
                updated[kind] = {**live_state, **archive_state,
                    'required': True, 'displayed': False,
                    'request_observed': bool(live_state.get('request_observed') or archive_state.get('request_observed')),
                    'errors': list(dict.fromkeys([*(live_state.get('errors') or []), *(archive_state.get('errors') or [])]))}
        return updated
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        audit['reason'] = 'archive_recheck_unavailable'
        return dict(result, archive_recheck=audit)
