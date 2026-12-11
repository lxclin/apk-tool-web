"""Bounded, package-owned LevelPlay initialization and Unity configuration evidence.

The stripped vgame schema is accepted only after checking its field definitions
and enum values in the same APK's IL2CPP v39 metadata. Unknown layouts fail closed.
No UnityPy dependency, decryption guesses, package-specific offsets or IDs.
"""
import copy
import re
import struct
import subprocess
import time
import zipfile
from apk_read_session import ApkReadSession, read_apk_file_info, static_apk_identity

FIELDS = {1: '插屏聚合id', 2: '激励视频聚合id'}
UNIT = re.compile(r'[a-z0-9]{16}')
SCHEMA = {
    ('vgame', 'ThirdPartyConfig'): 'syncIds mobileDefine webGLDefine trackingConfig adsConfig pushNotiConfig firbaseConfig',
    ('vgame', 'SymbolDefined'): 'useGoogleMobileAds useIronSrcAds useUnityAds useNativeAdmob useAppFlyer useAdjust useMaxSDK useFacebookSDK useFBInstant useFBInstantAds useJoliboxAds useAdsByGoogle useLionSDK useAmazonSDK useGameAnalytic isUseAmazonMediation isUseGoogleMobileAdsMediation useTradPlus',
    ('vgame.tracking', 'TrackingConfig'): 'debugLog appFlyerConfig androidAdjust iosAdjust useAdjustSandbox sendAdRevToAdjust ignoreGAMAdRev ignoreGAMAdImpression tiktokTracking vendors customEvents',
    ('vgame.tracking', 'AppFlyerConfig'): 'androidKey iosKey androidUriSchemes iOSUrlIdentifier iOSUrlSchemes iOSUniversalLinkDomains',
    ('vgame.ads', 'AdsConfig'): 'maxSDKDebug maxExtraParameters genAdmobId disableOptimizeInitialization disableOptimizeAdLoading simulateAdsTest simulateShowFailed simulateNoInterstitial simulateNoRewardAds simulateNoRewardInterAds showTestSuite interstitial banner rewardedAds appOpenAds nativeAds networks ios android web huawei',
    ('vgame.ads', 'AdsNetworkConfig'): 'id enabled enableSDKKey ios android web adsPlacementNames adsPlacement2ndNames',
    ('vgame.ads', 'AdsPlacementNames'): 'type names',
    ('vgame.ads', 'AdsPlatformConfig'): 'formats usages',
    ('vgame.ads', 'AdsFormatConfig'): 'type displays',
    ('vgame.ads', 'PlatformConfig'): 'sdkKey',
    ('vgame.ads', 'DisplayConfig'): 'networkId order placement placement2nd useMultiPlacements placements placement2nds',
}


def supplement_runtime_key(fields, lines):
    """Use native API lines from the report PID, never detector-quoted history."""
    if (not re.match(r'^LevelPlay\s*聚合', str(fields.get('最终判断', '')), re.I)
            or fields.get('_aggregation_evidence_conflict') or not fields.get('_detector_pid')):
        return fields
    keys = {}
    for line in lines:
        m = re.match(r'^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+(\d+)\s+\d+\s+[VDIWEF]\s+LevelPlaySDK:\s*API:\s*(.*)', line)
        if not m or m[1] != fields['_detector_pid']:
            continue
        key = re.search(r'(?:LevelPlay\.init\(\)\s+appkey\s*:|\binit\(appKey\s*:)\s*([a-f0-9]{8,16})(?=[,\s)]|$)', m[2], re.I)
        if key:
            keys[key[1]] = line
    if len(keys) > 1:
        fields['_levelplay_key_conflict'] = '本轮同进程存在多个 LevelPlay App Key，需复检'
        fields['_aggregation_evidence_conflict'] = fields['_levelplay_key_conflict']
        return fields
    if not keys:
        return fields
    key = next(iter(keys))
    rows = [r for r in fields.get('SDK列表', []) if str(r.get('名称', '')).lower() == 'levelplay']
    existing = [r.get('key') for r in rows if r.get('key') not in ('', None, '未找到', '未检测到')]
    direct = fields.get('LevelPlay SDK Key')
    if direct and direct not in ('未找到', '未检测到'):
        existing.append(direct)
    if any(value != key for value in existing):
        fields['_aggregation_evidence_conflict'] = 'LevelPlay 报告 Key 与本轮初始化 Key 不一致，需复检'
        return fields
    if not rows:
        rows = [{'名称': 'LevelPlay', 'key': key}]
        fields.setdefault('SDK列表', []).extend(rows)
    for row in rows:
        row['key'] = key
    fields['LevelPlay SDK Key'] = key
    fields['_levelplay_runtime_key'] = {'value': key, 'pid': fields['_detector_pid'], 'source': keys[key]}
    return fields


