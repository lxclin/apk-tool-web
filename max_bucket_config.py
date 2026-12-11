"""Package-owned MAX strategy and MMKV evidence, never proof of display."""
import copy
import json
import re
import struct
import subprocess
import time
import zipfile
import zlib
import xml.etree.ElementTree as ET
from datetime import datetime

from apk_read_session import ApkReadSession, read_apk_file_info, static_apk_identity
from automation_timing import operation_budget, operation_timeout
from max_preferences import _explicit_max, max_device_read, overlapping_max_units, parse_max_preferences
from recognition_rules import AUTODETECTOR_ROUND_START

LIMIT = 2 * 1024 * 1024
PATH = re.compile(r'assets/bucket_strategy/[\w.-]+/[\w+~.-]+/[\w.-]+\.json', re.ASCII)
UNIT = re.compile(r'[a-fA-F0-9]{16}')
TYPES = {'INTER': '插屏聚合id', 'REWARD': '激励视频聚合id', 'REWARDED': '激励视频聚合id'}
FIELDS = ('插屏聚合id', '激励视频聚合id')
UNITY_TEXT_ASSET = re.compile(r'assets/bin/Data/[a-f0-9]{32}')
UNITY_MAX_ROW = re.compile(rb'(?:^|\r?\n)maxm_ids,string,([^,\r\n]{1,512}),')


def read_unity_max_configs(apk_path):
    """Read the Unity defaults table, not arbitrary hex strings in assets."""
    configs = []
    with zipfile.ZipFile(apk_path) as apk:
        entries = [item for item in apk.infolist()
                   if UNITY_TEXT_ASSET.fullmatch(item.filename) and 0 < item.file_size <= 128 * 1024]
        if len(entries) > 1024 or sum(item.file_size for item in entries) > 8 * 1024 * 1024:
            raise ValueError('unity_max_asset_scan_limit')
        for item in entries:
            for match in UNITY_MAX_ROW.finditer(apk.read(item)):
                values = {}
                for pair in match[1].decode('ascii', errors='replace').split(';'):
                    name, sep, value = pair.partition('=')
                    if not sep or name in values:
                        raise ValueError('invalid_unity_max_defaults')
                    values[name] = value
                key = values.get('app_key', '')
                if not re.fullmatch(r'[A-Za-z0-9_-]{86}', key):
                    continue
                units = {field: _unit(values[name]) for field, name in
                         zip(FIELDS, ('maxm_f', 'maxm_v')) if values.get(name)}
                if len(units) != len(set(units.values())) or set(units.values()) & {
                    values.get('maxm_b'), values.get('maxm_open')
                }:
                    raise ValueError('unity_max_format_conflict')
                if units:
                    configs.append((key, item.filename, units))
    return configs


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:raise ValueError('duplicate_json_key')
        result[key] = value
    return result


def _json(raw):
    if len(raw) > LIMIT:raise ValueError('json_size_limit')
    try:return json.loads(raw, object_pairs_hook=_object)
    except RecursionError as exc:raise ValueError('json_depth') from exc


def _unit(value):
    if not isinstance(value, str) or not UNIT.fullmatch(value) or len(set(value)) < 2:
        raise ValueError('invalid_max_unit')
    return value


