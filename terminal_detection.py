"""One read-only reconciliation before persisting an inconclusive outcome."""
import re
import subprocess

from automation_adaptation import detection_field_issue, has_aggregation_type
from foreground_state import command_text
from automation_timing import operation_timeout

ELIGIBLE = {'AGGREGATION_RESULT_INCOMPLETE', 'AGGREGATION_TYPE_EMPTY',
            'AD_IDS_EMPTY', 'SUSPECTED_WHITE_PACKAGE'}
PID = re.compile(r'^\S+\s+\S+\s+(\d+)\s+\d+\s+[VDIWEF]\s')


def confirm_restart_process(fields, package, serial, *, adb='adb', runner=subprocess.run):
    """Recheck the live PID after any independent APK/AF supplements."""
    proof = fields.get('_max_restart_revalidated') or {}
    if not proof.get('pid'):
        return False
    try:
        result = runner([adb, '-s', serial, 'shell', 'pidof', package],
                        capture_output=True, timeout=operation_timeout(1.5))
        return result.returncode == 0 and command_text(result.stdout).split() == [proof['pid']]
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
    if (detection.get('code') not in ELIGIBLE or detection.get('ok')
            or old.get('_runtime_code') or old.get('_detection_environment_review')
            or old.get('_foreground_review_required') or old.get('_network_blocking_dialog')
            or stopped() or not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package or '')
            or not str(uid or '').isdigit() or not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial or '')
            or archive.get('status') != 'recording' or archive.get('had_interruptions')
            or archive.get('gaps') or archive.get('uid') != str(uid)
            or archive.get('device_serial') != serial):
        return None
    start = next((i for i in range(len(lines)-1, -1, -1)
                  if 'ZGSDK.AutoDetector: 开始聚合平台检测' in lines[i]), None)
    if start is None:
        return None
    match = PID.match(lines[start])
    if not match:
        return None
    pid = match[1]
    current = [line for line in lines[start:] if (m := PID.match(line)) and m[1] == pid]
    # Require a footer explicitly identifying this package, not a loose log hit.
    packages = re.findall(r'ZGSDK\.AutoDetector:\s*包名\s*[:：]\s*([\w.]+)', '\n'.join(current))
    from adb_pusher import parse_autodetector_fields
    latest = parse_autodetector_fields(current)
    complete = bool(packages and set(packages) == {package}
                    and latest.get('ok') and latest.get('_autodetector_report_complete')
                    and has_aggregation_type(latest) and not latest.get('_runtime_code')
                    and not latest.get('_aggregation_evidence_conflict'))
    from max_restart_evidence import propose_max_restart
    proposal = propose_max_restart(lines, package)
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
    for key in ('_google_play_installs', '_google_play_installs_text', '_google_play_installs_source',
                '_aggregation_detection_attempts', '_aggregation_retry_exhausted', '_detection_retry_exhausted'):
        if key in old:
            latest[key] = old[key]
    latest['_prewrite_detection_recovered'] = {'package': package, 'uid': str(uid),
        'pid': pid, 'device_serial': serial,
        'source': 'current_max_native_revalidated' if restart else 'current_uid_archive'}
    issue = detection_field_issue(latest)
    return dict(detection, fields=latest, ok=issue is None,
        code=issue[0] if issue else 'AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE',
        message=issue[1] if issue else '回填前复核取得本轮完整聚合参数，继续原有校验')
