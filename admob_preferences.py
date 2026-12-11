"""Read-only, UID-scoped AdMob per-unit mediation configuration evidence."""
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET

from admob_assets import APP_ID, UNIT_ID

EMPTY = {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}
PB_NAME = 'files/datastore/google_mobile_ads_app_settings.pb'


def admob_preference_candidate_rows(fields):
    """Display retained candidates that are absent from the regular fields."""
    if not fields.get('_admob_prefs_pending_validation'):
        return []
    cached = fields.get('_admob_prefs_ad_units') or {}
    return [(label, ', '.join(cached[field])) for field, label in (
        ('插屏聚合id', 'AdMob 插屏候选'), ('激励视频聚合id', 'AdMob 激励视频候选'),
    ) if cached.get(field) and not fields.get(field)]


def _has_gma_networks(strategy):
    """Recognize the per-unit GMA network schema, not arbitrary config text."""
    networks = strategy.get('ad_networks') if isinstance(strategy, dict) else None
    return isinstance(networks, list) and any(
        isinstance(network, dict) and any(
            isinstance(network.get(key), list) and any(
                isinstance(name, str) and re.fullmatch(
                    r'com\.google\.(?:ads\.mediation|android\.gms\.ads\.mediation)\.[\w.$]+', name)
                for name in network[key])
            for key in ('adapters', 'rtb_adapters'))
        for network in networks)


def _units_from_settings(body, expected_app_id, gate):
    """XML uses network config; PB accepts either supported per-unit schema."""
    if not isinstance(body, dict):
        raise ValueError('AdMob 配置不是对象')
    app_id = body.get('app_id', '')
    app = APP_ID.fullmatch(app_id) if isinstance(app_id, str) else None
    if not app or app[1] == '3940256099942544' or (expected_app_id and expected_app_id != app_id):
        raise ValueError('AdMob App ID 无效或与本轮日志冲突')
    rows = body.get('ad_unit_id_settings')
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError('AdMob 广告位配置格式无效')
    result = {'插屏聚合id': [], '激励视频聚合id': []}
    seen = {}
    evidence = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        # The marker belongs to EACH unit; never infer it from App ID/classes.
        if row.get('is_mediation') is not True:
            continue
        if gate == 'adapter':
            networks = row.get('adapter_settings')
            sources = []
            if isinstance(networks, list) and any(isinstance(n, dict) and n for n in networks):
                sources.append('adapter_settings')
            if _has_gma_networks(row.get('mediation_config')):
                sources.append('mediation_config.ad_networks')
            if not sources:
                continue
        else:
            strategy = row.get('mediation_config')
            networks = strategy.get('ad_networks') if isinstance(strategy, dict) else None
            if not isinstance(networks, list) or not any(isinstance(n, dict) and n for n in networks):
                continue
        unit = row.get('ad_unit_id', '')
        match = UNIT_ID.fullmatch(unit) if isinstance(unit, str) else None
        if not match or match[1] != app[1]:
            continue
        kind = str(row.get('format', '')).casefold()
        if unit in seen and seen[unit] != kind:
            raise ValueError('同一 AdMob 广告位类型冲突')
        seen[unit] = kind
        field = {'interstitial': '插屏聚合id', 'rewarded': '激励视频聚合id', 'rewarded_video': '激励视频聚合id'}.get(kind)
        if field and unit not in result[field]:
            result[field].append(unit)
        if field and gate == 'adapter':
            evidence[unit] = sorted(set(evidence.get(unit, []) + sources))
    if sum(map(len, result.values())) > 32:
        raise ValueError('AdMob 广告位数量超过限制')
    parsed = {'app_id': app_id, 'ad_units': result}
    if gate == 'adapter':
        parsed['ad_unit_evidence'] = evidence
    return parsed


def parse_admob_preferences(raw, expected_app_id=''):
    if len(raw) > 1024 * 1024:
        raise ValueError('AdMob 配置超过大小限制')
    root = ET.fromstring(raw)
    nodes = [n for n in root if n.tag == 'string' and n.get('name') == 'app_settings_json']
    if root.tag != 'map' or len(nodes) != 1:
        raise ValueError('AdMob 配置节点缺失或重复')
    return _units_from_settings(json.loads(nodes[0].text or ''), expected_app_id, 'networks')


