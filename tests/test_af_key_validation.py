from copy import deepcopy
from urllib.parse import parse_qs, urlparse
import pytest
from af_key_validation import (value_check, sanitize_detector_key, apply_verified_key,
                               usable_af_key, submission_error, key_assessment)

KEY='AbCdEfGhijkLmNopQrStUv'

def fields(value=KEY):
    return {'ok':True, '最终判断':'AdMob聚合（自动化检测确认）',
            '初始Activity':'com.example.MainActivity','归因平台':'AppsFlyer',
            '插屏聚合id':'ca-app-pub-1234567890123456/1234567890',
            'SDK列表':[{'名称':'Appsflyer','key':value}], 'af_key':value}

@pytest.mark.parametrize('value', ['currentLangCode','currentLanguage','devKey','af_key',
    '未找到','暂未找到','none','null','12345678901234567890','a b c d',
    'https://example.com/key','<YOUR_DEV_KEY>','a@b.com','abc',
    '12345678-abcd-abcd-abcd-1234567890ab'])
def test_bad_values_never_become_backend_parameters(value):
    from adb_pusher import build_backend_url
    from automation_adaptation import build_backend_submission_payload
    source=fields(value)
    assert not value_check(value)[0]
    assert not build_backend_submission_payload(source,'com.example.app')['af_key']
    assert 'af_key' not in parse_qs(urlparse(build_backend_url(source,'com.example.app')).fragment.split('?',1)[1])

@pytest.mark.parametrize('value',[KEY,'LettersOnlyValidKey','Mixed123KeyValue_abc-def','AbcdefgHijklmnopqrstuVw'])
def test_format_envelope_does_not_require_22_chars_or_digits(value):
    assert value_check(value)==(value,'')
    assert usable_af_key(fields(value))==value


def test_device_serial_is_not_a_key():
    f=sanitize_detector_key(fields('W4EEPZLVYL7PRK5H'),device_serial='W4EEPZLVYL7PRK5H')
    assert not usable_af_key(f) and f['_af_key_status']=='invalid'
    assert f['_af_key_candidates'][0]['reason']=='device_serial'


def test_log_extraction_filters_the_bound_device_serial(monkeypatch):
    import subprocess
    import adb_pusher as adb

    serial = 'DemoDeviceSerial01'
    log = f'11-18 12:08:02.039 17083 17513 I [ZG:I]  : ZGSDK.AutoDetector:   Appsflyer SDK Key: {serial}'
    def run(command, **kwargs):
        assert command[1:4] == ['-s', serial, 'logcat']
        return subprocess.CompletedProcess(command, 0, stdout=log)
    monkeypatch.setattr(adb, 'get_adb_path', lambda: 'adb')
    monkeypatch.setattr(adb.subprocess, 'run', run)
    with adb.bound_adb_serial(serial):
        result = adb.extract_logcat_fields(include_device_supplements=False)
    assert not result['af_key']
    assert result['_af_key_status'] == 'invalid'
    assert result['_af_key_candidates'][0]['reason'] == 'device_serial'


def test_parse_and_backend_boundary_do_not_trust_detector_key_label():
    from adb_pusher import parse_autodetector_fields
    from automation_adaptation import validate_backend_fields,build_backend_submission_payload
    for value in ('currentLangCode',KEY):
        parsed=parse_autodetector_fields([
            '10-27 12:00:00 I ZGSDK.AutoDetector: 最终判断: AdMob聚合（自动化检测确认）',
            '10-27 12:00:00 I ZGSDK.AutoDetector: Appsflyer:',
            '10-27 12:00:00 I ZGSDK.AutoDetector:   SDK Key: '+value,
            '10-27 12:00:00 I ZGSDK.AutoDetector: 归因平台: AppsFlyer'])
        assert not usable_af_key(parsed)
        assert not build_backend_submission_payload(parsed,'com.example.app')['af_key']
    candidate=sanitize_detector_key(fields())
    assert any('候选' in e for e in validate_backend_fields(candidate,'com.example.app'))
    # Preserve the authorized empty-key trial: it must send null, not candidate text.
    assert validate_backend_fields(candidate,'com.example.app',allow_missing_af_key=True)==[]
    assert build_backend_submission_payload(candidate,'com.example.app')['af_key'] is None
    assert submission_error(fields('currentLangCode'),allow_empty=True)


