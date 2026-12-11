"""Keep app-owned TopOn and MAX ad units separate until a replay verifies one."""

import re
import time
import zipfile

from ad_unit_validation import MAX_UNIT, normalize_ad_unit_id
from apk_read_session import read_apk_file_info, static_apk_identity
from appsflyer_dex import Dex, Unsupported, invoke_regs, width
from tradplus_apk import scan_call_constants


INSERT = '插屏聚合id'
REWARD = '激励视频聚合id'
PLATFORMS = ('max', 'topon')
SOURCE = 'apk_owned_typed_multi_platform'
_DEFINITIONS = (
    ('max', INSERT, 'Lcom/applovin/mediation/ads/MaxInterstitialAd;', '<init>', 'Ljava/lang/String;'),
    ('max', REWARD, 'Lcom/applovin/mediation/ads/MaxRewardedAd;', 'getInstance', 'Ljava/lang/String;'),
    ('topon', INSERT, 'Lcom/secmtp/sdk/interstitial/api/ATInterstitial;', '<init>', 'Landroid/content/Context;'),
    ('topon', REWARD, 'Lcom/secmtp/sdk/rewardvideo/api/ATRewardVideoAd;', '<init>', 'Landroid/content/Context;'),
    ('topon', INSERT, 'Lcom/thinkup/interstitial/api/TUInterstitial;', '<init>', 'Landroid/content/Context;'),
    ('topon', REWARD, 'Lcom/thinkup/rewardvideo/api/TURewardVideoAd;', '<init>', 'Landroid/content/Context;'),
)
_SHAPES = {(owner, name): (platform, kind, first) for platform, kind, owner, name, first in _DEFINITIONS}
_INVOKE = {0x6e, 0x6f, 0x70, 0x71, 0x72, 0x74, 0x75, 0x76, 0x77, 0x78}


def _instructions(dex, index):
    units, registers, incoming, flags = dex.instructions(index)
    pcs = []
    pc = 0
    while pc < len(units):
        dex.check_time()
        pcs.append(pc)
        pc += width(units, pc)
    if pc != len(units):
        raise Unsupported('instruction bounds')
    return units, pcs, registers - incoming, flags


def _string(dex, units, pc):
    op = units[pc] & 255
    if op in {0x1a, 0x1b}:
        index = units[pc + 1] if op == 0x1a else units[pc + 1] | units[pc + 2] << 16
        return dex.string(index)
    return ''


def _field_type(dex, index):
    count, offset = dex.pair(80)
    if not 0 <= index < count:
        raise Unsupported('field index')
    return dex.type(dex.u16(offset + index * 8 + 2))


def _singleton_max_id(dex, owner, parent, initializer, method, position):
    """Follow a receiver's trivial getter to its publisher singleton initializer."""
    if initializer is None or position < 2:
        return ''
    units, pcs, this, flags = method
    getter_pc, move_pc, call_pc = pcs[position - 2:position + 1]
    if flags & 8 or units[getter_pc] & 255 not in {0x6e, 0x74} or units[move_pc] & 255 != 0x0c:
        return ''
    call_args = invoke_regs(units, call_pc)
    arg = 1 if units[call_pc] & 255 in {0x70, 0x76} else 0
    if len(call_args) <= arg or call_args[arg] != units[move_pc] >> 8 or invoke_regs(units, getter_pc) != [this]:
        return ''
    getter_index = units[getter_pc + 1]
    getter = dex.method(getter_index)
    if getter[0] not in {owner, parent} or getter[2:] != ((), 'Ljava/lang/String;') or getter_index not in dex.code:
        return ''
    gu, gp, gthis, gflags = _instructions(dex, getter_index)
    if (gflags & 8 or len(gp) != 2 or gu[0] & 255 != 0x54 or gu[0] >> 12 != gthis
            or gu[gp[1]] & 255 != 0x11 or gu[gp[1]] >> 8 != (gu[0] >> 8 & 15)):
        return ''
    field = gu[1]
    iu, ip, _, _ = _instructions(dex, initializer)
    if len(ip) < 6 or iu[0] & 255 != 0x22 or dex.type(iu[1]) != owner:
        return ''
    instance = iu[0] >> 8
    ctor, store = ip[1:3]
    if (iu[ctor] & 255 != 0x70 or dex.method(iu[ctor + 1]) != (owner, '<init>', (), 'V')
            or invoke_regs(iu, ctor) != [instance]
            or iu[store] & 255 != 0x69 or iu[store] >> 8 != instance
            or _field_type(dex, iu[store + 1]) != owner):
        return ''
    # The two remaining leading instructions must assign a constant directly.
    value_pc, setter_pc = ip[3:5]
    value = _string(dex, iu, value_pc)
    if not MAX_UNIT.fullmatch(value) or iu[setter_pc] & 255 != 0x6e:
        return ''
    setter_index = iu[setter_pc + 1]
    setter = dex.method(setter_index)
    if (setter[0] != getter[0] or setter[2:] != (('Ljava/lang/String;',), 'V')
            or setter_index not in dex.code
            or invoke_regs(iu, setter_pc) != [instance, iu[value_pc] >> 8]):
        return ''
    su, sp, sthis, sflags = _instructions(dex, setter_index)
    if sflags & 8 or len(sp) not in {2, 4} or su[sp[-1]] != 0x0e:
        return ''
    if len(sp) == 4:
        if (_string(dex, su, sp[0]) != '<set-?>' or su[sp[1]] & 255 != 0x71
                or dex.method(su[sp[1] + 1])[2:] != (
                    ('Ljava/lang/Object;', 'Ljava/lang/String;'), 'V')
                or invoke_regs(su, sp[1]) != [sthis + 1, su[sp[0]] >> 8]):
            return ''
    put = sp[-2]
    if (su[put] & 255 != 0x5b or su[put + 1] != field or su[put] >> 12 != sthis
            or (su[put] >> 8 & 15) != sthis + 1):
        return ''
    return value


