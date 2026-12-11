import copy,json
from types import SimpleNamespace
import pytest
from firebase_ad_config import parse_firebase_ad_config,apply_firebase_candidates,supplement_firebase_ad_config,LIMIT
from automation_adaptation import build_aggregation_assessment,detection_field_issue,format_aggregation_fields,empty_aggregation_download_note,non_game_empty_backend_note,validate_backend_fields

I='ca-app-pub-1234567890123456/1234567890'
R='ca-app-pub-1234567890123456/9876543210'
APP='ca-app-pub-9876543210987654~1111111111'
M='ab1234567890cdef';MR='cd1234567890cdef'
NAME='frc_1:123:android:abcd_firebase_activate.json'
STAMP=1793069700000

def body(values,stamp=STAMP):
    return json.dumps({'configs_key':values,'fetch_time_key':stamp,'template_version_number_key':4}).encode()

def config():
    return {'ad_unit_id_placement':json.dumps({'inter_home':I,'reward_home':R,'banner_home':I,'aoa_resume':I,'native_full':I}),
            'ad_enable_placement':json.dumps({'inter_home':True,'reward_home':True,'banner_home':True,'aoa_resume':True,'native_full':True})}

def fields():
    return {'ok':True,'_detector_package':'com.example.app','_autodetector_report_complete':True,
            '_admob_config_app_id':APP,'最终判断':'','初始Activity':'com.example.app.Main','归因平台':'Adjust',
            '插屏聚合id':'','激励视频聚合id':'','_google_play_installs':10000000,'应用类型':'Native'}

@pytest.mark.parametrize('case', ['matched', 'wrong_pid', 'ambiguous_suffix', 'disabled', 'wrong_publisher', 'loaded_only'])
def test_cmp_remote_config_requires_current_unambiguous_load(case):
    placements = {'splash': {
        'interstitial': {'enabled': case != 'disabled', 'ad_unit_ids': [I]},
        'native': {'enabled': True, 'ad_unit_ids': [R]},
    }}
    if case == 'ambiguous_suffix':
        placements['splash']['interstitial']['ad_unit_ids'].append('ca-app-pub-1234567890123456/1111117890')
    raw = body({'ads_remote_config': json.dumps({'global': {'enable_ads': True}, 'placements': placements})})
    source = fields()
    source.update(最终判断='AdMob聚合', _detector_pid='123')
    if case != 'wrong_publisher':
        source['_admob_config_app_id'] = I.split('/')[0] + '~1111111111'
    pid = 124 if case == 'wrong_pid' else 123
    lines = [
        '11-10 17:45:01.000 123 456 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测',
        f'11-10 17:45:02.000 {pid} 456 D CmpInterstitial: loadStart placement=splash_interstitial adUnit=7890 index=0',
        '11-10 17:45:03.000 123 456 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: AdMob聚合',
        f'11-10 17:45:04.000 {pid} 456 D CmpInterstitial: onAdLoaded placement=splash_interstitial adUnit=7890',
    ]
    if case == 'loaded_only':
        lines.pop(1)
    result = apply_firebase_candidates(source, parse_firebase_ad_config(raw),
                                       package='com.example.app', path='cache', lines=lines)
    assert result['插屏聚合id'] == (I if case == 'matched' else '')
    assert result['激励视频聚合id'] == ''
    if case == 'matched':
        assert result['_firebase_ad_config']['groups']['admob'][0]['stage'] == 'load_verified'
        assert result['_firebase_config_pending_validation']


def test_candidate_map_does_not_require_same_publisher_or_treat_app_id_as_unit():
    p=parse_firebase_ad_config(body(config()))
    assert [(r['id'],r['type']) for r in p['groups']['admob']]==[(I,'interstitial'),(R,'rewarded')]
    f=apply_firebase_candidates(fields(),p,package='com.example.app',path='cache')
    assert f['插屏聚合id']==I and f['激励视频聚合id']==R
    assert not build_aggregation_assessment(f)['auto_submit']
    assert detection_field_issue(f)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert validate_backend_fields(f,'com.example.app',allow_missing_af_key=True)
    assert '配置候选(admob)' in format_aggregation_fields(f)
    assert empty_aggregation_download_note(f)==non_game_empty_backend_note(f)==''


