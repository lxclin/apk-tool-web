"""Keep per-call detection evidence separate from current submission fields.

History is never a parameter fallback. A fresh detector process must confirm
its own values; older typed parameters remain inspectable without being copied
into the current platform, SDK keys, AF key or ad-unit fields.
"""
from copy import deepcopy
from datetime import datetime
from functools import wraps
import re

REVIEW_CODE = 'DETECTION_RETRY_CHANGED'
IDS = ('插屏聚合id', '激励视频聚合id')
PARAMETERS = ('最终判断', '初始Activity', '应用类型', *IDS, '归因平台', 'af_key',
              'AppLovin SDK Key', 'LevelPlay SDK Key', 'IronSource SDK Key',
              'AdMob SDK Key', 'TradPlus APP ID', 'TradPlus SDK版本')
MAX_SNAPSHOTS = 24


def platform(value):
    text = str(value or '').strip()
    if any(s in text for s in ('未检测', '未识别', '待确认', '候选', '推断', '疑似', '待验证')):
        return ''
    for name, pattern in (
        ('MAX', r'^(?:MAX|AppLovin(?:\s+MAX)?)\s*聚合'),
        ('LevelPlay', r'^(?:LevelPlay|IronSource)\s*聚合'),
        ('TopOn', r'^(?:TopOn|ThinkUp|AnyThink)\s*聚合'),
        ('AdMob', r'^AdMob\s*聚合'), ('TradPlus', r'^TradPlus\s*聚合'),
        ('Fyber', r'^(?:Fyber|Digital\s*Turbine)\s*聚合'),
    ):
        if re.match(pattern, text, re.I):
            return name
    return ''


def _snapshot(fields, package, attempt, source):
    if not isinstance(fields, dict):
        return None
    # Never recursively retain a caller's older execution/history or raw logs.
    params = {k: str(fields[k])[:8192] for k in PARAMETERS if fields.get(k)}
    sdks = [{'名称': str(s.get('名称') or '')[:80], 'key': str(s.get('key') or '')[:512]}
            for s in (fields.get('SDK列表') or [])[:32] if isinstance(s, dict)]
    if sdks:
        params['SDK列表'] = sdks
    pid = str(fields.get('_detector_pid') or '')
    owner = str(fields.get('_detector_package') or '')
    # These gates describe the observation, not a new way to approve its data.
    pending = any(v for k, v in fields.items() if str(k).endswith('_pending_validation'))
    complete = fields.get('_autodetector_report_complete') is True
    trustworthy = bool(complete and owner == package and pid.isdigit()
        and fields.get('ok', True) and platform(params.get('最终判断'))
        and not pending and not fields.get('_aggregation_evidence_conflict')
        and not fields.get('_runtime_code') and not fields.get('_foreground_review_required')
        and not fields.get('_detection_environment_review')
        and not fields.get('_aggregation_type_inferred') and not fields.get('_max_aggregation_type_inferred'))
    from adb_pusher import prioritized_ad_unit_ids
    units = {k: list(prioritized_ad_unit_ids(fields.get(k), fields.get('最终判断', ''), k))[:32]
             for k in IDS}
    if set(units[IDS[0]]) & set(units[IDS[1]]):
        trustworthy = False
    return {
        'attempt': attempt, 'package': owner or package, 'pid': pid,
        'observed_at': datetime.now().astimezone().isoformat(timespec='seconds'),
        'source': source, 'report_complete': complete, 'parameters': params,
        'ad_units': units, 'typed_report': trustworthy,
        'af_key_status': str(fields.get('_af_key_status') or ''),
        'ad_id_source': str(fields.get('广告ID识别来源') or 'detector_report')[:160],
    }


