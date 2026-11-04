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