def test_explicit_interstitial_list_is_recovered_without_native_or_open_ad_ids():
    config = {'int_ad': [I, R, I], 'native_ad': {'ad_id': [M]},
              'open_ad': [MR], 'banner_ad': [APP]}
    parsed = parse_firebase_ad_config(body({'new_ad_config': json.dumps(config)}))
    rows = parsed['groups']['admob']
    assert [(r['id'], r['type']) for r in rows] == [(I, 'interstitial'), (R, 'interstitial')]
    assert all(r['stage'] == 'config_candidate' and r['placement'] == 'int_ad' for r in rows)
    f = apply_firebase_candidates(fields(), parsed, package='com.example.app', path='fixture')
    assert f['插屏聚合id'] == I + ', ' + R and not f['激励视频聚合id']
    assert f['_firebase_config_pending_validation']
    assert not build_aggregation_assessment(f)['auto_submit']


@pytest.mark.parametrize('entries', [I, {}, [None], [1], [APP], ['ca-app-pub-3940256099942544/1234567890'],
                                     [I + ',' + R], [I] * 33])
def test_interstitial_list_rejects_invalid_shape_test_app_and_untyped_values(entries):
    with pytest.raises(ValueError):
        parse_firebase_ad_config(body({'new_ad_config': json.dumps({'int_ad': entries})}))


@pytest.mark.parametrize('mapping', [[], None, {'native_ad': {'ad_id': [I]}}, {'int_ad': []}])
def test_untyped_native_and_empty_config_never_supply_target_units(mapping):
    if isinstance(mapping, dict):
        assert not parse_firebase_ad_config(body({'new_ad_config': json.dumps(mapping)}))['groups']
    else:
        with pytest.raises(ValueError):
            parse_firebase_ad_config(body({'new_ad_config': json.dumps(mapping)}))


def test_extra_same_format_candidates_do_not_block_or_overwrite_existing_detector_ids():
    f = fields(); f.update(最终判断='AdMob聚合（自动化检测确认）', 插屏聚合id=I,
                           广告ID识别来源='runtime_native')
    before = copy.deepcopy(f)
    parsed = parse_firebase_ad_config(body({'new_ad_config': json.dumps({'int_ad': [I, R]})}))
    found = apply_firebase_candidates(f, parsed, package='com.example.app', path='fixture')
    assert f == before and found['插屏聚合id'] == I
    assert found['广告ID识别来源'] == 'runtime_native'
    assert not found.get('_firebase_config_pending_validation')
    assert detection_field_issue(found) == detection_field_issue(before)
    assert R in format_aggregation_fields(found)  # Still visible as unverified configuration.


def test_default_only_interstitial_list_keeps_default_provenance():
    parsed = parse_firebase_ad_config(body({}), body({'new_ad_config': json.dumps({'int_ad': [I]})}, 0))
    assert parsed['groups']['admob'][0]['source'] == 'defaults'


def test_defaults_are_effective_fallbacks_but_remote_false_overrides_true():
    defaults={'applovin_interstitial_enabled':'true','applovin_interstitial_id':M,
              'applovin_rewarded_enabled':'true','applovin_rewarded_id':MR}
    p=parse_firebase_ad_config(body({'applovin_interstitial_enabled':'false'}),body(defaults,0))
    assert p['groups']['max']==[{'id':MR,'type':'rewarded','placement':'applovin_rewarded_id','source':'defaults','config_key':'applovin_rewarded_id','stage':'config_candidate'}]


@pytest.mark.parametrize('change',['disabled','missing-switch','native-name','app-id','test-id','conflict','oversize','future','zero','duplicate','numeric-switch'])
def test_ambiguous_invalid_stale_shape_or_untyped_data_never_becomes_confirmed(change):
    c=config();now=None;stamp=STAMP
    if change=='disabled':c['ad_enable_placement']=json.dumps({'inter_home':False,'reward_home':False})
    if change=='missing-switch':del c['ad_enable_placement']
    if change=='native-name':c={'ad_unit_id_placement':json.dumps({'native_reward':R}),'ad_enable_placement':json.dumps({'native_reward':True})}
    if change=='app-id':c['ad_unit_id_placement']=json.dumps({'inter_home':APP})
    if change=='test-id':c['ad_unit_id_placement']=json.dumps({'inter_home':'ca-app-pub-3940256099942544/1234567890'})
    if change=='conflict':c['ad_unit_id_placement']=json.dumps({'inter_home':I,'reward_home':I})
    if change=='oversize':c['ad_unit_id_placement']='x'*(LIMIT+1)
    if change=='future':stamp=STAMP+600000;now=STAMP
    if change=='zero':stamp=0
    if change=='numeric-switch':c['ad_enable_placement']=json.dumps({'inter_home':1,'reward_home':1})
    if change=='duplicate':c['ad_unit_id_placement']='{"inter_home":"'+I+'","inter_home":"'+R+'"}'
    if change in ('disabled','missing-switch','native-name','numeric-switch'):
        assert not parse_firebase_ad_config(body(c))['groups']
    else:
        with pytest.raises(ValueError):parse_firebase_ad_config(body(c,stamp),now_ms=now)


