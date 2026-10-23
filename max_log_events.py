"""Strict flat MAX SDK event fields; never nested network credentials."""
import re
from datetime import datetime, timedelta
from mediation_events import parse_mediation_event
from ad_unit_validation import MAX_UNIT

_UNITY_PREFIX = re.compile(
    r'^(?:(?:\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+'
    r'(?P<pid>\d+)\s+\d+\s+[VDIWEF]\s+)?Unity\s*:)\s*'
    r'(?:Debug\s+)?\[AppLovin MAX\] Invoking event: ')


def parse_unity_max_event(line):
    """Only typed top-level Unity callbacks; loaded never means displayed."""
    if any(tag in line for tag in ('ZGSDK.', 'AutoDetector', 'mDetector')):
        return None
    prefix = _UNITY_PREFIX.match(line.strip())
    if not prefix:
        return None
    payload = line.strip()[prefix.end():]
    if payload.startswith('OnSdkInitializedEvent.'):
        return {'platform': 'MAX', 'status': 'init_success',
                'pid': prefix['pid'], 'source': 'Unity MAX callback'}
    match = re.match(
        r'(OnRewardedAdLoadedEvent|OnInterstitialLoadedEvent)\. Params: '
        r'([0-9a-fA-F]{16}), \[AdInfo adUnitIdentifier: ([0-9a-fA-F]{16}), '
        r'adFormat: (REWARDED|INTER),', payload)
    if not match or match[2] != match[3]:
        return None
    kind = {'OnRewardedAdLoadedEvent': ('REWARDED', 'reward'),
            'OnInterstitialLoadedEvent': ('INTER', 'interstitial')}[match[1]]
    if match[4] != kind[0]:
        return None
    return {'platform': 'MAX', 'status': 'load_success', 'adType': kind[1],
            'adUnitId': match[2], 'pid': prefix['pid'], 'source': 'Unity MAX callback'}


def unity_max_replaces_failed_levelplay(lines, pid, level_ids, anchor_line):
    """Same-process MAX init + typed loads and failure/display ownership proof."""
    if not pid:
        return None
    try:
        cutoff = datetime.strptime('2000-' + anchor_line[:18].strip(), '%Y-%m-%d %H:%M:%S.%f') - timedelta(seconds=90)
    except ValueError:
        return None
    initialized = False
    native = []
    failed = False
    displayed = False
    typed_loaded = set()
    for line in lines:
        if not any(tag in line for tag in ('[AppLovin MAX]', 'LevelPlaySDK:', 'ZGSDK.mediationEvent', 'AppLovinSdk:')):
            continue
        owner = re.match(r'^\d{2}-\d{2}\s+\S+\s+(\d+)\s+\d+\s+[VDIWEF]\s', line)
        if not owner or owner[1] != pid:
            continue
        try:
            fresh = datetime.strptime('2000-' + line[:18].strip(), '%Y-%m-%d %H:%M:%S.%f') >= cutoff
        except ValueError:
            continue
        if 'AppLovinSdk:' in line and 'ZGSDK.' not in line:
            provider = re.search(r'(?:Mediation Provider:\s*|mediationProvider\s*=\s*)([A-Za-z0-9_-]+)', line, re.I)
            if (re.search(r'non.max mediation detected|initializing sdk in non.max environment', line, re.I)
                    or provider and provider[1].casefold() not in {'max', 'null', 'unknown', 'none'}):
                return None
        if ('LevelPlaySDK:' in line and not any(t in line for t in ('ZGSDK.', 'mDetector'))
                and re.search(r'\binit\s*\(|onInitSuccess|onInitializationComplete|\.loadAd\(|\.showAd\(', line)):
            return None  # Competing native activity requires review, not an override.
        event = parse_mediation_event(line)
        if (fresh and event and str(event.get('platform', '')).upper() == 'MAX'
                and event.get('status') == 'display_success'
                and (event.get('adUnitId'), event.get('adType')) in typed_loaded):
            displayed = True
        if event and str(event.get('platform', '')).upper() == 'LEVEL_PLAY':
            if event.get('status') in {'load_success', 'display_success', 'rewarded'}:
                return None
            kind = 'reward' if event.get('adType') in {'reward', 'rewarded'} else event.get('adType')
            if (fresh and event.get('status') == 'load_failed' and str(event.get('errorCode')) == '625'
                    and event.get('errorMessage') == 'Load must be called after init success callback'
                    and event.get('adUnitId') in level_ids.get(kind, ())):
                failed = True
        event = parse_unity_max_event(line)
        if event and event['status'] == 'init_success':
            initialized = True
            native = []
            typed_loaded = set()
            displayed = False
        elif event and initialized and event['status'] == 'load_success':
            native.append(line)
            typed_loaded.add((event['adUnitId'], event['adType']))
    ids = extract_max_runtime_ad_unit_ids(native)
    if (failed or displayed) and ids['interstitial_ids'] and ids['rewarded_ids'] and not ids.get('conflicting_ids'):
        return ids
    return None


