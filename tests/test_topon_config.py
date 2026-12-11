import json
import sqlite3
import struct
import subprocess
from types import SimpleNamespace

import pytest

from mediation_config import supplement_family_config
from topon_config import (fastkv_strings, extract_topon_strategies, supplement_topon_config)
from automation_adaptation import (build_backend_submission_payload, build_aggregation_assessment,
                                   format_aggregation_fields, format_detection_review_evidence,
                                   detect_aggregation_with_one_retry)
from ad_replay import AdReplayEvaluator, ReplayExpectation


def pack(records):
    payload = bytearray()
    for key, value, flags in records:
        key, value = key.encode(), value.encode() if isinstance(value, str) else value
        payload += bytes([flags, len(key)]) + key
        payload += struct.pack('<I' if (flags & 63) >= 9 else '<H', len(value)) + value
    checksum = 0
    for offset in range(0, len(payload), 8):
        checksum ^= int.from_bytes(payload[offset:offset+8].ljust(8, b'\0'), 'little')
    checksum = ((checksum << 32) | (checksum >> 32)) & ((1 << 64) - 1)
    return struct.pack('<iQ', len(payload), checksum) + payload + bytes(16)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'db.sqlite'
    with sqlite3.connect(path) as connection:
        connection.execute('create table sdkconfig(key text,type text,value text)')
        connection.execute("insert into sdkconfig values('appABC','AP_SY','{}')")
    return path.read_bytes()


def strategy(format):
    return json.dumps({'format': format, 's2shb_list': [
        {'unit_id': 'network-source-id', 'content': {'placement_id': 'network-placement'}}]}).encode()


def snapshot():
    return pack([('appABCninter01_PL_SY', 'a'*32, 0x46),
                 ('appABCnreward1_PL_SY', 'b'*32, 0x46)])


def fields():
    return {'ok': True, '最终判断': 'TopOn聚合（日志与配置综合分析确认）',
            '初始Activity': 'com.example.Main', '归因平台': 'AppsFlyer, Adjust',
            '插屏聚合id': '', '激励视频聚合id': ''}


def test_live_records_only_not_deleted_hashes_or_padding(database):
    index = pack([('appABCninter01_PL_SY', 'c'*32, 0x86),
                  ('appABCninter01_PL_SY', 'a'*32, 0x46)])
    requested = []
    def external(name):
        requested.append(name)
        return strategy(3)
    result = extract_topon_strategies(database, index, external)
    assert result['插屏聚合id'] == ['ninter01']
    assert requested == ['a'*32]


def test_format_from_root_never_network_unit_or_nested_format(database):
    result = extract_topon_strategies(database, snapshot(),
                                     lambda name: strategy(3 if name == 'a'*32 else 1))
    assert result == {'插屏聚合id': ['ninter01'], '激励视频聚合id': ['nreward1']}
    assert 'network' not in str(result)


@pytest.mark.parametrize('kind', [6, 9])
def test_inline_json_and_large_strings(database, kind):
    index = pack([('appABCnreward1_PL_SY', strategy('1'), kind)])
    result = extract_topon_strategies(database, index, lambda name: pytest.fail('inline'))
    assert result['激励视频聚合id'] == ['nreward1']


def test_app_scope_and_strategy_key_exclude_unrelated_values(database):
    index = pack([('otherAppnreward1_PL_SY', strategy(1), 6),
                  ('appABCnetwork-source-id', strategy(1), 6)])
    assert not any(extract_topon_strategies(database, index, lambda _: b'').values())


def test_conflicting_formats_for_same_id_are_not_auto_filled(tmp_path):
    path = tmp_path / 'conflict.db'
    with sqlite3.connect(path) as connection:
        connection.execute('create table sdkconfig(key text,type text)')
        connection.executemany('insert into sdkconfig values(?,?)',
                               [('appABC','AP_SY'), ('appDEF','AP_SY')])
    index = pack([('appABCnshared1_PL_SY', strategy(1), 6),
                  ('appDEFnshared1_PL_SY', strategy(3), 6)])
    with pytest.raises(ValueError, match='conflicting formats'):
        extract_topon_strategies(path.read_bytes(), index, lambda _: b'')