def read_bucket_strategies(apk_path):
    """Do not choose a group by directory order or a guessed numeric platform."""
    rows = []
    with zipfile.ZipFile(apk_path) as apk:
        infos = [i for i in apk.infolist() if PATH.fullmatch(i.filename)]
        if not infos:return None
        if (len(infos) > 64 or sum(i.file_size for i in infos) > LIMIT
                or len({i.filename for i in infos}) != len(infos)):
            raise ValueError('bucket_size_or_duplicate')
        for info in infos:
            data = _json(apk.read(info))
            if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
                raise ValueError('ambiguous_bucket_rows')
            ad = data[0].get('ad_info')
            if not isinstance(ad, dict):raise ValueError('missing_ad_info')
            units = {}
            for name, field in (('insert', FIELDS[0]), ('reward', FIELDS[1])):
                section = ad.get(name)
                if not isinstance(section, dict):raise ValueError('missing_bucket_format')
                units[field] = _unit(section.get('adunit'))
                # Nested SDK choices cannot disagree with the main typed value.
                config = ad.get('ab_config') or {}
                if not isinstance(config, dict):raise ValueError('invalid_ab_config')
                config = config.get(name) or {}
                if not isinstance(config, dict):raise ValueError('invalid_typed_config')
                nested = config.get('ae_sdk_config') or {}
                if not isinstance(nested, dict):raise ValueError('invalid_nested_strategy')
                for item in nested.values():
                    if isinstance(item, dict) and item.get('ad_unit') != units[field]:
                        raise ValueError('nested_strategy_conflict')
            if units[FIELDS[0]] == units[FIELDS[1]]:raise ValueError('bucket_type_conflict')
            banner = (ad.get('banner') or {}).get('adunit')
            if banner and banner in units.values():raise ValueError('banner_type_conflict')
            rows.append({'path':info.filename, 'ad_units':units})
    if any(row['ad_units'] != rows[0]['ad_units'] for row in rows[1:]):
        raise ValueError('bucket_group_conflict')
    return {'ad_units':rows[0]['ad_units'], 'paths':[row['path'] for row in rows]}


def _varint(raw, pos, end):
    value = 0
    for i in range(5):
        if pos >= end:raise ValueError('mmkv_varint_bounds')
        b = raw[pos];pos += 1;value |= (b & 127) << (i * 7)
        if b < 128:return value, pos
    raise ValueError('mmkv_varint_limit')


def parse_mmkv(raw, crc):
    """Validate committed v4 bytes, then use the latest value per key.

    Never regex-search stale mmap tail bytes or deleted/replaced JSON records.
    Other metadata formats/encrypted files are deliberately unsupported.
    """
    if not 8 <= len(raw) <= LIMIT or not 36 <= len(crc) <= 4096:
        raise ValueError('mmkv_size')
    size = struct.unpack_from('<I', raw)[0]
    checksum, version = struct.unpack_from('<II', crc)
    if (version != 4 or size != struct.unpack_from('<I', crc, 28)[0]
            or not 0 < size <= len(raw)-4 or zlib.crc32(raw[4:4+size]) & 0xffffffff != checksum):
        raise ValueError('mmkv_commit_or_crc')
    end = 4 + size
    _, pos = _varint(raw, 4, end)  # MMKV's encoded size placeholder
    records = {}; count = 0
    while pos < end:
        count += 1
        if count > 10000:raise ValueError('mmkv_entry_limit')
        size, pos = _varint(raw, pos, end)
        if not 0 < size <= 1024 or pos+size > end:raise ValueError('mmkv_key_bounds')
        key = raw[pos:pos+size].decode('utf-8');pos += size
        size, pos = _varint(raw, pos, end)
        if pos+size > end:raise ValueError('mmkv_value_bounds')
        records[key] = raw[pos:pos+size];pos += size
    return records


def _mmkv_string(raw):
    if not raw:return ''
    size, pos = _varint(raw, 0, len(raw))
    if pos+size != len(raw):raise ValueError('mmkv_string_bounds')
    return raw[pos:].decode('utf-8')


def typed_load_history(records):
    selected = selected_max_ids(records)
    raw = records.get('key_algo_load_history_AdHisLoadInfo')
    if not raw:raise ValueError('typed_load_history_missing')
    data = _json(_mmkv_string(raw))
    if not isinstance(data, dict):raise ValueError('load_history_object')
    types = {}; loaded = set(); observations = 0
    for kind, groups in data.items():
        field = TYPES.get(kind)
        if not field:continue  # banner/open never supplies interstitial/rewarded
        if not isinstance(groups, dict) or len(groups) > 16:raise ValueError('load_history_groups')
        for group in groups.values():
            if not isinstance(group, dict):raise ValueError('load_history_group')
            for outcome in ('suc', 'fail'):
                rows = group.get(outcome, [])
                if not isinstance(rows, list):raise ValueError('load_history_rows')
                for row in rows:
                    observations += 1
                    if observations > 4096:raise ValueError('load_history_limit')
                    if not isinstance(row, dict) or TYPES.get(row.get('ad_format')) != field:
                        raise ValueError('load_format_conflict')
                    unit = _unit(row.get('adUnitId'))
                    if unit not in selected:raise ValueError('load_unit_not_selected')
                    if unit in types and types[unit] != field:raise ValueError('load_unit_type_conflict')
                    types[unit] = field
                    status = row.get('load_status')
                    if type(status) is not int or status not in (0, 1):raise ValueError('load_status_invalid')
                    if outcome == 'suc' and status == 1:loaded.add(unit)
    return {'types':types, 'loaded':sorted(loaded)}