def test_other_mediation_hint_or_two_groups_keeps_ids_separate():
    c={**config(),'applovin_interstitial_id':M,'applovin_interstitial_enabled':'true'}
    p=parse_firebase_ad_config(body(c));f=apply_firebase_candidates(fields(),p,package='com.example.app',path='cache')
    assert not f['最终判断'] and not f['插屏聚合id']
    assert len(f['_firebase_ad_config']['groups'])==2
    assert not build_aggregation_assessment(f)['auto_submit']
    p=parse_firebase_ad_config(body({'applovin_interstitial_id':M,'applovin_interstitial_enabled':'true',
                                        'admost_open_enabled':'true'}))
    f=apply_firebase_candidates(fields(),p,package='com.example.app',path='cache')
    assert not f['最终判断'] and not f['插屏聚合id']
    assert 'admost' in format_aggregation_fields(f)


def test_existing_log_id_and_environment_evidence_are_not_overwritten():
    f=fields();f.update(最终判断='AdMob聚合',插屏聚合id=R,_sdk_detection_evidence={'admob_module_load_failed':{'pid':'123'}})
    before=copy.deepcopy(f);r=apply_firebase_candidates(f,parse_firebase_ad_config(body(config())),package='com.example.app',path='cache')
    assert f==before and r['插屏聚合id']==R
    assert r['_sdk_detection_evidence']==f['_sdk_detection_evidence']
    assert r['_firebase_config_pending_validation']


class Device:
    def __init__(self,*,shared=False,changed=False,namespace=False,root=False):
        self.calls=[];self.lookups=0;self.shared=shared;self.changed=changed;self.namespace=namespace;self.root=root
    def __call__(self,args,**kwargs):
        self.calls.append(args)
        assert 0<kwargs['timeout']<=2
        text='';code=0
        if args[-1]=='get-serialno':text='test-device'
        else:
            assert args[1:3]==['-s','test-device']
            if '--uid' in args:
                self.lookups+=1;text='package:com.example.app uid:10333\n'
                if self.shared or self.changed and self.lookups==2:text+='package:com.other uid:10333\n'
            elif 'path' in args:text='package:/data/app/example/base.apk\n'
            elif 'run-as' in args and self.root:code=1
            elif 'ls' in args:text=NAME+'\n'+('frc_1:123:android:OTHER_firebase_activate.json\n' if self.namespace else '')
            elif args[-1].endswith('_activate.json'):text=body(config())
            elif args[-1].endswith('_defaults.json'):code=1
        if kwargs.get('text') is False and isinstance(text,str):text=text.encode()
        return SimpleNamespace(returncode=code,stdout=text)


@pytest.mark.parametrize('root',[False,True])
def test_scoped_read_only_lookup_and_root_fallback(root):
    d=Device(root=root);r=supplement_firebase_ad_config(fields(),'adb','10333',runner=d)
    assert r['激励视频聚合id']==R and r['_firebase_config_pending_validation']
    assert d.lookups==2
    assert not any(s in ' '.join(c) for c in d.calls for s in ('am start','force-stop','setprop','rm ','install'))
    before=len(d.calls);supplement_firebase_ad_config(r,'adb','10333',runner=d);assert len(d.calls)==before


@pytest.mark.parametrize('option',['shared','changed','namespace'])
def test_identity_change_or_ambiguous_namespace_rejects_all_candidates(option):
    f=supplement_firebase_ad_config(fields(),'adb','10333',runner=Device(**{option:True}))
    assert not f.get('_firebase_ad_config') and not f['插屏聚合id']


