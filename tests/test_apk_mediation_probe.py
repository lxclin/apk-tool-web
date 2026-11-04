import base64
import json
import shutil
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from apk_mediation_probe import parse_topon_presets, inspect_apk, probe_installed_apk, apply_topon_preset_candidates, _CACHE
from automation_adaptation import detection_field_issue, build_aggregation_assessment, non_game_empty_backend_note, aggregation_verdict_display


def enc(data):return base64.b64encode(json.dumps(data).encode())


def resources():
    return {'assets/localTt/happABC.json':enc({'a_c':{},'s_p_data':{}}),
            'assets/localTt/ninter01.json':enc({'pl_id':'ninter01','pl_data':{'format':3,'ug_list':[{'unit_id':'source-not-unit'}]}}),
            'assets/localTt/nreward1.json':enc({'pl_id':'nreward1','pl_data':{'format':1,'hb_list':[{'unit_id':'source-not-unit'}]}})}


def test_presets_use_typed_root_placement_not_network_ids():
    r=parse_topon_presets(resources())
    assert r['app_id']=='happABC'
    assert r['ad_units']=={'插屏聚合id':['ninter01'],'激励视频聚合id':['nreward1']}


@pytest.mark.parametrize('kind',[0,2,4,5])
def test_non_target_formats_do_not_become_rewarded_or_interstitial(kind):
    rs=resources();rs['assets/localTt/ninter01.json']=enc({'pl_id':'ninter01','pl_data':{'format':kind,'ug_list':[{}]}})
    assert not parse_topon_presets(rs)['ad_units']['插屏聚合id']


@pytest.mark.parametrize('mutation',['wrong-id','no-app','two-apps','invalid-base64','no-strategy'])
def test_invalid_or_ambiguous_presets_fail_closed(mutation):
    rs=resources()
    if mutation=='wrong-id':rs['assets/localTt/ninter01.json']=enc({'pl_id':'other','pl_data':{'format':3}})
    elif mutation=='no-app':rs.pop('assets/localTt/happABC.json')
    elif mutation=='two-apps':rs['assets/localTt/hother1.json']=enc({'a_c':{}})
    elif mutation=='invalid-base64':rs['assets/localTt/ninter01.json']=b'!notbase64'
    else:
        rs['assets/localTt/ninter01.json']=enc({'pl_id':'ninter01','pl_data':{'format':3}})
        assert not parse_topon_presets(rs)['ad_units']['插屏聚合id'];return
    with pytest.raises(ValueError):parse_topon_presets(rs)


@pytest.fixture
def apk(tmp_path):
    _CACHE.clear();p=tmp_path/'source.apk'
    with zipfile.ZipFile(p,'w') as z:
        z.writestr('classes.dex',b'dex\nLcom/secmtp/sdk/core/api/ATSDK;')
        for n,v in resources().items():z.writestr(n,v)
    return p


MANIFEST='A: package="com.example.game"\nE: provider\n A: android:name="com.secmtp.sdk.core.api.ATInitializationProvider"\n'


def test_target_manifest_required_and_alias_is_only_hint(apk):
    e=inspect_apk(apk,MANIFEST,'com.example.game')
    assert e['topon_new'] and e['presets']['ad_units']['激励视频聚合id']==['nreward1']
    assert not inspect_apk(apk,MANIFEST.replace('com.secmtp.sdk','com.other.sdk'),'com.example.game')['topon_new']
    with pytest.raises(ValueError):inspect_apk(apk,MANIFEST,'com.other.game')


def test_preset_candidates_are_visible_but_not_auto_submittable(apk):
    evidence=inspect_apk(apk,MANIFEST,'com.example.game')
    f={'最终判断':'未检测到主要聚合平台','_topon_sdk_candidate':True,
       '_topon_preset_candidates':evidence['presets'],'_apk_mediation_package':'com.example.game',
       '初始Activity':'com.example.Main','归因平台':'Adjust'}
    apply_topon_preset_candidates(f)
    assert f['插屏聚合id']=='ninter01'
    assert f['_topon_presets_pending_validation']
    assert not build_aggregation_assessment(f)['auto_submit']
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert f['广告ID来源详情']['插屏聚合id']['package']=='com.example.game'


@pytest.mark.parametrize('extra',[{'最终判断':'MAX聚合'},{'_aggregation_evidence_conflict':'conflict'},
                                  {'插屏聚合id':'real-id'},{'_runtime_code':'LOGCAT_ENDED'}])
def test_presets_do_not_replace_other_platform_or_ids(extra):
    f={'最终判断':'', '_topon_preset_candidates':parse_topon_presets(resources()),**extra}
    apply_topon_preset_candidates(f)
    assert not f.get('_topon_presets_pending_validation')


def test_tradplus_config_is_pending_not_white_or_terminal():
    f={'最终判断':'','应用类型':'Native','_tradplus_config_candidate':True,'_google_play_installs':1000}
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert not non_game_empty_backend_note(f)
    assert not build_aggregation_assessment(f)['auto_submit']
    assert 'TradPlus' in aggregation_verdict_display(f)