def inspect_typed_platforms(apk, manifest, package, *, max_seconds=6):
    """Read exact format-specific SDK arguments in the target APK's own code."""
    if not re.search(r'\bpackage="' + re.escape(package) + r'"', manifest):
        raise Unsupported('APK ownership')
    owner_prefix = 'L' + package.replace('.', '/') + '/'
    deadline = time.monotonic() + max_seconds
    found = {platform: {INSERT: set(), REWARD: set()} for platform in PLATFORMS}
    with zipfile.ZipFile(apk) as archive:
        entries = [e for e in archive.infolist() if re.fullmatch(r'classes\d*\.dex', e.filename)]
        if (len(entries) > 20 or sum(e.file_size for e in entries) > 128 * 1024 * 1024
                or len({e.filename for e in entries}) != len(entries)):
            raise Unsupported('APK DEX scan budget')
        for entry in entries:
            data = archive.read(entry)
            if not any(owner.encode() in data for owner, _ in _SHAPES):
                continue
            dex = Dex(data, deadline)
            owned = {i: dex.method(i) for i in dex.code if
                     dex.type(dex.u16(dex.method_off + i * 8)).startswith(owner_prefix)}
            parents = {}
            for ci in range(dex.class_count):
                descriptor, parent = (dex.u32(dex.class_off + ci * 32 + offset) for offset in (0, 8))
                child = dex.type(descriptor)
                if child.startswith(owner_prefix) and parent != 0xffffffff:
                    parents[child] = dex.type(parent)
            initializers = {m[0]: i for i, m in owned.items() if m[1:] == ('<clinit>', (), 'V')}
            for index, method in owned.items():
                try:
                    decoded = _instructions(dex, index)
                    units, pcs, _, _ = decoded
                    targets = {}
                    for pos, pc in enumerate(pcs):
                        if units[pc] & 255 not in _INVOKE:
                            continue
                        mid = units[pc + 1]
                        row = dex.method(mid)
                        if row[:2] in _SHAPES:
                            platform, kind, first = _SHAPES[row[:2]]
                            expected = (first, 'Ljava/lang/String;' if platform == 'topon' else 'Landroid/content/Context;')
                            if row[2] == expected:
                                targets[mid] = (platform, kind, pos, row)
                    if not targets:
                        continue
                    direct = {pc: values for pc, _, values in scan_call_constants(dex, index, targets)}
                    for mid, (platform, kind, _, row) in targets.items():
                        for pos, pc in enumerate(pcs):
                            if units[pc] & 255 not in _INVOKE or units[pc + 1] != mid:
                                continue
                            args = direct.get(pc)
                            n = 2 if platform == 'topon' else 0 if row[1] == 'getInstance' else 1
                            value = args[n] if args and len(args) > n else ''
                            # scan_call_constants includes reachable calls even when the
                            # receiver ID came from the trivial getter rather than a const.
                            if not value and platform == 'max' and pc in direct:
                                value = _singleton_max_id(dex, method[0], parents.get(method[0]),
                                                          initializers.get(method[0]), decoded, pos)
                            value = normalize_ad_unit_id(value)
                            if (MAX_UNIT.fullmatch(value) if platform == 'max' else
                                    re.fullmatch(r'n[A-Za-z0-9]{8,40}', value)):
                                found[platform][kind].add(value)
                except (IndexError, Unsupported):
                    continue
    return {p: {k: ', '.join(sorted(v)) for k, v in units.items() if v}
            for p, units in found.items() if any(units.values())
            and all(len(v) <= 12 for v in units.values()) and not units[INSERT] & units[REWARD]}


