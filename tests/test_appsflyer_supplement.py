from copy import deepcopy
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock
import pytest
from af_key_validation import sanitize_detector_key,usable_af_key
from appsflyer_supplement import preference_facts,supplement_af_key
from apk_read_session import ApkReadSession

KEY='ExampleRealDeveloperKey';PKG='com.example.app';UID='10077';SERIAL='test-device'
FIELDS={'ok':True,'归因平台':'AppsFlyer','SDK列表':[{'名称':'Appsflyer','key':'currentLangCode'}]}


def run_for(*,prefs='',owners=None,bad_manifest=False):
    owners=iter(owners or [PKG]*4);calls=[]
    def run(cmd,**kw):
        calls.append(cmd)
        if cmd[-1]=='get-serialno':return CompletedProcess(cmd,0,SERIAL,'')
        assert cmd[:3]==['adb','-s',SERIAL]
        assert kw['timeout']<=25
        if '--uid' in cmd:return CompletedProcess(cmd,0,'package:'+next(owners)+' uid:'+UID,'')
        if 'head' in cmd:return CompletedProcess(cmd,0,prefs.encode(),'')
        if 'path' in cmd:return CompletedProcess(cmd,0,'package:/data/app/example/base.apk','')
        if 'stat' in cmd:return CompletedProcess(cmd,0,'4:1:2' if '%s:%Y:%i' in cmd else '4','')
        if 'pull' in cmd:
            from pathlib import Path
            Path(cmd[-1]).write_bytes(b'fake')
            return CompletedProcess(cmd,0,'','')
        raise AssertionError(cmd)
    return run,calls


def test_preferences_only_use_known_appsflyer_fields():
    xml='<map><string name="deviceId">WrongDeviceIdentifier</string><string name="AppsFlyerKey">'+KEY+'</string></map>'
    assert preference_facts(xml)==[{'value':KEY,'source':'appsflyer_preferences','field':'AppsFlyerKey'}]
    assert preference_facts('<map><string name="savedProperties">{"AppsFlyerKey":"'+KEY+'","deviceId":"OtherDeviceID"}</string></map>')[0]['value']==KEY
    assert not preference_facts('<map><string name="devKey">currentLangCode</string></map>')


def test_valid_prefs_skip_apk_and_keep_original_immutable():
    run,calls=run_for(prefs='<map><string name="AppsFlyerKey">'+KEY+'</string></map>')
    f=sanitize_detector_key(FIELDS);before=deepcopy(f);manifest=Mock()
    result=supplement_af_key(f,'adb',UID,manifest_reader=manifest,runner=run)
    assert usable_af_key(result)==KEY and f==before
    assert result['_af_key_evidence'][0]['package']==PKG
    assert len(calls)==4
    manifest.assert_not_called()


def test_apk_fallback_reuses_same_identity_and_records_source(monkeypatch):
    import appsflyer_supplement as m
    run,calls=run_for();recover=Mock(return_value=[{'value':KEY,'source':'apk_init_argument'}])
    manifest=Mock(return_value={'ok':True,'text':'<manifest package="'+PKG+'"/>'})
    monkeypatch.setattr(m,'recover_init_keys',recover)
    with ApkReadSession() as session:
        for _ in range(2):
            result=supplement_af_key(sanitize_detector_key(FIELDS),'adb',UID,manifest_reader=manifest,runner=run,session=session)
            assert usable_af_key(result)==KEY
        assert session.downloads==1 and session.hits==1
    assert recover.call_count==1 and manifest.call_count==1


@pytest.mark.parametrize('unsupported', [False, True])
def test_lookup_reports_unsupported_init_separately_from_missing_key(monkeypatch, unsupported):
    from af_key_validation import key_display_note
    from automation_adaptation import format_aggregation_fields

    def recover(*args, diagnostics, **kwargs):
        if unsupported:
            diagnostics.append({'stage': 'apk_init_argument', 'error': 'unknown switch selector'})
        return []

    run, _ = run_for()
    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', recover)
    result = supplement_af_key(sanitize_detector_key({**FIELDS, 'af_key': '', 'SDK列表': []}), 'adb', UID,
        manifest_reader=lambda *a, **k: {'ok': True, 'text': f'<manifest package="{PKG}"/>'}, runner=run)
    assert result['_af_key_lookup']['status'] == ('unsupported_init' if unsupported else 'missing')
    assert result['_af_key_status'] == 'missing'
    assert ('未能还原' in key_display_note(result)) is unsupported
    assert ('未能还原' in format_aggregation_fields(result)) is unsupported
    assert not usable_af_key(result)


