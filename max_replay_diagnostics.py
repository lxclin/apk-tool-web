"""MAX load ownership observations, deliberately independent of replay verdicts.

The caller supplies only the current target UID/round stream. Native listeners
prove an SDK load, not that the injected plugin received or displayed that ad.
"""
from collections import OrderedDict
from copy import deepcopy
from datetime import time
import re
from time import monotonic

from mediation_events import parse_mediation_event
from replay_callbacks import parse_unified_callback

NATIVE_LOADED_CALLBACK_TIMEOUT = 'native_loaded_plugin_callback_timeout'
_LOAD_TIMEOUT = re.compile(r'\b(?:timed?\s*out|timeout)\b', re.I)
_HEADER = re.compile(r'^((?:\d{4}-)?\d{2}-\d{2}\s+\S+)\s+(\d+)\s+\d+\s+[VDIWEF]\s+(\S+)\s*:\s*(.*)$')
_LOADED = re.compile(
    r'\[(MaxRewardedAd|MaxInterstitialAd)\] MaxAdListener\.onAdLoaded\('
    r'ad=MediatedAd\{([^{}\r\n]*)\}\), listener=([\w.$]+@[0-9a-fA-F]+)')
_OBJECT = re.compile(
    r'ZGSDK\.Max: (showInterAd maxIntAd|showRewardAd maxRewardedAd) = '
    r'MaxInterstitialAdMulti\{mInterstitialAd=(MaxInterstitialAd|MaxRewardedAd)\{'
    r"adUnitId='([0-9a-fA-F]{16})', adListener=([^,{}\s]+), "
    r'revenueListener=[^{}\r\n]*, isReady=(true|false)\}\}')
_DEBUGGER_BLOCK = re.compile(
    r'ZGSDK\.scheduledAds: start task failed: currentActivity is ad activity: '
    r'(com\.applovin\.mediation\.MaxDebuggerActivity)@([0-9a-fA-F]+)')
_ACTIVITY_CHANGE = re.compile(r'ZGSDK\.actMonitor: onActivity(Resumed|Paused|Stopped):([\w.$]+)@([0-9a-fA-F]+)')
MAX_DEBUGGER_ACTIVITY = 'com.applovin.mediation.MaxDebuggerActivity'


def _clock_seconds(stamp):
    clock = time.fromisoformat(stamp.split()[-1])
    return clock.hour * 3600 + clock.minute * 60 + clock.second + clock.microsecond / 1e6


