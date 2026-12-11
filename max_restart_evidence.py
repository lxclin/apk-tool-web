"""Propose MAX recovery only when a new process independently repeats evidence.

Older complete reports are a comparison baseline, never current parameters.
The caller must still verify the live device/UID/PID and resolve its launcher.
"""
from datetime import datetime
import re

from recognition_rules import AUTODETECTOR_ROUND_START

HEADER = re.compile(r'^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+\d+\s+[VDIWEF]\s')


def _stamp(line):
    match = HEADER.match(line)
    try:
        return datetime.strptime('2000-' + match[1], '%Y-%m-%d %H:%M:%S.%f') if match else None
    except ValueError:
        return None


def native_max_loads(current, *, require_both=True):
    """Read typed top-level MAX callbacks and reject competing SDK owners."""
    from mediation_events import parse_mediation_event

    loaded = {'interstitial': set(), 'rewarded': set()}
    proofs = []
    adapter_init = {}
    for line in current:
        event = parse_mediation_event(line)
        if (event and str(event.get('platform', '')).casefold() not in {'', 'max', 'applovin'}
                and event.get('status') in {'load_start', 'load_success', 'display_success', 'rewarded'}):
            return None
        header = HEADER.match(line)
        if not header or 'ZGSDK.' in line:
            continue
        body = line[header.end():].strip()
        provider = re.match(r'AppLovinSdk:.*(?:Mediation Provider:\s*|mediationProvider\s*=\s*)([\w-]+)', body, re.I)
        if (provider and provider[1].lower() != 'max'
                or re.match(r'AppLovinSdk:.*(?:non.max mediation|non.max environment)', body, re.I)):
            return None
        if not require_both and (adapter := re.match(
                r'AppLovinSdk:\s*\[IronSourceMediationAdapter\] Initializing IronSource SDK with app key: ([\w-]+)\.{3}$', body)):
            adapter_init[adapter[1]] = _stamp(line)
        if body.startswith('LevelPlaySDK:') and re.search(r'\binit\s*\(|LevelPlay\.init|\.loadAd\(', body):
            init = re.search(r'\bappkey\s*:\s*([\w-]+)', body, re.I)
            began = adapter_init.get(init[1]) if init else None
            stamp = _stamp(line)
            if (require_both or '.loadAd(' in body or not began or not stamp
                    or not 0 <= (stamp - began).total_seconds() <= 5):
                return None
        match = re.match(r'AppLovinSdk:\s*\[(MaxInterstitialAd|MaxRewardedAd)\] '
                         r'MaxAdListener\.onAdLoaded\(ad=MediatedAd\{([^{}]+)\}\), listener=', body)
        if not match:
            continue
        units = re.findall(r'\badUnitId=([0-9a-fA-F]{16})(?=,|\s|$)', match[2])
        kinds = re.findall(r'\bformat=(INTER|REWARDED)(?=,|\s|$)', match[2])
        kind, expected = ('interstitial', 'INTER') if match[1] == 'MaxInterstitialAd' else ('rewarded', 'REWARDED')
        if len(units) != 1 or kinds != [expected]:
            return None
        loaded[kind].add(units[0].lower())
        proofs.append(line)
    if (not any(loaded.values()) or require_both and not all(loaded.values())
            or loaded['interstitial'] & loaded['rewarded']):
        return None
    return loaded, proofs