def _pb_app_settings(raw):
    """Minimal protobuf wire scan; returns (field-1 bytes, last varint of fields 2/3)."""
    value, scalars, i, end = None, {}, 0, len(raw)
    while i < end:
        tag = shift = 0
        while True:
            if i >= end or shift > 63:
                raise ValueError('pb 线格式截断')
            b = raw[i]; i += 1
            tag |= (b & 0x7f) << shift
            if not b & 0x80:
                break
            shift += 7
        fno, wt = tag >> 3, tag & 7
        if wt == 0:
            v = shift = 0
            while True:
                if i >= end or shift > 63:
                    raise ValueError('pb 线格式截断')
                b = raw[i]; i += 1
                v |= (b & 0x7f) << shift
                if not b & 0x80:
                    break
                shift += 7
            if fno in (2, 3):
                scalars[fno] = v
        elif wt == 2:
            ln = shift = 0
            while True:
                if i >= end or shift > 63:
                    raise ValueError('pb 线格式截断')
                b = raw[i]; i += 1
                ln |= (b & 0x7f) << shift
                if not b & 0x80:
                    break
                shift += 7
            if ln > end - i:
                raise ValueError('pb 长度越界')
            if fno == 1:
                value = raw[i:i + ln]
            i += ln
        elif wt in (1, 5):
            i += 8 if wt == 1 else 4
        else:
            raise ValueError('pb 线格式不支持')
    if value is None:
        raise ValueError('pb 缺少 app settings 字段')
    return value, scalars


def parse_admob_pb(raw, expected_app_id=''):
    if len(raw) > 1024 * 1024:
        raise ValueError('pb 超过大小限制')
    value, scalars = _pb_app_settings(raw)
    parsed = _units_from_settings(json.loads(value.decode('utf-8')), expected_app_id, 'adapter')
    parsed['cache_ttl_sec'] = scalars.get(3)
    parsed['fetched_at_ms'] = scalars.get(2)
    return parsed


