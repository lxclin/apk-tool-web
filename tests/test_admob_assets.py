import copy
import json
import shutil
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from admob_assets import parse_admob_assets, supplement_admob_assets, _CACHE
from adb_pusher import parse_autodetector_fields
from automation_adaptation import detection_field_issue, build_aggregation_assessment, format_detection_review_evidence

APP='ca-app-pub-5179928085266214~3751829785'
INTER='ca-app-pub-5179928085266214/6152005682'
REWARD='ca-app-pub-5179928085266214/1587997225'


def config():
    return {'configs':{'enable':True,'app_id':APP},'units':{
        'i':[{'network':'admob','enable':True,'ads_type':'inter','unit_id':INTER}],
        'r':[{'network':'admob','enable':True,'ads_type':'rewarded','unit_id':REWARD}],
        'native':[{'network':'admob','enable':True,'ads_type':'native','unit_id':'ca-app-pub-5179928085266214/7776489600'}]}}


def fields():
    return parse_autodetector_fields(['ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台',
        'ZGSDK.AutoDetector: 额外信息: {AdMob应用ID='+APP+'}',
        'ZGSDK.AutoDetector: 初始页面Activity: com.example.Main',
        'ZGSDK.AutoDetector: 归因平台: Adjust', 'ZGSDK.AutoDetector: 日志分析:'])


def test_typed_enabled_config_excludes_native():
    assert parse_admob_assets(json.dumps(config()),APP)=={'插屏聚合id':[INTER],'激励视频聚合id':[REWARD]}


@pytest.mark.parametrize('change', ['disabled','other-network','app-id-as-unit','other-publisher','disabled-unit'])
def test_invalid_unit_is_not_borrowed(change):
    c=config();r=c['units']['i'][0]
    if change=='disabled':c['configs']['enable']=False
    elif change=='other-network':r['network']='max'
    elif change=='app-id-as-unit':r['unit_id']=APP
    elif change=='other-publisher':r['unit_id']='ca-app-pub-1111111111111111/6152005682'
    else:r['enable']=False
    if change=='disabled':
        with pytest.raises(ValueError):parse_admob_assets(json.dumps(c),APP)
    else:assert parse_admob_assets(json.dumps(c),APP)['插屏聚合id']==[]


def test_app_id_mismatch_and_conflicting_types_are_rejected():
    with pytest.raises(ValueError):parse_admob_assets(json.dumps(config()),'ca-app-pub-1111111111111111~3751829785')
    c=config();c['units']['r'][0]['unit_id']=INTER
    with pytest.raises(ValueError):parse_admob_assets(json.dumps(c),APP)


@pytest.fixture
def device(tmp_path):
    _CACHE.clear()
    path=tmp_path/'source.apk'
    with zipfile.ZipFile(path,'w') as z:z.writestr('assets/ads_config.json',json.dumps(config()))
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        if 'packages' in args:out='package:com.example.game uid:10001\n'
        elif 'path' in args:out='package:/data/app/random/base.apk\n'
        elif 'get-serialno' in args:out='device1'
        elif 'stat' in args:out=str(path.stat().st_size)
        elif 'pull' in args:shutil.copyfile(path,args[-1]);out=''
        else:pytest.fail(str(args))
        return SimpleNamespace(returncode=0,stdout=out)
    manifest=Mock(return_value={'ok':True,'text':'A: package="com.example.game"\nE: meta-data\n  A: android:name="com.google.android.gms.ads.APPLICATION_ID"\n  A: android:value="'+APP+'"\nE: activity\n'})
    return run,calls,manifest


def test_device_pipeline_fills_candidates_but_blocks_automatic_submission(device):
    run,calls,manifest=device;f=fields()
    supplement_admob_assets(f,'adb','10001',runner=run,manifest_reader=manifest)
    assert f['插屏聚合id']==INTER and f['激励视频聚合id']==REWARD
    assert f['_admob_assets_pending_validation']
    assert f['广告ID来源详情']['插屏聚合id']['package']=='com.example.game'
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(f)['auto_submit']
    assert 'APK 内置广告配置候选' in format_detection_review_evidence(f)
    assert manifest.call_count==1
    f2=fields();supplement_admob_assets(f2,'adb','10001',runner=run,manifest_reader=manifest)
    assert sum('pull' in c for c in calls)==1
    assert f2['插屏聚合id']==INTER


def test_partial_existing_runtime_id_is_preserved(device):
    run,_,manifest=device;f=fields();f['插屏聚合id']='runtime-inter'
    supplement_admob_assets(f,'adb','10001',runner=run,manifest_reader=manifest)
    assert f['插屏聚合id']=='runtime-inter' and f['激励视频聚合id']==REWARD


@pytest.mark.parametrize('extra', [{'最终判断':'MAX聚合'}, {'_topon_init_call_detected':True},
    {'_aggregation_evidence_conflict':'conflict'}, {'_runtime_code':'LOGCAT_ENDED'},
    {'_admob_config_app_id':''}, {'插屏聚合id':INTER,'激励视频聚合id':REWARD}])
def test_unrelated_complete_or_unsafe_context_skips_device_reads(extra):
    f=fields();f.update(extra)
    supplement_admob_assets(f,'adb','10001',manifest_reader=Mock(),runner=Mock(side_effect=AssertionError('read')))
    assert not f.get('_admob_assets_pending_validation')


def test_shared_uid_and_manifest_mismatch_do_not_fill(device):
    run,_,manifest=device
    def shared(args,**kwargs):
        if 'packages' in args:return SimpleNamespace(returncode=0,stdout='package:com.one uid:10001\npackage:com.two uid:10001\n')
        return run(args,**kwargs)
    f=fields();supplement_admob_assets(f,'adb','10001',runner=shared,manifest_reader=manifest)
    assert not f['插屏聚合id']
    manifest.return_value['text']=manifest.return_value['text'].replace('com.example.game','com.other.game')
    f=fields();supplement_admob_assets(f,'adb','10001',runner=run,manifest_reader=manifest)
    assert not f['插屏聚合id']