@pytest.mark.parametrize('raw', [b'', b'garbage', strategy(0), strategy(2), strategy(4),
                               b'{"format":1}', b'[]', b'{"format":3,"hb_list":[]}'])
def test_missing_unknown_or_untyped_strategy_does_not_create_ids(database, raw):
    assert not any(extract_topon_strategies(database, snapshot(), lambda _: raw).values())


@pytest.mark.parametrize('mutation', ['checksum', 'truncated', 'negative-length', 'bad-filename'])
def test_corrupt_or_unsafe_fastkv_is_rejected(mutation):
    index = bytearray(snapshot())
    if mutation == 'checksum': index[13] ^= 1
    elif mutation == 'truncated': index = index[:20]
    elif mutation == 'negative-length': index[:4] = struct.pack('<i', -1)
    else: index = pack([('appABCnreward1_PL_SY', '../../outside', 0x46)])
    with pytest.raises(ValueError): fastkv_strings(index)


def device_runner(database, *, shared_uid=False, fail_reads=False, bad_index=False):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if 'packages' in args:
            text = 'package:com.example.game uid:10001\n'
            if shared_uid: text += 'package:com.other.game uid:10001\n'
            return SimpleNamespace(returncode=0, stdout=text)
        # ADB exec-out can return exit=0 for remote errors. Never choose this mode.
        if 'run-as' in args: return SimpleNamespace(returncode=0, stdout=b'run-as: not debuggable\n')
        if '-c' in args and 'su' in args and '0' not in args:
            return SimpleNamespace(returncode=0, stdout=b"su: invalid uid/gid '-c'\n")
        if fail_reads: return SimpleNamespace(returncode=1, stdout=b'')
        path = args[-1]
        if path.endswith('.db'): data = database
        elif path.endswith('.kva'): data = b'bad' if bad_index else snapshot()
        elif path.endswith('.kvb'): data = snapshot()
        else: data = strategy(3 if path.endswith('a'*32) else 1)
        return SimpleNamespace(returncode=0, stdout=data)
    return run, calls


@pytest.mark.parametrize(('primary', 'backup', 'expected'), [
    (pack([]), pack([]), 'SUSPECTED_WHITE_PACKAGE'),
    (pack([]), snapshot(), 'AGGREGATION_RESULT_INCOMPLETE'),
    (pack([]), b'corrupt', 'AGGREGATION_RESULT_INCOMPLETE'),
    (b'corrupt', pack([]), 'AGGREGATION_RESULT_INCOMPLETE'),
    (pack([('otherAppnreward1_PL_SY', strategy(1), 6)]), pack([]), 'AGGREGATION_RESULT_INCOMPLETE'),
])
def test_only_confirmed_empty_strategy_copies_reach_low_install_rule(database, primary, backup, expected):
    from automation_adaptation import detection_field_issue

    default_run, _ = device_runner(database)

    def run(args, **kwargs):
        suffix = args[-1][-4:]
        if suffix in {'.kva', '.kvb'}:
            return SimpleNamespace(returncode=0, stdout=primary if suffix == '.kva' else backup)
        return default_run(args, **kwargs)

    result = fields()
    result.update({'最终判断': '', '_autodetector_report_complete': True,
                   '_autodetector_final_verdict': '未检测到主要聚合平台',
                   '_topon_config_candidate': True, '_topon_sdk_candidate': True,
                   '_google_play_installs': 1000})
    supplement_topon_config(result, 'adb', '10001', runner=run)
    assert detection_field_issue(result)[0] == expected
    if expected == 'SUSPECTED_WHITE_PACKAGE':
        assert detection_field_issue(dict(result, _google_play_installs=180000))[0] == 'AGGREGATION_TYPE_EMPTY'
        assert detection_field_issue(dict(result, _topon_init_call_detected=True))[0] == 'AGGREGATION_RESULT_INCOMPLETE'
        assert detection_field_issue(dict(result, _autodetector_report_complete=False))[0] == 'DETECTION_REPORT_INCOMPLETE'


