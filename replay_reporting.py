"""Bounded display observations and timing summaries; never a replay verdict."""
from collections import OrderedDict, deque
from copy import deepcopy
import math
import re

from mediation_events import parse_mediation_event

HEADER = re.compile(r'^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+\d+\s+[VDIWEF]\s')


class DisplayObservations:
    """Record complete same-PID/session display chains in this UID capture.

    A capture beginning with an old display_success alone records nothing.
    The archive owns package/device attribution; callers freeze a copy before
    formal replay, so future rounds never mutate this earlier evidence.
    """
    def __init__(self):
        self.attempts = OrderedDict()
        self.displays = deque(maxlen=64)

    def feed(self, line):
        if 'ZGSDK.mediationEvent:' not in line:
            return
        header = HEADER.match(line)
        event = parse_mediation_event(line)
        if not header or not event:
            return
        unit, sid = event.get('adUnitId'), event.get('session_id')
        kind = {'interstitial':'interstitial', 'reward':'rewarded', 'rewarded':'rewarded'}.get(event.get('adType'))
        platform = str(event.get('platform') or '').lower().replace('_', '')
        platform = {'applovin':'max', 'iron':'ironsource', 'level':'levelplay', 'anythink':'topon'}.get(platform, platform)
        if not unit or not sid or not kind or platform not in {'admob','max','ironsource','levelplay','topon','tradplus','fyber'}:
            return
        key = (header[2], platform, kind, unit, sid)
        status = event.get('status')
        if status == 'load_start':
            self.attempts.pop(key, None)
            self.attempts[key] = status
            while len(self.attempts) > 256:
                self.attempts.popitem(last=False)
            return
        previous = self.attempts.get(key)
        expected = {'load_start':'load_success','load_success':'display_start','display_start':'display_success'}
        if status != expected.get(previous):
            if status in {'load_failed','display_failed','mediation_call_failed','closed'}:
                self.attempts.pop(key,None)
            return
        self.attempts[key] = status
        if status == 'display_success':
            self.displays.append({'timestamp':header[1], 'pid':header[2], 'platform':platform,
                                  'ad_type':kind, 'ad_unit_id':unit, 'session_id':sid,
                                  'evidence':'complete SDK load/display callback chain'})
            self.attempts.pop(key,None)

    def snapshot(self):
        return deepcopy(list(self.displays))


def prior_display_matches(rows, fields):
    """Only earlier observations matching current configured platform and IDs."""
    verdict = str(fields.get('最终判断') or '').lower()
    platform = next((name for name in ('tradplus','levelplay','ironsource','admob','topon','max','fyber')
                     if name in verdict), '')
    if not platform and 'applovin' in verdict:
        platform = 'max'
    if not platform:
        return []
    allowed = {kind:set(re.split(r'[,，\s]+',str(fields.get(field) or '')))
               for kind,field in [('interstitial','插屏聚合id'),('rewarded','激励视频聚合id')]}
    return [deepcopy(row) for row in rows[-64:] if isinstance(row,dict)
            and row.get('platform') == platform
            and row.get('ad_unit_id') in allowed.get(row.get('ad_type'),set())][:16]


def _seconds(value):
    try:
        number = float(value)
        return round(number,3) if math.isfinite(number) and number >= 0 else None
    except (TypeError,ValueError):
        return None


def replay_timing_lines(result):
    timing = result.get('replay_timing') or {}
    total = _seconds(timing.get('total_elapsed_seconds'))
    if total is None:
        legacy = _seconds(result.get('elapsed_seconds'))
        return [f'本轮监听时间：{legacy} 秒'] if legacy is not None else []
    rows = [f'回放累计耗时：{total} 秒（含各轮启动、监听及轮间操作）']
    for item in (timing.get('rounds') or [])[:3]:
        execution = _seconds(item.get('execution_seconds'))
        listening = _seconds(item.get('listen_seconds'))
        detail=[]
        if execution is not None: detail.append(f'执行 {execution} 秒')
        if listening is not None: detail.append(f'监听 {listening} 秒')
        rows.append(f"第 {item.get('round', '?')} 轮：" + '，'.join(detail) + f"；{item.get('code') or '结果未记录'}")
    return rows


def prior_display_lines(result):
    rows = result.get('prior_display_evidence') or []
    if not rows:
        return []
    lines=['阶段补充：正式回放开始前已采集到目标广告展示回调；不计入本次正式回放通过判定。']
    for row in rows[:16]:
        label={'interstitial':'插屏','rewarded':'激励视频'}.get(row.get('ad_type'),'广告')
        lines.append(f"- {row.get('timestamp','')}，PID {row.get('pid','')}，{label}，ID {row.get('ad_unit_id','')}")
    return lines