def test_forwarding_budget_survives_lookup_reporting(monkeypatch):
    from af_key_validation import key_display_note

    def recover(*args, diagnostics, **kwargs):
        diagnostics.extend([{'stage': 'apk_init_argument', 'error': 'init argument could not be resolved'},
                            {'stage': 'forwarding', 'error': 'forwarding method budget'}])
        return []

    run, _ = run_for()
    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', recover)
    result = supplement_af_key(sanitize_detector_key({**FIELDS, 'SDK列表': []}), 'adb', UID,
        manifest_reader=lambda *a, **k: {'ok': True, 'text': f'<manifest package="{PKG}"/>'}, runner=run)
    lookup = result['_af_key_lookup']
    assert lookup['reason'] == 'forwarding method budget'
    assert lookup['apk_init_diagnostics']['apk_init_argument'] == 'init argument could not be resolved'
    assert '方法引用上限' in key_display_note(result)
    assert not usable_af_key(result)


def test_optional_af_budget_exhaustion_is_shown_without_blocking_adjust(monkeypatch):
    from af_key_validation import key_display_note
    from appsflyer_dex import Unsupported
    from automation_adaptation import detection_field_issue, format_aggregation_fields

    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', Mock(side_effect=Unsupported('APK time budget')))
    run, _ = run_for()
    fields = sanitize_detector_key({**FIELDS, 'af_key': '', '归因平台': 'Adjust, AppsFlyer',
        '最终判断': 'MAX聚合（强关系证据确认）', '初始Activity': 'com.demo.Main',
        '插屏聚合id': 'cf0390e47baf6c23', '激励视频聚合id': 'c32194beebedb5d9',
        'SDK列表': [{'名称': 'AppLovin', 'key': 'example-key'}]})
    result = supplement_af_key(fields, 'adb', UID,
        manifest_reader=lambda *a, **k: {'ok': True, 'text': f'<manifest package="{PKG}"/>'}, runner=run)
    assert result['_af_key_lookup']['status'] == 'timed_out'
    assert result['_af_key_status'] == 'missing' and not usable_af_key(result)
    assert '补查超时' in key_display_note(result) and '补查超时' in format_aggregation_fields(result)
    assert detection_field_issue(result) is None


@pytest.mark.parametrize('owners',[[PKG,'com.other.app'],['com.first.app\npackage:com.second.app']])
def test_uid_owner_must_remain_unique_and_stable(owners):
    run,_=run_for(prefs='<map><string name="AppsFlyerKey">'+KEY+'</string></map>',owners=owners)
    result=supplement_af_key(sanitize_detector_key(FIELDS),'adb',UID,manifest_reader=Mock(),runner=run)
    assert not usable_af_key(result)


def test_package_mismatch_and_invalid_zip_fail_soft(monkeypatch):
    run,_=run_for();f=sanitize_detector_key(FIELDS)
    for manifest in ('<manifest package="com.other.app"/>','<manifest package="'+PKG+'"/>'):
        run,_=run_for()
        result=supplement_af_key(f,'adb',UID,manifest_reader=lambda *a,**k:{'ok':True,'text':manifest},runner=run)
        assert not usable_af_key(result) and result['ok']
        assert result['_af_key_lookup']['reason']


@pytest.mark.parametrize('f,uid', [({'ok':False},UID),({'ok':True,'归因平台':'Adjust'},UID),(FIELDS,'bad')])
def test_unrelated_or_failed_tasks_do_not_add_device_queries(f,uid):
    run=Mock()
    assert supplement_af_key(f,'adb',uid,manifest_reader=Mock(),runner=run) is f
    run.assert_not_called()


def test_complete_runtime_detection_still_supplements_af_but_fast_poll_does_not(monkeypatch):
    import adb_pusher as a
    f={'ok':True,'最终判断':'AdMob聚合（自动化检测确认）','初始Activity':PKG+'.MainActivity',
       '插屏聚合id':'ca-app-pub-1234567890123456/1234567890', '归因平台':'AppsFlyer',
       '_autodetector_report_complete':True,'af_key':'','SDK列表':[]}
    monkeypatch.setattr(a,'get_adb_path',lambda:'adb')
    monkeypatch.setattr(a.subprocess,'run',lambda *a,**k:CompletedProcess(a,0,'report',''))
    monkeypatch.setattr(a,'parse_autodetector_fields',lambda _:deepcopy(f))
    supplement=Mock(side_effect=lambda f,*a,**k:f)
    monkeypatch.setattr(a,'supplement_af_key',supplement)
    a.extract_logcat_fields(uid=UID,include_device_supplements=False)
    supplement.assert_not_called()
    a.extract_logcat_fields(uid=UID)
    assert supplement.call_count==1


