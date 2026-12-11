"""Synthetic contracts; these cases do not measure production recognition rate."""
import copy
import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from adb_pusher import parse_autodetector_fields
from automation_adaptation import (
    build_aggregation_assessment, detection_field_issue, empty_aggregation_download_note,
    format_aggregation_fields, is_suspected_white_package, non_game_empty_backend_note,
)
from max_preferences import apply_max_preferences, parse_max_preferences, supplement_max_preferences
from tradplus_fields import supplement_tradplus_fields

INTER = '0123456789abcdef'
REWARD = 'abcdef0123456789'
TP = '0123456789abcdef0123456789abcdef'
NAME = 'com.applovin.sdk.preferences.demo.xml'


def xml(units=None, *, timestamp=100, provider='max', signal=True):
    root = ET.Element('map')
    ET.SubElement(root, 'long', name='com.applovin.sdk.last_launch_timestamp', value=str(timestamp))
    body = {'mediation_provider': provider, 'ads': units if units is not None else [
        {'ad_unit_id': INTER, 'ad_format': 'INTER'},
        {'ad_unit_id': REWARD, 'ad_size': 'REWARDED'},
    ]}
    if signal:
        body['mediation_adapter_config'] = {'adapter': 'example.Adapter'}
    ET.SubElement(root, 'string', name='cache').text = json.dumps(body)
    return ET.tostring(root, encoding='unicode')


def max_fields():
    return {'最终判断': 'MAX聚合', '初始Activity': 'com.demo.MainActivity', '归因平台': 'Adjust'}


def max_duplicate_report():
    return ['10-16 09:00:00.100 123 123 I [ZG:I] : ZGSDK.AutoDetector: ' + text for text in (
        '开始聚合平台检测...', '最终判断: MAX聚合（强关系证据确认）', '包名: com.demo',
        '初始页面Activity: com.demo.MainActivity', '归因平台: Adjust', 'AppLovin SDK Key: test-key',
        f'插屏广告单元ID列表: [{INTER}]', f'激励视频广告单元ID列表: [{REWARD}, {INTER}]', '日志分析:',
    )]


def max_typed_event(unit, ad_format, *, event='mediated_ad_displayed', pid=123, tag='AppLovinSdk'):
    return (f'10-16 09:00:08.100 {pid} {pid} I {tag}: [HealthEventsReporter] Reporting '
            f'{event} with extra parameters collection [{{ad_unit_id={unit}, ad_format={ad_format}}}]')


def test_same_round_native_max_display_removes_only_the_wrong_duplicate():
    fields = parse_autodetector_fields(max_duplicate_report() + [
        max_typed_event(INTER, 'INTER'),
        max_typed_event('ffffffffffffffff', 'REWARDED'),
    ])
    assert fields['插屏聚合id'] == INTER
    assert fields['激励视频聚合id'] == REWARD
    assert fields['_max_ad_unit_format_correction']['original']['激励视频聚合id'] == f'{REWARD}, {INTER}'
    assert detection_field_issue(fields) is None


@pytest.mark.parametrize('case', ['matched', 'other_unit', 'wrong_order', 'conflicting_load'])
def test_native_max_load_only_corrects_duplicate_after_matching_request(case):
    request = max_typed_event(INTER if case != 'other_unit' else REWARD, 'INTER', event='mediated_ad_requested')
    loaded = max_typed_event(INTER, 'INTER', event='mediated_ad_load_success')
    events = [loaded, request] if case == 'wrong_order' else [request, loaded]
    if case == 'conflicting_load':
        events.append(max_typed_event(INTER, 'REWARDED', event='mediated_ad_load_success'))
    fields = parse_autodetector_fields(max_duplicate_report() + events)
    if case == 'matched':
        assert fields['插屏聚合id'] == INTER
        assert fields['激励视频聚合id'] == REWARD
        assert fields['_max_ad_unit_format_correction']['units'][0]['event'] == 'load_success'
        assert detection_field_issue(fields) is None
    else:
        assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'


@pytest.mark.parametrize('case', ['foreign_pid', 'request_only', 'native_conflict', 'before_round', 'copied_tag'])
def test_max_duplicate_remains_blocked_without_unique_native_success(case):
    report = max_duplicate_report()
    inter = max_typed_event(INTER, 'INTER')
    if case == 'foreign_pid':
        logs = report + [max_typed_event(INTER, 'INTER', pid=321)]
    elif case == 'request_only':
        logs = report + [max_typed_event(INTER, 'INTER', event='mediated_ad_requested')]
    elif case == 'native_conflict':
        logs = report + [inter, max_typed_event(INTER, 'REWARDED', event='mediated_ad_requested')]
    elif case == 'before_round':
        logs = [inter] + report
    else:
        logs = report + [max_typed_event(INTER, 'INTER', tag='OtherLog: AppLovinSdk')]
    fields = parse_autodetector_fields(logs)
    assert not fields.get('_max_ad_unit_format_correction')
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'