def selected_max_ids(records):
    """A selection list supplies candidates, never a format or a display fact."""
    lists = [set(_mmkv_string(records[k]).split(',')) for k in
             ('key_max_selective_ids', 'rn_key_max_selective_ids') if records.get(k)]
    if not lists or any(ids != lists[0] for ids in lists):raise ValueError('max_selective_ids_conflict')
    if not 1 <= len(lists[0]) <= 32:raise ValueError('max_selective_ids_limit')
    for unit in lists[0]:_unit(unit)
    return sorted(lists[0])


_LOG = re.compile(r'^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+(\d+)\s+(\d+)\s+[VDIWEF]\s+(.+?):\s+(.*)$')


def unity_max_units(configs, lines, fields, key):
    """Cross-check APK defaults with typed logs from the current detector process."""
    owned = [(path, units) for sdk_key, path, units in configs if sdk_key == key]
    pid = str(fields.get('_detector_pid') or '')
    if not owned or not pid.isdigit():
        return {}
    path, units = owned[0]
    if any(other != units for _, other in owned):
        raise ValueError('unity_max_defaults_conflict')
    if isinstance(lines, str):
        lines = lines.splitlines()
    rows = [row for line in lines if (row := _LOG.match(line)) and row[2] == pid]
    finals = [i for i, row in enumerate(rows) if row[5].startswith('ZGSDK.AutoDetector: 最终判断:')]
    if not finals or rows[finals[-1]][5].split('最终判断:', 1)[1].strip() != fields['最终判断']:
        return {}
    final = finals[-1]
    start = next((i for i in range(len(rows) - 1, -1, -1)
                  if AUTODETECTOR_ROUND_START.match(rows[i][5])), None)
    if start is not None and start > final:
        return {}
    if start is None or (len(finals) > 1 and start < finals[-2]):
        # If the start has rotated out of logcat, only use fresh post-report evidence.
        start = final
    anchor = datetime.strptime('2000-' + rows[final][1], '%Y-%m-%d %H:%M:%S.%f')
    current = [row for row in rows[start:] if abs(
        (datetime.strptime('2000-' + row[1], '%Y-%m-%d %H:%M:%S.%f') - anchor).total_seconds()) <= 120]
    formats = {}
    selected = {}
    for row in current:
        tag, body = row[4].strip(), row[5]
        if tag == 'Unity' and (active := re.fullmatch(
            r'(?:\d{4}-\d{2}-\d{2} \S+ )?\[SD\] AdIds, idBanner:[^,]*,idInterstitail:([^,]*),'
            r'idVideo:([^,]*),idOpen:[^,]*,idRewardedInti:[^,]*,appKey:(\S+)', body
        )):
            if active[3] != key:
                raise ValueError('unity_max_runtime_key_conflict')
            for field, unit in zip(FIELDS, active.groups()[:2]):
                if unit:
                    selected.setdefault(field, set()).add(unit)
    for previous, row in zip(current, current[1:]):
        if previous[1] != row[1] or previous[3] != row[3]:
            continue
        if previous[4].strip() != 'AppLovinSdk' or row[4].strip() != 'AppLovinSdk':
            continue
        unit = re.fullmatch(r'Identifier\s+-\s+([0-9a-fA-F]{16})', previous[5])
        fmt = re.fullmatch(r'Format\s+-\s+([A-Z_]+)', row[5])
        if unit and fmt:
            formats.setdefault(unit[1], set()).add(fmt[1])
    verified = {}
    overlapping = overlapping_max_units(fields)
    for field, fmt in zip(FIELDS, ('INTER', 'REWARDED')):
        if not (unit := units.get(field)):
            continue
        existing = set(re.split(r'[,，\s]+', fields.get(field) or '')) - {''}
        if ((field in selected and selected[field] != {unit})
                or (unit in formats and formats[unit] != {fmt})
                or (existing and existing - {unit} - (overlapping & set(units.values())))):
            raise ValueError('unity_max_runtime_conflict')
        if (not existing or overlapping) and (field in selected or unit in formats):
            verified[field] = unit
    if overlapping and len(verified) != len(FIELDS):
        return {}
    return {'path': path, 'ad_units': verified} if verified else {}


