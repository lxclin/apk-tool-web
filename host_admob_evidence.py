"""Keep host-owned AdMob load evidence separate from replay success.

Only completed detector rounds with a package footer and one owning PID may
recover fields. No app/tag/package names or advertising IDs are hardcoded.
"""
import re

EMPTY = {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}
UNIT = r'ca-app-pub-(?!3940256099942544/)\d{16}/\d{10}'
OWNER = re.compile(r'^\d{2}-\d{2}\s+(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s+(\d+)\s+\d+\s+[VDIWEF]\s+(.+?):\s+(.*)$')
CALLBACK = re.compile(
    r'^(inter|interstitial|reward|rewarded|rewardvideo|rewardedvideo)\s+'
    r'\[?('+UNIT+r')\]?\s+(onAdLoading|onAdLoaded|onAdFailedToLoad)(?:\s|$)', re.I)


def extract_host_admob_callbacks(lines, pid):
    """Require a load-start/load-success pair in the same PID, ID and format.

    A short type word alone, config text, a quoted callback, another process,
    failed loads, and a display-looking message cannot manufacture success.
    """
    pending = {}
    formats = {}
    loaded = {}
    evidence = []
    for line in lines:
        row = OWNER.match(str(line))
        if not row or row[5] != str(pid) or any(x in row[6] for x in ('ZGSDK', 'ZG:', 'ZygoteHole')):
            continue
        match = CALLBACK.match(row[7])
        if not match:
            continue
        kind = 'interstitial' if match[1].lower().startswith('inter') else 'rewarded'
        unit = match[2]
        formats.setdefault(unit, set()).add(kind)
        at = int(row[1])*3600+int(row[2])*60+int(row[3])+int(row[4])/1000
        key = (kind, unit)
        event = match[3].lower()
        if event == 'onadloading':
            pending[key] = (at, line)
        elif event == 'onadfailedtoload':
            pending.pop(key, None)
        else:
            start = pending.pop(key, None)
            if start and 0 <= at-start[0] <= 120:
                loaded[key] = {'id': unit, 'type': kind, 'pid': str(pid), 'stage': 'loaded',
                               'source': 'host_admob_load_callbacks'}
                evidence.extend([start[1], line])
    conflicts = [unit for unit, kinds in formats.items() if len(kinds) > 1]
    return {'matches': [value for (_, unit), value in loaded.items() if unit not in conflicts],
            'conflicting_ids': conflicts, 'evidence': list(dict.fromkeys(evidence))[-12:]}


def supplement_host_admob_callbacks(fields, lines, pid):
    if not pid or not fields.get('_autodetector_report_complete'):
        return fields
    owners = set()
    for line in lines:
        row = OWNER.match(str(line))
        if row and row[5] == str(pid):
            package = re.fullmatch(r'ZGSDK\.AutoDetector:\s*包名:\s*([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)\s*', row[7])
            if package:
                owners.add(package[1])
    if len(owners) != 1:
        return fields
    result = extract_host_admob_callbacks(lines, pid)
    if not result['matches']:
        return fields
    fields['_host_admob_callbacks'] = dict(result, package=next(iter(owners)), pid=str(pid))
    verdict = str(fields.get('最终判断') or '').strip()
    if (fields.get('_aggregation_evidence_conflict') or result['conflicting_ids']
            or any(fields.get(k) for k in ('_topon_config_candidate', '_topon_init_call_detected',
                                           '_topon_sdk_candidate', '_tradplus_config_candidate'))
            or (verdict not in EMPTY and 'admob' not in verdict.lower())):
        # A child AdMob network is not proof of the host's primary mediation.
        return fields
    if verdict in EMPTY:
        if not re.fullmatch(r'ca-app-pub-\d{16}~\d{10}', str(fields.get('_admob_config_app_id') or '')):
            return fields
        fields.setdefault('_raw_aggregation_verdict', verdict)
        fields['最终判断'] = 'AdMob聚合（应用加载回调候选，主平台待验证）'
        fields['_host_admob_pending_validation'] = True
    for kind, field in (('interstitial', '插屏聚合id'), ('rewarded', '激励视频聚合id')):
        ids = [m['id'] for m in result['matches'] if m['type'] == kind]
        if ids and not fields.get(field):
            fields[field] = ', '.join(ids)
            fields['广告ID识别来源'] = 'admob_host_callbacks'
            fields.setdefault('广告ID来源详情', {})[field] = {
                'platform': 'admob', 'package': next(iter(owners)),
                'source': 'same-round same-PID host load-start + load-success',
                'confidence': '已加载；不代表主聚合已确认或真实展示'}
    fields['完整日志'] = '\n'.join([str(fields.get('完整日志') or ''), *result['evidence']])
    return fields
