"""Propose MAX recovery only when a new process independently repeats evidence.

Older complete reports are a comparison baseline, never current parameters.
The caller must still verify the live device/UID/PID and resolve its launcher.
"""
from datetime import datetime
import re

HEADER = re.compile(r'^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+\d+\s+[VDIWEF]\s')
START = re.compile(r'ZGSDK\.AutoDetector:\s*开始聚合平台检测')


def _stamp(line):
    match = HEADER.match(line)
    try:
        return datetime.strptime('2000-' + match[1], '%Y-%m-%d %H:%M:%S.%f') if match else None
    except ValueError:
        return None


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
    # Refuse competing SDK owners and provider changes, even after a MAX load.
    for line in current:
        if 'ZGSDK.' in line:
            continue
        provider = re.search(r'AppLovinSdk:.*(?:Mediation Provider:\s*|mediationProvider\s*=\s*)([\w-]+)', line, re.I)
        if (provider and provider[1].lower() != 'max'
                or re.search(r'AppLovinSdk:.*(?:non.max mediation|non.max environment)', line, re.I)
                or 'LevelPlaySDK:' in line and re.search(r'\binit\s*\(|LevelPlay\.init|\.loadAd\(', line)):
            return None
    loaded = {'interstitial': set(), 'rewarded': set()}
    proofs = []
    for line in current:
        if 'ZGSDK.' in line:
            continue
        match = re.search(r'AppLovinSdk:\s*\[(MaxInterstitialAd|MaxRewardedAd)\] '
                          r'MaxAdListener\.onAdLoaded\(ad=MediatedAd\{([^{}]+)\}\), listener=', line)
        if not match:
            continue
        units = re.findall(r'\badUnitId=([0-9a-fA-F]{16})(?=,|\s|$)', match[2])
        kinds = re.findall(r'\bformat=(INTER|REWARDED)(?=,|\s|$)', match[2])
        kind, expected = ('interstitial', 'INTER') if match[1] == 'MaxInterstitialAd' else ('rewarded', 'REWARDED')
        if len(units) != 1 or kinds != [expected]:
            return None
        loaded[kind].add(units[0])
        proofs.append(line)
    if not all(loaded.values()) or loaded['interstitial'] & loaded['rewarded']:
        return None
    start_indexes = [i for i, line in enumerate(lines[:provider_index]) if START.search(line)]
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