def current_max_adapter_evidence(lines, fields):
    """Only a native initialize stack in this detector process/session counts.

    Detector summaries, plugin events, JavaScript reports and exception text
    quoting a class name cannot confirm MAX. Require two contiguous stack
    frames from the same exception, including the native mediation caller.
    """
    pid = str(fields.get('_detector_pid') or '')
    if not pid.isdigit():return []
    if isinstance(lines, str):lines = lines.splitlines()
    if len(lines) > 100000:return []
    rows = []
    for raw in lines:
        match = _LOG.match(str(raw))
        if match and match[2] == pid:
            try:stamp = datetime.strptime('2000-'+match[1], '%Y-%m-%d %H:%M:%S.%f')
            except ValueError:continue
            rows.append((stamp, match[3], match[4].strip(), match[5], str(raw)))
    anchors = [r for r in rows if re.match(r'ZGSDK\.AutoDetector:\s*最终判断\s*[:：]',r[3])]
    if not anchors:return []
    anchor = anchors[-1][0]; previous = None; evidence = []
    previous_final = anchors[-2][0] if len(anchors) > 1 else None
    starts = [r[0] for r in rows if r[0] <= anchor and
              AUTODETECTOR_ROUND_START.match(r[3])]
    round_start = starts[-1] if starts else None
    for row in rows:
        stamp, thread, tag, text, raw = row
        age = (anchor-stamp).total_seconds()
        if (not 0 <= age <= 120 or previous_final is not None and stamp <= previous_final
                or round_start is not None and stamp < round_start):
            previous = None;continue
        if tag not in {'ChimeraApkLoader','DynamiteLoaderV2Impl','DynamitePackage','AndroidRuntime'}:
            previous = None;continue
        if (previous and previous[1:3] == row[1:3]
                and 0 <= (stamp-previous[0]).total_seconds() <= 1
                and re.fullmatch(r'at com\.applovin\.mediation\.adapters\.[A-Za-z0-9_$]+\.initialize\([^\r\n]*\)', previous[3])
                and re.fullmatch(r'at com\.applovin\.impl\.mediation\.[A-Za-z0-9_.$]+\([^\r\n]*\)', text)):
            evidence.extend((previous[4],raw))
        previous = row
    return list(dict.fromkeys(evidence))[:8]


def current_max_initialization_evidence(preferences, *, now_ms):
    """Only a fresh MAX init response after this SDK launch; never old caches."""
    proof = preferences.get('max_initialization') or {}
    response = proof.get('response_at_ms', 0)
    launch = preferences.get('timestamp', 0)
    if (preferences.get('non_max') or not launch or not response
            or not launch <= response <= now_ms or now_ms - launch > 180000):
        return None
    return dict(proof, sdk_launch_at_ms=launch)


