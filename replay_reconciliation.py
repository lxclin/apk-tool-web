"""Read-only reconciliation of a recent, still-current device replay.

This is invoked on an explicit manual replay, before restarting the app. It
does not poll all packages or turn historical display fragments into success.
"""
from datetime import datetime, timedelta
import json
import re
import subprocess
import time

from replay_reporting import DisplayObservations
from mediation_events import parse_mediation_event

_HEADER = re.compile(r'^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+\d+\s+[VDIWEF]\s')


def _stamp(value, now):
    try:
        current = datetime.fromtimestamp(now)
        stamp = datetime.strptime(f'{current.year}-{value}', '%Y-%m-%d %H:%M:%S.%f')
        if stamp > current + timedelta(days=180):
            stamp = stamp.replace(year=current.year-1)
        return stamp.timestamp()
    except (TypeError, ValueError):
        return None


def verified_current_display(lines, expectation, *, pid, now, not_before=0,
                             allow_loaded_anchor=False):
    """Full same-attempt chains only, with a fresh start and matching format."""
    lines = tuple(lines)
    collector = DisplayObservations(allow_loaded_anchor=allow_loaded_anchor)
    for line in lines:
        collector.feed(line)
    aliases = {'level':'levelplay', 'iron':'ironsource'}
    platform = aliases.get(expectation.platform_log_token, expectation.platform_log_token)
    if not platform:
        return None
    allowed_platforms = {'levelplay', 'ironsource'} if platform in {'levelplay','ironsource'} else {platform}
    lower = max(float(not_before), now-600)
    matched = []
    for row in collector.snapshot():
        start, end = _stamp(row.get('started_at'), now), _stamp(row.get('timestamp'), now)
        if (row['pid'] != str(pid) or row['platform'] not in allowed_platforms
                or row['ad_type'] not in expectation.required_types
                or row['ad_unit_id'] not in expectation.ids_for(row['ad_type'])
                or start is None or end is None or not lower <= start <= end <= now
                or end-start > 120):
            continue
        matched.append(row)
    if not matched:
        return None
    # A later invocation/initialization failure for another required format
    # must still go through normal environment handling, not be hidden by an
    # earlier display from this process. Ignore old failures before this chain.
    start_of_display = min(_stamp(r['started_at'], now) for r in matched)
    from ad_replay import AdReplayEvaluator
    request_evidence = AdReplayEvaluator(expectation)
    for line in lines:
        header = _HEADER.match(line)
        if not header or header[2] != str(pid):
            continue
        at = _stamp(header[1], now)
        if at is None or not lower <= at <= now:
            continue
        # Reuse request/failure parsing only. Actual display flags below still
        # come exclusively from the complete same-session/auction chains.
        request_evidence.feed(line)
        event = parse_mediation_event(line)
        if not event:
            continue
        kind = 'rewarded' if event.get('adType') in {'reward','rewarded'} else event.get('adType')
        event_platform = str(event.get('platform','')).lower().replace('_','')
        event_platform = {'iron':'ironsource','level':'levelplay','applovin':'max','anythink':'topon'}.get(event_platform,event_platform)
        if (at is not None and start_of_display <= at <= now
                and event_platform in allowed_platforms and kind in expectation.required_types
                and event.get('adUnitId') in expectation.ids_for(kind)
                and (event.get('status') == 'mediation_call_failed'
                     or event.get('status') == 'load_failed' and str(event.get('errorCode')) in {'508','625'})):
            return None
    states = {}
    for kind in ('interstitial', 'rewarded'):
        rows = [r for r in matched if r['ad_type'] == kind]
        observed = request_evidence.states[kind].as_dict()
        states[kind] = {'required':kind in expectation.required_types, 'displayed':bool(rows),
            'request_observed':bool(rows) or observed['request_observed'], 'evidence':rows,
            'errors':observed['errors'],
            'expected_ids':list(expectation.ids_for(kind))}
        for key in ('last_failure_status', 'last_failure_reason', 'last_failure_code',
                    'last_failure_platform', 'last_request_status', 'load_timeout_source'):
            if observed.get(key):
                states[kind][key] = observed[key]
    complete = all(states[k]['displayed'] for k in expectation.required_types)
    return dict(states, ok=True, code='AGGREGATION_REPLAY_SUCCESS' if complete else 'AGGREGATION_REPLAY_PARTIAL_SUCCESS',
        partial_success=not complete, message='核对当前手机日志：目标聚合广告已真实展示成功',
        current_display_verification={'pid':str(pid), 'observations':matched, 'source':'current device UID snapshot'})