def test_dispatch_submission_and_exact_id_replay_pipeline(database):
    run, calls = device_runner(database)
    f = fields()
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert f['插屏聚合id'] == 'ninter01'
    assert f['激励视频聚合id'] == 'nreward1'
    assert f['广告ID来源详情']['插屏聚合id']['package'] == 'com.example.game'
    assert f['广告ID识别来源'] == 'topon_config_strategy'
    assessment = build_aggregation_assessment(f)
    assert assessment['confidence'] == '高' and assessment['auto_submit']
    assert assessment['submit_mode'] == 'full'
    detected = detect_aggregation_with_one_retry('com.example.game', lambda: f, first_fields=f)
    assert detected['ok']
    payload = build_backend_submission_payload(f, 'com.example.game')
    assert payload['aggr_platform'] == 'topon'
    assert payload['aggr_chaping_id'] == 'ninter01'
    assert payload['aggr_jilishipin_id'] == 'nreward1'
    assert 'TopOn数据库与有效策略缓存' in format_aggregation_fields(f)
    assert 'TopOn 策略缓存' in format_detection_review_evidence(f)
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values('ninter01', 'nreward1', 'TopOn聚合'))
    evaluator.feed('UnityAds: Started showing ad for placement network-placement')
    assert not evaluator.complete
    for format, unit in [('interstitial','ninter01'), ('rewarded','nreward1')]:
        evaluator.feed('ZGSDK.mediationEvent: '+json.dumps({
            'platform':'TopOn','adType':format,'adUnitId':unit,'status':'load_success'}))
    assert not evaluator.complete
    for format, unit in [('interstitial','ninter01'), ('rewarded','nreward1')]:
        evaluator.feed('ZGSDK.mediationEvent: '+json.dumps({
            'platform':'TopOn','adType':format,'adUnitId':unit,'status':'display_success'}))
    assert evaluator.complete


def test_bad_a_snapshot_falls_back_to_b(database):
    run, calls = device_runner(database, bad_index=True)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=run)
    assert f['插屏聚合id'] == 'ninter01'
    assert any(call[-1].endswith('.kvb') for call in calls)


def test_existing_unit_is_preserved_only_missing_format_is_filled(database):
    run, _ = device_runner(database)
    f = fields(); f['插屏聚合id'] = 'existing-inter'
    supplement_topon_config(f, 'adb', '10001', runner=run)
    assert f['插屏聚合id'] == 'existing-inter'
    assert f['激励视频聚合id'] == 'nreward1'


@pytest.mark.parametrize('shared,fail', [(True, False), (False, True)])
def test_unreadable_or_shared_uid_never_fabricates_ids(database, shared, fail):
    run, calls = device_runner(database, shared_uid=shared, fail_reads=fail)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=run)
    assert not f['插屏聚合id'] and not f['激励视频聚合id']
    assert not build_aggregation_assessment(f)['auto_submit']
    if shared: assert len(calls) == 1


def test_timeout_and_non_topon_are_bounded():
    def timeout(args, **kwargs): raise subprocess.TimeoutExpired(args, kwargs['timeout'])
    f = supplement_topon_config(fields(), 'adb', '10001', runner=timeout)
    assert 'TimeoutExpired' in f['_topon_config_read']
    f = fields(); f['最终判断'] = 'MAX聚合'
    supplement_topon_config(f, 'adb', '10001', runner=lambda *a, **k: pytest.fail('unrelated'))
    assert not f['插屏聚合id']