def recover_incomplete_max(lines, fields):
    """Retain typed native request/load evidence without synthesizing a footer."""
    pid = fields.get('_detector_pid')
    if (not pid or fields.get('_autodetector_report_complete') is not False
            or fields.get('最终判断') or any(fields.get(flag) for flag in (
                '_runtime_code', '_aggregation_evidence_conflict', '_max_non_max_evidence',
                '_admob_provider_hint', '_host_admob_pending_validation', '_topon_init_call_detected',
                '_tradplus_explicit_pending_validation'))):
        return fields
    from max_log_events import parse_max_log_event
    from max_preferences import _existing_applovin_key
    current = [line for line in lines if (m := HEADER.match(line)) and m[2] == pid]
    providers = [(index, line) for index, line in enumerate(current) if re.fullmatch(
        r'.*\sAppLovinSdk:\s*Mediation Provider:\s*max\s*', line, re.I) and 'ZGSDK.' not in line]
    if len(providers) != 1:
        return fields
    provider_index, provider = providers[0]
    stamp = _stamp(provider)
    if not stamp:
        return fields
    same_init = [line for line in current[:provider_index] if line[:18] == provider[:18]]
    keys = {m[1] for line in same_init if (m := re.search(
        r'\sAppLovinSdk:\s*SDK Key:\s*([A-Za-z0-9_-]{86})\s*$', line))}
    if keys != {_existing_applovin_key(fields)} or not keys:
        return fields
    fresh = [line for line in current[provider_index:] if (t := _stamp(line))
             and 0 <= (t - stamp).total_seconds() <= 120]
    evidence = native_max_loads(fresh, require_both=False)
    if not evidence:
        return fields
    loaded, proofs = evidence
    proofs = set(proofs)
    confirmed = {'interstitial': set(), 'rewarded': set()}
    requested = set()
    for line in fresh:
        if 'AppLovinSdk:' not in line or 'ZGSDK.' in line:
            continue
        event = parse_max_log_event(line) if 'mediated_ad_requested' in line else None
        if event and event['status'] == 'load_start':
            requested.add(('interstitial' if event['adType'] == 'interstitial' else 'rewarded',
                           event['adUnitId'].lower()))
        if line in proofs:
            callback = re.search(r'\badUnitId=([0-9a-fA-F]{16})(?=,|\s|$)', line)
            if callback:
                unit = callback[1].lower()
                for kind, units in loaded.items():
                    if unit in units and (kind, unit) in requested:
                        confirmed[kind].add(unit)
    if not any(confirmed.values()):
        return fields
    for field, kind in (('插屏聚合id', 'interstitial'), ('激励视频聚合id', 'rewarded')):
        existing = set(re.split(r'[,，\s]+', str(fields.get(field) or '').lower())) - {''}
        if not existing <= confirmed[kind]:
            return fields
    return dict(fields, 最终判断='MAX聚合（本轮原生请求和加载确认）',
                插屏聚合id=', '.join(sorted(confirmed['interstitial'])),
                激励视频聚合id=', '.join(sorted(confirmed['rewarded'])),
                广告ID识别来源='max_incomplete_native_request_and_load',
                _max_incomplete_native_confirmed=True)


def propose_current_max(lines, fields):
    """Recognize native MAX in the current negative detector round."""
    pid = fields.get('_detector_pid')
    if (not pid or not fields.get('_detector_package') or not fields.get('_autodetector_report_complete')
            or fields.get('_autodetector_final_verdict') != '未检测到主要聚合平台'
            or fields.get('最终判断') != '未检测到主要聚合平台'
            or any(fields.get(k) for k in ('_runtime_code', '_aggregation_evidence_conflict',
                '_max_non_max_evidence', '_admob_provider_hint', '_topon_config_candidate',
                '_topon_init_call_detected', '_tradplus_explicit_pending_validation',
                '_host_admob_pending_validation'))):
        return None
    start = next((i for i in range(len(lines) - 1, -1, -1)
                  if AUTODETECTOR_ROUND_START.search(lines[i]) and (m := HEADER.match(lines[i])) and m[2] == pid), None)
    if start is None:
        return None
    current = [line for line in lines[start:] if (m := HEADER.match(line)) and m[2] == pid]
    native = [m[1] for line in current if (m := re.match(
        r'^\S+\s+\S+\s+\d+\s+\d+\s+[VDIWEF]\s+AppLovinSdk:\s*(.*)$', line))]
    if not any(re.fullmatch(r'Mediation Provider:\s*max\s*', body, re.I) for body in native):
        return None
    keys = {m[1] for body in native if (m := re.fullmatch(
        r'SDK Key:\s*([A-Za-z0-9_-]{86})\s*', body))}
    from max_preferences import _existing_applovin_key
    observed_key = _existing_applovin_key(fields)
    if len(keys) != 1 or observed_key and observed_key not in keys:
        return None
    evidence = native_max_loads(current)
    if evidence is None:
        return None
    loaded, proofs = evidence
    for kind, field in (('interstitial', '插屏聚合id'), ('rewarded', '激励视频聚合id')):
        existing = set(re.split(r'[,，\s]+', str(fields.get(field) or ''))) - {''}
        if not existing <= loaded[kind]:
            return None
    proposal = dict(fields, 最终判断='MAX聚合（本轮原生配置和两类加载确认）',
        插屏聚合id=', '.join(sorted(loaded['interstitial'])),
        激励视频聚合id=', '.join(sorted(loaded['rewarded'])),
        广告ID识别来源='max_current_native_loads',
        广告ID识别置信度='平台及类型已核验；真实展示待验证',
        完整日志=fields['完整日志']+'\n'+'\n'.join(proofs[-4:]),
        _aggregation_platform_corrected='unknown_to_max_current_native',
        **{'AppLovin SDK Key': next(iter(keys))})
    proposal.pop('_detector_mediation_setup_failure_pid', None)
    return proposal


