"""Bounded read-only Firebase ad configuration candidates, never replay proof."""
import copy
import json
import re
import subprocess
import time

from host_admob_evidence import EMPTY

LIMIT = 1024 * 1024
NAMESPACE = re.compile(r'frc_[A-Za-z0-9:_-]{1,160}_firebase_activate\.json')
FIELDS = {'interstitial': '插屏聚合id', 'rewarded': '激励视频聚合id'}


def parameter_evidence_rows(fields):
    """Shared positive-only rows for the result window, copy and Asana notes."""
    result = []
    parent = fields.get('_mediation_parent_evidence') or {}
    if parent.get('confirmed'):
        result.append(('主聚合归属证据', '应用 GoogleMobileAds 初始化回调及 LevelPlay 的 AdMob 广告源关系已确认；不代表回放成功'))
    host = fields.get('_host_admob_callbacks') or {}
    for kind, label in (('interstitial', '插屏'), ('rewarded', '激励')):
        ids = [r['id'] for r in host.get('matches', []) if r['type'] == kind]
        if ids:
            result.append((f'应用加载证据(AdMob){label}ID（非展示确认）', ', '.join(ids)))
    config = fields.get('_firebase_ad_config') or {}
    for platform, rows in config.get('groups', {}).items():
        for kind, label in (('interstitial', '插屏'), ('rewarded', '激励')):
            selected = [r for r in rows if r['type'] == kind]
            if selected:
                note = '含默认回退项，未验证' if any(r.get('source') == 'defaults' for r in selected) else '未验证'
                result.append((f'配置候选({platform}){label}ID（{note}）', ', '.join(r['id'] for r in selected)))
    if config.get('other_platforms'):
        result.append(('其他平台配置线索', ', '.join(config['other_platforms'])+'；不得混填广告位'))
    return result


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate_config_key')
        result[key] = value
    return result