def test_total_read_budget_stops_before_more_device_commands(database, monkeypatch):
    clock = iter([0, 3, 6, 9])
    monkeypatch.setattr('topon_config.time.monotonic', lambda: next(clock))
    run, calls = device_runner(database)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=run)
    assert len(calls) == 2  # UID query and first permission attempt, then deadline.
    assert 'TimeoutExpired' in f['_topon_config_read']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_conflict_is_not_bypassed_by_loading_old_backup(database, tmp_path):
    path = tmp_path / 'two-apps.db'
    path.write_bytes(database)
    with sqlite3.connect(path) as connection:
        connection.execute("insert into sdkconfig values('appDEF','AP_SY','{}')")
    run, calls = device_runner(path.read_bytes())
    conflicting = pack([('appABCnshared1_PL_SY', strategy(1), 6),
                        ('appDEFnshared1_PL_SY', strategy(3), 6)])
    def wrapped(args, **kwargs):
        if args[-1].endswith('.kva'):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout=conflicting)
        return run(args, **kwargs)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=wrapped)
    assert f['_aggregation_evidence_conflict']
    assert not any(call[-1].endswith('.kvb') for call in calls)
    assert not build_aggregation_assessment(f)['auto_submit']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_external_read_limit_applies_even_to_unreadable_strategies(database):
    index = pack([(f'appABCnlimit{i:03}_PL_SY', 'a'*32, 0x46) for i in range(17)])
    reads = []
    def unreadable(name):
        reads.append(name)
        return b''
    with pytest.raises(ValueError, match='limit exceeded'):
        extract_topon_strategies(database, index, unreadable)
    assert len(reads) == 16


def unknown_fields(config=True):
    from adb_pusher import parse_autodetector_fields
    return parse_autodetector_fields([
        'ZGSDK.AutoDetector: 开始聚合平台检测...',
        f'ZGSDK.mDetector: TopOn: 0 (有TopOn配置: {str(config).lower()})',
        'ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台',
        'ZGSDK.AutoDetector: 初始页面Activity: com.example.Main',
        'ZGSDK.AutoDetector: 应用类型: Flutter',
        'ZGSDK.AutoDetector: AppLovin:',
        'ZGSDK.AutoDetector: SDK Key: 未找到',
        'ZGSDK.AutoDetector: IronSource:',
        'ZGSDK.AutoDetector: 激励视频聚合id: video',
        'ZGSDK.AutoDetector: 插屏聚合id: inter',
        'ZGSDK.AutoDetector: 归因平台: [AppsFlyer, Adjust]',
        'ZGSDK.AutoDetector: 日志分析:',
    ])


def test_unknown_platform_current_hint_recovers_from_verified_strategy(database):
    from automation_adaptation import detection_field_issue
    f = unknown_fields()
    assert f['_topon_config_candidate']
    assert '有TopOn配置: true' in f['完整日志']
    run, _ = device_runner(database)
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert f['_aggregation_platform_corrected'] == 'unknown_to_topon_config'
    assert f['_raw_aggregation_verdict'] == '未检测到主要聚合平台'
    assert f['插屏聚合id'] == 'ninter01' and f['激励视频聚合id'] == 'nreward1'
    assert detection_field_issue(f) is None
    assessment = build_aggregation_assessment(f)
    assert assessment['method'] == '目标包TopOn配置补查'
    assert assessment['auto_submit']
    assert build_backend_submission_payload(f, 'com.example.game')['aggr_platform'] == 'topon'


@pytest.mark.parametrize('config', [False, None])
def test_no_positive_config_hint_does_not_probe_from_sdk_names(database, config):
    f = unknown_fields(False)
    if config is None:
        f.pop('_topon_config_candidate', None)
    f['SDK列表'].append({'名称': 'TopOn', 'key': ''})
    supplement_family_config(f, 'adb', '10001', runner=lambda *a, **k: pytest.fail('SDK only'))
    assert f['最终判断'] == '未检测到主要聚合平台'


def test_hint_is_limited_to_latest_round_and_latest_value():
    from adb_pusher import parse_autodetector_fields
    yes = 'ZGSDK.mDetector: TopOn: 0 (有TopOn配置: true)'
    no = 'ZGSDK.mDetector: TopOn: 0 (有TopOn配置: false)'
    assert not parse_autodetector_fields([yes, no])['_topon_config_candidate']
    assert '_topon_config_candidate' not in parse_autodetector_fields([
        yes, 'ZGSDK.AutoDetector: 开始聚合平台检测...',
        'ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台'])


@pytest.mark.parametrize('extra', [
    {'最终判断': 'MAX聚合'}, {'_aggregation_evidence_conflict': 'conflict'},
    {'插屏聚合id': 'other-unit'}, {'AppLovin SDK Key': 'other-key'},
    {'_runtime_code': 'LOGCAT_ENDED'},
])
def test_unknown_topon_probe_does_not_override_other_evidence(extra):
    f = unknown_fields(); f.update(extra)
    before = dict(f)
    supplement_family_config(f, 'adb', '10001', runner=lambda *a, **k: pytest.fail('protected'))
    assert f == before