class Reader:
    def __init__(self, data, pos=0):
        self.data, self.pos = data, pos

    def take(self, size):
        if size < 0 or self.pos + size > len(self.data):
            raise ValueError('truncated Unity config')
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def number(self):
        return struct.unpack('<I', self.take(4))[0]

    def count(self, limit=32):
        value = self.number()
        if value > limit:
            raise ValueError('Unity collection limit')
        return value

    def boolean(self):
        value = self.number()  # Unity serialized bool followed by alignment
        if value not in (0, 1):
            raise ValueError('Unity boolean')
        return value

    def string(self):
        value = self.take(self.count(2048)).decode('utf-8')
        self.take((-self.pos) % 4)
        if any(ord(c) < 32 for c in value):
            raise ValueError('Unity string')
        return value

    def strings(self):
        return [self.string() for _ in range(self.count())]


def validate_metadata(data):
    if len(data) > 24 * 1024 * 1024 or len(data) < 380 or struct.unpack_from('<II', data) != (0xFAB11BAF, 39):
        raise ValueError('unsupported IL2CPP metadata')
    sections = [struct.unpack_from('<III', data, 8 + i * 12) for i in range(31)]
    for offset, size, _ in sections:
        if offset + size > len(data):
            raise ValueError('metadata section bounds')
    def rows(index, stride):
        offset, size, count = sections[index]
        if count * stride != size:
            raise ValueError('metadata layout')
        return range(offset, offset + size, stride)
    def text(index):
        offset, size, _ = sections[2]
        if index >= size:
            raise ValueError('metadata string bounds')
        end = data.index(b'\0', offset + index, offset + size)
        return data[offset + index:end].decode('utf-8')
    field_rows = list(rows(11, 10))
    types = {}
    for p in rows(19, 76):
        name, ns = struct.unpack_from('<II', data, p)
        key = (text(ns), text(name))
        if key not in SCHEMA and key not in {('vgame.ads', 'AdsNetworkID'), ('vgame.ads', 'AdsType')}:
            continue
        if key in types:
            raise ValueError('ambiguous metadata type')
        start = struct.unpack_from('<I', data, p + 20)[0]
        count = struct.unpack_from('<H', data, p + 56)[0]
        if start + count > len(field_rows):
            raise ValueError('metadata field bounds')
        types[key] = [(i, text(struct.unpack_from('<I', data, field_rows[i])[0])) for i in range(start, start + count)]
    for key, expected in SCHEMA.items():
        if [name for _, name in types.get(key, [])] != expected.split():
            raise ValueError('unsupported vgame field schema')
    defaults = {struct.unpack_from('<I', data, p)[0]: struct.unpack_from('<I', data, p + 6)[0] for p in rows(7, 10)}
    for enum, expected in [('AdsNetworkID', 'APPLOVIN UNITY IRONSRC ADMOB FB_INSTANT AMAZON JOLIBOX ADSBYGOOGLE TIKTOK TRADPLUS'),
                           ('AdsType', 'BANNER INTERSTITIAL REWARDED NATIVE RWD_INTER APP_OPEN')]:
        entries = types.get(('vgame.ads', enum), [])
        if [name for _, name in entries] != ['value__', *expected.split()]:
            raise ValueError('unsupported vgame enums')
        for value, (index, _) in enumerate(entries[1:]):
            at = defaults.get(index, sections[8][1])
            if at >= sections[8][1] or data[sections[8][0] + at] != value:
                raise ValueError('vgame enum value mismatch')