def test_verified_init_parameter_replaces_bad_candidate_without_mutation():
    source=sanitize_detector_key(fields('currentLangCode'));before=deepcopy(source)
    result=apply_verified_key(source,[{'value':KEY,'source':'apk_init_argument','caller':'Example.init'}])
    assert source==before
    assert usable_af_key(result)==KEY
    assert not submission_error(result)
    assert key_assessment(result)['source_verified']
    assert result['_af_key_candidates'][0]['value']=='currentLangCode'


def test_static_unity_key_cannot_be_submitted_for_another_package():
    from automation_adaptation import build_backend_submission_payload, validate_backend_fields

    result = apply_verified_key(sanitize_detector_key(fields('')), [
        {'value': KEY, 'source': 'unity_android_config', 'package': 'com.example.app'}])
    assert build_backend_submission_payload(result, 'com.example.app')['af_key'] == KEY
    assert build_backend_submission_payload(result, 'com.other.app')['af_key'] is None
    assert 'af_key 来源与提交包名不一致' in validate_backend_fields(result, 'com.other.app')


def test_unknown_source_cannot_promote_key_and_conflicts_block_even_empty_trial():
    source=sanitize_detector_key(fields())
    assert not usable_af_key(apply_verified_key(source,[{'value':KEY,'source':'random_string'}]))
    result=apply_verified_key(source,[{'value':KEY,'source':'apk_init_argument'},
         {'value':'OtherValidDeveloperKey','source':'appsflyer_preferences'}])
    assert result['_af_key_status']=='conflict' and not usable_af_key(result)
    assert submission_error(result,allow_empty=True)
    assert not usable_af_key({**fields(), 'af_key':'OtherValidDeveloperKey'})


def test_aggregation_confidence_does_not_verify_af_key():
    from automation_adaptation import build_aggregation_assessment,format_aggregation_fields
    f=sanitize_detector_key(fields())
    assert not build_aggregation_assessment(f)['field_checks']['af_key']['source_verified']
    assert 'af_key校验:仅候选' in format_aggregation_fields(f)


def test_diagnostics_do_not_count_unverified_candidate_as_available_key():
    from automation_diagnostics import field_snapshot
    snapshot=field_snapshot(sanitize_detector_key(fields()))
    assert not snapshot['af_key_present']
    assert snapshot['af_key_check']['status']=='candidate'
    assert KEY not in str(snapshot)


def test_candidate_explanation_does_not_call_it_invalid_or_allow_silent_backend_fill():
    from af_key_validation import key_display_note
    from adb_pusher import build_backend_url
    f = sanitize_detector_key(fields())
    note = key_display_note(f)
    assert '候选' in note and '不代表Key错误' in note and '不携带' in note
    assert 'af_key' not in parse_qs(urlparse(build_backend_url(f, 'com.example.app')).fragment.split('?', 1)[1])
    verified = apply_verified_key(f, [{'value': KEY, 'source': 'apk_init_argument'}])
    assert not key_display_note(verified)
    assert parse_qs(urlparse(build_backend_url(verified, 'com.example.app')).fragment.split('?', 1)[1])['af_key'] == [KEY]


def test_backend_navigation_explains_withheld_key_without_changing_evidence(monkeypatch):
    from gui import APKToolApp
    from types import SimpleNamespace
    from unittest.mock import Mock
    import gui
    f = sanitize_detector_key(fields()); before = deepcopy(f)
    app = object.__new__(APKToolApp)
    app.pkg_entry = SimpleNamespace(get=lambda: 'com.example.app')
    app.status_label = Mock()
    monkeypatch.setattr(gui, 'private_feature_enabled', lambda _: True)
    opened = Mock(); monkeypatch.setattr('webbrowser.open', opened)
    app._open_backend_url(f)
    assert opened.call_count == 1
    assert '来源尚未验证' in app.status_label.config.call_args.kwargs['text']
    assert f == before and 'af_key=' not in opened.call_args.args[0]