def apply_cache_candidates(fields, selected, preferences, *, package, runtime_evidence, history=None,
                           initialization_evidence=None):
    """Keep untyped units out of backend fields; platform proof is independent."""
    result = copy.deepcopy(fields)
    if preferences['non_max'] or not preferences['mediation_signal']:
        raise ValueError('max_owner_not_confirmed')
    if any(result.get(k) for k in ('_topon_config_candidate','_topon_init_call_detected',
                                  '_topon_sdk_candidate','_tradplus_config_candidate',
                                  '_tradplus_sdk_candidate','_aggregation_evidence_conflict','_max_non_max_evidence')):
        raise ValueError('other_platform_evidence')
    verdict = str(result.get('最终判断') or '').strip()
    explicit = bool(re.match(r'^(?:MAX|AppLovin(?:\s+MAX)?)\s*聚合', verdict, re.I))
    if verdict not in {'','未检测到主要聚合平台'} and not explicit:
        raise ValueError('existing_platform_conflict')
    confirmed = explicit or bool(runtime_evidence) or bool(initialization_evidence)
    result['_max_cache_evidence'] = {'package':package, 'candidate_ids':selected,
        'platform_confirmed':confirmed, 'runtime_evidence':runtime_evidence,
        'source':'committed MMKV MAX selection + SDK-key-owned mediation config'}
    if initialization_evidence:
        result['_max_cache_evidence']['initialization_evidence'] = initialization_evidence
    if confirmed and history:
        typed = {field:sorted(unit for unit in history['loaded']
                             if history['types'].get(unit) == field) for field in FIELDS}
        # Current detector values remain authoritative; never replace them
        # with an older cached set, even if some IDs overlap.
        for field, units in typed.items():
            if units and not result.get(field):
                result[field] = ', '.join(units)
                result.setdefault('广告ID来源详情',{})[field] = {'platform':'max', 'package':package,
                    'source':'目标包有效MMKV明确类型加载记录（历史配置，展示未验证）',
                    'path':'files/mmkv/J_AD'}
        if any(typed.values()):
            result['_max_cache_evidence']['typed_ad_units'] = typed
            result['广告ID识别来源'] = 'max_cache_typed_history'
            result['广告ID识别置信度'] = '缓存类型已核对；当前生效策略与展示未验证'
    if confirmed and not explicit:
        result.setdefault('_raw_aggregation_verdict',verdict)
        result['最终判断'] = ('MAX聚合（本次SDK聚合响应与目标包配置确认；广告位类型及展示需独立验证）'
            if initialization_evidence and not runtime_evidence else
            'MAX聚合（本进程适配器调用与应用配置确认；当前生效策略与展示未验证）'
            if result['_max_cache_evidence'].get('typed_ad_units') else
            'MAX聚合（本进程适配器调用与应用配置确认；广告位类型待确认）')
    result['_max_prefs_pending_validation'] = True
    return result


def apply_bucket_evidence(fields, strategy, history, preferences, *, package):
    result = copy.deepcopy(fields)
    if not strategy:return result
    if preferences['non_max'] or not preferences['mediation_signal']:
        raise ValueError('max_owner_not_confirmed')
    for field, unit in strategy['ad_units'].items():
        if history['types'].get(unit) != field or unit not in history['loaded']:
            raise ValueError('bucket_and_loaded_history_disagree')
        if result.get(field) and set(re.split(r'[,，\s]+', result[field])) != {unit}:
            raise ValueError('existing_unit_conflict')
    if any(result.get(k) for k in ('_topon_config_candidate','_topon_init_call_detected',
                                  '_topon_sdk_candidate','_tradplus_config_candidate',
                                  '_aggregation_evidence_conflict','_max_non_max_evidence')):
        raise ValueError('other_platform_evidence')
    verdict = str(result.get('最终判断') or '').strip()
    if verdict not in {'', '未检测到主要聚合平台'} and not re.match(r'^(?:MAX|AppLovin)\s*聚合', verdict, re.I):
        raise ValueError('existing_platform_conflict')
    if verdict in {'', '未检测到主要聚合平台'}:
        result['最终判断'] = 'MAX聚合（APK策略与应用缓存一致，展示未验证）'
    result.update(strategy['ad_units'])
    result['_max_bucket_config'] = {'package':package, 'paths':strategy['paths'],
        'ad_units':strategy['ad_units'], 'history_types':history['types'],
        'source':'APK bucket strategy + committed MMKV typed loads + MAX mediation config'}
    result['_max_prefs_pending_validation'] = True
    result['广告ID识别来源'] = 'max_bucket_config'
    result['广告ID识别置信度'] = '配置类型已核对；真实展示未验证'
    for field in FIELDS:
        result.setdefault('广告ID来源详情', {})[field] = {'platform':'max', 'package':package,
            'source':'APK分组策略与目标包缓存类型一致', 'path':strategy['paths'][0]}
    return result