class MaxReplayDiagnostics:
    def __init__(self, expectation):
        self.expectation = expectation
        self.rows = OrderedDict()
        self.scheduler_blocks = OrderedDict()
        self._debugger_blocks = OrderedDict()
        self._debugger_resumed = OrderedDict()

    def debugger_block_candidate(self):
        if self._debugger_blocks:
            pid = next(reversed(self._debugger_blocks))
            if self._debugger_blocks[pid][2] and monotonic() - self._debugger_blocks[pid][3] <= 10:
                return pid
        return ''

    def feed(self, line):
        if self.expectation.platform_log_token != 'max':
            return
        header = _HEADER.fullmatch(str(line).strip())
        if not header:
            return
        at, pid, tag, body = header.groups()
        event = None
        native = False
        listener = ''
        plugin_object = None
        if tag == 'AppLovinSdk' and (match := _LOADED.fullmatch(body)):
            fields = {}
            for pair in match[2].split(', '):
                key, sep, value = pair.partition('=')
                if not sep or key in fields:
                    return
                fields[key] = value
            kind = {'MaxRewardedAd': ('REWARDED', 'rewarded'),
                    'MaxInterstitialAd': ('INTER', 'interstitial')}[match[1]]
            if fields.get('format') != kind[0]:
                return
            event = {'adType': kind[1], 'adUnitId': fields.get('adUnitId'), 'status': 'load_success'}
            native, listener = True, match[3]
        elif tag in {'[ZG:D]', '[ZG:I]', '[ZG:W]', '[ZG:E]'}:
            if match := _DEBUGGER_BLOCK.fullmatch(body):
                row = self.scheduler_blocks.setdefault(pid, {'pid': pid, 'count': 0, 'first_at': at,
                    'activity': MAX_DEBUGGER_ACTIVITY})
                row.update(count=row['count'] + 1, last_at=at)
                self.scheduler_blocks.move_to_end(pid)
                while len(self.scheduler_blocks) > 8:
                    self.scheduler_blocks.popitem(last=False)
                try:
                    stamp = _clock_seconds(at)
                except ValueError:
                    return
                previous = self._debugger_blocks.get(pid)
                if not previous or stamp != previous[1] or match[2] != previous[0]:
                    confirmed = bool(previous and previous[0] == match[2]
                                     and 0 < (stamp - previous[1]) % 86400 <= 10)
                    resumed = self._debugger_resumed.get(pid)
                    confirmed = confirmed or bool(resumed and resumed[0] == match[2]
                                                  and 0 <= (stamp - resumed[1]) % 86400 <= 60)
                    self._debugger_blocks[pid] = (match[2], stamp, confirmed, monotonic())
                    self._debugger_blocks.move_to_end(pid)
                    while len(self._debugger_blocks) > 8:
                        self._debugger_blocks.popitem(last=False)
                return
            if activity_change := _ACTIVITY_CHANGE.match(body):
                state, activity, instance = activity_change.groups()
                if state == 'Resumed' and activity == MAX_DEBUGGER_ACTIVITY:
                    try:
                        self._debugger_resumed[pid] = (instance, _clock_seconds(at))
                    except ValueError:
                        return
                    self._debugger_resumed.move_to_end(pid)
                    while len(self._debugger_resumed) > 8:
                        self._debugger_resumed.popitem(last=False)
                elif state == 'Resumed' or activity == MAX_DEBUGGER_ACTIVITY:
                    self._debugger_blocks.pop(pid, None)
                    self._debugger_resumed.pop(pid, None)
            if match := _OBJECT.fullmatch(body):
                kind = 'interstitial' if match[1] == 'showInterAd maxIntAd' else 'rewarded'
                if match[2] != ('MaxInterstitialAd' if kind == 'interstitial' else 'MaxRewardedAd'):
                    return
                event = {'adType': kind, 'adUnitId': match[3], 'status': 'object_snapshot'}
                plugin_object = {'listener': match[4], 'is_ready': match[5] == 'true'}
            else:
                event = parse_mediation_event(line) or parse_unified_callback(line)
                if not event or str(event.get('platform', '')).upper() not in {'MAX', 'APPLOVIN'}:
                    return
                if event.get('status') in {'load_start', 'load_failed', 'display_start',
                                          'display_success', 'display_failed'}:
                    self._debugger_blocks.pop(pid, None)
        if not event:
            return
        kind = 'rewarded' if event.get('adType') in {'reward', 'rewarded'} else event.get('adType')
        unit = event.get('adUnitId')
        if kind not in self.expectation.required_types or unit not in self.expectation.ids_for(kind):
            return
        status = event.get('status')
        field = ('sdk_load_success' if native else {
            'load_start': 'plugin_load_start', 'load_success': 'plugin_load_success',
            'load_failed': 'plugin_load_failed', 'display_start': 'plugin_display_start',
            'display_success': 'plugin_display_success',
            'object_snapshot': 'plugin_object',
        }.get(status))
        if not field:
            return
        key = (pid, kind, unit)
        row = self.rows.setdefault(key, {'pid': pid, 'ad_type': kind, 'ad_unit_id': unit})
        session = event.get('session_id')
        if status == 'load_start':
            if session and session == row.get('_load_session') and at == row['plugin_load_start']['at']:
                return
            row['_load_overlapped'] = bool(row.get('_load_pending'))
            row['_load_pending'] = bool(session)
            for old in ('sdk_load_success', 'plugin_load_success', 'plugin_load_failed',
                        'plugin_display_start', 'plugin_display_success', 'load_callback_diagnosis'):
                row.pop(old, None)
            row['_load_session'] = session
        row[field] = {'at': at, 'source': 'MAX native listener' if native else 'plugin callback'}
        if native:
            row[field]['listener'] = listener
        if plugin_object is not None:
            row[field].update(plugin_object)
            row[field]['source'] = 'plugin object snapshot'
        self.rows.move_to_end(key)
        while len(self.rows) > 16:
            self.rows.popitem(last=False)
        if field in {'plugin_load_success', 'plugin_load_failed', 'plugin_display_start', 'plugin_display_success'}:
            row.pop('load_callback_diagnosis', None)
            if session and session == row.get('_load_session'):
                row['_load_pending'] = False
        if (field == 'plugin_load_failed' and session and session == row.get('_load_session')
                and not row.get('_load_overlapped')
                and _LOAD_TIMEOUT.search(str(event.get('errorMessage') or ''))
                and not any(row.get(item) for item in ('plugin_load_success', 'plugin_display_start', 'plugin_display_success'))
                and row['plugin_load_start']['at'] <= row.get('sdk_load_success', {}).get('at', '') <= at):
            row['load_callback_diagnosis'] = NATIVE_LOADED_CALLBACK_TIMEOUT
            return NATIVE_LOADED_CALLBACK_TIMEOUT

    def snapshot(self):
        return deepcopy([{key: value for key, value in row.items() if not key.startswith('_')}
                         for row in self.rows.values()])


def max_load_diagnostic_lines(rows, blocks=None):
    lines = []
    for row in rows or []:
        obj = row.get('plugin_object') or {}
        if obj.get('listener') == 'null':
            lines.append(f"MAX监听器诊断：PID {row['pid']}，广告位 {row['ad_unit_id']}，"
                         f"插件对象在 {obj['at']} 打印 adListener=null；需检查监听器注册及后续覆盖，"
                         '该快照不能证明后续始终为空。')
        if not row.get('sdk_load_success') or row.get('plugin_display_success'):
            continue
        label = '插屏' if row['ad_type'] == 'interstitial' else '激励视频'
        state = ('已观察到插件加载成功，未确认展示' if row.get('plugin_load_success') else
                 '未观察到插件加载成功回调，需核对广告对象、监听器及展示触发')
        if row.get('load_callback_diagnosis') == NATIVE_LOADED_CALLBACK_TIMEOUT:
            state = '同一广告请求的回放插件等待加载成功回调超时，未确认展示'
        lines.append(f"MAX加载诊断：{label} {row['ad_unit_id']}，PID {row['pid']}，"
                     f"SDK加载成功（{row['sdk_load_success']['at']}）；{state}。加载不计为展示成功。")
    for row in blocks or []:
        lines.append(f"MAX调度阻挡：PID {row['pid']} 在 {row['first_at']} 至 {row['last_at']} "
                     f"共 {row['count']} 次因 MaxDebuggerActivity 页面停止广告触发；"
                     '需检查调试页的打开、退出及广告页面分类。')
    return lines
