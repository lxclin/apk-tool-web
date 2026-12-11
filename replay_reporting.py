"""Bounded display observations and timing summaries; never a replay verdict."""
from collections import OrderedDict, deque
from copy import deepcopy
import math
import re
from datetime import datetime

from mediation_events import parse_mediation_event
from max_replay_diagnostics import NATIVE_LOADED_CALLBACK_TIMEOUT
from replay_callbacks import parse_unified_callback

FULL_REPLAY_LABEL = '聚合回放全部通过'
PARTIAL_REPLAY_LABEL = '聚合回放部分通过'


def replay_success_label(result):
    return PARTIAL_REPLAY_LABEL if result.get('partial_success') else FULL_REPLAY_LABEL


def sdk_failure_message(value):
    """Keep a bounded, single-line SDK explanation suitable for reports."""
    from launch_diagnostics import safe_line
    if not isinstance(value, str):
        return ''
    return safe_line(re.sub(r'[\x00-\x1f\x7f]', ' ', value[:4096])).strip()


def replay_failure_detail(state):
    """Describe a final target failure, never a previous failure during retry."""
    if state.get('displayed') or state.get('request_in_flight') or state.get('last_request_status') in {
            'load_start', 'load_success', 'display_start', 'display_success'}:
        return ''
    if state.get('load_callback_diagnosis') == NATIVE_LOADED_CALLBACK_TIMEOUT:
        return 'MAX SDK 已加载，回放插件等待加载成功回调超时'
    reason = sdk_failure_message(state.get('last_failure_reason'))
    if not reason:
        return ''
    stage = {'load_failed': '加载失败', 'display_failed': '展示失败',
             'mediation_call_failed': '调用失败'}.get(state.get('last_failure_status'), '广告失败')
    platform = sdk_failure_message(state.get('last_failure_platform'))
    code = sdk_failure_message(str(state.get('last_failure_code') or ''))
    identity = ' '.join(s for s in (platform, 'code=' + code if code else '') if s)
    return f'{stage}（{identity + "：" if identity else ""}{reason}）'

HEADER = re.compile(r'^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+(\d+)\s+\d+\s+[VDIWEF]\s')


class DisplayObservations:
    """Record complete same-PID/session display chains in this UID capture.

    A capture beginning with an old display_success alone records nothing.
    The archive owns package/device attribution; callers freeze a copy before
    formal replay, so future rounds never mutate this earlier evidence.
    """
    def __init__(self, *, allow_loaded_anchor=False):
        self.attempts = OrderedDict()
        self.allow_loaded_anchor = allow_loaded_anchor
        self.displays = deque(maxlen=64)
        self._started = {}
        self._legacy = OrderedDict()

    def feed(self, line):
        if 'ZGSDK.mediationEvent:' not in line and 'unifiedAd =' not in line:
            return
        header = HEADER.match(line)
        callback = parse_unified_callback(line)
        if header and callback:
            # Older LevelPlay plugins lack session JSON. Require the typed
            # loaded and displayed objects to share an auction, PID and unit.
            auction = callback.get('auction_id') or callback.get('ad_id')
            if not auction:
                return
            key = (header[2], callback['platform'], callback['adType'], callback['adUnitId'], auction)
            if callback['status'] == 'load_success':
                self._legacy[key] = header[1]
                while len(self._legacy) > 256:
                    self._legacy.popitem(last=False)
            elif callback['status'] == 'display_success':
                start = self._legacy.pop(key, None)
                try:
                    seconds = (datetime.strptime('2000-'+header[1], '%Y-%m-%d %H:%M:%S.%f') - datetime.strptime('2000-'+start, '%Y-%m-%d %H:%M:%S.%f')).total_seconds()
                except (ValueError, TypeError):
                    return
                if not 0 <= seconds <= 120:
                    return
                platform = {'LEVEL_PLAY':'levelplay', 'IRON_SOURCE':'ironsource'}.get(callback['platform'], callback['platform'].lower())
                self.displays.append({'timestamp':header[1], 'started_at':start, 'pid':header[2],
                    'platform':platform, 'ad_type':'rewarded' if callback['adType'] == 'reward' else callback['adType'],
                    'ad_unit_id':callback['adUnitId'], 'session_id':auction,
                    'evidence':'same-auction typed load/display callback chain'})
            elif callback['status'] == 'closed':
                self._legacy.pop(key, None)
            return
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
            self._started[key] = header[1]
            while len(self.attempts) > 256:
                old, _ = self.attempts.popitem(last=False)
                self._started.pop(old, None)
            return
        previous = self.attempts.get(key)
        # A current-device manual check may begin after load_start rolled out
        # of logcat. Still require fresh same-session load_success, display_start
        # and display_success; an isolated historical display never qualifies.
        if self.allow_loaded_anchor and status == 'load_success' and previous is None:
            self.attempts[key] = status
            self._started[key] = header[1]
            while len(self.attempts) > 256:
                old, _ = self.attempts.popitem(last=False)
                self._started.pop(old, None)
            return
        expected = {'load_start':'load_success','load_success':'display_start','display_start':'display_success'}
        if status != expected.get(previous):
            if status in {'load_failed','display_failed','mediation_call_failed','closed'}:
                self.attempts.pop(key,None)
                self._started.pop(key,None)
            return
        self.attempts[key] = status
        if status == 'display_success':
            self.displays.append({'timestamp':header[1], 'started_at':self._started.pop(key, header[1]), 'pid':header[2], 'platform':platform,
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


def replay_progress_lines(result):
    """Explain a bounded observation and a service warning independently of success."""
    lines = []
    end = result.get('early_single_format_no_progress') or {}
    if end.get('current_main_pid_verified'):
        lines.append('本轮有界观察结束：已有一类广告真实展示，另一类持续未发起请求，仍未验证；保留当前参数')
    for row in (result.get('close_service_diagnostics') or [])[:4]:
        codes = ', '.join(str(c) for c in (row.get('http_statuses') or []) if isinstance(c,int) and 500 <= c < 600)
        if codes and row.get('error_count'):
            lines.append(f"关闭坐标接口告警：HTTP {codes}，同一已展示广告进程记录{row['error_count']}次；请检查插件请求和服务链路")
    return lines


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