def test_max_candidate_supplements_missing_format_and_blocks_auto_submit():
    fields = max_fields()
    fields['插屏聚合id'] = 'ffffffffffffffff'
    result = apply_max_preferences(fields, {NAME: {'xml': xml(), 'mtime': 101}}, 'com.demo')
    assert result['插屏聚合id'] == 'ffffffffffffffff'
    assert result['激励视频聚合id'] == REWARD
    assert result['广告ID来源详情']['激励视频聚合id']['path'].endswith(NAME)
    assert detection_field_issue(result)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(result)['auto_submit']
    assert 'MAX最新配置候选' in format_aggregation_fields(result)


@pytest.mark.parametrize('provider,signal', [('admob', True), ('max', False)])
def test_nonmax_or_no_strategy_rejected(provider, signal):
    fields = apply_max_preferences(max_fields(), {NAME: {'xml': xml(provider=provider, signal=signal)}}, 'com.demo')
    assert not fields.get('激励视频聚合id')


@pytest.mark.parametrize('verdict', ['未检测到主要聚合平台', 'AdMob聚合', 'TopOn聚合'])
def test_max_never_promotes_unknown_or_other_platform(verdict):
    fields = {'最终判断': verdict}
    assert apply_max_preferences(fields, {NAME: {'xml': xml()}}, 'com.demo') == fields
    assert not fields.get('_max_prefs_pending_validation')


def test_latest_empty_config_never_falls_back_to_old_ids():
    result = apply_max_preferences(max_fields(), {
        NAME: {'xml': xml(), 'mtime': 200},
        NAME.replace('demo', 'new'): {'xml': xml([], timestamp=101), 'mtime': 100},
    }, 'com.demo')
    assert not result.get('插屏聚合id')


def test_missing_launch_uses_common_mtime_order_and_ties_rejected():
    files = {NAME: {'xml': xml(), 'mtime': 200},
             NAME.replace('demo', 'new'): {'xml': xml([], timestamp=0), 'mtime': 300}}
    assert not apply_max_preferences(max_fields(), files, 'com.demo').get('插屏聚合id')
    files[NAME]['mtime'] = 300
    with pytest.raises(ValueError):
        apply_max_preferences(max_fields(), files, 'com.demo')


def test_ad_source_ids_ignored_and_type_conflict_rejected():
    root = ET.fromstring(xml())
    root[-1].text = json.dumps({'signal_providers': [{}], 'ad_networks': [{'ad_unit_id': INTER, 'ad_format': 'INTER'}]})
    assert not any(parse_max_preferences(ET.tostring(root, encoding='unicode'))['ad_units'].values())
    with pytest.raises(ValueError):
        parse_max_preferences(xml([{'ad_unit_id': INTER, 'ad_format': 'INTER'}, {'ad_unit_id': INTER, 'ad_format': 'REWARDED'}]))


@pytest.mark.parametrize('raw', ['bad', '<other/>', 'x' * (1024*1024+1)])
def test_malformed_or_large_preferences_rejected(raw):
    with pytest.raises((ValueError, ET.ParseError)):
        parse_max_preferences(raw)


@pytest.mark.parametrize('flag', ['_runtime_code', '_aggregation_evidence_conflict', '_max_non_max_evidence'])
def test_max_errors_or_nonmax_skip_device_reads(flag):
    def no_call(*args, **kwargs):
        pytest.fail('must not read device')
    fields = max_fields() | {flag: 'evidence'}
    assert supplement_max_preferences(fields, 'adb', '10360', runner=no_call) == fields


def test_uid_ambiguity_and_read_failure_leave_original_fields():
    for response in (SimpleNamespace(returncode=0, stdout='package:com.a uid:10360\npackage:com.b uid:10360\n'),
                     SimpleNamespace(returncode=1, stdout='')):
        fields = max_fields()
        result = supplement_max_preferences(fields, 'adb', '10360', runner=lambda *a, **kw: response)
        assert not result.get('插屏聚合id')
        assert not result.get('_max_prefs_pending_validation')
        assert result['_max_prefs_read']