def test_completed_late_report_has_one_followup_not_repeated_polling(monkeypatch):
    from appsflyer_supplement import complete_af_key_lookup
    run,calls=run_for(prefs='<map><string name="AppsFlyerKey">'+KEY+'</string></map>')
    f=sanitize_detector_key({**FIELDS,'_autodetector_report_complete':True,
        '最终判断':'AdMob聚合（自动化检测确认）','初始Activity':PKG+'.MainActivity',
        '插屏聚合id':'ca-app-pub-1234567890123456/1234567890'})
    detection={'code':'AF_KEY_EMPTY','ok':False,'fields':f}
    result=complete_af_key_lookup(detection,'adb',UID,manifest_reader=Mock(),runner=run,expected_package=PKG)
    assert result['ok'] and result['code']=='AF_KEY_SOURCE_RECOVERED'
    calls.clear()
    assert complete_af_key_lookup(result,'adb',UID,manifest_reader=Mock(),runner=run) is result
    assert not calls
    failed={'code':'AF_KEY_EMPTY','fields':{**f,'_af_key_lookup':{'status':'unresolved'}}}
    assert complete_af_key_lookup(failed,'adb',UID,manifest_reader=Mock(),runner=run) is failed
    assert not calls


def test_expected_package_mismatch_does_not_read_other_app_preferences():
    run,calls=run_for()
    result=supplement_af_key(sanitize_detector_key(FIELDS),'adb',UID,
        manifest_reader=Mock(),runner=run,expected_package='com.other.app')
    assert not usable_af_key(result)
    assert not any('head' in c for c in calls)


@pytest.mark.parametrize('config_key, expected_status', [(KEY, 'verified'), ('DifferentDeveloperKey', 'conflict')])
def test_runtime_key_is_cross_checked_with_config(config_key, expected_status):
    from af_key_validation import UNITY_RUNTIME_INIT, apply_verified_key

    fields = apply_verified_key(sanitize_detector_key(FIELDS), [
        {'value': KEY, 'source': UNITY_RUNTIME_INIT, 'package': PKG, 'pid': '20536'},
    ])
    run, _ = run_for(prefs=f'<map><string name="AppsFlyerKey">{config_key}</string></map>')
    result = supplement_af_key(fields, 'adb', UID, manifest_reader=Mock(), runner=run)
    assert result['_af_key_status'] == result['_af_key_lookup']['status'] == expected_status
    assert {fact['source'] for fact in result['_af_key_evidence']} == {UNITY_RUNTIME_INIT, 'appsflyer_preferences'}
    assert usable_af_key(result) == (KEY if expected_status == 'verified' else '')


@pytest.mark.parametrize('config_key,expected_status', [('', 'verified'), ('DifferentDeveloperKey', 'conflict')])
def test_known_sdk_runtime_key_checks_preferences_without_scanning_apk(config_key, expected_status):
    from af_key_validation import SDK_RUNTIME_KEY, apply_verified_key

    fields = apply_verified_key(sanitize_detector_key(FIELDS), [
        {'value': KEY, 'source': SDK_RUNTIME_KEY, 'package': PKG, 'pid': '20536'},
    ])
    run, calls = run_for(prefs=f'<map><string name="AppsFlyerKey">{config_key}</string></map>')
    manifest = Mock()
    result = supplement_af_key(fields, 'adb', UID, manifest_reader=manifest, runner=run)
    assert result['_af_key_status'] == expected_status
    assert len(calls) == 4
    manifest.assert_not_called()