def parse_max_log_event(line):
    unity = parse_unity_max_event(line)
    if unity and unity['status'] != 'init_success':
        return unity
    if 'AppLovinSdk:' not in line or any(s in line for s in ('ZGSDK.Auto', 'ZGSDK.mDetector')):
        return None
    m = re.search(r'\[CommunicatorService\] Sending "max_ad_events" message: Bundle\[\{([^{}]*)\}\]', line)
    source = 'MAX CommunicatorService'
    if m:
        payload = m[1]
        pairs = re.findall(r'(?:^|,\s*)([a-z_]+)=([^,]*)(?=,|$)', payload)
        values = {}
        for k, v in pairs:
            if k in values:
                return None
            values[k] = v.strip()
        unit = values.get('max_ad_unit_id', '')
        status = {'DID_DISPLAY':'display_success', 'WILL_DISPLAY':'display_start'}.get(values.get('type'))
    else:
        m = re.search(r'\[HealthEventsReporter\] Reporting (mediated_ad_requested|mediated_ad_displayed) with extra parameters collection \[\{([^{}]*)\}\]', line)
        if not m:
            return None
        values = {}
        for k,v in re.findall(r'(?:^|,\s*)([a-z_]+)=([^,]*)(?=,|$)', m[2]):
            if k in values:
                return None
            values[k] = v.strip()
        unit = values.get('ad_unit_id', '')
        status = {'mediated_ad_requested':'load_start','mediated_ad_displayed':'display_success'}[m[1]]
        source = 'MAX HealthEventsReporter'
    kind = {'INTER':'interstitial','INTERSTITIAL':'interstitial','REWARDED':'reward','REWARD':'reward'}.get(values.get('ad_format',''))
    if not status or not kind or not re.fullmatch(r'[0-9a-fA-F]{16}', unit):
        return None
    return {'platform':'MAX','adUnitId':unit,'adType':kind,'status':status,'source':source}


_MAX_FORMATS = {
    'INTER':'interstitial', 'INTERSTITIAL':'interstitial', 'INTERSTITIAL_AD':'interstitial',
    'REWARD':'rewarded', 'REWARDED':'rewarded', 'REWARD_VIDEO':'rewarded',
    'REWARDED_VIDEO':'rewarded', 'REWARDED_INTERSTITIAL':'rewarded',
}
_UNIT_FIELD = re.compile(r'\b(?:max_ad_unit_id|ad_unit_id|adUnitId)\b[\'"]?\s*[=:]\s*[\'"]?([A-Za-z0-9_.*\\/-]+)', re.I)
_FORMAT_FIELD = re.compile(r'\b(?:ad_format|ad_size|adType|format)\b[\'"]?\s*[=:]\s*[\'"]?([A-Za-z_]+)', re.I)


def extract_max_runtime_ad_unit_ids(lines):
    """Pair MAX units with formats in one SDK event; conflicts never auto-fill."""
    result = {'interstitial_ids':[], 'rewarded_ids':[], 'candidate_ids':[],
              'matches':[], 'evidence':[], 'source':'', 'conflicting_ids':[]}
    formats = {}
    proofs = {}
    for raw in lines:
        line = str(raw or '').strip()
        if not line or any(tag in line for tag in ('ZGSDK.Auto', 'ZGSDK.mDetector')):
            continue
        event = parse_max_log_event(line)
        structured = None if event else parse_mediation_event(line)
        kinds = set()
        reason = ''
        if event:
            unit = event['adUnitId']
            kinds = {'interstitial' if event['adType'] == 'interstitial' else 'rewarded'}
            reason = event['source'] + ' 聚合层字段与类型匹配'
        elif structured is not None:
            if structured.get('platform', '').casefold() != 'max':
                continue
            unit = structured.get('adUnitId', '')
            kind = _MAX_FORMATS.get(structured.get('adType', '').upper())
            kinds = {kind} if kind else set()
            reason = 'MAX 结构化事件的同一对象广告位与类型'
        elif 'AppLovinSdk:' in line:
            if ('ZGSDK.' in line or re.search(r'credentials|server_parameters|network_placement|placementId|placement_id', line, re.I)
                    or '[HealthEventsReporter]' in line or '[CommunicatorService]' in line):
                continue
            units = _UNIT_FIELD.findall(line)
            if len(units) != 1:
                continue  # Multiple records on one line cannot be paired by proximity.
            unit = units[0]
            explicit = _FORMAT_FIELD.findall(line)
            if explicit:
                kinds = {_MAX_FORMATS.get(value.upper()) for value in explicit}
                if None in kinds:
                    continue
            primary = re.search(r'AppLovinSdk:\s*\[(MaxRewardedAd|MaxInterstitialAd)\]', line)
            if primary:
                kinds.add('rewarded' if primary[1] == 'MaxRewardedAd' else 'interstitial')
            reason = 'AppLovin 原始 SDK 日志的单一广告位与明确类型'
        else:
            continue
        if not MAX_UNIT.fullmatch(unit):
            continue
        if unit not in result['candidate_ids']:
            result['candidate_ids'].append(unit)
        formats.setdefault(unit, set()).update(kinds)
        for kind in kinds:
            proofs.setdefault((unit, kind), reason)
        if kinds and line not in result['evidence']:
            result['evidence'].append(line)
    for unit in result['candidate_ids']:
        kinds = formats[unit]
        if len(kinds) == 1:
            kind = next(iter(kinds))
            result[kind+'_ids'].append(unit)
            result['matches'].append({'id':unit, 'type':kind, 'confidence':'高', 'reason':proofs[(unit, kind)]})
        else:
            if len(kinds) > 1:
                result['conflicting_ids'].append(unit)
            result['matches'].append({'id':unit, 'type':'', 'confidence':'待验证',
                                      'reason':'同一 MAX 广告位出现类型冲突' if kinds else 'MAX 广告位缺少明确类型'})
    if result['interstitial_ids'] or result['rewarded_ids']:
        result['source'] = 'max_runtime_log_explicit'
    return result
