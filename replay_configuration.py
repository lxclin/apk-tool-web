"""Observe fresh scheduler configuration drift; never adopt or submit new IDs."""
import json
import re
import math

from mediation_events import parse_mediation_event
from ad_unit_validation import normalize_ad_unit_id

CODE = 'REPLAY_CONFIGURATION_CHANGED'
_HEADER = re.compile(r'^\d{2}-\d{2}\s+\S+\s+(\d+)\s+\d+\s+[VDIWEF]\s')


class ReplayConfiguration:
    def __init__(self, expectation):
        self.expectation = expectation
        self.configs = {}
        self.requests = {}
        self.delays = {}

    def observe(self, line):
        header = _HEADER.match(line)
        if not header or any(x in line for x in ('ZGSDK.Auto', 'ZGSDK.mDetector')):
            return
        pid = header[1]
        marker = 'ZGSDK.http: onSuccess: '
        if marker in line:
            raw = line.split(marker, 1)[1]
            if len(raw) > 128 * 1024:
                return
            try:
                payload = json.loads(raw)
            except (ValueError, TypeError, RecursionError):
                # A truncated response is diagnostic evidence only. Never
                # conclude an expected ID is absent from its missing tail.
                return
            data = payload.get('data') if isinstance(payload, dict) else None
            if (not isinstance(data, dict) or payload.get('message') != 'ok'
                    or data.get('mediation_platform') != self.expectation.platform_log_token
                    or not isinstance(data.get('ad_units'), list)):
                return
            units = {kind: set() for kind in self.expectation.required_types}
            delays = {}
            for item in data['ad_units']:
                if not isinstance(item, dict):
                    return
                if not isinstance(item.get('ad_type'), str) or not isinstance(item.get('id'), str):
                    return
                kind = {'reward': 'rewarded', 'rewarded': 'rewarded',
                        'interstitial': 'interstitial'}.get(item['ad_type'])
                unit = normalize_ad_unit_id(item['id'])
                if kind in units and unit:
                    units[kind].add(unit)
                    delay = item.get('delayMillis')
                    if (unit in self.expectation.ids_for(kind) and isinstance(delay, (int, float))
                            and not isinstance(delay, bool) and math.isfinite(delay) and delay >= 0):
                        delays[kind] = min(delays.get(kind, float('inf')), delay / 1000)
            self.configs[pid] = units
            self.configs = dict(list(self.configs.items())[-8:])
            self.delays[pid] = delays
            self.delays = dict(list(self.delays.items())[-8:])
        event = parse_mediation_event(line)
        if not event or event.get('status') != 'load_start':
            return
        platform = str(event.get('platform') or '').lower()
        platform = {'applovin': 'max', 'level_play': 'levelplay', 'iron_source': 'ironsource'}.get(platform, platform)
        kind = {'reward': 'rewarded', 'rewarded': 'rewarded', 'interstitial': 'interstitial'}.get(event.get('adType'))
        unit = event.get('adUnitId')
        if (platform == self.expectation.platform_log_token and kind in self.expectation.required_types
                and isinstance(unit, str) and unit not in self.expectation.ids_for(kind)):
            self.requests[(pid, kind)] = unit
            self.requests = dict(list(self.requests.items())[-16:])

    def with_startup_timing(self, result, main_pid):
        delays = self.delays.get(str(main_pid))
        if not delays:
            return result
        return dict(result, replay_startup_timing={
            'pid': str(main_pid), 'source': 'current_process_scheduler_config',
            'first_trigger_seconds_by_type': dict(delays)})

    def mismatch(self, result, main_pid, *, complete_only=False):
        """Caller pins main_pid to the current target process on the bound device.

        Complete config plus a same-process request can stop early. Without a
        complete config, annotate only the eventual missing-request outcome.
        A matching display always takes precedence over other rotated units.
        """
        if not main_pid or not str(main_pid).isdigit():
            return result
        differences = []
        for kind in self.expectation.required_types:
            state = result.get(kind) or {}
            if state.get('displayed') or state.get('request_observed'):
                continue
            actual = self.requests.get((str(main_pid), kind))
            configured = self.configs.get(str(main_pid), {}).get(kind)
            complete = bool(configured and actual in configured
                            and configured.isdisjoint(self.expectation.ids_for(kind)))
            if actual and (complete or not complete_only):
                differences.append({'ad_type': kind, 'expected_ids': list(self.expectation.ids_for(kind)),
                    'requested_id': actual, 'configured_ids': sorted(configured) if configured else [],
                    'complete_config': complete, 'pid': str(main_pid)})
        if not differences:
            return result
        return dict(result, ok=False, code=CODE,
            message='本轮实际请求的广告位与监听参数不一致；请重新提取并校对后台参数后回放，本次不判定广告未触发或适配失败',
            configuration_mismatch=differences)