class DetectionHistory:
    def __init__(self, package):
        self.package, self.attempt = package, 1
        self.snapshots = []
        self.first_typed = None

    def observe(self, fields, source):
        row = _snapshot(fields, self.package, self.attempt, source)
        if row is None:
            return fields
        # Polling the identical snapshot doesn't grow the saved report.
        identity = lambda r: {k: v for k, v in r.items() if k not in {'source', 'observed_at'}}
        if not self.snapshots or identity(row) != identity(self.snapshots[-1]):
            self.snapshots.append(row)
            if len(self.snapshots) > MAX_SNAPSHOTS:
                del self.snapshots[1]
        if (self.first_typed is None and row['typed_report']
                and any(row['ad_units'].values())):
            self.first_typed = deepcopy(row)
        elif (self.first_typed and row['typed_report']
              and row['attempt'] == self.first_typed['attempt']
              and row['pid'] == self.first_typed['pid']
              and platform(row['parameters'].get('最终判断')) == platform(self.first_typed['parameters'].get('最终判断'))
              and all(set(self.first_typed['ad_units'][k]) <= set(row['ad_units'][k]) for k in IDS)):
            self.first_typed = deepcopy(row)
        return fields

    def finish(self, result):
        if not isinstance(result, dict) or not isinstance(result.get('fields'), dict):
            return result
        current = deepcopy(result['fields'])
        # An early retry crash can return first-round fields. Do not relabel
        # that old PID as a freshly observed second-round detector report.
        if not self.snapshots:
            self.observe(current, 'returned_result')
        current['_detection_round_history'] = deepcopy(self.snapshots)
        if self.first_typed and self.first_typed not in current['_detection_round_history']:
            current['_detection_round_history'].insert(0, deepcopy(self.first_typed))
        # These markers belong to this call only; a previous task cannot lend
        # a review decision or historical values to the next package.
        current.pop('_detection_retry_regression', None)
        earlier = self.first_typed
        if earlier and self.attempt > earlier['attempt']:
            from adb_pusher import prioritized_ad_unit_ids
            after = platform(current.get('最终判断'))
            lost = [k for k in IDS if earlier['ad_units'][k]
                    and not prioritized_ad_unit_ids(current.get(k), current.get('最终判断', ''), k)]
            changed = bool(after and after != platform(earlier['parameters'].get('最终判断')))
            if lost or changed:
                current['_detection_retry_regression'] = {
                    'earlier_attempt': earlier['attempt'], 'earlier_pid': earlier['pid'],
                    'current_attempt': self.attempt, 'current_pid': str(current.get('_detector_pid') or ''),
                    'lost_formats': lost, 'platform_changed': changed,
                    'earlier_platform': platform(earlier['parameters'].get('最终判断')),
                    'current_platform': after or '未确认',
                }
        result = dict(result, fields=current)
        code = str(result.get('code') or '')
        from automation_timing import DETECTION_REVIEW_CODES
        # Preserve cancellation, device/reader faults, crashes and blockers.
        protected = (code.startswith(('APP_', 'ADB_', 'DEVICE_', 'LOGCAT_', 'INJECTION_'))
                     or code in {'AUTOMATION_STOPPED', 'AGGREGATION_RESTART_FAILED', *DETECTION_REVIEW_CODES}
                     or current.get('_runtime_code') or current.get('_foreground_review_required')
                     or current.get('_network_blocking_dialog'))
        if current.get('_detection_retry_regression') and not protected:
            result.update(ok=False, code=REVIEW_CODE, message=review_message(current))
        return result


def review_message(fields):
    change = fields.get('_detection_retry_regression') or {}
    reasons = []
    if change.get('platform_changed'):
        reasons.append('主聚合由' + change['earlier_platform'] + '变为' + change['current_platform'])
    if change.get('lost_formats'):
        labels = {'插屏聚合id': '插屏ID', '激励视频聚合id': '激励ID'}
        reasons.append('首轮已取得的' + '、'.join(labels[k] for k in change['lost_formats']) + '在复检中未取得')
    return '复检结果变化：' + '；'.join(reasons) + '。已保留各轮参数，需人工检查；旧进程参数未自动提交'


def evidence_lines(fields, *, include_ids=True):
    """Display past parameters as explicitly historical, never SDK/AF keys."""
    launch_history = fields.get('_launch_detection_history') or []
    show_launch = bool(launch_history and (fields.get('_runtime_code') or not fields.get('ok', True)
                      or max((r.get('attempt', 0) for r in launch_history), default=0) > 1))
    history = [*(launch_history if show_launch else []), *(fields.get('_detection_round_history') or [])]
    if not fields.get('_detection_retry_regression') and not show_launch:
        return []
    lines = ['复检说明：' + review_message(fields)] if fields.get('_detection_retry_regression') else [
        '启动检测历史：已保留先前观测参数；不证明当前启动或回放成功，不自动回填。']
    seen = set()
    for row in history:
        if not row.get('typed_report') or not any((row.get('ad_units') or {}).values()):
            continue
        identity = (row['attempt'], row['pid'], str(row.get('parameters', {}).get('最终判断')),
                    tuple(tuple(row.get('ad_units', {}).get(k) or []) for k in IDS))
        if identity in seen:
            continue
        seen.add(identity)
        prefix = f"第{row['attempt']}轮历史候选（PID {row['pid']}，{row['observed_at']}）"
        lines.append(prefix + '：' + str(row.get('parameters', {}).get('最终判断') or ''))
        for key in IDS:
            units = row.get('ad_units', {}).get(key) or []
            if units:
                value = ', '.join(units) if include_ids else str(len(units)) + '个'
                lines.append('历史候选' + key + '（不自动回填）：' + value)
    return lines


def preserve_detection_history(function):
    """Observe every reader and retry exit without changing reader behaviour."""
    @wraps(function)
    def run(package_name, extract_fields, **options):
        history = DetectionHistory(package_name)
        def fresh(fields):
            if not isinstance(fields, dict):
                return fields
            fields = dict(fields)
            fields.pop('_detection_round_history', None)
            fields.pop('_detection_retry_regression', None)
            return fields
        options = dict(options)
        if options.get('first_fields') is not None:
            options['first_fields'] = fresh(options['first_fields'])
            history.observe(options['first_fields'], 'first_fields')
        def reader(callback, source):
            def read():
                return history.observe(fresh(callback()), source)
            return read
        for key in ('final_extract_fields', 'final_supplement_fields'):
            if options.get(key) is not None:
                options[key] = reader(options[key], key)
        restart = options.get('restart_app', function.__kwdefaults__['restart_app'])
        def restarting(package):
            result = restart(package)
            if result[0]:
                history.attempt += 1
            return result
        options['restart_app'] = restarting
        return history.finish(function(package_name, reader(extract_fields, 'extract_fields'), **options))
    return run