def test_desktop_popup_cannot_prefill_a_different_package(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app.pkg_entry = SimpleNamespace(get=lambda: 'com.other.app')
    app.status_label = Mock()
    opened = Mock()
    monkeypatch.setattr('gui.private_feature_enabled', lambda _: True)
    monkeypatch.setattr('webbrowser.open', opened)
    app._open_backend_url({**fields(), '_manual_extraction': {'package': 'com.example.app'}})
    opened.assert_not_called()
    assert '其他包名' in app.status_label.config.call_args.kwargs['text']


APP_PACKAGE = 'com.example.app'
ROUND_START = '11-25 14:43:08.338 20536 20536 I [ZG:I]  : ZGSDK.AutoDetector: 开始聚合平台检测...'


def unity_initialization_log(key=KEY, *, pid='20536', package=APP_PACKAGE, tester='False'):
    return (f'11-25 14:43:13.144 {pid} 20702 I Unity   : Example :  AppsFlyer Service - Initialize devKey {key}'
            f' - appId {package} - userId example-id - isTester {tester}')


def read_detector_round(*init_logs, before=(), after=(), complete=True, start=ROUND_START):
    from adb_pusher import parse_autodetector_fields

    report = ['最终判断: AdMob聚合（自动化检测确认）', '包名: ' + APP_PACKAGE,
              '应用类型: Unity', '初始页面Activity: com.example.MainActivity', '归因平台: AppsFlyer',
              'AdMob:', '插屏聚合id: ca-app-pub-1234567890123456/1234567890', 'Appsflyer SDK Key: ' + KEY]
    if complete:
        report.append('日志分析:')
    lines = ['11-25 14:44:08.440 20536 20612 I [ZG:I]  : ZGSDK.AutoDetector: ' + msg for msg in report]
    return parse_autodetector_fields([*before, start, *init_logs, *lines, *after])


def test_production_unity_initialization_supplies_the_backend_key_for_the_same_package():
    from automation_adaptation import build_backend_submission_payload, detection_field_issue, validate_backend_fields

    parsed = read_detector_round(unity_initialization_log(), unity_initialization_log())
    assert usable_af_key(parsed) == KEY
    assert detection_field_issue(parsed) is None
    assert key_assessment(parsed)['sources'] == ['unity_runtime_init']
    assert len(parsed['_af_key_evidence']) == 1
    assert 'example-id' not in str(parsed['_af_key_evidence'])
    assert build_backend_submission_payload(parsed, APP_PACKAGE)['af_key'] == KEY
    assert build_backend_submission_payload(parsed, 'com.other.app')['af_key'] is None
    assert any('包名不一致' in error for error in validate_backend_fields(parsed, 'com.other.app'))


@pytest.mark.parametrize('change', [
    {'pid': '20537'}, {'package': 'com.other.app'}, {'tester': 'True'}, {'key': 'currentLangCode'},
])
def test_unity_init_with_unconfirmed_identity_or_source_remains_a_candidate(change):
    from automation_adaptation import detection_field_issue

    parsed = read_detector_round(unity_initialization_log(**change))
    assert not usable_af_key(parsed)
    assert detection_field_issue(parsed) == ('AF_KEY_EMPTY', 'af_key仅为候选，来源尚未确认，禁止自动回填')


def test_unity_initialization_must_belong_to_a_complete_current_round():
    init = unity_initialization_log()
    assert not usable_af_key(read_detector_round(before=(init,)))
    assert not usable_af_key(read_detector_round(after=(init,)))
    assert not usable_af_key(read_detector_round(init, complete=False))


def test_two_distinct_unity_initialization_keys_block_submission():
    parsed = read_detector_round(unity_initialization_log(), unity_initialization_log('OtherDeveloperKey'))
    assert key_assessment(parsed)['status'] == 'conflict'
    assert not usable_af_key(parsed)
    assert submission_error(parsed, allow_empty=True)


SDK_INIT = ('11-25 14:43:12.033 20536 20702 D AppsFlyer_6.14.0: '
            '[General] Initializing AppsFlyer SDK: (v6.14.0.288)')


def sdk_reflection_log(key=KEY, *, pid='20536', leaf='AFLogger'):
    return (f'11-25 14:43:16.103 {pid} 20536 I [ZG:I]  : ZGSDK.AutoMediaDetect: 找到AppsFlyer Dev Key: '
            f'{key} (路径: com.appsflyer.internal.AFb1vSDK.force.afInfoLog.d.{leaf})')


def test_known_appsflyer_runtime_slot_reaches_backend_for_the_reported_package():
    from automation_adaptation import build_backend_submission_payload, validate_backend_fields

    parsed = read_detector_round(SDK_INIT, sdk_reflection_log())
    assert key_assessment(parsed)['sources'] == ['appsflyer_sdk_runtime_key']
    assert not validate_backend_fields(parsed, APP_PACKAGE)
    assert build_backend_submission_payload(parsed, APP_PACKAGE)['af_key'] == KEY
    assert build_backend_submission_payload(parsed, 'com.other.app')['af_key'] is None


def test_appsflyer_6175_uses_its_own_slot_after_earlier_detector_candidates():
    from automation_adaptation import build_backend_submission_payload

    init = SDK_INIT.replace('6.14.0', '6.17.5').replace('.288', '.366')
    reflection = sdk_reflection_log().replace(
        'AFb1vSDK.force.afInfoLog.d.AFLogger', 'AFa1ySDK.copy.AFInAppEventType.component1')
    earlier = ('11-25 14:43:14.555 20536 20702 I [ZG:I]  : '
               'ZGSDK.AutoDetector: Appsflyer SDK Key: sourceFloatLanguageTag')
    fields = read_detector_round(init, earlier, reflection)
    assert build_backend_submission_payload(fields, APP_PACKAGE)['af_key'] == KEY
    assert fields['_af_key_evidence'][0]['sdk_version'] == '6.17.5.366'
    assert not usable_af_key(read_detector_round(init, sdk_reflection_log()))
    assert not usable_af_key(read_detector_round(SDK_INIT, reflection))


def test_automatic_round_marker_keeps_current_runtime_slot_for_apk_validation():
    from adb_pusher import build_backend_url
    from af_key_validation import sdk_apk_key_facts

    start = ROUND_START.replace('开始聚合平台检测', '开始自动化聚合平台检测')
    slot = sdk_reflection_log().replace(
        'AFb1vSDK.force.afInfoLog.d.AFLogger', 'AFa1ySDK.copy.AFInAppEventType.component1')
    parsed = read_detector_round(slot, start=start, before=(ROUND_START, SDK_INIT, sdk_reflection_log('OldDeveloperKey')))
    assert not usable_af_key(parsed)
    assert len(parsed['_af_key_runtime_slots']) == 1
    facts = sdk_apk_key_facts(parsed, APP_PACKAGE, {('com.appsflyer.internal.AFa1ySDK', '366')})
    assert facts[0]['value'] == KEY
    verified = apply_verified_key(parsed, facts)
    query = parse_qs(urlparse(build_backend_url(verified, APP_PACKAGE)).fragment.split('?', 1)[1])
    assert query['af_key'] == [KEY]


@pytest.mark.parametrize('version,build,path,announcement', [
    ('6.12.2', '262', 'AFa1eSDK.onConversionDataFail.AFVersionDeclaration.afDebugLog.AFInAppEventParameterName',
     'Starting AppsFlyer'),
    ('6.14.2', '292', 'AFb1rSDK.force.afInfoLog.d.AFLogger', 'Initializing AppsFlyer SDK'),
    ('6.17.6', '372', 'AFa1ySDK.copy.AFInAppEventType.component1', 'Initializing AppsFlyer SDK'),
    ('6.18.1', '383', 'AFa1uSDK.copydefault.AFInAppEventParameterName.AFAdRevenueData', 'Initializing AppsFlyer SDK'),
])
def test_other_sdk_builds_accept_their_confirmed_paths(version, build, path, announcement):
    init = f'11-25 14:43:12.033 20536 20702 I AppsFlyer_{version}: {announcement}: (v{version}.{build})'
    reflection = sdk_reflection_log().replace('AFb1vSDK.force.afInfoLog.d.AFLogger', path)
    fields = read_detector_round(init, reflection)
    assert usable_af_key(fields, package_name=APP_PACKAGE) == KEY


def test_sdk_build_fallback_does_not_trust_key_without_unique_package_bound_build():
    from af_key_validation import apply_verified_key, sdk_apk_key_facts, sdk_build_candidates

    reflection = sdk_reflection_log().replace(
        'AFb1vSDK.force.afInfoLog.d.AFLogger', 'AFa1ySDK.copy.AFInAppEventType.component1')
    fields = read_detector_round(reflection)
    assert fields['_af_key_status'] == 'candidate'
    builds = set(sdk_build_candidates(fields, APP_PACKAGE))
    assert builds == {('com.appsflyer.internal.AFa1ySDK', '366'), ('com.appsflyer.internal.AFa1ySDK', '372')}
    assert not sdk_apk_key_facts(fields, APP_PACKAGE, builds)
    assert not sdk_apk_key_facts(fields, 'com.other.app', builds)
    facts = sdk_apk_key_facts(fields, APP_PACKAGE, {('com.appsflyer.internal.AFa1ySDK', '372')})
    assert usable_af_key(apply_verified_key(fields, facts), package_name=APP_PACKAGE) == KEY
    callback = sdk_reflection_log().replace(
        'AFb1vSDK.force.afInfoLog.d.AFLogger', 'AFb1rSDK.AFInAppEventType.this$0.afDevKey')
    fields = read_detector_round(callback)
    assert not sdk_build_candidates(fields, APP_PACKAGE)


@pytest.mark.parametrize('init,reflection', [
    ('', {}),
    (SDK_INIT.replace('.288', '.289'), {}),
    (SDK_INIT.replace('20536', '20537'), {}),
    (SDK_INIT, {'pid': '20537'}),
    (SDK_INIT, {'leaf': 'currentLanguage'}),
    (SDK_INIT, {'key': 'DifferentDeveloperKey'}),
])
def test_appsflyer_runtime_slot_needs_known_build_path_process_and_report_match(init, reflection):
    parsed = read_detector_round(init, sdk_reflection_log(**reflection))
    assert parsed['_af_key_status'] == 'candidate'
    assert not usable_af_key(parsed)


def test_appsflyer_runtime_slot_requires_initialization_then_reflection_before_footer():
    assert not usable_af_key(read_detector_round(sdk_reflection_log(), SDK_INIT))
    assert not usable_af_key(read_detector_round(SDK_INIT, sdk_reflection_log(), complete=False))
    assert not usable_af_key(read_detector_round(SDK_INIT, after=(sdk_reflection_log(),)))
    assert not usable_af_key(read_detector_round(sdk_reflection_log(), before=(SDK_INIT,)))
    assert not usable_af_key(read_detector_round(SDK_INIT, sdk_reflection_log(), SDK_INIT.replace('.288', '.289')))


def test_conflicting_values_in_known_appsflyer_runtime_sources_block_submission():
    for extra in (sdk_reflection_log('OtherDeveloperKey'), unity_initialization_log('OtherDeveloperKey')):
        parsed = read_detector_round(SDK_INIT, sdk_reflection_log(), extra)
        assert parsed['_af_key_status'] == 'conflict'
        assert not usable_af_key(parsed)