def _json(raw):
    if not isinstance(raw, (str, bytes)) or len(raw) > LIMIT:
        raise ValueError('config_size')
    try:
        return json.loads(raw, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError('config_depth') from exc


def _enabled(value):
    return value is True or isinstance(value, str) and value.lower() == 'true'


def parse_firebase_ad_config(activated, defaults=None, *, now_ms=None):
    """Support explicit ad maps and named MAX fields; retain source per ID.

    Names provide configuration candidates only. Native/banner/open, downstream
    network settings, business vouchers and arbitrary UUIDs are never units.
    """
    active = _json(activated)
    default = _json(defaults) if defaults is not None else {'configs_key': {}}
    if not isinstance(active, dict) or not isinstance(default, dict):
        raise ValueError('config_object')
    values, fallback = active.get('configs_key'), default.get('configs_key')
    stamp = active.get('fetch_time_key')
    now_ms = time.time()*1000 if now_ms is None else now_ms
    if (not isinstance(values, dict) or not isinstance(fallback, dict)
            or max(len(values), len(fallback)) > 2048
            or isinstance(stamp, bool) or not isinstance(stamp, (int, float))
            or not 0 < stamp <= now_ms+300000):
        raise ValueError('config_identity_or_time')
    merged = {**fallback, **values}
    groups = {'admob': [], 'max': []}
    def add(platform, kind, raw, key, placement, source_key=None):
        if not isinstance(raw, str) or len(raw) > 4096:
            raise ValueError('unit_list')
        entries = re.split(r'[,;]', raw)
        if len(entries) > 32:
            raise ValueError('too_many_units')
        for unit in entries:
            unit = unit.strip()
            pattern = r'ca-app-pub-(?!3940256099942544/)\d{16}/\d{10}' if platform == 'admob' else r'[a-fA-F0-9]{16}'
            if not re.fullmatch(pattern, unit) or platform == 'max' and len(set(unit)) == 1:
                raise ValueError('invalid_config_unit')
            prior = [r for r in groups[platform] if r['id'] == unit]
            if any(r['type'] != kind for r in prior):
                raise ValueError('config_type_conflict')
            if not prior:
                source = source_key or key
                groups[platform].append({'id': unit, 'type': kind, 'placement': placement,
                                         'source': 'activate' if source in values else 'defaults',
                                         'config_key': key, 'stage': 'config_candidate'})
    if 'ad_unit_id_placement' in merged:
        mapping = _json(merged['ad_unit_id_placement'])
        switches = _json(merged.get('ad_enable_placement', '{}'))
        if not isinstance(mapping, dict) or not isinstance(switches, dict) or len(mapping) > 128:
            raise ValueError('placement_map')
        for name, raw in mapping.items():
            if not _enabled(switches.get(name)):
                continue
            kind = ('interstitial' if re.fullmatch(r'(?:inter|interstitial)_[A-Za-z0-9_]+', name)
                    else 'rewarded' if re.fullmatch(r'(?:reward|rewarded)_[A-Za-z0-9_]+', name) else '')
            if kind:
                add('admob', kind, raw, 'ad_unit_id_placement', name)
    for key, kind, switch in (
        ('applovin_interstitial_id', 'interstitial', 'applovin_interstitial_enabled'),
        ('applovin_multiple_interstitial_id', 'interstitial', 'applovin_interstitial_enabled'),
        ('applovin_rewarded_id', 'rewarded', 'applovin_rewarded_enabled'),
    ):
        if merged.get(key) and _enabled(merged.get(switch)):
            add('max', kind, merged[key], key, key)
    if sum(map(len, groups.values())) > 32:
        raise ValueError('too_many_units')
    other = ['admost'] if any(_enabled(merged.get(k)) for k in (
        'admost_interstitial_enabled', 'admost_open_enabled', 'admost_rewarded_enabled')) else []
    return {'groups': {k: v for k, v in groups.items() if v}, 'other_platforms': other,
            'fetch_time_ms': stamp, 'template_version': active.get('template_version_number_key')}


def apply_firebase_candidates(fields, parsed, *, package, path):
    groups = parsed['groups']
    if not groups:
        return fields
    result = copy.deepcopy(fields)
    result['_firebase_ad_config'] = dict(copy.deepcopy(parsed), package=package, path=path)
    result['_firebase_config_pending_validation'] = True
    result['广告ID识别来源'] = 'firebase_ad_config'
    verdict = str(result.get('最终判断') or '').strip()
    platform = 'admob' if 'admob' in verdict.lower() else 'max' if re.match(r'(?:max|applovin)聚合', verdict, re.I) else ''
    other_hint = any(result.get(k) for k in ('_topon_config_candidate', '_topon_init_call_detected',
                                           '_topon_sdk_candidate', '_tradplus_config_candidate'))
    if verdict in EMPTY and len(groups) == 1 and not parsed['other_platforms'] and not other_hint:
        platform = next(iter(groups))
        result.setdefault('_raw_aggregation_verdict', verdict)
        result['最终判断'] = f'{"AdMob" if platform == "admob" else "MAX"}聚合（Firebase配置候选，主平台待验证）'
    # Conflicting families remain visible as grouped candidates, never mixed
    # into the current platform's fields or used to overwrite actual IDs.
    if len(groups) != 1 or parsed['other_platforms'] or other_hint or platform not in groups:
        return result
    for kind, field in FIELDS.items():
        ids = [row['id'] for row in groups[platform] if row['type'] == kind]
        if ids and not result.get(field):
            result[field] = ', '.join(ids)
            result.setdefault('广告ID来源详情', {})[field] = {
                'platform': platform, 'package': package, 'path': path,
                'source': 'Firebase activate/defaults + enabled placement mapping',
                'confidence': '配置候选；未验证类型调用、加载或真实展示'}
    return result


def supplement_firebase_ad_config(fields, adb, uid, *, serial=None, runner=subprocess.run):
    verdict = str(fields.get('最终判断') or '').strip()
    package = fields.get('_detector_package', '')
    if (not fields.get('_autodetector_report_complete') or not str(uid or '').isdigit()
            or not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', str(package))
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or fields.get('_firebase_ad_config_checked')
            or all(fields.get(k) for k in FIELDS.values())
            or (verdict not in EMPTY and not re.match(r'(?:admob|max|applovin)聚合', verdict, re.I))
            or (verdict in EMPTY and not fields.get('_admob_config_app_id'))):
        return fields
    result = copy.deepcopy(fields)
    result['_firebase_ad_config_checked'] = True
    started = time.monotonic()
    def run(args, *, unbound=False, binary=False):
        remaining = 8-(time.monotonic()-started)
        if remaining <= 0:
            raise ValueError('firebase_read_budget')
        response = runner([adb, *([] if unbound else ['-s', serial]), *args],
                          capture_output=True, text=not binary, timeout=min(2, remaining))
        if response.returncode:
            raise ValueError('firebase_read_failed')
        return response.stdout
    def identity():
        raw = run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)])
        rows = re.findall(r'^package:([^\s]+)(?: uid:(\d+))?\s*$', raw, re.M)
        if len(rows) != 1 or rows[0][0] != package or rows[0][1] not in ('', str(uid)):
            raise ValueError('firebase_uid_mismatch')
        paths = run(['shell', 'pm', 'path', '--user', str(int(uid)//100000), package])
        bases = re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$', paths, re.M)
        if len(bases) != 1:
            raise ValueError('firebase_apk_identity')
        return bases[0]
    try:
        serial = serial or run(['get-serialno'], unbound=True).strip()
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in ('unknown', 'offline', 'unauthorized'):
            raise ValueError('firebase_device_identity')
        before = identity()
        base = f'/data/user/{int(uid)//100000}/{package}/files/'
        mode = None
        modes = ([['exec-out', 'run-as', package]] if int(uid) < 100000 else []) + [['exec-out', 'su', '0']]
        for candidate in modes:
            try:
                names = run([*candidate, 'ls', base]).splitlines()
                mode = candidate
                break
            except ValueError:
                pass
        if mode is None:
            raise ValueError('firebase_files_unreadable')
        names = [n for n in names if NAMESPACE.fullmatch(n)]
        if len(names) != 1:
            raise ValueError('firebase_namespace_missing_or_ambiguous')
        name = names[0]
        activated = run([*mode, 'head', '-c', str(LIMIT+1), base+name], binary=True)
        defaults = None
        default_name = name.replace('_activate.json', '_defaults.json')
        # Missing defaults are normal; never borrow a different namespace.
        try:
            defaults = run([*mode, 'head', '-c', str(LIMIT+1), base+default_name], binary=True)
        except ValueError:
            pass
        parsed = parse_firebase_ad_config(activated, defaults)
        if identity() != before:
            raise ValueError('firebase_identity_changed')
        result = apply_firebase_candidates(result, parsed, package=package, path=base+name)
        result['_firebase_ad_config_read'] = '已保留配置候选，禁止自动提交' if parsed['groups'] else '未发现受支持的广告配置结构'
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
        result['_firebase_ad_config_read'] = 'Firebase补查未完成：'+(str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    return result
