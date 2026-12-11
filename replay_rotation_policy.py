"""Shared wall-time budget for a single candidate-replay pass, not a verdict."""
from contextlib import contextmanager
from contextvars import ContextVar
from automation_timing import ElapsedBudget

TOTAL_SECONDS = 360
MAX_ROUNDS = 3
MULTI_ID_ROUND_SECONDS = 120
# A fresh process needs startup, its first scheduled trigger and time to
# observe a request. This admission threshold never truncates a live request.
STARTUP_RESERVE_SECONDS = 15
REQUEST_OBSERVATION_SECONDS = 15
DEFAULT_FIRST_TRIGGER_SECONDS = 15
BUDGET_REVIEW = 'REPLAY_BUDGET_REVIEW'
ROTATION_REVIEW = 'REPLAY_ROTATION_REVIEW'
REVIEW_CODES = frozenset({BUDGET_REVIEW, ROTATION_REVIEW})
_active = ContextVar('replay_rotation_budget', default=None)


def current_budget():
    return _active.get()


def minimum_start_budget(result=None, pending=()):
    import math
    timing = (result or {}).get('replay_startup_timing') or {}
    delays = timing.get('first_trigger_seconds_by_type') or {}
    values = [delays.get(kind, DEFAULT_FIRST_TRIGGER_SECONDS) for kind in pending]
    valid = [v if isinstance(v, (int, float)) and not isinstance(v, bool)
             and math.isfinite(v) and v >= 0 else DEFAULT_FIRST_TRIGGER_SECONDS for v in values]
    # One verified format is sufficient under the existing acceptance rule.
    delay = min(valid) if valid else DEFAULT_FIRST_TRIGGER_SECONDS
    return STARTUP_RESERVE_SECONDS + max(DEFAULT_FIRST_TRIGGER_SECONDS, delay) + REQUEST_OBSERVATION_SECONDS


@contextmanager
def rotation_budget(*, paused=lambda: 0):
    parent = current_budget()
    timer = parent or ElapsedBudget(TOTAL_SECONDS, paused=paused)
    token = _active.set(timer)
    try:
        yield timer
    finally:
        _active.reset(token)


def failure_kind(state):
    """Prefer the final target-unit callback; don't classify an ongoing retry."""
    if (state.get('displayed') or state.get('request_in_flight')
            or state.get('last_request_status') in {'load_start', 'load_success', 'display_start', 'display_success'}):
        return ''
    code = str(state.get('last_failure_code', ''))
    message = str(state.get('last_failure_reason', '')).strip().casefold().rstrip('.')
    if state.get('last_failure_platform') == 'admob' and code == '0' and message == 'internal error':
        return 'internal'
    if (state.get('last_failure_platform') == 'admob' and code == '3'
            and (not message or 'no fill' in message or 'no ads meet ecpm floor' in message
                 or message == '未满足 ecpm 底价')):
        return 'no_fill'
    if state.get('last_failure_platform') == 'admob' and code:
        return ''
    # Keep the existing standardized error representation usable by MAX and
    # other platforms; only target-unit errors are stored here by the evaluator.
    if any('no fill' in str(e).casefold() for e in state.get('errors', [])):
        return 'no_fill'
    return ''


def prioritize_loaded_candidates(ids, kind, platform, lines):
    """Reorder existing candidates only, using the current detector PID."""
    import re
    from mediation_events import parse_mediation_event
    from max_log_events import parse_max_log_event, parse_unity_max_event
    from replay_callbacks import parse_unified_callback
    owner = re.compile(r'^\d{2}-\d{2}\s+\S+\s+(\d+)\s+\d+\s+[VDIWEF]\s')
    anchors = [m[1] for line in lines if 'ZGSDK.AutoDetector:' in line and (m := owner.match(line))]
    if not anchors:
        return ids
    ranks = {}
    for line in sorted(lines, key=lambda line: line[:18]):
        pid = owner.match(line)
        if not pid or pid[1] != anchors[-1]:
            continue
        event = parse_mediation_event(line) or parse_unified_callback(line) or parse_max_log_event(line) or parse_unity_max_event(line)
        if not event:
            continue
        event_platform = str(event.get('platform') or '').casefold().replace('_', '')
        compatible = {platform}
        if platform in {'iron', 'level'}:
            compatible = {'ironsource', 'levelplay'}
        if platform == 'max': compatible.add('applovin')
        if event_platform not in compatible:
            continue
        event_kind = 'rewarded' if event.get('adType') in {'reward', 'rewarded'} else event.get('adType')
        unit = event.get('adUnitId')
        if event_kind != kind or unit not in ids:
            continue
        status = event.get('status')
        if status == 'display_success':
            ranks[unit] = 0
        elif ranks.get(unit) != 0:
            if status == 'load_success': ranks[unit] = 1
            elif status in {'load_failed', 'display_failed', 'mediation_call_failed'}: ranks[unit] = 2
    return tuple(sorted(ids, key=lambda unit: ranks.get(unit, 2)))