def propose_max_restart(lines, package):
    from adb_pusher import parse_autodetector_fields
    # Only an actual SDK log can select the new process; injected echoes cannot.
    providers = [(i, m[2]) for i, line in enumerate(lines) if (m := HEADER.match(line))
                 and re.search(r'AppLovinSdk:\s*Mediation Provider:\s*max\s*$', line, re.I)
                 and 'ZGSDK.' not in line]
    if not providers:
        return None
    provider_index, pid = providers[-1]
    current = [line for line in lines if (m := HEADER.match(line)) and m[2] == pid]
    parsed = parse_autodetector_fields(current)
    if (parsed.get('_aggregation_evidence_conflict') or parsed.get('_max_non_max_evidence')
            or parsed.get('_autodetector_report_complete')
            or parsed.get('最终判断') and not re.match(r'^MAX聚合', parsed['最终判断'], re.I)):
        return None
    evidence = native_max_loads(current)
    if evidence is None:
        return None
    loaded, proofs = evidence
    start_indexes = [i for i, line in enumerate(lines[:provider_index]) if AUTODETECTOR_ROUND_START.search(line)]
    for start in reversed(start_indexes):
        match = HEADER.match(lines[start])
        if not match or match[2] == pid:
            continue
        end = next((i for i in start_indexes if i > start), provider_index)
        prior_lines = [line for line in lines[start:end] if (m := HEADER.match(line)) and m[2] == match[2]]
        prior = parse_autodetector_fields(prior_lines)
        if not prior.get('_autodetector_report_complete'):
            continue
        # The nearest complete result is authoritative; never skip a conflict
        # to cherry-pick an older MAX result from this capture.
        if (prior.get('_detector_package') != package or prior.get('_aggregation_evidence_conflict')
                or not re.match(r'^MAX聚合', prior.get('最终判断', ''), re.I)):
            return None
        last, old = _stamp(lines[-1]), _stamp(prior_lines[-1])
        if not last or not old or not 0 <= (last - old).total_seconds() <= 300:
            return None
        keys = [s.get('key') for s in prior.get('SDK列表', []) if s.get('名称') == 'AppLovin' and s.get('key')]
        native_keys = {m[1] for line in current if 'ZGSDK.' not in line
                       and (m := re.search(r'AppLovinSdk:\s*SDK Key:\s*(\S+)\s*$', line))}
        if len(keys) != 1 or native_keys != set(keys):
            return None
        for kind, field in (('interstitial', '插屏聚合id'), ('rewarded', '激励视频聚合id')):
            prior_ids = set(re.split(r'[,，\s]+', str(prior.get(field) or ''))) - {''}
            if not prior_ids or loaded[kind] != prior_ids:
                return None
        # Fresh values come from this process's SDK callback, not the old report.
        parsed.update(最终判断='MAX聚合（重启后原生配置及两类加载重新确认）',
                      插屏聚合id=', '.join(sorted(loaded['interstitial'])),
                      激励视频聚合id=', '.join(sorted(loaded['rewarded'])),
                      af_key='', SDK列表=[{'名称': 'AppLovin', 'key': next(iter(native_keys))}],
                      初始Activity='', 归因平台='', _af_key_status='missing',
                      广告ID识别来源='max_restart_native_revalidated')
        # Do not pretend that a detector footer or ad display was observed.
        parsed['_max_restart_revalidated'] = {
            'prior_pid': match[2], 'pid': pid, 'source': 'current_max_native_revalidated',
            'sdk_key_matches': True, 'typed_loaded_formats': ['interstitial', 'rewarded'],
            'loaded_is_not_displayed': True}
        parsed['完整日志'] = '\n'.join(proofs[-4:])
        return parsed
    return None