@pytest.mark.parametrize('change',[
    {'_autodetector_report_complete':False},{'_runtime_code':'APP_CRASHED'},
    {'_detector_package':'com.other'}, {'最终判断':'TopOn聚合'},
    {'插屏聚合id':I,'激励视频聚合id':R},{'_aggregation_evidence_conflict':'conflict'},
])
def test_completed_results_failures_and_foreign_packages_do_not_read_or_apply(change):
    f=fields();f.update(change);d=Device();r=supplement_firebase_ad_config(f,'adb','10333',runner=d)
    assert not r.get('_firebase_ad_config')
    if change!={'_detector_package':'com.other'}:assert not d.calls


def test_timeouts_are_soft_and_do_not_erase_detected_fields():
    import subprocess
    f=fields();f['插屏聚合id']=I
    def fail(*a,**k):raise subprocess.TimeoutExpired(a,2)
    r=supplement_firebase_ad_config(f,'adb','10333',runner=fail)
    assert r['插屏聚合id']==I and not r.get('_firebase_config_pending_validation')


def test_extraction_pipeline_only_uses_config_lookup_after_slow_complete_detection(monkeypatch):
    import adb_pusher as a
    from unittest.mock import Mock
    f=fields()
    monkeypatch.setattr(a,'get_adb_path',lambda:'adb')
    monkeypatch.setattr(a.subprocess,'run',lambda *args,**kw:SimpleNamespace(returncode=0,stdout='report',stderr=''))
    monkeypatch.setattr(a,'parse_autodetector_fields',lambda _:copy.deepcopy(f))
    for name in ('probe_installed_apk','supplement_admob_preferences','supplement_family_config',
                 'supplement_max_preferences','apply_topon_preset_candidates','supplement_admob_assets','supplement_af_key','supplement_initial_activity'):
        monkeypatch.setattr(a,name,lambda value,*args,**kw:value)
    lookup=Mock(side_effect=lambda value,*args,**kw:apply_firebase_candidates(
        value,parse_firebase_ad_config(body(config())),package='com.example.app',path='fixture'))
    monkeypatch.setattr(a,'supplement_firebase_ad_config',lookup)
    a.extract_logcat_fields(uid='10333',include_device_supplements=False)
    lookup.assert_not_called()
    found=a.extract_logcat_fields(uid='10333')
    assert lookup.call_count==1 and found['_firebase_config_pending_validation']
    assert not build_aggregation_assessment(found)['auto_submit']
    f.update(最终判断='AdMob聚合',插屏聚合id=I,激励视频聚合id=R)
    a.extract_logcat_fields(uid='10333')
    assert lookup.call_count==1


def test_grouped_candidates_in_manual_review_never_become_empty_terminal_note():
    from automation_adaptation import format_detection_review_evidence
    p=parse_firebase_ad_config(body({'applovin_interstitial_id':M,'applovin_interstitial_enabled':True,'admost_open_enabled':True}))
    f=apply_firebase_candidates(fields(),p,package='com.example.app',path='fixture')
    assert M in format_detection_review_evidence(f)
    assert empty_aggregation_download_note(f)==non_game_empty_backend_note(f)==''


def test_popup_rows_and_copy_include_candidates_without_empty_diagnostics():
    from firebase_ad_config import parameter_evidence_rows
    from gui import APKToolApp
    assert parameter_evidence_rows({})==[]
    p=parse_firebase_ad_config(body({'applovin_interstitial_enabled':'true','applovin_interstitial_id':M,
                                       'admost_open_enabled':'true'}))
    f=apply_firebase_candidates(fields(),p,package='com.example.app',path='fixture')
    captured=[];gui=SimpleNamespace(_copy_to_clipboard=captured.append)
    APKToolApp._copy_all_fields(gui,f)
    assert M in captured[0] and '配置候选' in captured[0] and 'admost' in captured[0]
    assert not build_aggregation_assessment(f)['auto_submit']


def test_deeply_nested_untrusted_configuration_fails_closed(monkeypatch):
    def too_deep(*args,**kwargs):raise RecursionError('nested input')
    monkeypatch.setattr('firebase_ad_config.json.loads',too_deep)
    with pytest.raises(ValueError,match='config_depth'):
        parse_firebase_ad_config('{}')