def test_read_only_bounded_device_pipeline():
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert 0 < kwargs['timeout'] <= 2
        if '--uid' in args:
            text = 'package:com.demo uid:10360\n'
        elif 'ls' in args:
            text = NAME
        elif 'stat' in args:
            text = '123'
        else:
            assert 'head' in args
            assert args[-1] == '/data/user/0/com.demo/shared_prefs/' + NAME
            text = xml()
        return SimpleNamespace(returncode=0, stdout=text)
    result = supplement_max_preferences(max_fields(), 'adb', '10360', runner=run)
    assert result['激励视频聚合id'] == REWARD
    assert len(calls) == 4


def line(body, pid=123):
    return f'10-16 09:00:00.100 {pid} {pid} D Example: {body}'


def test_unknown_tradplus_candidates_are_not_a_platform_or_white_package():
    for installs in (10000, 1000000):
        fields = supplement_tradplus_fields({'最终判断': '未检测到主要聚合平台', '应用类型': 'Flutter',
                                           '_google_play_installs': installs}, [line('tpBountySlotId="' + TP + '"')])
        assert fields['_tradplus_explicit_candidates']['激励视频聚合id'] == [TP]
        assert not fields.get('激励视频聚合id')
        assert not is_suspected_white_package(fields)
        assert not empty_aggregation_download_note(fields)
        assert not non_game_empty_backend_note(fields)
        assert not build_aggregation_assessment(fields)['auto_submit']
        assert 'TradPlus候选激励视频聚合id:' + TP in format_aggregation_fields(fields)


def test_known_other_platform_unchanged_and_complete_tradplus_not_blocked():
    fields = max_fields()
    original = copy.deepcopy(fields)
    result = supplement_tradplus_fields(fields, [line('tpBountySlotId=' + TP)])
    assert all(result[k] == v for k, v in original.items())
    assert not result.get('_tradplus_explicit_pending_validation')
    complete = {'最终判断': 'TradPlus聚合', '插屏聚合id': 'a'*32, '激励视频聚合id': 'b'*32}
    assert not supplement_tradplus_fields(complete, [line('tpBountySlotId=' + TP)]).get('_tradplus_explicit_pending_validation')


def test_known_tradplus_fills_missing_only_and_conflicts_blocked():
    fields = supplement_tradplus_fields({'最终判断': 'TradPlus聚合', '插屏聚合id': 'a'*32}, [line('tpBountySlotId=' + TP)])
    assert fields['激励视频聚合id'] == TP
    assert fields['插屏聚合id'] == 'a'*32
    assert fields['_tradplus_explicit_pending_validation']
    result = supplement_tradplus_fields({}, [line(f'tpBountySlotId={TP} tpInterludeSlotId={TP}')])
    assert result['_aggregation_evidence_conflict']


@pytest.mark.parametrize('body', ['tpDeckSecret='+TP, 'Auto Load is open '+TP, 'tpBountySlotId='+TP+'z',
                                  'tpBountySlotId='+TP+'0', 'ZGSDK.AutoMediaDetect: tpBountySlotId='+TP])
def test_tradplus_non_slot_or_truncated_ids_not_used(body):
    assert not supplement_tradplus_fields({}, [line(body)]).get('_tradplus_explicit_candidates')


def test_tradplus_round_and_process_scope():
    logs = [line('ZGSDK.AutoDetector: 开始聚合平台检测...'), line('tpBountySlotId='+TP),
            line('ZGSDK.AutoDetector: 开始聚合平台检测...', 456), line('tpBountySlotId='+TP, 123),
            line('ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台', 456)]
    assert not parse_autodetector_fields(logs).get('_tradplus_explicit_candidates')
    logs.append(line('tpInterludeSlotId='+TP, 456))
    result = parse_autodetector_fields(logs)
    assert result['_tradplus_explicit_candidates']['插屏聚合id'] == [TP]
    unowned = ['ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台', 'tpBountySlotId=' + TP]
    assert not parse_autodetector_fields(unowned).get('_tradplus_explicit_candidates')


def test_current_original_nonmax_provider_blocks_preferences():
    logs = [line('ZGSDK.AutoDetector: 开始聚合平台检测...'),
            line('AppLovinSdk: Mediation Provider: admob'), line('ZGSDK.AutoDetector: 最终判断: MAX聚合')]
    result = parse_autodetector_fields(logs)
    assert result['_max_non_max_evidence']
    assert not apply_max_preferences(result, {NAME: {'xml': xml()}}, 'com.demo').get('插屏聚合id')


def test_rejected_placeholders_never_clear_backend_via_high_install_empty_note():
    fields = {'最终判断': '', '_symbolic_ad_ids_rejected': True,
              '_google_play_installs': 1000000, '应用类型': 'Native'}
    assert non_game_empty_backend_note(fields) == ''