def check_current_device_replay(adb, package, appid, uid, expectation, *, not_before=0,
                                stop_event=None, runner=None, clock=time.monotonic,
                                captured_lines=None, expected_serial=None, budget_seconds=8,
                                allow_loaded_anchor=False):
    """Bounded single-device read; all uncertain identities fall back to replay."""
    if not adb or not appid or not str(uid).isdigit() or not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package):
        return None
    runner = runner or subprocess.run
    if budget_seconds < 1:
        return None
    deadline = clock()+min(8, budget_seconds)
    serial = str(expected_serial or '')
    if serial and (not re.fullmatch(r'[\w.:-]+', serial) or serial in {'unknown', 'offline'}):
        return None

    def query(*args):
        remaining = deadline-clock()
        if remaining <= 0 or stop_event is not None and stop_event.is_set():
            raise ValueError('verification cancelled or timed out')
        cmd = [adb, *(['-s', serial] if serial else []), *args]
        p = runner(cmd, capture_output=True, text=True, timeout=min(2, remaining))
        if p.returncode:
            raise ValueError('device query failed')
        return p.stdout.strip()

    def config():
        d = json.loads(query('shell','cat','/data/local/tmp/zygotehole/config.json'))
        rows = d.get('data') if isinstance(d,dict) else None
        if not isinstance(rows,list) or len(rows) != 1 or not isinstance(rows[0],dict):
            raise ValueError('ambiguous configuration')
        row = rows[0]
        if (row.get('packageName') != package or row.get('appId') != appid
                or row.get('taskUUID') != 'mediation_test_snow'):
            raise ValueError('different replay configuration')
        return d

    try:
        serial = query('get-serialno')
        if not re.fullmatch(r'[\w.:-]+',serial) or serial in {'unknown','offline'}:
            return None
        if expected_serial is not None and serial != expected_serial:
            return None
        before = config()
        packages = query('shell','pm','list','packages','--uid',str(uid)).splitlines()
        if packages not in [[f'package:{package}'], [f'package:{package} uid:{uid}']]:
            return None
        processes = query('shell','ps','-A','-o','PID,NAME')
        pids = re.findall(r'(?m)^\s*(\d+)\s+'+re.escape(package)+r'\s*$', processes)
        if len(pids) != 1:
            return None
        now = float(query('shell','date','+%s'))
        # Report timestamps originate on the computer; don't compare unsynced clocks.
        if abs(now-time.time()) > 120:
            return None
        if captured_lines is None:
            logs = query('logcat','-d','-t','8000','--uid',str(uid),'-v','threadtime')
            if not logs:
                # Some test ROMs expose no UID logs to shell. A read-only root
                # fallback must keep the same pinned device and UID scope.
                logs = query('exec-out','su','0','logcat','-d','-t','8000',
                             '--uid',str(uid),'-v','threadtime')
        else:
            logs = '\n'.join(captured_lines)
        if len(logs.encode('utf-8')) > 6*1024*1024:
            return None
        result = verified_current_display(logs.splitlines(), expectation, pid=pids[0], now=now,
            not_before=not_before, allow_loaded_anchor=allow_loaded_anchor)
        if not result:
            return None
        after_processes = query('shell','ps','-A','-o','PID,NAME')
        if re.findall(r'(?m)^\s*(\d+)\s+'+re.escape(package)+r'\s*$', after_processes) != pids or config() != before:
            return None
        result['current_display_verification'].update(serial=serial, package_name=package)
        if captured_lines is not None:
            result['current_display_verification']['source'] = 'same-run target UID archive'
        return result
    except (ValueError, OSError, subprocess.SubprocessError, TypeError):
        return None
