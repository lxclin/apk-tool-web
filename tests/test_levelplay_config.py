import copy
import json
import struct
import zipfile
from types import SimpleNamespace

import pytest

from levelplay_config import (SCHEMA, inspect_levelplay_apk, parse_unity_asset,
                              supplement_levelplay_apk, supplement_runtime_key, validate_metadata)
from adb_pusher import parse_autodetector_fields, build_backend_url
from automation_adaptation import build_aggregation_assessment, format_aggregation_fields

KEY = '7722fa8d'
PACKAGE = 'com.example.game'
I, I2, R, R2 = ('i' * 16, 'j' * 16, 'r' * 16, 's' * 16)


def u(n):
    return struct.pack('<I', n)


def text(s):
    b = s.encode()
    return u(len(b)) + b + b'\0' * (-len(b) % 4)


def metadata():
    sections = [b''] * 31
    counts = [0] * 31
    strings = bytearray(b'\0')
    def name(s):
        p = len(strings)
        strings.extend(s.encode() + b'\0')
        return p
    fields, types, defaults, values = bytearray(), bytearray(), bytearray(), bytearray()
    schemas = dict(SCHEMA)
    schemas[('vgame.ads', 'AdsNetworkID')] = 'value__ APPLOVIN UNITY IRONSRC ADMOB FB_INSTANT AMAZON JOLIBOX ADSBYGOOGLE TIKTOK TRADPLUS'
    schemas[('vgame.ads', 'AdsType')] = 'value__ BANNER INTERSTITIAL REWARDED NATIVE RWD_INTER APP_OPEN'
    for (ns, cls), names in schemas.items():
        start = len(fields) // 10
        for ordinal, field in enumerate(names.split()):
            idx = len(fields) // 10
            fields.extend(struct.pack('<IHI', name(field), 1, 0x04000000 + idx))
            if cls in ('AdsNetworkID', 'AdsType') and ordinal:
                defaults.extend(struct.pack('<IHI', idx, 1, len(values)))
                values.append(ordinal - 1)
        row = bytearray(76)
        struct.pack_into('<II', row, 0, name(cls), name(ns))
        struct.pack_into('<I', row, 20, start)
        struct.pack_into('<H', row, 56, len(names.split()))
        types.extend(row)
    for index, data, count in [(2, strings, len(strings)), (7, defaults, len(defaults)//10),
                               (8, values, len(values)), (11, fields, len(fields)//10), (19, types, len(types)//76)]:
        sections[index], counts[index] = data, count
    header = bytearray(380)
    struct.pack_into('<II', header, 0, 0xFAB11BAF, 39)
    result = bytearray()
    for index, data in enumerate(sections):
        struct.pack_into('<III', header, 8 + index * 12, 380 + len(result), len(data), counts[index])
        result.extend(data)
    return bytes(header + result)


def platform(ids, *, network=2):
    result = u(6)
    for kind in range(6):
        result += u(kind) + u(int(kind in ids))
        if kind in ids:
            a, b = ids[kind]
            result += u(network) + u(1) + text(a) + text(b) + u(0) + u(0) + u(0)
    # usages are separately typed and ordered.
    return result + u(1) + u(network) + u(6) + b''.join(u(k) + u(0) for k in range(6))


def asset(*, key=KEY, android=None, android_network=2, af_key='AndroidAFKey2026', ios_key='iOSAFKey2026', mobile_af=True):
    # Prefix contents are intentionally variable, not the real package offsets.
    payload = b'\0' * 28 + text('ThirdPartyConfig')
    payload += u(1) + b''.join(u(int(i == 4 and mobile_af)) for i in range(18)) + u(0)*18 + u(0)
    payload += text(af_key) + text(ios_key) + u(0) + text('ios.uri') + u(0) + u(0)
    payload += u(1) + u(2) + u(1) + u(1) + text('ios-key') + text(key) + text('') + u(0) + u(0)
    payload += platform({1: ('a'*16, 'b'*16), 2: ('c'*16, 'd'*16)})
    payload += platform(android if android is not None else {1: (I, I2), 2: (R, R2)}, network=android_network)
    payload += platform({}) + platform({})
    version = b'6000.3.25f1\0'
    info = version + u(13) + b'\0' + u(1) + u(114) + b'\0' * 35 + u(1)
    info += b'\0' * (-(48 + len(info)) % 4)
    info += struct.pack('<qQII', 1, 0, len(payload), 0)
    offset = (48 + len(info) + 15) & ~15
    header = bytearray(48)
    struct.pack_into('>4I', header, 0, 0, 0, 22, 0)
    struct.pack_into('>IQQ', header, 20, len(info), offset + len(payload), offset)
    return bytes(header) + info + b'\0' * (offset - 48 - len(info)) + payload


def apk(tmp_path, **options):
    path = tmp_path / 'base.apk'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('assets/bin/Data/Managed/Metadata/global-metadata.dat', metadata())
        z.writestr('assets/bin/Data/' + 'a'*32, asset(**options))
    return path


def snapshot():
    return {'ok': True, '最终判断': 'LevelPlay聚合', 'SDK列表': [{'名称': 'LevelPlay', 'key': '未找到'}],
            '_detector_pid': '123', '_detector_package': PACKAGE, '_autodetector_report_complete': True,
            '归因平台': 'Adjust', '初始Activity': 'example.Main', '插屏聚合id': '', '激励视频聚合id': '',
            '_levelplay_runtime_key': {'value': KEY, 'pid': '123'}}


def log(pid, content, tag='LevelPlaySDK'):
    return f'11-13 15:49:58.060 {pid} 456 I {tag}: {content}'


def test_actual_runtime_api_key_replaces_missing_label_and_survives_parser():
    lines = [log(123, '开始聚合平台检测...', 'ZGSDK.AutoDetector'),
             log(123, f'API: vb c - LevelPlay.init() appkey: {KEY}, userId: abc'),
             log(123, f'API: p a - init(appKey:{KEY})'),
             log(123, '最终判断: LevelPlay聚合', 'ZGSDK.AutoDetector'),
             log(123, 'LevelPlay:', 'ZGSDK.AutoDetector'),
             log(123, 'SDK Key: 未找到', 'ZGSDK.AutoDetector'),
             log(123, '日志分析:', 'ZGSDK.AutoDetector')]
    result = parse_autodetector_fields(lines)
    assert result['LevelPlay SDK Key'] == KEY
    assert next(s for s in result['SDK列表'] if s['名称'] == 'LevelPlay')['key'] == KEY


@pytest.mark.parametrize('lines', [[log(999, f'API: p a - init(appKey:{KEY})')],
    [log(123, f'hasIronSourceInit: {log(123, f"API: p a - init(appKey:{KEY})")}', 'ZGSDK.AutoMediaDetect')],
    [log(123, f'ADAPTER_API: init(appKey:{KEY})')]])
def test_foreign_pid_replayed_history_and_adapters_cannot_fill_key(lines):
    f = snapshot(); f.pop('_levelplay_runtime_key')
    supplement_runtime_key(f, lines)
    assert f['SDK列表'][0]['key'] == '未找到'
    assert '_levelplay_runtime_key' not in f


def test_runtime_key_conflicts_and_other_platform_fail_closed():
    f = snapshot()
    supplement_runtime_key(f, [log(123, f'API: p a - init(appKey:{k})') for k in [KEY, 'abcdef12']])
    assert f['_aggregation_evidence_conflict']
    f = snapshot(); f['最终判断'] = 'MAX聚合'
    supplement_runtime_key(f, [log(123, f'API: p a - init(appKey:{KEY})')])
    assert f['SDK列表'][0]['key'] == '未找到'


def test_android_slots_exclude_ios_and_keep_types(tmp_path):
    result = inspect_levelplay_apk(apk(tmp_path), f'<manifest package="{PACKAGE}"/>', PACKAGE, KEY)
    assert [(r['field'], r['id'], r['slot']) for r in result['rows']] == [
        ('插屏聚合id', I, 'placement'), ('插屏聚合id', I2, 'placement2nd'),
        ('激励视频聚合id', R, 'placement'), ('激励视频聚合id', R2, 'placement2nd')]


@pytest.mark.parametrize('options', [{'key': 'bad-key'}, {'android_network': 3},
    {'android': {1: (I, ''), 2: (I, '')}}, {'android': {1: ('video', '')}}])
def test_mismatch_foreign_network_overlapping_type_and_symbolic_units_rejected(options):
    with pytest.raises(ValueError):
        parse_unity_asset(asset(**options), KEY)


def test_unknown_metadata_schema_or_truncation_rejected():
    validate_metadata(metadata())
    for data in [metadata()[:400], metadata().replace(b'placement2nd\0', b'placementBAD\0'),
                 metadata()[:4] + u(38) + metadata()[8:]]:
        with pytest.raises(ValueError):
            validate_metadata(data)
    with pytest.raises(ValueError):
        parse_unity_asset(asset()[:-1], KEY)


def test_wrong_manifest_and_duplicate_config_assets_rejected(tmp_path):
    path = apk(tmp_path)
    with pytest.raises(ValueError):
        inspect_levelplay_apk(path, '<manifest package="com.other"/>', PACKAGE, KEY)
    with zipfile.ZipFile(path, 'a') as z:
        z.writestr('assets/bin/Data/' + 'b'*32, asset())
    with pytest.raises(ValueError):
        inspect_levelplay_apk(path, f'<manifest package="{PACKAGE}"/>', PACKAGE, KEY)


def test_supplement_owned_apk_parameters_allow_submit_then_replay(tmp_path):
    path = apk(tmp_path)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if 'packages' in args:
            output = f'package:{PACKAGE} uid:10001\n'
        elif 'path' in args:
            output = 'package:/installed/base.apk\n'
        elif 'stat' in args:
            output = f'{path.stat().st_size}:123:456'
        elif 'get-serialno' in args:
            output = 'device-a'
        elif 'pull' in args:
            from pathlib import Path
            Path(args[-1]).write_bytes(path.read_bytes()); output = ''
        else:
            pytest.fail(str(args))
        assert kwargs['timeout'] <= 10
        return SimpleNamespace(returncode=0, stdout=output)
    original = snapshot()
    result = supplement_levelplay_apk(original, 'adb', '10001', runner=run,
        manifest_reader=lambda *a, **kw: {'ok': True, 'text': f'<manifest package="{PACKAGE}"/>'})
    assert result['插屏聚合id'] == f'{I}, {I2}'
    assert result['激励视频聚合id'] == f'{R}, {R2}'
    assert not original['插屏聚合id']
    assert result['_levelplay_unity_pending_validation']
    assert build_aggregation_assessment(result)['auto_submit']
    assert result['_af_key_status'] == 'verified'
    assert result['af_key'] == 'AndroidAFKey2026'
    from automation_adaptation import validate_backend_fields
    assert validate_backend_fields(result, PACKAGE) == []
    from urllib.parse import parse_qs, urlparse
    query = parse_qs(urlparse(build_backend_url(result, PACKAGE)).fragment.split('?', 1)[1])
    assert query['aggr_chaping_id'] == [I]
    assert query['aggr_jilishipin_id'] == [R]
    assert '提交并回读后试播' in format_aggregation_fields(result)
    # Already complete runtime IDs require zero device reads.
    again = supplement_levelplay_apk(result, 'adb', '10001', runner=lambda *a, **kw: pytest.fail('unexpected read'), manifest_reader=None)
    assert again == result


def test_foreign_package_and_missing_runtime_key_never_read_apk():
    f = snapshot()
    result = supplement_levelplay_apk(f, 'adb', '10001', manifest_reader=None,
        runner=lambda *a, **kw: SimpleNamespace(returncode=0, stdout='package:com.foreign uid:10001\n'))
    assert not result['插屏聚合id'] and '_levelplay_unity_evidence' not in result
    f.pop('_levelplay_runtime_key')
    assert supplement_levelplay_apk(f, 'adb', '10001', manifest_reader=None,
        runner=lambda *a, **kw: pytest.fail('unexpected read')) == f


def test_existing_values_and_old_round_keys_are_not_overwritten(tmp_path):
    f = snapshot(); f['SDK列表'][0]['key'] = 'abcdef12'
    supplement_runtime_key(f, [log(123, f'API: p a - init(appKey:{KEY})')])
    assert f['SDK列表'][0]['key'] == 'abcdef12'
    assert f['_aggregation_evidence_conflict']
    lines = [log(123, f'API: p a - init(appKey:{KEY})'),
             log(123, '开始聚合平台检测...', 'ZGSDK.AutoDetector'),
             log(123, '最终判断: LevelPlay聚合', 'ZGSDK.AutoDetector'),
             log(123, '日志分析:', 'ZGSDK.AutoDetector')]
    assert '_levelplay_runtime_key' not in parse_autodetector_fields(lines)


def test_encoded_cache_is_reported_as_unsupported_not_no_units():
    from mediation_config import supplement_family_config
    def run(args, **kwargs):
        return SimpleNamespace(returncode=0, stdout=(f'package:{PACKAGE}\n' if 'packages' in args else
            '<map><string name="last_response">AWRTXo5ocEncoded</string></map>'))
    f = supplement_family_config(snapshot(), 'adb', '10001', runner=run)
    assert '不能据此判断无广告位' in f['_mediation_config_read']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_manual_navigation_levelplay_candidates_prefill_without_enabling_auto_submit():
    from urllib.parse import parse_qs, urlparse
    from automation_adaptation import validate_backend_fields
    f = snapshot()
    f.update({'插屏聚合id': 'fixtureunit00003, fixtureunit00004',
              '激励视频聚合id': 'fixtureunit00002, fixtureunit00001',
              '_levelplay_unity_pending_validation': True,
              '归因平台': 'AppsFlyer, AppMetrica',
              'af_key': 'ExampleLevelPlayAfKey123', '_af_key_status': 'candidate'})
    original = copy.deepcopy(f)
    query = parse_qs(urlparse(build_backend_url(f, PACKAGE)).fragment.split('?', 1)[1])
    assert query['aggr_platform'] == ['level_play']
    assert query['aggr_chaping_id'] == ['fixtureunit00003']
    assert query['aggr_jilishipin_id'] == ['fixtureunit00002']
    assert query['activity_main_page'] == ['example.Main']
    assert 'af_key' not in query
    assert f == original
    assert not build_aggregation_assessment(f)['auto_submit']
    assert validate_backend_fields(f, PACKAGE)
    f['_aggregation_evidence_conflict'] = 'platform conflict'
    query = parse_qs(urlparse(build_backend_url(f, PACKAGE)).fragment.split('?', 1)[1])
    assert not any(k in query for k in ('aggr_platform', 'aggr_chaping_id', 'aggr_jilishipin_id'))


def test_automatic_browser_submission_still_rejects_static_candidates_before_opening(monkeypatch):
    import automation_adaptation as automation
    f = snapshot()
    f.update({'插屏聚合id': I, '激励视频聚合id': R, '_levelplay_unity_pending_validation': True})
    monkeypatch.setattr(automation.subprocess, 'run', lambda *a, **kw: pytest.fail('must not open browser'))
    assert automation.auto_submit_backend_url(f, PACKAGE)['code'] == 'BACKEND_VALIDATION_FAILED'


def trial_fields(tmp_path):
    from af_key_validation import apply_verified_key
    e = inspect_levelplay_apk(apk(tmp_path), f'<manifest package="{PACKAGE}"/>', PACKAGE, KEY)
    f = snapshot()
    f.update({'归因平台': 'AppsFlyer, AppMetrica', '插屏聚合id': f'{I}, {I2}',
              '激励视频聚合id': f'{R}, {R2}', '_levelplay_unity_pending_validation': True,
              '_levelplay_unity_evidence': dict(e, package=PACKAGE, app_key=KEY)})
    return apply_verified_key(f, [{'source': 'unity_android_config', 'value': e['appsflyer_android_key'],
        'package': PACKAGE, 'path': e['asset'], 'field': 'trackingConfig.appFlyerConfig.androidKey'}])


def test_verified_android_config_allows_af_url_payload_and_trial_without_display_claim(tmp_path):
    from automation_adaptation import (detection_field_issue, validate_backend_fields,
                                      build_backend_submission_payload)
    from levelplay_config import levelplay_trial_ready
    f = trial_fields(tmp_path)
    assert levelplay_trial_ready(f, PACKAGE)
    assert detection_field_issue(f) is None
    assert validate_backend_fields(f, PACKAGE) == []
    assert build_aggregation_assessment(f)['auto_submit']
    payload = build_backend_submission_payload(f, PACKAGE)
    assert payload['af_key'] == 'AndroidAFKey2026'
    assert payload['aggr_chaping_id'] == I and payload['aggr_jilishipin_id'] == R
    assert 'aggr_chaping_id' in build_backend_url(f, PACKAGE)
    assert not f.get('_af_key_missing_replay_verified')
    assert '真实展示成功才通过' in format_aggregation_fields(f)
    # Manual package changes cannot submit the old package's configuration.
    assert validate_backend_fields(f, 'com.other.game')


@pytest.mark.parametrize('mutation', ['pid', 'key', 'package', 'unit', 'types', 'runtime', 'conflict', 'footer'])
def test_trial_requires_matching_runtime_package_keys_types_and_complete_report(tmp_path, mutation):
    from levelplay_config import levelplay_trial_ready
    from automation_adaptation import validate_backend_fields
    f = trial_fields(tmp_path)
    if mutation == 'pid': f['_levelplay_runtime_key']['pid'] = '999'
    if mutation == 'key': f['_levelplay_unity_evidence']['app_key'] = 'bad-key'
    if mutation == 'package': f['_levelplay_unity_evidence']['package'] = 'com.foreign.game'
    if mutation == 'unit': f['插屏聚合id'] = 'z'*16
    if mutation == 'types': f['激励视频聚合id'] = I
    if mutation == 'runtime': f['_runtime_code'] = 'APP_LAUNCH_NOT_CONFIRMED'
    if mutation == 'conflict': f['_aggregation_evidence_conflict'] = 'other platform'
    if mutation == 'footer': f['_autodetector_report_complete'] = False
    assert not levelplay_trial_ready(f, PACKAGE)
    assert validate_backend_fields(f, PACKAGE)


def test_android_af_config_never_uses_ios_or_disabled_vendor(tmp_path):
    f = inspect_levelplay_apk(apk(tmp_path, af_key='AndroidKeyABC', ios_key='DifferentIOSKey'),
        f'<manifest package="{PACKAGE}"/>', PACKAGE, KEY)
    assert f['appsflyer_android_key'] == 'AndroidKeyABC'
    f = inspect_levelplay_apk(apk(tmp_path, mobile_af=False), f'<manifest package="{PACKAGE}"/>', PACKAGE, KEY)
    assert f['appsflyer_android_key'] == ''


def test_submit_and_readback_precede_replay_and_only_display_passes(tmp_path):
    from tests.test_backend_write_guard import Backend, URL
    from backend_write_guard import BackendWriteJournal
    from automation_adaptation import submit_backend_via_api, build_backend_submission_payload
    from ad_replay import AdReplayEvaluator, ReplayExpectation
    f = trial_fields(tmp_path)
    payload = build_backend_submission_payload(f, PACKAGE)
    backend = Backend(dict(payload, af_key=None, aggr_chaping_id=None, aggr_jilishipin_id=None))
    submitted = submit_backend_via_api(f, PACKAGE, api_url=URL, x_token='test-x', token='test-token',
        session=backend.session, journal=BackendWriteJournal(tmp_path/'journal'), readback_delay_seconds=0)
    assert submitted['ok'] and submitted['device_verification'] == 'pending_replay'
    assert backend.record['af_key'] == 'AndroidAFKey2026'
    assert backend.record['aggr_chaping_id'] == I
    ev = AdReplayEvaluator(ReplayExpectation.from_values(I, R, 'LevelPlay聚合'))
    assert ev.result(timed_out=True)['code'] == 'REPLAY_NOT_TRIGGERED'
    for unit, kind in [(I, 'interstitial'), (R, 'reward')]:
        for status in ['load_start', 'load_success', 'display_start']:
            ev.feed('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
                'status': status, 'platform': 'LEVEL_PLAY', 'adUnitId': unit, 'adType': kind, 'session_id': 'trial'}))
    assert not ev.result()['ok']  # A successful load is not a display.
    for unit, kind in [(I, 'interstitial'), (R, 'reward')]:
        ev.feed('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
            'status': 'display_success', 'platform': 'LEVEL_PLAY', 'adUnitId': unit, 'adType': kind, 'session_id': 'trial'}))
    assert ev.result()['code'] == 'AGGREGATION_REPLAY_SUCCESS'


