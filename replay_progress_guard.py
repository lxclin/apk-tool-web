"""Fresh, complete display-chain evidence for bounded single-format observation.

This does not change what counts as display success, close ads, call a service,
or decide that an unrequested ad unit is invalid.
"""
from collections import defaultdict, deque
from datetime import datetime
import re
import time

from mediation_events import parse_mediation_event
from replay_reporting import DisplayObservations
from sdk_runtime_guard import record

MIN_OBSERVATION_SECONDS = 180
IDLE_AFTER_DISPLAY_SECONDS = 120
SERVICE_MIN_OBSERVATION_SECONDS = 150
SERVICE_IDLE_SECONDS = 90
SERVICE_MIN_ERRORS = 3
SERVICE_ERROR_SPAN_SECONDS = 30
CLOSE_ERROR = re.compile(
    r'^ZGSDK\.adClick: HTTP error, code=(5\d\d),已失败(\d+),'
    r'(\d+) 毫秒后将再次请求获取关闭坐标(?:\s|$)')
PLATFORMS = {'MAX':'max', 'APPLOVIN':'max', 'ADMOB':'admob',
             'TRADPLUS':'tradplus', 'TOPON':'topon', 'ANYTHINK':'topon',
             'LEVEL_PLAY':'levelplay', 'LEVELPLAY':'levelplay',
             'IRON_SOURCE':'ironsource', 'IRONSOURCE':'ironsource', 'FYBER':'fyber'}


def is_close_service_error(line):
    if 'ZGSDK.adClick: HTTP error, code=5' not in line:
        return False
    row = record(line)
    return bool(row and row[3] in {'[ZG:D]', '[ZG:I]', '[ZG:W]', '[ZG:E]'}
                and CLOSE_ERROR.match(row[4]))


class SingleFormatProgressGuard:
    def __init__(self, expectation, launched_at, *, clock=time.monotonic, wall_clock=time.time):
        self.expectation = expectation
        self.platform = {'level':'levelplay', 'iron':'ironsource'}.get(
            expectation.platform_log_token, expectation.platform_log_token)
        self.clock, self.wall_clock = clock, wall_clock
        self.launch = self._wall_stamp(launched_at)
        self.displays = DisplayObservations()
        self.anchors = {}
        self.progress = {}
        self.active = {}
        self.recovery_at = 0.0
        self.close_errors = defaultdict(lambda: deque(maxlen=32))

    @staticmethod
    def _wall_stamp(value):
        return datetime.fromtimestamp(value).replace(year=2000).timestamp()

    def observe(self, line):
        if not self.platform or not any(token in line for token in ('ZGSDK.mediationEvent:', 'ZGSDK.adClick: HTTP error, code=5')):
            return
        row = record(line)
        if not row or row[3] not in {'[ZG:D]', '[ZG:I]', '[ZG:W]', '[ZG:E]'}:
            return
        stamp, pid, _, _, body = row
        if not self.launch <= stamp <= self._wall_stamp(self.wall_clock()) + 2:
            return
        error = CLOSE_ERROR.match(body)
        if error:
            # The service response contains no unit/session: associate it only
            # with a still-open complete display in the same process.
            active = self.active.get(pid)
            if active:
                items = self.close_errors[active]
                if not any(item['stamp'] == stamp for item in items):
                    items.append({'stamp':stamp, 'at':self.clock(), 'code':int(error[1])})
            return
        if not body.startswith('ZGSDK.mediationEvent:'):
            return
        event = parse_mediation_event(line)
        if not event or PLATFORMS.get(str(event.get('platform') or '').upper()) != self.platform:
            return
        kind = {'interstitial':'interstitial', 'reward':'rewarded', 'rewarded':'rewarded'}.get(event.get('adType'))
        unit, sid = event.get('adUnitId'), event.get('session_id')
        if kind not in self.expectation.required_types or unit not in self.expectation.ids_for(kind) or not sid:
            return
        status = event.get('status')
        key = (pid, kind, unit, sid)
        if status in {'load_start','load_success','display_start','display_success','load_failed',
                      'display_failed','mediation_call_failed','closed','rewarded'}:
            self.progress[pid] = self.clock()
        self.displays.feed(line)
        if status == 'display_success':
            matched = [d for d in self.displays.displays if
                       (d['pid'],d['ad_type'],d['ad_unit_id'],d['session_id']) == key]
            if matched:
                self.anchors[key] = self.clock()
                self.active[pid] = key
                # One replay can encounter child processes, but cannot grow
                # an unbounded map from noisy logs.
                if len(self.anchors) > 32:
                    oldest = next(iter(self.anchors))
                    self.anchors.pop(oldest)
                    self.close_errors.pop(oldest, None)
                    if self.active.get(oldest[0]) == oldest:
                        self.active.pop(oldest[0], None)
        elif status == 'closed' and self.active.get(pid) == key:
            self.active.pop(pid, None)
        self.progress = dict(list(self.progress.items())[-32:])

    def entry_triggered(self):
        # A real UI recovery action deserves its own request observation time.
        self.recovery_at = self.clock()

    def diagnostics(self):
        rows = []
        for key, errors in self.close_errors.items():
            if key not in self.anchors or not errors:
                continue
            rows.append({'pid':key[0], 'ad_type':key[1], 'http_statuses':sorted({e['code'] for e in errors}),
                         'error_count':len(errors),
                         'error_span_seconds':round(errors[-1]['at'] - errors[0]['at'], 1),
                         'source':'close_coordinate_http_response_during_complete_display'})
        return rows[-4:]

    def candidate(self, states, elapsed, *, has_in_flight=False):
        """Only a real displayed format plus an entirely unrequested format."""
        if has_in_flight or len(self.expectation.required_types) != 2:
            return None
        shown = [k for k in self.expectation.required_types if states[k].displayed]
        missing = [k for k in self.expectation.required_types if not states[k].displayed]
        if len(shown) != 1 or len(missing) != 1 or states[missing[0]].request_observed:
            return None
        now = self.clock()
        for key, displayed_at in reversed(list(self.anchors.items())):
            pid, kind, _, _ = key
            if kind != shown[0]:
                continue
            idle = now - max(displayed_at, self.progress.get(pid, displayed_at), self.recovery_at)
            errors = self.close_errors.get(key, []) if self.active.get(pid) == key else []
            service_failed = (len(errors) >= SERVICE_MIN_ERRORS
                              and errors[-1]['at'] - errors[0]['at'] >= SERVICE_ERROR_SPAN_SECONDS)
            minimum, quiet = ((SERVICE_MIN_OBSERVATION_SECONDS, SERVICE_IDLE_SECONDS) if service_failed
                              else (MIN_OBSERVATION_SECONDS, IDLE_AFTER_DISPLAY_SECONDS))
            if elapsed >= minimum and idle >= quiet:
                return {'pid':pid, 'verified_format':shown[0], 'unrequested_format':missing[0],
                        'reason':'repeated_close_service_errors' if service_failed else 'single_format_no_new_request',
                        'observed_seconds':round(elapsed,1), 'idle_seconds':round(idle,1),
                        'minimum_observation_seconds':minimum, 'minimum_idle_seconds':quiet,
                        'close_service_error_count':len(errors)}
        return None