def test_installed_probe_cache_and_shared_uid_protection(apk):
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        if 'packages' in args:out='package:com.example.game uid:10001\n'
        elif 'path' in args:out='package:/data/app/random/base.apk\n'
        elif 'stat' in args:out=str(apk.stat().st_size)
        elif 'get-serialno' in args:out='device'
        elif 'pull' in args:shutil.copyfile(apk,args[-1]);out=''
        else:pytest.fail(str(args))
        return SimpleNamespace(returncode=0,stdout=out)
    reader=Mock(return_value={'ok':True,'text':MANIFEST})
    for _ in range(2):
        f={'最终判断':''};probe_installed_apk(f,'adb','10001',runner=run,manifest_reader=reader)
        assert f['_topon_sdk_candidate'] and f['_topon_preset_candidates']
    assert sum('pull' in c for c in calls)==1
    def shared(args,**kwargs):return SimpleNamespace(returncode=0,stdout='package:com.one uid:10001\npackage:com.two uid:10001\n')
    f={'最终判断':''};probe_installed_apk(f,'adb','10001',runner=shared,manifest_reader=reader)
    assert not f.get('_topon_sdk_candidate')


def test_empty_log_snapshot_only_yields_pending_presets_not_completed_platform():
    from topon_config import should_probe_topon_config
    f={'最终判断':'','_topon_sdk_candidate':True,'_apk_probe_without_detection':True,
       '_topon_preset_candidates':parse_topon_presets(resources())}
    assert not should_probe_topon_config(f)
    apply_topon_preset_candidates(f)
    assert f['_topon_presets_pending_validation']
    assert not build_aggregation_assessment(f)['auto_submit']
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'


THINKUP_MANIFEST = MANIFEST.replace('com.secmtp.sdk.core.api.ATInitializationProvider',
                                    'com.thinkup.core.api.TUInitializationProvider')


@pytest.mark.parametrize('provider,sdk', [(True, True), (True, False), (False, True), (False, False)])
def test_thinkup_requires_both_target_manifest_provider_and_sdk(tmp_path, provider, sdk):
    p = tmp_path/'thinkup.apk'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('classes.dex', b'dex\nLcom/thinkup/core/api/TUSDK;' if sdk else b'dex\nunrelated')
    manifest = THINKUP_MANIFEST if provider else 'A: package="com.example.game"'
    evidence = inspect_apk(p, manifest, 'com.example.game')
    assert evidence['thinkup'] is (provider and sdk)
    assert not evidence['topon_new'] and not evidence['presets']


@pytest.mark.parametrize('detector_seen', [True, False])
def test_installed_thinkup_hint_alone_never_creates_ids_or_success(tmp_path, detector_seen):
    from topon_config import should_probe_topon_config
    _CACHE.clear()
    p = tmp_path/'thinkup.apk'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('classes2.dex', b'dex\nLcom/thinkup/core/api/TUSDK;')
    def run(args, **kwargs):
        if 'packages' in args: out = 'package:com.example.game uid:10001\n'
        elif 'path' in args: out = 'package:/data/app/thinkup/base.apk\n'
        elif 'stat' in args: out = str(p.stat().st_size)
        elif 'get-serialno' in args: out = 'device'
        elif 'pull' in args: shutil.copyfile(p, args[-1]); out = ''
        else: pytest.fail(str(args))
        return SimpleNamespace(returncode=0, stdout=out)
    f = {'最终判断': '未检测到主要聚合平台', '_autodetector_result_seen': detector_seen,
         '初始Activity': 'com.example.Main', '应用类型': 'Native', '_google_play_installs': 1000}
    probe_installed_apk(f, 'adb', '10001', runner=run,
                        manifest_reader=Mock(return_value={'ok': True, 'text': THINKUP_MANIFEST}))
    assert f['_topon_sdk_candidate'] and f['_topon_sdk_family'] == 'thinkup'
    assert f['_apk_probe_without_detection'] is not detector_seen
    assert should_probe_topon_config(f) is detector_seen
    assert f['最终判断'] == '未检测到主要聚合平台'
    assert not f.get('插屏聚合id') and not f.get('激励视频聚合id')
    assert not non_game_empty_backend_note(f)
    assert not build_aggregation_assessment(f)['auto_submit']
    from automation_adaptation import format_detection_review_evidence
    text = format_detection_review_evidence(f)
    assert 'TopOn/ThinkUp Provider' in text
    assert 'com.secmtp.sdk' not in text


def test_both_topon_families_remain_hints_without_choosing_app_scope(tmp_path):
    p = tmp_path/'both.apk'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('classes.dex', b'dex\nLcom/thinkup/core/api/TUSDK;\nLcom/secmtp/sdk/core/api/ATSDK;')
    manifest = THINKUP_MANIFEST + '\n' + MANIFEST
    e = inspect_apk(p, manifest, 'com.example.game')
    assert e['thinkup'] and e['topon_new']
    assert e['presets'] is None