@pytest.mark.parametrize('shared,failed', [(True, False), (False, True)])
def test_unknown_topon_probe_failure_stays_reviewable_not_white(database, shared, failed):
    from automation_adaptation import detection_field_issue, non_game_empty_backend_note
    f = unknown_fields(); f['_google_play_installs'] = 1000
    run, _ = device_runner(database, shared_uid=shared, fail_reads=failed)
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert f['最终判断'] == '未检测到主要聚合平台'
    assert detection_field_issue(f)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert non_game_empty_backend_note(f) == ''
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_unknown_topon_empty_strategy_does_not_promote(database):
    f = unknown_fields()
    run, _ = device_runner(database)
    def empty(args, **kwargs):
        if args[-1].endswith('.kva'):
            return SimpleNamespace(returncode=0, stdout=pack([]))
        return run(args, **kwargs)
    supplement_family_config(f, 'adb', '10001', runner=empty)
    assert f['最终判断'] == '未检测到主要聚合平台'
    assert not f.get('_aggregation_platform_corrected')


def test_unknown_topon_multiple_app_scopes_do_not_promote(database, tmp_path):
    path = tmp_path / 'multiple.db'; path.write_bytes(database)
    with sqlite3.connect(path) as connection:
        connection.execute("insert into sdkconfig values('appDEF','AP_SY','{}')")
    f = unknown_fields()
    run, _ = device_runner(path.read_bytes())
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert f['最终判断'] == '未检测到主要聚合平台'
    assert '未唯一确定' in f['_topon_config_read']


INIT_LINE = 'I TUFlutterBridge: initThinkUpSDK: appABC123, secretkey12345678901234567890'


def init_only_fields():
    from adb_pusher import parse_autodetector_fields
    return parse_autodetector_fields([
        'ZGSDK.AutoDetector: 开始聚合平台检测...', INIT_LINE,
        'ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台',
        'ZGSDK.AutoDetector: 初始页面Activity: com.example.Main',
        'ZGSDK.AutoDetector: 应用类型: Flutter',
        'ZGSDK.AutoDetector: 归因平台: [AppsFlyer, Adjust]',
        'ZGSDK.AutoDetector: 日志分析:',
    ])


def test_thinkup_init_call_is_review_evidence_not_platform_or_success():
    from automation_adaptation import detection_field_issue, non_game_empty_backend_note, has_aggregation_type
    f = init_only_fields()
    assert f['_topon_init_call_detected']
    assert not has_aggregation_type(f)
    f['_google_play_installs'] = 1000
    assert detection_field_issue(f) == ('AGGREGATION_RESULT_INCOMPLETE', '检测到 ThinkUp/TopOn 初始化调用，参数待验证')
    assert not non_game_empty_backend_note(f)
    f['_google_play_installs'] = 1000000
    assert not non_game_empty_backend_note(f)
    a = build_aggregation_assessment(f)
    assert not a['auto_submit']
    assert a['method'] == 'ThinkUp/TopOn初始化调用（待验证）'
    text = format_aggregation_fields(f) + format_detection_review_evidence(f) + f['完整日志']
    assert '检测到 ThinkUp/TopOn 初始化调用，参数待验证' in text
    assert 'secretkey12345678901234567890' not in text
    assert 'appABC123' not in text


@pytest.mark.parametrize('line', [
    'D ZygoteHoleImpl.App: SDK init TopOn',
    'Dex静态检测到 TopOn: classes.dex',
    'TUFlutterBridge: initThinkUpSDK: , ',
    'TUFlutterBridge: initThinkUpSDK failed',
    'OtherTag: initThinkUpSDK: appABC123, secretkey12345678901234567890',
])
def test_sdk_or_failed_or_empty_init_text_does_not_create_invocation_evidence(line):
    from adb_pusher import parse_autodetector_fields
    assert not parse_autodetector_fields([line]).get('_topon_init_call_detected')