def mono_payload(data):
    """Accept a single stripped MonoBehaviour in Unity's v22 serialized format."""
    if len(data) < 64 or len(data) > 256 * 1024 or data[16] != 0:
        raise ValueError('unsupported Unity asset')
    _, _, version, _ = struct.unpack_from('>4I', data)
    metadata_size, size, offset = struct.unpack_from('>IQQ', data, 20)
    if version != 22 or size != len(data) or offset >= size or metadata_size > offset:
        raise ValueError('Unity header')
    r = Reader(data, 48)
    end = data.index(b'\0', r.pos, min(len(data), r.pos + 40))
    if not re.fullmatch(rb'6000\.3\.\d+f\d+', data[r.pos:end]):
        raise ValueError('unsupported Unity version')
    r.pos = end + 1
    if r.number() != 13 or r.take(1) != b'\0' or r.number() != 1:
        raise ValueError('unsupported Unity types')
    if r.number() != 114:
        raise ValueError('not MonoBehaviour')
    r.take(1 + 2 + 16 + 16)  # stripped flag, script index, script/hash IDs
    if r.number() != 1:
        raise ValueError('ambiguous Unity objects')
    r.pos = (r.pos + 3) & ~3
    r.take(8)
    start = struct.unpack('<Q', r.take(8))[0] + offset
    length, type_id = r.number(), r.number()
    if type_id != 0 or start < offset or start + length > len(data):
        raise ValueError('Unity object bounds')
    payload = data[start:start + length]
    name = Reader(payload, 28)
    if name.string() != 'ThirdPartyConfig':
        raise ValueError('not ThirdPartyConfig')
    return payload, name.pos


def parse_platform(r):
    formats = []
    if r.number() != 6:
        raise ValueError('unsupported formats')
    for kind in range(6):
        if r.number() != kind:
            raise ValueError('format order')
        displays = []
        for _ in range(r.count()):
            net, order = r.count(9), r.count(32)
            displays.append({'network_id': net, 'order': order, 'placement': r.string(),
                             'placement2nd': r.string(), 'useMultiPlacements': r.boolean(),
                             'placements': r.strings(), 'placement2nds': r.strings()})
        formats.append({'type': kind, 'displays': displays})
    ids = []
    for _ in range(r.count(10)):
        ids.append(r.count(9))
        if r.number() != 6:
            raise ValueError('usage formats')
        for kind in range(6):
            if r.number() != kind or r.number() not in (0, 1):
                raise ValueError('usage mapping')
    if len(set(ids)) != len(ids):
        raise ValueError('duplicate usage network')
    return formats


def parse_unity_asset(data, runtime_key):
    payload, start = mono_payload(data)
    results = []
    # Earlier fields vary in length. Locate the complete network collection,
    # validate every entry, then decode ios/android/web/huawei in schema order.
    for pos in range(start, len(payload) - 32, 4):
        if payload[pos:pos + 4] not in tuple(struct.pack('<I', n) for n in range(1, 11)):
            continue
        r = Reader(payload, pos)
        try:
            nets = {}
            for _ in range(r.count(10)):
                net = r.count(9)
                if net in nets:
                    raise ValueError('duplicate network')
                enabled, enable_key = r.boolean(), r.boolean()
                ios, android, web = r.string(), r.string(), r.string()
                for _ in range(2):  # AdsPlacementNames[]: type + names[]
                    for _ in range(r.count(6)):
                        r.count(5)
                        r.strings()
                nets[net] = (enabled, enable_key, android)
            if nets.get(2) != (1, 1, runtime_key):
                continue
            platforms = [parse_platform(r) for _ in range(4)]
            selected = []
            for f in platforms[1]:  # Android only; iOS is explicitly skipped.
                if f['type'] not in FIELDS:
                    continue
                for display in f['displays']:
                    if display['network_id'] != 2 or display['order'] != 1:
                        continue
                    values = ([*display['placements'], *display['placement2nds']] if display['useMultiPlacements']
                              else [display['placement'], display['placement2nd']])
                    for value in values:
                        if value:
                            if not UNIT.fullmatch(value):
                                raise ValueError('invalid LevelPlay unit')
                            selected.append({'field': FIELDS[f['type']], 'id': value,
                                             'slot': ('placement' if value == display['placement'] else 'placement2nd')})
            if selected:
                results.append(selected)
        except (ValueError, UnicodeError, struct.error):
            continue
    if len(results) != 1:
        raise ValueError('missing or ambiguous Android LevelPlay config')
    ids = {field: {row['id'] for row in results[0] if row['field'] == field} for field in FIELDS.values()}
    if ids['插屏聚合id'] & ids['激励视频聚合id']:
        raise ValueError('conflicting ad types')
    return results[0]


