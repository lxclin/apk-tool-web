"""Read-only, UID-scoped AdMob per-unit mediation configuration evidence."""
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET

from admob_assets import APP_ID, UNIT_ID

EMPTY = {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}


def parse_admob_preferences(raw, expected_app_id=''):
    if len(raw) > 1024 * 1024:
        raise ValueError('AdMob 配置超过大小限制')
    root = ET.fromstring(raw)
    nodes = [n for n in root if n.tag == 'string' and n.get('name') == 'app_settings_json']
    if root.tag != 'map' or len(nodes) != 1:
        raise ValueError('AdMob 配置节点缺失或重复')
    body = json.loads(nodes[0].text or '')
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
    for row in rows:
        if not isinstance(row, dict):
            continue
        # The marker belongs to EACH unit; never infer it from App ID/classes.
        strategy = row.get('mediation_config')
        if row.get('is_mediation') is not True or not isinstance(strategy, dict):
            continue
        networks = strategy.get('ad_networks')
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
    if sum(map(len, result.values())) > 32:
        raise ValueError('AdMob 广告位数量超过限制')
    return {'app_id': app_id, 'ad_units': result}


def supplement_admob_preferences(fields, adb, uid, *, runner=subprocess.run):
    verdict = str(fields.get('最终判断') or '').strip()
    if (not str(uid or '').isdigit() or fields.get('_runtime_code')
            or fields.get('_aggregation_evidence_conflict')
            or (verdict not in EMPTY and 'admob' not in verdict.casefold())):
        return fields
    started = time.monotonic()
    def run(args):
        budget = 8 - (time.monotonic() - started)
        if budget <= 0:
            raise ValueError('AdMob 配置补查超时')
        r = runner([adb, *args], capture_output=True, text=True, timeout=min(2, budget))
        if r.returncode:
            raise ValueError('AdMob 配置不可读')
        return r.stdout
    try:
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]), re.M)
        packages = [p for p, u in rows if not u or u == str(uid)]
        if len(packages) != 1:
            raise ValueError('UID 未唯一对应包名')
        package = packages[0]
        path = f'/data/user/{int(uid)//100000}/{package}/shared_prefs/admob.xml'
        parsed = None
        for args in (
            ['exec-out', 'run-as', package, 'head', '-c', '1048577', path],
            ['exec-out', 'su', '0', 'head', '-c', '1048577', path],
        ):
            try:
                raw = run(args)
            except (ValueError, OSError, subprocess.SubprocessError):
                continue
            # A readable but invalid config must fail closed, not switch copies.
            parsed = parse_admob_preferences(raw, fields.get('_admob_config_app_id', ''))
            break
        if parsed is None:
            raise ValueError('配置不可读')
        ids = parsed['ad_units']
        if not any(ids.values()):
            fields['_admob_prefs_read'] = '未找到带聚合标记和非空策略的插屏/激励配置'
            return fields
        fields['_admob_prefs_candidate'] = True
        fields['_admob_prefs_app_id'] = parsed['app_id']
        fields['_admob_prefs_ad_units'] = ids
        fields['_admob_prefs_read'] = '目标包广告位 is_mediation=true，且聚合策略非空'
        top_hint = any(fields.get(k) for k in ('_topon_config_candidate', '_topon_init_call_detected', '_topon_sdk_candidate', '_tradplus_config_candidate'))
        if verdict in EMPTY and top_hint:
            fields['_admob_prefs_pending_validation'] = True
            fields['_admob_prefs_read'] += '；并存其他平台线索，主要平台需复检'
            return fields
        applied = False
        for field, values in ids.items():
            if values and not fields.get(field):
                fields[field] = ', '.join(values)
                fields.setdefault('广告ID来源详情', {})[field] = {
                    'platform': 'admob', 'package': package, 'path': path,
                    'source': 'app_settings_json.ad_unit_id_settings: is_mediation + mediation_config.ad_networks + format',
                    'confidence': '配置候选，需确认当前生效策略并回放验证',
                }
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