def supplement_max_bucket_config(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None, lines=()):
    """Only incomplete typed results with a MAX key incur this bounded probe."""
    verdict = str(fields.get('最终判断') or '').strip()
    keys = {s.get('key') for s in fields.get('SDK列表', [])
            if s.get('名称') == 'AppLovin' and isinstance(s.get('key'), str)
            and re.fullmatch(r'[A-Za-z0-9_-]{86}', s['key'])}
    if (not fields.get('ok') or not str(uid or '').isdigit() or len(keys) != 1
            or fields.get('_autodetector_report_complete') is not True
            or (all(fields.get(f) for f in FIELDS) and not overlapping_max_units(fields))
            or fields.get('_runtime_code')
            or fields.get('_detection_environment_review') or fields.get('_aggregation_evidence_conflict')
            or fields.get('_foreground_review_required') or fields.get('_network_blocking_dialog')
            or fields.get('_max_non_max_evidence') or fields.get('_max_bucket_config')
            or (verdict not in {'', '未检测到主要聚合平台'} and not re.match(r'^(?:MAX|AppLovin)\s*聚合', verdict, re.I))):
        return fields
    from adb_pusher import _bound_device_serial
    serial = _bound_device_serial.get(); result = copy.deepcopy(fields); started = time.monotonic()
    lookup = {'status':'unresolved'}
    def invoke(args, *, binary=False, timeout=4, unbound=False):
        prefix = [adb] if unbound else [adb, '-s', serial]
        return runner(prefix+args, capture_output=True, text=not binary, timeout=operation_timeout(timeout))
    def run(args, **kwargs):
        r = invoke(args, **kwargs)
        if r.returncode:raise ValueError('device_read_failed')
        return r.stdout
    def identity():
        raw = run(['shell','pm','list','packages','--user',str(int(uid)//100000),'--uid',str(uid)])
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?\s*$',raw,re.M)
        if len(rows) != 1 or rows[0][1] not in {'',str(uid)}:raise ValueError('uid_owner_unconfirmed')
        return rows[0][0]
    owned = session is None
    session = session or ApkReadSession()
    try:
        with operation_budget(15):
            serial = serial or run(['get-serialno'], unbound=True).strip()
            if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown','offline'}:
                raise ValueError('device_unconfirmed')
            package = identity()
            if fields.get('_detector_package') not in (None, '', package):raise ValueError('detector_owner_conflict')
            paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$',
                               run(['shell','pm','path','--user',str(int(uid)//100000),package]), re.M)
            if len(paths) != 1:raise ValueError('apk_path_unconfirmed')
            remote = paths[0];size,stamp = read_apk_file_info(run,remote,with_identity=True)
            local,manifest = session.read(static_apk_identity(adb,serial,uid,package,remote,size,stamp),
                size=size,package=package,pull=lambda p:run(['pull',remote,str(p)],timeout=10),
                manifest_reader=manifest_reader,timeout_seconds=lambda:operation_timeout(4))
            # Keep reasons on early exits; no strategy is not "no ad ID".
            strategy_error = None
            try:
                strategy = session.static_result('max_bucket_strategies',lambda:read_bucket_strategies(local))
            except ValueError as exc:
                strategy = None;strategy_error = str(exc)
            lookup['strategy_status'] = strategy_error or ('found' if strategy else 'no_bucket_strategy')
            key = next(iter(keys))
            if (not strategy and not strategy_error and _explicit_max(fields)
                    and fields.get('应用类型', '').strip().casefold() == 'unity'):
                configs = session.static_result('unity_max_defaults', lambda: read_unity_max_configs(local))
                unity = unity_max_units(configs, lines, fields, key)
                if unity:
                    if identity() != package or read_apk_file_info(run, remote, with_identity=True) != (size, stamp):
                        raise ValueError('unity_max_owner_or_apk_changed')
                    result.update(unity['ad_units'])
                    result['广告ID识别来源'] = 'max_unity_defaults_runtime'
                    result['广告ID识别置信度'] = '配置及类型已核对；展示未验证'
                    result['_max_prefs_pending_validation'] = True
                    result['_max_prefs_read'] = 'Unity 包体配置与本轮 MAX 广告位类型一致；展示未验证'
                    for field in unity['ad_units']:
                        result.setdefault('广告ID来源详情', {})[field] = {
                            'platform': 'max', 'package': package, 'path': unity['path'],
                            'source': 'Unity APK defaults + current process typed logs'}
                    lookup.update(status='unity_typed_configuration_confirmed',
                                  elapsed_seconds=round(time.monotonic()-started, 3))
                    result['_max_bucket_lookup'] = lookup
                    return result
            base = '/data/user/'+str(int(uid)//100000)+'/'+package+'/'
            def read(path):
                try:
                    value = max_device_read(lambda args: invoke(args, binary=True),
                                            ['exec-out','head','-c',str(LIMIT+1),base+path])
                except ValueError:
                    value = b''
                if not value or value.startswith((b'head:', b'/system/bin/sh:')):
                    part = 'mmkv' if path.startswith('files/') else 'preferences'
                    raise ValueError('configuration_file_unavailable: ' + part)
                return value
            prefs = parse_max_preferences(read('shared_prefs/com.applovin.sdk.preferences.'+key+'.xml'))
            before = read('files/mmkv/J_AD.crc')
            raw = read('files/mmkv/J_AD');after = read('files/mmkv/J_AD.crc')
            if before != after:raise ValueError('mmkv_changed_during_read')
            records = parse_mmkv(raw, after)
            selected = selected_max_ids(records)
            history = None
            try:history = typed_load_history(records)
            except ValueError as exc:lookup['history_status'] = str(exc)
            if identity() != package:raise ValueError('uid_owner_changed')
            if read_apk_file_info(run,remote,with_identity=True) != (size,stamp):raise ValueError('apk_changed')
            if manifest.get('ok') is not True:raise ValueError('manifest_unconfirmed')
            runtime = current_max_adapter_evidence(lines,fields)
            initialization = None
            if str(fields.get('_detector_pid') or '').isdigit() and not fields.get('_sdk_detection_evidence'):
                proof = current_max_initialization_evidence(prefs, now_ms=time.time()*1000)
                if proof and run(['shell', 'pidof', package]).split() == [str(fields['_detector_pid'])]:
                    initialization = dict(proof, pid=str(fields['_detector_pid']))
            # APK strategies still select the primary IDs when available.
            result = apply_cache_candidates(fields,selected,prefs,package=package,
                runtime_evidence=runtime, history=history if not strategy and not strategy_error else None,
                initialization_evidence=initialization)
            lookup['status'] = 'untyped_candidates_preserved'
            if result['_max_cache_evidence'].get('typed_ad_units'):
                lookup['status'] = 'typed_cache_candidates_preserved'
            if strategy and history:
                try:
                    typed_result = apply_bucket_evidence(fields,strategy,history,prefs,package=package)
                    typed_result['_max_cache_evidence'] = result['_max_cache_evidence']
                    result = typed_result
                    lookup['status'] = 'typed_configuration_confirmed'
                    result['_max_cache_evidence']['platform_confirmed'] = True
                except ValueError as exc:lookup['typed_reason'] = str(exc)
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            zipfile.BadZipFile, struct.error, ET.ParseError) as exc:
        lookup['reason'] = type(exc).__name__+': '+str(exc)[:160]
    finally:
        if owned:session.close()
    lookup['elapsed_seconds'] = round(time.monotonic()-started,3)
    result['_max_bucket_lookup'] = lookup
    if lookup['status'] == 'untyped_candidates_preserved':
        missing = []
        if lookup.get('strategy_status') == 'no_bucket_strategy':missing.append('APK无明文分组策略')
        elif strategy_error:missing.append('APK分组策略存在冲突或不支持')
        if lookup.get('history_status'):missing.append('缓存无可用的明确广告类型记录')
        if lookup.get('typed_reason'):missing.append('APK策略与加载记录不一致')
        result['_max_prefs_read'] = ('已保留'+str(len(selected))+'个MAX广告位候选（类型待确认，不自动回填）；'
                                     +'；'.join(missing))
    elif lookup['status'] == 'typed_cache_candidates_preserved':
        result['_max_prefs_read'] = '已保留带类型MAX加载缓存广告位；当前生效策略与真实展示未验证，不自动提交'
    elif lookup['status'] == 'unresolved':
        result['_max_prefs_read'] = 'MAX补查未完成（配置不可读、归属/一致性校验未通过或超时）；不能据此判定没有广告位'
    return result
