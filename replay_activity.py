"""Conservative evidence for a replay scheduler with no usable host Activity."""
from datetime import datetime
import re
import subprocess

CODE = 'REPLAY_ACTIVITY_UNAVAILABLE'
LINE = re.compile(r'^(\d\d-\d\d) (\d\d:\d\d:\d\d\.\d{3})\s+(\d+)\s+\d+\s+E\s+\[ZG:E\]\s*:\s*'
                  r'ZGSDK\.scheduledAds: start task failed: currentActivity = null\s*$')


class ReplayActivityEvidence:
    def __init__(self, started_at):
        self.started_at = started_at
        self.rows = {}

    def feed(self, line):
        m = LINE.fullmatch(line.strip())
        if not m:
            return
        try:
            stamp = datetime.strptime(f'{datetime.fromtimestamp(self.started_at).year}-{m[1]} {m[2]}',
                                      '%Y-%m-%d %H:%M:%S.%f').timestamp()
        except (ValueError, OverflowError, OSError):
            return
        if stamp < self.started_at:
            return
        pid = m[3]
        if pid not in self.rows:
            if len(self.rows) >= 64:
                return
            self.rows[pid] = {'first': stamp, 'last': stamp, 'count': 1}
        elif stamp > self.rows[pid]['last']:
            self.rows[pid]['last'] = stamp
            self.rows[pid]['count'] += 1

    def candidates(self, now, elapsed, states):
        if elapsed < 45 or any(s.request_observed or s.displayed for s in states):
            return {}
        return {pid: dict(row) for pid, row in self.rows.items()
                if row['count'] >= 3 and row['last'] - row['first'] >= 20
                and 0 <= now - row['last'] <= 10}


class OwnedReplayActivityEvidence(ReplayActivityEvidence):
    """Require a fresh target replay task before extending the MAX guard.

    A missing Activity is a scheduler failure shared by mediation platforms.
    Other tasks, copied detector output, stale processes and real ad requests
    must not turn a warning into an early replay failure.
    """
    def __init__(self, started_at, package):
        super().__init__(started_at)
        self.package = package
        self.launch = datetime.fromtimestamp(started_at).replace(year=2000).timestamp()
        self.owners, self.started, self.show = {}, {}, {}
        self.requested_pids = set()

    def _forget(self, pid):
        for values in (self.owners, self.started, self.show, self.rows):
            values.pop(pid, None)
        self.requested_pids.discard(pid)

    def feed(self, line):
        if not any(marker in line for marker in (
                'AppConfig{', 'ZGSDK.scheduledAds:', 'ZGSDK.mediationEvent:')):
            return
        from sdk_runtime_guard import record
        from mediation_events import parse_mediation_event
        parsed = record(line)
        if not parsed or parsed[0] < self.launch:
            return
        at, pid, level, tag, body = parsed
        if (tag == 'ZygoteHoleImpl' and body.startswith((
                'onContextCreated:', 'Test1 onApplicationPreCreate:',
                'Test2 onApplicationCreated:')) and 'AppConfig{' in body):
            name = re.search(r"\bpackageName='([\w.]+)'", body)
            task = re.search(r"\btaskUUID='([^']+)'", body)
            requested = pid in self.requested_pids
            self._forget(pid)
            if name and task and name[1] == self.package and task[1] == 'mediation_test_snow':
                if len(self.owners) >= 8:
                    self._forget(next(iter(self.owners)))
                self.owners[pid] = at
                if requested:
                    self.requested_pids.add(pid)
            return
        if pid not in self.owners:
            return
        event = parse_mediation_event(line)
        if event and event.get('status') in {
                'load_start', 'load_success', 'display_start', 'display_success', 'rewarded'}:
            # Even an unexpected unit proves this process can invoke ads.
            self.requested_pids.add(pid)
        if tag not in {'[ZG:D]', '[ZG:I]', '[ZG:E]'}:
            return
        if body == 'ZGSDK.scheduledAds: startTask' and at >= self.owners[pid]:
            self.started[pid] = at
            self.show.pop(pid, None)
            self.rows.pop(pid, None)
        elif body == 'ZGSDK.scheduledAds: startShowAd' and at >= self.started.get(pid, float('inf')):
            self.show[pid] = at
        elif (level == 'E' and at >= self.show.get(pid, float('inf'))
                and body == 'ZGSDK.scheduledAds: start task failed: currentActivity = null'):
            super().feed(line)

    def candidates(self, now, elapsed, states):
        return {pid: row for pid, row in super().candidates(now, elapsed, states).items()
                if pid not in self.requested_pids and pid in self.owners}


def main_process_pid(adb, package, *, runner=None):
    """Exact process name only; child processes or ambiguous data do not qualify."""
    if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package):
        return ''
    try:
        from adb_pusher import _adb_prefix
        result = (runner or subprocess.run)([*_adb_prefix(adb), 'shell', 'ps', '-A', '-o', 'PID,NAME'],
                                           capture_output=True, text=True, timeout=1)
        if result.returncode:
            return ''
        matches = {parts[0] for line in result.stdout.splitlines()
                   if len(parts := line.split()) == 2 and parts[0].isdigit() and parts[1] == package}
        return next(iter(matches)) if len(matches) == 1 else ''
    except (OSError, subprocess.SubprocessError, TypeError, AttributeError):
        return ''