def read_installation_identity(adb, serial, uid, package, *, runner, deadline):
    """Require the installed package, exact UID, and usable APK stat identity."""
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial or '') or not str(uid).isdigit():
        raise ValueError('设备或 UID 未核验')

    def run(args, timeout=3):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('multi-platform read budget')
        result = runner([adb, '-s', serial, *args], capture_output=True, text=True,
                        timeout=min(timeout, remaining))
        if result.returncode != 0:
            raise ValueError('APK read failed')
        return result.stdout

    owners = run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]).splitlines()
    if owners not in ([f'package:{package}'], [f'package:{package} uid:{uid}']):
        raise ValueError('目标 UID 未唯一匹配包名')
    matches = re.findall(r'^package:(/[^\r\n]+/base\.apk)$', run(
        ['shell', 'pm', 'path', '--user', str(int(uid) // 100000), package]), re.M)
    if len(matches) != 1:
        raise ValueError('APK path not unique')
    path = matches[0]
    size, stamp = read_apk_file_info(run, path, with_identity=True)
    identity = static_apk_identity(adb, serial, uid, package, path, size, stamp)
    if identity is None:
        raise ValueError('APK identity unavailable')
    return identity, run


def detect_installed_platforms(adb, serial, uid, package, *, manifest_reader, session, runner):
    """Read currently installed bytes under the same device, UID and APK identity."""
    deadline = time.monotonic() + 23
    identity, run = read_installation_identity(adb, serial, uid, package, runner=runner, deadline=deadline)
    base, size = identity[4:6]
    local, manifest = session.read(identity, size=size, package=package,
        pull=lambda target: run(['pull', base, str(target)], timeout=12),
        manifest_reader=manifest_reader, timeout_seconds=lambda: 5)
    result = session.static_result('typed_multi_platforms', lambda: inspect_typed_platforms(
        local, manifest['text'], package, max_seconds=max(0.05, min(6, deadline - time.monotonic()))))
    confirmed, _ = read_installation_identity(adb, serial, uid, package, runner=runner, deadline=deadline)
    if confirmed != identity:
        raise ValueError('APK identity changed')
    return result, list(identity)


def trial_candidates(fields, package):
    """Build independent submissions, applying the usual Activity/AF/key gates."""
    from automation_adaptation import detection_field_issue, get_applovin_sdk_key, validate_backend_fields
    found = fields.get('_multi_mediation_parameters') or {}
    if set(found) != set(PLATFORMS):
        return []
    candidates = []
    verdict = str(fields.get('最终判断') or '').casefold()
    max_key = get_applovin_sdk_key(fields)
    for platform in PLATFORMS:
        units = found[platform]
        def choose(kind):
            options = split_units(units.get(kind))
            detected = split_units(fields.get(kind)) if verdict.startswith(platform) else ()
            return next((unit for unit in detected if unit in options), options[0] if options else '')
        trial = {key: fields[key] for key in (
            '初始Activity', '归因平台', 'af_key', 'SDK列表', 'AppLovin SDK Key', '应用类型',
            '_af_key_status', '_af_key_evidence', '_recognition_rules', '_multi_mediation_scope') if key in fields}
        if max_key:
            trial['SDK列表'] = [row for row in fields.get('SDK列表', [])
                              if str(row.get('名称', '')).casefold() != 'applovin']
            trial['SDK列表'].append({'名称': 'AppLovin', 'key': max_key})
        trial.update(最终判断=('MAX' if platform == 'max' else 'TopOn') + '聚合（APK广告调用确认）',
                     广告ID识别来源=SOURCE, 插屏聚合id=choose(INSERT),
                     激励视频聚合id=choose(REWARD), _multi_mediation_parameters=found)
        issue = detection_field_issue(trial)
        af_only = bool(issue and issue[0] == 'AF_KEY_EMPTY')
        if (issue is None or af_only) and not validate_backend_fields(trial, package, allow_missing_af_key=af_only):
            candidates.append((platform, trial, af_only))
    return candidates


def split_units(value):
    return tuple(unit for unit in re.split(r'[,，\s]+', str(value or '')) if unit)


def admob_preferences_trial(fields, package):
    """Build a provisional pair from package-owned, typed AdMob settings."""
    from admob_assets import APP_ID, UNIT_ID
    from admob_preferences import EMPTY
    from automation_adaptation import detection_field_issue, validate_backend_fields

    app_id = fields.get('_admob_prefs_app_id')
    app = APP_ID.fullmatch(app_id) if isinstance(app_id, str) else None
    verdict = str(fields.get('最终判断') or '').strip()
    topon_hint = fields.get('_topon_sdk_candidate') or fields.get('_topon_config_candidate')
    # The retained cache is the source of truth while the main verdict is
    # unknown. Keep other providers' typed placements out of this trial.
    cached_only = (verdict in EMPTY and topon_hint and fields.get('_admob_prefs_candidate')
                   and fields.get('_admob_prefs_package') == package
                   and not (fields.get(INSERT) or fields.get(REWARD)))
    regular = (verdict == 'AdMob聚合（目标包聚合配置候选，待验证）'
               and fields.get('广告ID识别来源') == 'admob_preferences' and not topon_hint)
    if (not fields.get('_admob_prefs_pending_validation')
            or not (cached_only or regular)
            or fields.get('_detector_package') != package
            or not fields.get('_autodetector_report_complete')
            or not fields.get('ok', True)
            or not app or app[1] == '3940256099942544'
            or app_id != fields.get('_admob_config_app_id')
            or any(fields.get(flag) for flag in (
                '_runtime_code', '_detection_environment_review', '_foreground_review_required',
                '_network_blocking_dialog', '_aggregation_evidence_conflict', '_sdk_detection_evidence',
                '_detection_retry_regression', '_final_supplement_interruption',
                '_device_supplements_deferred', '_supplement_cadence_deferred',
                '_topon_init_call_detected', '_topon_config_scope', '_topon_apk_evidence',
                '_topon_load_mode_current_verified', '_topon_presets_pending_validation',
                '_tradplus_config_candidate', '_multi_mediation_parameters'))):
        return {}, []

    units = {}
    trial = dict(fields)
    ownership = fields.get('广告ID来源详情') or {}
    cached = fields.get('_admob_prefs_ad_units') or {}
    for kind in (INSERT, REWARD):
        configured = cached.get(kind) or ()
        values = tuple(configured) if cached_only else split_units(fields.get(kind))
        if not values:
            continue
        source = ownership.get(kind) or {}
        if ((not cached_only and (source.get('package') != package or source.get('platform') != 'admob'
                                  or set(values) != set(configured)))
                or any(not isinstance(unit, str) or not (match := UNIT_ID.fullmatch(unit)) or match[1] != app[1]
                       for unit in values)):
            return {}, []
        units[kind] = ', '.join(values)
        trial[kind] = values[0]
    if not units or set(split_units(units.get(INSERT))) & set(split_units(units.get(REWARD))):
        return {}, []
    trial.pop('_admob_prefs_pending_validation')
    trial.update(最终判断='AdMob聚合（配置试播）', 广告ID识别来源='admob_preferences', _admob_prefs_trial=True)
    issue = detection_field_issue(trial)
    af_only = bool(issue and issue[0] == 'AF_KEY_EMPTY')
    if (issue and not af_only) or validate_backend_fields(
            trial, package, allow_missing_af_key=af_only, allow_admob_preferences_trial=True):
        return {}, []
    return {'admob': units}, [('admob', trial, af_only)]


def may_try_other_platform(result):
    """Only a completed normal observation with no display qualifies."""
    return (not result.get('ok') and not result.get('replay_not_started')
            and result.get('replay_environment') == 'normal'
            and result.get('code') in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED', 'REPLAY_ID_CANDIDATES_EXHAUSTED'}
            and not any((result.get(k) or {}).get(flag) for k in ('interstitial', 'rewarded')
                        for flag in ('displayed', 'request_in_flight')))