def test_af_conflict_remains_blocked_even_when_ad_config_is_trial_ready(tmp_path):
    from af_key_validation import apply_verified_key
    from automation_adaptation import validate_backend_fields
    f = trial_fields(tmp_path)
    f = apply_verified_key(f, [*f['_af_key_evidence'], {'source': 'appsflyer_preferences', 'value': 'OtherAFKeyXYZ'}])
    assert f['_af_key_status'] == 'conflict'
    assert validate_backend_fields(f, PACKAGE)


def test_trial_no_fill_and_partial_display_keep_distinct_outcomes(tmp_path):
    from ad_replay import AdReplayEvaluator, ReplayExpectation, accept_single_format_replay
    f = trial_fields(tmp_path)
    ex = ReplayExpectation.from_values(I, R, f['最终判断'])
    ev = AdReplayEvaluator(ex)
    for unit, kind in [(I, 'interstitial'), (R, 'reward')]:
        for status in ['load_start', 'load_failed']:
            ev.feed('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
                'status': status, 'platform': 'LEVEL_PLAY', 'adUnitId': unit, 'adType': kind,
                'session_id': 'trial', 'errorCode': 3, 'errorMessage': 'No Fill'}))
    failed = accept_single_format_replay(ev.result(timed_out=True))
    assert not failed['ok'] and failed['code'] == 'REPLAY_TIMEOUT'
    for status in ['load_success', 'display_start', 'display_success']:
        ev.feed('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
            'status': status, 'platform': 'LEVEL_PLAY', 'adUnitId': R, 'adType': 'reward', 'session_id': 'trial'}))
    partial = accept_single_format_replay(ev.result(timed_out=True))
    assert partial['ok'] and partial['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert partial['rewarded']['displayed'] and not partial['interstitial']['displayed']
    assert partial['interstitial']['errors']
