"""Elapsed budgets and non-sensitive stage timing for automation workers."""
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from automation_errors import ART_RUNTIME_REVIEW_CODE

DETECTION_REVIEW_CODES = frozenset({'DETECTION_REPORT_INCOMPLETE', 'DETECTION_STAGE_TIMEOUT', 'DETECTION_LOG_INCOMPLETE', 'DETECTION_SUPPLEMENT_FAILED', 'DETECTION_SDK_ENVIRONMENT_REVIEW', 'GOOGLE_LOGIN_REVIEW',
                                  'INJECTION_NETWORK_REVIEW', 'APP_LAUNCH_ENTRY_REVIEW', 'DETECTION_RETRY_CHANGED',
                                  ART_RUNTIME_REVIEW_CODE})
_operation_budget = ContextVar('apk_tool_operation_budget', default=None)


class ElapsedBudget:
    def __init__(self, seconds, *, clock=time.monotonic, wall_clock=time.time, paused=lambda: 0):
        self.limit = max(0, float(seconds))
        self.clock, self.wall_clock, self.paused = clock, wall_clock, paused
        self.started, self.wall_started, self.pause_started = clock(), wall_clock(), paused()
        self.scheduled = 0

    @property
    def elapsed(self):
        # Wall time also observes sleep on systems whose monotonic clock stops.
        actual = max(0, self.clock() - self.started, self.wall_clock() - self.wall_started)
        active = max(0, actual - max(0, self.paused() - self.pause_started))
        return max(self.scheduled, active)

    @property
    def remaining(self):
        return max(0, self.limit - self.elapsed)

    def slept(self, seconds):
        # Keeps injected no-op sleeps deterministic while including real I/O.
        self.scheduled = self.elapsed + max(0, seconds)

    def snapshot(self):
        return {'budget_seconds': self.limit, 'elapsed_seconds': round(self.elapsed, 3)}


class StageTimeline:
    def __init__(self, *, clock=time.monotonic, wall_clock=time.time):
        self.clock, self.wall_clock = clock, wall_clock
        self._lock = threading.RLock()
        self.started, self.wall_started = clock(), wall_clock()
        self.phase_started, self.phase_wall_started = self.started, self.wall_started
        self.phase = '准备任务'
        self.pause_started = None
        self.pause_total = 0
        self.phase_pause_base = 0

    def paused_seconds(self):
        with self._lock:
            ongoing = (max(0, self.wall_clock() - self.pause_started[1],
                           self.clock() - self.pause_started[0]) if self.pause_started else 0)
            return self.pause_total + ongoing

    def pause(self):
        with self._lock:
            if self.pause_started is None:
                self.pause_started = (self.clock(), self.wall_clock())

    def resume(self):
        with self._lock:
            if self.pause_started is not None:
                self.pause_total = self.paused_seconds()
                self.pause_started = None

    def snapshot(self):
        with self._lock:
            mono, wall = self.clock(), self.wall_clock()
            paused = self.paused_seconds()
            elapsed = max(0, mono - self.started, wall - self.wall_started)
            phase_elapsed = max(0, mono - self.phase_started, wall - self.phase_wall_started)
            return {'phase': self.phase, 'wall_seconds': round(elapsed, 3),
                    'active_seconds': round(max(0, elapsed - paused), 3),
                    'paused_seconds': round(paused, 3),
                    'phase_active_seconds': round(max(0, phase_elapsed - (paused - self.phase_pause_base)), 3),
                    'wall_monotonic_gap_seconds': round(max(0, (wall - self.wall_started) - (mono - self.started)), 3)}

    def transition(self, stage):
        # Countdown/progress messages share a phase instead of flooding reports.
        phase = re.split(r'[:：（(]', str(stage), maxsplit=1)[0].strip()[:80]
        with self._lock:
            if not phase or phase == self.phase:
                return None
            previous = self.snapshot()
            self.phase = phase
            self.phase_started, self.phase_wall_started = self.clock(), self.wall_clock()
            self.phase_pause_base = self.paused_seconds()
            return previous


def detection_review(fields, code, message, *, timing=None):
    fields = dict(fields or {})
    fields['_detection_environment_review'] = True
    fields['_detection_environment_code'] = code
    fields['_detection_environment_message'] = message
    if timing:
        fields['_detection_timing'] = timing
    return {'ok': False, 'code': code, 'message': message, 'fields': fields}


@contextmanager
def operation_budget(seconds, *, reuse_parent=False):
    parent = _operation_budget.get()
    if reuse_parent and parent is not None and parent.remaining <= seconds:
        yield parent
        return
    timer = ElapsedBudget(min(seconds, parent.remaining) if parent else seconds)
    token = _operation_budget.set(timer)
    try:
        yield timer
    finally:
        _operation_budget.reset(token)


def operation_timeout(seconds):
    import subprocess
    budget = _operation_budget.get()
    if budget is None:
        return seconds
    remaining = budget.remaining
    if remaining <= 0:
        raise subprocess.TimeoutExpired('页面预检总时间预算', budget.limit)
    return min(seconds, remaining)


def precheck_timeout_result(package, timer):
    return {'code': 'UNKNOWN', 'title': '页面预检超时',
            'detail': '页面预检总时间预算已用尽，待人工复检',
            'continue_adaptation': None, 'page_ready': False, 'evidence': [],
            'visible_texts': [], 'package_name': package, 'source': '',
            'precheck_timed_out': True, 'stage_timing': timer.snapshot()}