def inspect_levelplay_apk(path, manifest, package, runtime_key):
    if not re.search(r'\bpackage="' + re.escape(package) + r'"', manifest):
        raise ValueError('APK package mismatch')
    with zipfile.ZipFile(path) as apk:
        info = apk.getinfo('assets/bin/Data/Managed/Metadata/global-metadata.dat')
        if info.file_size > 24 * 1024 * 1024:
            raise ValueError('metadata limit')
        validate_metadata(apk.read(info))
        infos = [i for i in apk.infolist() if re.fullmatch(r'assets/bin/Data/[a-f0-9]{32}', i.filename) and i.file_size <= 256 * 1024]
        if len(infos) > 4096 or sum(i.file_size for i in infos) > 32 * 1024 * 1024:
            raise ValueError('Unity asset scan limit')
        matches = []
        for info in infos:
            data = apk.read(info)
            if b'ThirdPartyConfig' not in data:
                continue
            rows = parse_unity_asset(data, runtime_key)
            payload, start = mono_payload(data)
            tracking = Reader(payload, start)
            tracking.boolean()  # syncIds
            mobile = [tracking.boolean() for _ in range(18)]
            for _ in range(18):
                tracking.boolean()  # webGLDefine, not Android
            tracking.boolean()  # trackingConfig.debugLog
            android_key, _ios_key = tracking.string(), tracking.string()
            tracking.strings()  # androidUriSchemes
            tracking.string()  # iOSUrlIdentifier
            tracking.strings()  # iOSUrlSchemes
            tracking.strings()  # iOSUniversalLinkDomains
            matches.append({'asset': info.filename, 'rows': rows,
                            'appsflyer_android_key': android_key if mobile[4] else ''})
        if len(matches) != 1:
            raise ValueError('ambiguous ThirdPartyConfig asset')
        return matches[0]