def supplement_admob_preferences(fields, adb, uid, *, runner=subprocess.run):
    verdict = str(fields.get('最终判断') or '').strip()
    if (not str(uid or '').isdigit() or fields.get('_runtime_code')
            or fields.get('_aggregation_evidence_conflict')
            or (verdict not in EMPTY and 'admob' not in verdict.casefold())):
        return fields
    started = time.monotonic()
    def run(args, binary=False):
        budget = 8 - (time.monotonic() - started)
        if budget <= 0:
            raise ValueError('AdMob 配置补查超时')
        r = runner([adb, *args], capture_output=True, text=not binary, timeout=min(2, budget))
        if r.returncode:
            raise ValueError('AdMob 配置不可读')
        # Some su wrappers return zero even when head could not open a file.
        # Only a concrete read error permits fallback; malformed XML does not.
        output = r.stdout.decode('utf-8', errors='replace') if isinstance(r.stdout, bytes) else r.stdout
        # adb exec-out can also hide run-as/su's nonzero child exit status.
        # These command diagnostics are not readable XML/PB configurations.
        if (('run-as' in args and (output or '').startswith('run-as:'))
                or ('su' in args and re.match(r'^(?:[^\r\n]*?sh: )?su:', output or ''))):
            raise ValueError('AdMob 配置不可读')
        if re.match(r'^head: [^\r\n]*(?:No such file or directory|Permission denied)', output or ''):
            raise ValueError('AdMob 配置不可读')
        return r.stdout
    try:
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]), re.M)
        packages = [p for p, u in rows if not u or u == str(uid)]
        if len(packages) != 1:
            raise ValueError('UID 未唯一对应包名')
        package = packages[0]
        if fields.get('_detector_package') not in (None, '', package):
            raise ValueError('AdMob 配置的 UID 与检测包名不一致')
        base = f'/data/user/{int(uid)//100000}/{package}'
        path = f'{base}/shared_prefs/admob.xml'
        pb_path = f'{base}/{PB_NAME}'
        expected = fields.get('_admob_config_app_id', '')
        parsed = source = None
        for args in (
            ['exec-out', 'run-as', package, 'head', '-c', '1048577', path],
            ['exec-out', 'su', '0', 'head', '-c', '1048577', path],
        ):
            try:
                raw = run(args)
            except (ValueError, OSError, subprocess.SubprocessError):
                continue
            # A readable but invalid config must fail closed, not switch copies.
            parsed, source = parse_admob_preferences(raw, expected), 'admob.xml'
            break
        if parsed is None:
            # admob.xml 两个权限副本都读不到时才兜底 GMA datastore pb；
            # pb 要 MobileAds.initialize() 成功拉取后才存在，缺失属正常缺口不另报错。
            for args in (
                ['exec-out', 'run-as', package, 'head', '-c', '1048577', pb_path],
                ['exec-out', 'su', '0', 'head', '-c', '1048577', pb_path],
            ):
                try:
                    raw = run(args, binary=True)
                except (ValueError, OSError, subprocess.SubprocessError):
                    continue
                parsed, source = parse_admob_pb(raw, expected), 'pb'
                break
        if parsed is None:
            raise ValueError('配置不可读')
        ids = parsed['ad_units']
        used_sources = sorted({item for sources in parsed.get('ad_unit_evidence', {}).values() for item in sources})
        marker_note = ('聚合策略非空' if source == 'admob.xml' else
                       ' / '.join(used_sources or ['adapter_settings']) + ' 非空')
        if not any(ids.values()):
            fields['_admob_prefs_read'] = f'未找到带聚合标记和{marker_note}的插屏/激励配置'
            return fields
        fields['_admob_prefs_candidate'] = True
        fields['_admob_prefs_package'] = package
        fields['_admob_prefs_app_id'] = parsed['app_id']
        fields['_admob_prefs_ad_units'] = ids
        fields['_admob_prefs_read'] = f'目标包广告位 is_mediation=true，且{marker_note}'
        top_hint = any(fields.get(k) for k in ('_topon_config_candidate', '_topon_init_call_detected', '_topon_sdk_candidate', '_tradplus_config_candidate'))
        if verdict in EMPTY and top_hint:
            fields['_admob_prefs_pending_validation'] = True
            fields['_admob_prefs_read'] += '；并存其他平台线索，主要平台需复检'
            return fields
        applied = False
        for field, values in ids.items():
            if values and not fields.get(field):
                fields[field] = ', '.join(values)
                detail = {
                    'platform': 'admob', 'package': package, 'path': path,
                    'source': 'app_settings_json.ad_unit_id_settings: is_mediation + mediation_config.ad_networks + format',
                    'confidence': '配置候选，需确认当前生效策略并回放验证',
                }
                if source == 'pb':
                    detail['path'] = pb_path
                    unit_sources = sorted({item for unit in values for item in parsed['ad_unit_evidence'].get(unit, [])})
                    detail['source'] = 'google_mobile_ads_app_settings.pb: is_mediation + ' + ' / '.join(unit_sources) + ' + format'
                    for key in ('cache_ttl_sec', 'fetched_at_ms'):
                        if parsed.get(key) is not None:
                            detail[key] = parsed[key]
                fields.setdefault('广告ID来源详情', {})[field] = detail
                applied = True
        if verdict in EMPTY:
            fields.setdefault('_raw_aggregation_verdict', verdict)
            fields['最终判断'] = 'AdMob聚合（目标包聚合配置候选，待验证）'
        if applied or verdict in EMPTY:
            fields['_admob_prefs_pending_validation'] = True
            fields['广告ID识别来源'] = 'admob_preferences'
            fields['广告ID识别置信度'] = '中'
    except (ValueError, TypeError, OSError, ET.ParseError, subprocess.SubprocessError):
        fields['_admob_prefs_read'] = 'AdMob 配置补查未完成（不可读、格式无效、归属冲突或超时）'
    return fields