def test_installed_sdk_build_verifies_only_current_package_and_runtime_candidate(monkeypatch):
    run, _ = run_for()
    read = Mock(return_value={('com.appsflyer.internal.AFa1ySDK', '372')})
    monkeypatch.setattr('appsflyer_supplement.read_sdk_builds', read)
    static_scan = Mock(side_effect=AssertionError('proven runtime slot should skip init scan'))
    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', static_scan)
    manifest = Mock(return_value={'ok': True, 'text': f'<manifest package="{PKG}"/>'})
    def fields_with_slot(key):
        return sanitize_detector_key({**FIELDS, 'af_key': key, 'SDK列表': [],
            '_detector_package': PKG, '_detector_pid': '42', '_autodetector_report_complete': True,
            '_af_key_runtime_slots': [{'package': PKG, 'pid': '42', 'value': key,
                'field': 'com.appsflyer.internal.AFa1ySDK.copy.AFInAppEventType.component1'}]})
    with ApkReadSession() as session:
        for key in (KEY, 'DifferentDeveloperKey'):
            result = supplement_af_key(fields_with_slot(key), 'adb', UID,
                manifest_reader=manifest, runner=run, session=session, expected_package=PKG)
            assert usable_af_key(result, package_name=PKG) == key
            assert not usable_af_key(result, package_name='com.other.app')
            assert result['_af_key_evidence'][0]['sdk_build_source'] == 'installed_apk'
    read.assert_called_once()


@pytest.mark.parametrize('recovered', [False, True])
@pytest.mark.parametrize('candidate', ['', KEY, 'currentLangCode'])
def test_timed_out_lookup_gets_one_followup_with_independent_budget(monkeypatch, recovered, candidate):
    from appsflyer_supplement import complete_af_key_lookup
    from appsflyer_dex import Unsupported
    from automation_timing import operation_timeout

    def recover(_apk, *, max_seconds, diagnostics):
        assert 3 < max_seconds <= 12
        if not recovered:
            raise Unsupported('APK time budget')
        return [{'value': KEY, 'source': 'apk_init_argument'}]

    run, calls = run_for()
    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', recover)
    f = sanitize_detector_key({**FIELDS, 'af_key': candidate, 'SDK列表': [],
        '_autodetector_report_complete': True, '最终判断': 'AdMob聚合（自动化检测确认）',
        '初始Activity': PKG+'.MainActivity', '插屏聚合id': 'ca-app-pub-1234567890123456/1234567890'})
    f['_af_key_lookup'] = {'status': 'timed_out'}
    detection = {'ok': False, 'code': 'AF_KEY_EMPTY', 'fields': f}
    def manifest(*args, **kwargs):
        assert 3 < operation_timeout(60) <= 12
        return {'ok': True, 'text': f'<manifest package="{PKG}"/>'}
    result = complete_af_key_lookup(detection, 'adb', UID, manifest_reader=manifest, runner=run, expected_package=PKG)
    assert result['ok'] is recovered
    assert result['fields']['_af_key_lookup']['retried_after_timeout']
    calls.clear()
    assert complete_af_key_lookup(result, 'adb', UID, manifest_reader=manifest, runner=run, expected_package=PKG) is result
    assert not calls


def test_forwarding_timeout_is_not_reused_from_apk_cache(monkeypatch):
    from appsflyer_supplement import complete_af_key_lookup

    attempts = iter([False, True])

    def recover(_apk, *, max_seconds, diagnostics):
        if next(attempts):
            return [{'value': KEY, 'source': 'apk_init_argument'}]
        diagnostics.append({'stage': 'forwarding', 'error': 'APK time budget'})
        return []

    monkeypatch.setattr('appsflyer_supplement.recover_init_keys', recover)
    run, _ = run_for(owners=[PKG] * 5)
    fields = sanitize_detector_key({**FIELDS, 'SDK列表': [], '_autodetector_report_complete': True,
        '最终判断': 'AdMob聚合（自动化检测确认）', '初始Activity': PKG + '.MainActivity',
        '插屏聚合id': 'ca-app-pub-1234567890123456/1234567890'})
    manifest = Mock(return_value={'ok': True, 'text': f'<manifest package="{PKG}"/>'})
    with ApkReadSession() as session:
        first = supplement_af_key(fields, 'adb', UID, manifest_reader=manifest, runner=run, session=session)
        assert first['_af_key_lookup']['status'] == 'timed_out'
        retry = complete_af_key_lookup({'ok': False, 'code': 'AF_KEY_EMPTY', 'fields': first}, 'adb', UID,
            manifest_reader=manifest, runner=run, session=session, expected_package=PKG)
        assert retry['ok'] and usable_af_key(retry['fields']) == KEY
        assert session.downloads == 1 and session.hits == 1