def test_previous_round_thinkup_init_call_is_not_reused():
    from adb_pusher import parse_autodetector_fields
    f = parse_autodetector_fields([INIT_LINE, 'ZGSDK.AutoDetector: 开始聚合平台检测...',
                                  'ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台'])
    assert not f.get('_topon_init_call_detected')


def test_init_only_triggers_probe_but_only_valid_config_can_promote(database):
    run, calls = device_runner(database)
    f = init_only_fields()
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert calls
    assert f['_aggregation_platform_corrected'] == 'unknown_to_topon_config'
    assert f['插屏聚合id'] == 'ninter01'
    assert build_aggregation_assessment(f)['auto_submit']


def test_init_only_unreadable_config_stays_pending(database):
    from automation_adaptation import detection_field_issue
    run, _ = device_runner(database, fail_reads=True)
    f = init_only_fields()
    supplement_family_config(f, 'adb', '10001', runner=run)
    assert not f.get('_aggregation_platform_corrected')
    assert detection_field_issue(f)[1] == '检测到 ThinkUp/TopOn 初始化调用，参数待验证'
    assert not build_aggregation_assessment(f)['auto_submit']


def test_init_call_from_another_process_is_not_attributed_to_target():
    from adb_pusher import parse_autodetector_fields
    f = parse_autodetector_fields([
        '10-14 15:00:00.000 100 100 I ZGSDK.AutoDetector: 开始聚合平台检测...',
        '10-14 15:00:01.000 200 200 I '+INIT_LINE,
        '10-14 15:00:02.000 100 100 I ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台',
    ])
    assert not f.get('_topon_init_call_detected')


def test_manual_copy_includes_pending_init_without_secret():
    from gui import APKToolApp
    from unittest.mock import MagicMock
    app = object.__new__(APKToolApp)
    app._copy_to_clipboard = MagicMock()
    app._copy_all_fields(init_only_fields())
    text = app._copy_to_clipboard.call_args.args[0]
    assert '检测到 ThinkUp/TopOn 初始化调用，参数待验证' in text
    assert 'secretkey12345678901234567890' not in text


def test_pending_init_is_visible_in_final_display_without_mutating_platform():
    from automation_adaptation import aggregation_verdict_display, has_aggregation_type
    f = init_only_fields()
    original = f['最终判断']
    expected = '待确认（检测到 ThinkUp/TopOn 初始化调用，参数待验证）'
    assert aggregation_verdict_display(f) == expected
    assert f['最终判断'] == original
    assert '最终判断:'+expected in format_aggregation_fields(f)
    assert not has_aggregation_type(f)
    assert not build_aggregation_assessment(f)['auto_submit']
    f['最终判断'] = 'MAX聚合'
    assert aggregation_verdict_display(f) == 'MAX聚合'


def test_secmtp_layout_resolves_with_existing_strict_strategy_parser(database):
    run,calls=device_runner(database)
    f=unknown_fields();f['_topon_sdk_candidate']=True
    supplement_family_config(f,'adb','10001',runner=run)
    assert f['插屏聚合id']=='ninter01' and f['激励视频聚合id']=='nreward1'
    assert any(c[-1].endswith('/databases/secmtp.db') for c in calls)
    assert 'secmtp_place_data_tkv' in f['广告ID来源详情']['插屏聚合id']['path']
    assert not f.get('_topon_presets_pending_validation')


def test_direct_read_works_without_run_as_or_su_and_stays_package_scoped(database):
    calls = []
    def direct(args, **kwargs):
        calls.append(args)
        if 'packages' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.example.game uid:10001\n')
        assert args[1:3] == ['exec-out', 'head']
        assert kwargs['text'] is False and 0 < kwargs['timeout'] <= 2
        path = args[-1]
        assert path.startswith('/data/user/0/com.example.game/')
        if path.endswith('/thinkup.db'):
            data = database
        elif path.endswith('.kva'):
            data = snapshot()
        else:
            data = strategy(3 if path.endswith('a'*32) else 1)
        return SimpleNamespace(returncode=0, stdout=data)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=direct)
    assert f['插屏聚合id'] == 'ninter01' and f['激励视频聚合id'] == 'nreward1'
    assert f['_topon_config_read_mode'] == 'direct'
    assert len(calls) == 5  # UID, database, index and two live strategies.


