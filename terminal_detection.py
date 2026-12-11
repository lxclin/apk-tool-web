"""One read-only reconciliation before persisting an inconclusive outcome."""
import re
import subprocess

from automation_adaptation import detection_field_issue, has_aggregation_type
from foreground_state import command_text
from automation_timing import operation_timeout
from recognition_rules import AUTODETECTOR_ROUND_START

INCOMPLETE_REPORT = 'DETECTION_REPORT_INCOMPLETE'
ELIGIBLE = {INCOMPLETE_REPORT, 'AGGREGATION_RESULT_INCOMPLETE', 'AGGREGATION_TYPE_EMPTY',
            'AD_IDS_EMPTY', 'SUSPECTED_WHITE_PACKAGE'}
PID = re.compile(r'^(?P<date>\S+)\s+(?P<time>\S+)\s+(?P<pid>\d+)\s+\d+\s+[VDIWEF]\s')


def confirm_restart_process(fields, package, serial, *, adb='adb', runner=subprocess.run):
    proof = fields.get('_max_restart_revalidated') or {}
    return confirm_detection_process(proof.get('pid'), package, serial, adb=adb, runner=runner)


def confirm_detection_process(pid, package, serial, *, adb='adb', runner=subprocess.run):
    """Recheck the live PID after any independent APK/AF supplements."""
    if not pid:
        return False
    try:
        result = runner([adb, '-s', serial, 'shell', 'pidof', package],
                        capture_output=True, timeout=operation_timeout(1.5))
        return result.returncode == 0 and command_text(result.stdout).split() == [pid]
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def recover_before_failure(detection, lines, *, package, uid, serial, archive,
                           runner=subprocess.run, adb='adb', stopped=lambda: False):
    """Return a replacement decision, or None without changing the original.

    No waiting for new detector output, APK reads or UI actions. Only a healthy
    current UID archive and a complete current-process report qualify. MAX can
    alternatively revalidate a previous complete report against fresh native
    configuration and typed loads. Discovery never means replay has succeeded.
    """
    old = detection.get('fields') or {}
    incomplete_report = detection.get('code') == INCOMPLETE_REPORT
    runtime_code = old.get('_runtime_code')
    if (detection.get('code') not in ELIGIBLE or detection.get('ok')
            or (runtime_code and (not incomplete_report or runtime_code != INCOMPLETE_REPORT))
            or (old.get('_detection_environment_review')
                and (not incomplete_report or old.get('_detection_environment_code') != INCOMPLETE_REPORT))
            or old.get('_foreground_review_required') or old.get('_network_blocking_dialog')
            or (incomplete_report and (old.get('_final_supplement_interruption')
                                       or old.get('_detection_retry_regression')
                                       or old.get('_aggregation_evidence_conflict')))
            or stopped() or not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package or '')
            or not str(uid or '').isdigit() or not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial or '')
            or archive.get('status') != 'recording' or archive.get('had_interruptions')
            or archive.get('gaps') or archive.get('uid') != str(uid)
            or archive.get('device_serial') != serial):
        return None
    start = next((i for i in range(len(lines)-1, -1, -1)
                  if AUTODETECTOR_ROUND_START.search(lines[i])), None)
    if start is None:
        return None
    match = PID.match(lines[start])
    if not match:
        return None
    pid = match['pid']
    round_started_at = f"{match['date']} {match['time']}"
    current = [line for line in lines[start:] if (m := PID.match(line)) and m['pid'] == pid]
    if incomplete_report:
        progress = old.get('_detector_progress') or {}
        if str(old.get('_detector_pid') or progress.get('pid') or '') != pid:
            return None
        previous_start = old.get('_detector_round_started_at')
        if previous_start:
            if previous_start != round_started_at:
                return None
        elif not progress.get('at') or not any(
                line.startswith(progress['at'] + ' ') for line in current):
            return None
    # Require a footer explicitly identifying this package, not a loose log hit.
    packages = re.findall(r'ZGSDK\.AutoDetector:\s*包名\s*[:：]\s*([\w.]+)', '\n'.join(current))
    if incomplete_report and set(packages) != {package}:
        return None
    from adb_pusher import bound_adb_serial, parse_autodetector_fields
    from max_restart_evidence import propose_current_max, propose_max_restart
    with bound_adb_serial(serial):
        latest = parse_autodetector_fields(current)
        if not incomplete_report and set(packages) == {package}:
            latest = propose_current_max(current, latest) or latest
        proposal = None if incomplete_report else propose_max_restart(lines, package)
    complete = bool(packages and set(packages) == {package}
                    and latest.get('ok') and latest.get('_autodetector_report_complete')
                    and has_aggregation_type(latest) and not latest.get('_runtime_code')
                    and not latest.get('_aggregation_evidence_conflict'))
    restart = proposal is not None
    if restart:
        latest = proposal
        pid = latest['_max_restart_revalidated']['pid']
    elif not complete:
        return None
    try:
        def read(args):
            result = runner([adb, '-s', serial, *args], capture_output=True, timeout=operation_timeout(1.5))
            if result.returncode:
                raise ValueError('device query failed')
            return command_text(result.stdout).strip()
        ownership = read(['shell', 'pm', 'list', 'packages', '--user', str(int(uid)//100000), '--uid', str(uid)])
        owners = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?\s*$', ownership, re.M)
        if owners not in [[(package, str(uid))], [(package, '')]]:
            return None
        if read(['shell', 'pidof', package]).split() != [pid] or stopped():
            return None
        if restart:
            output = read(['shell', 'cmd', 'package', 'resolve-activity', '--brief',
                           '--user', str(int(uid)//100000), '-a', 'android.intent.action.MAIN',
                           '-c', 'android.intent.category.LAUNCHER', package])
            components = [line.strip() for line in output.splitlines() if '/' in line]
            if len(components) != 1 or components[0].count('/') != 1:
                return None
            owner, activity = components[0].split('/')
            if owner != package:
                return None
            latest['初始Activity'] = package + activity if activity.startswith('.') else activity
            if '.' not in latest['初始Activity']:
                latest['初始Activity'] = package + '.' + activity
            if not re.fullmatch(r'(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*', latest['初始Activity']):
                return None
            # The process and UID must remain stable throughout resolution.
            if read(['shell', 'pidof', package]).split() != [pid] or read([
                    'shell', 'pm', 'list', 'packages', '--user', str(int(uid)//100000), '--uid', str(uid)]) != ownership or stopped():
                return None
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    # Empty same-process logs cannot erase independently sourced candidates.
    # Keep the original pending result; never merge it into another process.
    from max_preferences import _explicit_max
    candidate_platform = ('admob' if old.get('_admob_prefs_pending_validation')
                          and old.get('_admob_prefs_candidate')
                          and 'admob' in str(old.get('最终判断', '')).casefold()
                          and 'admob' in str(latest.get('最终判断', '')).casefold()
                          else 'max' if old.get('_max_prefs_pending_validation')
                          and _explicit_max(old) and _explicit_max(latest) else '')
    def owned_candidate(key):
        source = (old.get('广告ID来源详情', {}).get(key) or {})
        if not old.get(key) or source.get('package') != package:
            return False
        if candidate_platform == 'max':
            units = re.split(r'[,，\s]+', old[key])
            return source.get('platform') == 'max' and all(re.fullmatch(r'[a-fA-F0-9]{16}', u) for u in units)
        return bool(candidate_platform)
    if (not restart and candidate_platform
            and str(old.get('_detector_pid')) == pid
            and not latest.get('插屏聚合id') and not latest.get('激励视频聚合id')
            and (detection_field_issue(latest) or ('',))[0] == 'AD_IDS_EMPTY'
            and any(owned_candidate(key) for key in ('插屏聚合id', '激励视频聚合id'))):
        return None
    for key in ('_google_play_installs', '_google_play_installs_text', '_google_play_installs_source',
                '_aggregation_detection_attempts', '_aggregation_retry_exhausted', '_detection_retry_exhausted'):
        if key in old:
            latest[key] = old[key]
    latest['_prewrite_detection_recovered'] = {'package': package, 'uid': str(uid),
        'pid': pid, 'device_serial': serial,
        'source': 'current_max_native_revalidated' if restart else 'current_uid_archive'}
    if incomplete_report:
        latest['_prewrite_detection_recovered']['round_started_at'] = round_started_at
    issue = detection_field_issue(latest)
    return dict(detection, fields=latest, ok=issue is None,
        code=issue[0] if issue else 'AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE',
        message=issue[1] if issue else '回填前复核取得本轮完整聚合参数，继续原有校验')
