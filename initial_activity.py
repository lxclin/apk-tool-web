"""Read-only launcher fallback when a completed detector report lacks Activity."""
import re
import subprocess

from automation_timing import operation_budget, operation_timeout
from foreground_state import command_text

_PACKAGE = re.compile(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+')
_ACTIVITY = re.compile(r'(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*')


def supplement_initial_activity(fields, adb, uid, *, serial=None, runner=subprocess.run):
    # Preserve real detector output, failed reads and unresolved platform results.
    if (not fields.get('ok') or str(fields.get('初始Activity') or '').strip()
            or not str(uid or '').isdigit() or not adb
            or not re.match(r'^(?:admob|max|applovin|ironsource|levelplay|topon|anythink|tradplus)\s*聚合',
                            str(fields.get('最终判断') or ''), re.I)):
        return fields
    lookup = {'status': 'unavailable', 'source': 'android_package_manager'}
    result = dict(fields, _initial_activity_lookup=lookup)

    def query(args, *, unbound=False):
        prefix = [adb] if unbound else [adb, '-s', serial]
        r = runner(prefix + args, capture_output=True, text=True,
                   timeout=operation_timeout(2))
        if r.returncode:
            raise ValueError('query_failed')
        return command_text(r.stdout).strip()

    def identity():
        rows = query(['shell', 'pm', 'list', 'packages', '--user', str(int(uid)//100000), '--uid', str(uid)])
        matches = re.findall(r'^package:([^\s]+)(?: uid:(\d+))?\s*$', rows, re.M)
        if len(matches) != 1 or matches[0][1] not in {'', str(uid)} or not _PACKAGE.fullmatch(matches[0][0]):
            raise ValueError('ambiguous_uid')
        return matches[0][0]

    try:
        with operation_budget(5):
            serial = serial or query(['get-serialno'], unbound=True)
            if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown', 'offline'}:
                raise ValueError('device_unconfirmed')
            package = identity()
            output = query(['shell', 'cmd', 'package', 'resolve-activity', '--brief', '--user', str(int(uid)//100000),
                            '-a', 'android.intent.action.MAIN',
                            '-c', 'android.intent.category.LAUNCHER', package])
            # Metadata may precede the component. Reject foreign or multiple
            # components rather than selecting an arbitrary launcher/resolver.
            components = [line.strip() for line in output.splitlines() if '/' in line]
            if len(components) != 1 or components[0].count('/') != 1:
                raise ValueError('launcher_unconfirmed')
            owner, activity = components[0].split('/')
            if owner != package:
                raise ValueError('foreign_component')
            if activity.startswith('.'):
                activity = package + activity
            elif '.' not in activity:
                activity = package + '.' + activity
            if not _ACTIVITY.fullmatch(activity):
                raise ValueError('invalid_component')
            if identity() != package:
                raise ValueError('identity_changed')
            result['初始Activity'] = activity
            lookup.update(status='resolved', package=package, uid=str(uid),
                          device_serial=serial, component=components[0])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        lookup['reason'] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    return result