def supplement_levelplay_apk(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None):
    needs_af = ('appsflyer' in str(fields.get('归因平台', '')).casefold()
                and fields.get('_af_key_status') != 'verified')
    if (not str(uid or '').isdigit() or not fields.get('_autodetector_report_complete')
            or not re.match(r'^LevelPlay\s*聚合', str(fields.get('最终判断', '')), re.I)
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or (all(fields.get(k) for k in FIELDS.values()) and not needs_af)
            or not fields.get('_levelplay_runtime_key')):
        return fields
    result = copy.deepcopy(fields)
    owned = session is None
    session = session or ApkReadSession()
    started = time.monotonic()
    def run(args, limit=3):
        remaining = 10 - (time.monotonic() - started)
        if remaining <= 0:
            raise ValueError('LevelPlay APK budget exceeded')
        r = runner([adb, *args], capture_output=True, text=True, timeout=min(limit, remaining))
        if r.returncode:
            raise ValueError('LevelPlay APK read failed')
        return r.stdout
    try:
        rows = re.findall(r'^package:([^\s]+)(?: uid:(\d+))?\s*$', run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]), re.M)
        if len(rows) != 1 or rows[0][1] not in ('', str(uid)) or rows[0][0] != fields.get('_detector_package'):
            raise ValueError('LevelPlay package/UID mismatch')
        package = rows[0][0]
        paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$', run(['shell', 'pm', 'path', '--user', str(int(uid)//100000), package]), re.M)
        if len(paths) != 1:
            raise ValueError('LevelPlay APK identity')
        remote = paths[0]
        size, stamp = read_apk_file_info(run, remote, with_identity=True)
        serial = run(['get-serialno']).strip()
        key = fields['_levelplay_runtime_key']['value']
        local, manifest = session.read(static_apk_identity(adb, serial, uid, package, remote, size, stamp),
            size=size, package=package, pull=lambda local: run(['pull', remote, str(local)], 8),
            manifest_reader=manifest_reader, timeout_seconds=lambda: max(.01, 10-(time.monotonic()-started)))
        evidence = session.static_result('levelplay_unity_' + key,
            lambda: inspect_levelplay_apk(local, manifest['text'], package, key))
        result['_levelplay_unity_evidence'] = dict(evidence, package=package, app_key=key)
        from af_key_validation import apply_verified_key, value_check
        af_key = value_check(evidence.get('appsflyer_android_key'))[0]
        if af_key:
            result = apply_verified_key(result, [*result.get('_af_key_evidence', []), {
                'source': 'unity_android_config', 'value': af_key, 'package': package,
                'path': evidence['asset'],
                'field': 'ThirdPartyConfig.trackingConfig.appFlyerConfig.androidKey'}])
        applied = []
        for field in FIELDS.values():
            candidates = [row for row in evidence['rows'] if row['field'] == field]
            if candidates and not result.get(field):
                result[field] = ', '.join(dict.fromkeys(row['id'] for row in candidates))
                applied.append(field)
                result.setdefault('广告ID来源详情', {})[field] = {'platform': 'levelplay', 'package': package,
                    'path': evidence['asset'], 'source': 'ThirdPartyConfig.adsConfig.android.formats',
                    'confidence': 'Android配置候选；主/第二广告位当前生效及展示待验证', 'candidates': candidates}
        if applied:
            result['_levelplay_unity_pending_validation'] = True
            result['广告ID识别来源'] = 'levelplay_unity_config'
        result['_levelplay_unity_read'] = '已核对Android平台、初始化Key及广告类型；提交回读后试播验证真实展示'
    except (ValueError, KeyError, OSError, UnicodeError, struct.error, zipfile.BadZipFile, subprocess.SubprocessError):
        result['_levelplay_unity_read'] = 'LevelPlay APK补查未完成（格式不支持、归属不匹配或超时）；不能据此判定无广告位'
    finally:
        if owned:
            session.close()
    return result


def levelplay_trial_ready(fields, package=None):
    """Typed same-package config permits a trial, never certifies a display."""
    evidence = fields.get('_levelplay_unity_evidence') or {}
    runtime = fields.get('_levelplay_runtime_key') or {}
    owner = fields.get('_detector_package')
    if (not fields.get('_autodetector_report_complete')
            or not re.match(r'^LevelPlay\s*聚合', str(fields.get('最终判断', '')), re.I)
            or not owner or evidence.get('package') != owner
            or (package is not None and package != owner)
            or not fields.get('_detector_pid') or runtime.get('pid') != fields['_detector_pid']
            or not runtime.get('value') or evidence.get('app_key') != runtime['value']
            or not re.fullmatch(r'assets/bin/Data/[a-f0-9]{32}', str(evidence.get('asset', '')))
            or any(fields.get(k) for k in ('_runtime_code', '_aggregation_evidence_conflict',
                '_foreground_review_required', '_detection_environment_review', '_network_blocking_dialog'))):
        return False
    groups = {}
    for field in FIELDS.values():
        actual = {v for v in re.split(r'[,，\s]+', str(fields.get(field) or '')) if v}
        proven = {row.get('id') for row in evidence.get('rows', [])
                  if row.get('field') == field and row.get('slot') in {'placement', 'placement2nd'}}
        if actual and (not actual <= proven or not all(UNIT.fullmatch(v) for v in actual)):
            return False
        groups[field] = actual
    return bool(any(groups.values()) and not groups['插屏聚合id'] & groups['激励视频聚合id'])


def levelplay_submission_note(fields):
    return ('Android平台、初始化Key和广告类型已核对；提交并回读后试播，真实展示成功才通过'
            if levelplay_trial_ready(fields) else
            'Android配置候选；参数归属尚未完整核对，待确认后提交')