@pytest.mark.parametrize('failure', [
    (1, b''), (0, b'head: Permission denied'),
    (0, b'/system/bin/sh: head: not found'), (0, b'not a database'),
])
def test_direct_read_failure_retains_legacy_permission_fallback(database, failure):
    legacy, calls = device_runner(database)
    def denied(args, **kwargs):
        if args[1:3] == ['exec-out', 'head']:
            calls.append(args)
            return SimpleNamespace(returncode=failure[0], stdout=failure[1])
        return legacy(args, **kwargs)
    f = supplement_topon_config(fields(), 'adb', '10001', runner=denied)
    assert f['插屏聚合id'] == 'ninter01' and f['激励视频聚合id'] == 'nreward1'
    assert f['_topon_config_read_mode'] == 'su-0'
    assert sum(c[1:3] == ['exec-out', 'head'] for c in calls) == 1


@pytest.mark.parametrize('family', ['thinkup', 'secmtp'])
def test_apk_family_hint_avoids_reading_other_sdk_database(database, family):
    run, calls = device_runner(database)
    f = fields(); f.update(_topon_sdk_candidate=True, _topon_sdk_family=family)
    supplement_topon_config(f, 'adb', '10001', runner=run)
    databases = [c[-1] for c in calls if c[-1].endswith('.db')]
    assert databases == [f'/data/user/0/com.example.game/databases/{family}.db']
    assert f'/{family}_place_data_tkv' in f['广告ID来源详情']['插屏聚合id']['path']


def test_missing_preferred_database_never_mixes_family_index(database):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if 'packages' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.example.game uid:10001\n')
        path = args[-1]
        if args[1:3] != ['exec-out', 'head'] or path.endswith('/thinkup.db'):
            return SimpleNamespace(returncode=1, stdout=b'')
        assert path.endswith('/secmtp.db') or '/secmtp_place_data_tkv' in path
        raw = database if path.endswith('.db') else snapshot() if path.endswith('.kva') else strategy(3 if path.endswith('a'*32) else 1)
        return SimpleNamespace(returncode=0, stdout=raw)
    f = fields(); f.update(_topon_sdk_candidate=True, _topon_sdk_family='thinkup')
    supplement_topon_config(f, 'adb', '10001', runner=run)
    assert f['插屏聚合id'] == 'ninter01' and f['激励视频聚合id'] == 'nreward1'
    assert not any('thinkup_place_data_tkv' in str(c) for c in calls)


def test_direct_read_respects_android_user_in_uid(database):
    legacy, calls = device_runner(database)
    def work_profile(args, **kwargs):
        if 'packages' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.example.game uid:1010001\n')
        assert '/data/user/10/com.example.game/' in args[-1]
        return legacy(args, **kwargs)
    f = supplement_topon_config(fields(), 'adb', '1010001', runner=work_profile)
    assert f['_topon_config_read_mode'] == 'direct'
    assert f['激励视频聚合id'] == 'nreward1'


def test_completed_thinkup_hint_can_recover_but_no_detector_round_cannot(database):
    from topon_config import should_probe_topon_config
    f = unknown_fields(False)
    f.update(_topon_sdk_candidate=True, _topon_sdk_family='thinkup', _apk_probe_without_detection=False)
    run, _ = device_runner(database)
    supplement_topon_config(f, 'adb', '10001', runner=run)
    assert f['_aggregation_platform_corrected'] == 'unknown_to_topon_config'
    assert build_backend_submission_payload(f, 'com.example.game')['aggr_chaping_id'] == 'ninter01'
    pending = dict(f, 最终判断='', 插屏聚合id='', 激励视频聚合id='', _apk_probe_without_detection=True)
    assert not should_probe_topon_config(pending)
    supplement_topon_config(pending, 'adb', '10001', runner=lambda *a, **k: pytest.fail('no detection'))
    assert not pending['插屏聚合id'] and not pending['激励视频聚合id']
