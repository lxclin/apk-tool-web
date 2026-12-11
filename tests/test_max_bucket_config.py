"""Offline MAX bucket/MMKV evidence: configuration is never display proof."""
from copy import deepcopy
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import json
import struct
import zipfile
import zlib
import xml.etree.ElementTree as ET

import pytest

from max_bucket_config import (read_bucket_strategies, parse_mmkv, typed_load_history,
                               apply_bucket_evidence, supplement_max_bucket_config)

INTER='a123456789abcdef'; REWARD='b123456789abcdef'; BANNER='c123456789abcdef'
PKG='com.example.offline'; UID='10123'; SERIAL='test-phone'; KEY='AbcDef0123456789_'*5+'X'
assert len(KEY)==86


def varint(n):
    b=bytearray()
    while n>127:b.append((n&127)|128);n>>=7
    b.append(n);return bytes(b)


def string(value):
    raw=value.encode();return varint(len(raw))+raw


def mmkv(entries=None, tail=b''):
    if entries is None:entries=cache_entries()
    payload=varint(123456)
    for key,value in entries:
        raw=key.encode();payload+=varint(len(raw))+raw+varint(len(value))+value
    crc=bytearray(4096);struct.pack_into('<II',crc,0,zlib.crc32(payload)&0xffffffff,4)
    struct.pack_into('<I',crc,28,len(payload))
    return struct.pack('<I',len(payload))+payload+tail,bytes(crc)


def loads():
    return {'INTER':{'low':{'suc':[{'adUnitId':INTER,'ad_format':'INTER','load_status':1}], 'fail':[]}},
            'REWARD':{'low':{'suc':[{'adUnitId':REWARD,'ad_format':'REWARD','load_status':1}], 'fail':[]}}}


def cache_entries(data=None):
    return [('key_max_selective_ids',string(','.join([INTER,REWARD,BANNER]))),
            ('key_algo_load_history_AdHisLoadInfo',string(json.dumps(loads() if data is None else data)))]


def strategy():
    return [{'ad_info':{'insert':{'adunit':INTER},'reward':{'adunit':REWARD},
                       'banner':{'adunit':BANNER}}}]


def apk(tmp_path, rows=None):
    path=tmp_path/'test.apk'
    with zipfile.ZipFile(path,'w') as z:
        for i,row in enumerate(rows if rows is not None else [strategy(),strategy()]):
            z.writestr(f'assets/bucket_strategy/group_{i}/0~9/channel.json',json.dumps(row))
    return path


def fields(**updates):
    return {'ok':True,'最终判断':'未检测到主要聚合平台','归因平台':'AppsFlyer',
            '初始Activity':PKG+'.Main','SDK列表':[{'名称':'AppLovin','key':KEY}],
            '_autodetector_report_complete':True,**updates}


def test_consistent_groups_have_exact_typed_ids_and_banner_is_excluded(tmp_path):
    result=read_bucket_strategies(apk(tmp_path))
    assert result['ad_units']=={'插屏聚合id':INTER,'激励视频聚合id':REWARD}
    assert len(result['paths'])==2 and BANNER not in str(result['ad_units'])


@pytest.mark.parametrize('change', ['group','cross_type','banner','invalid','nested','multiple'])
def test_bucket_conflicts_and_ambiguous_rows_are_rejected(tmp_path,change):
    a=strategy();b=strategy()
    if change=='group':b[0]['ad_info']['insert']['adunit']='d123456789abcdef'
    if change=='cross_type':b[0]['ad_info']['reward']['adunit']=INTER
    if change=='banner':b[0]['ad_info']['banner']['adunit']=REWARD
    if change=='invalid':b[0]['ad_info']['reward']['adunit']='video'
    if change=='nested':b[0]['ad_info']['ab_config']={'insert':{'ae_sdk_config':{'choice':{'ad_unit':REWARD}}}}
    if change=='multiple':b+=strategy()
    with pytest.raises(ValueError):read_bucket_strategies(apk(tmp_path,[a,b]))


def test_mmkv_uses_latest_value_and_ignores_bytes_outside_committed_length():
    old=cache_entries({'INTER':{}});new=cache_entries()
    raw,crc=mmkv(old+new,tail=b'key_algo_load_history_AdHisLoadInfo'+b'{"stale":"data"}')
    result=typed_load_history(parse_mmkv(raw,crc))
    assert result['types']=={INTER:'插屏聚合id',REWARD:'激励视频聚合id'}
    assert set(result['loaded'])=={INTER,REWARD}
    raw,crc=mmkv(new+[('key_algo_load_history_AdHisLoadInfo',b'')])
    with pytest.raises(ValueError):typed_load_history(parse_mmkv(raw,crc))


@pytest.mark.parametrize('change',['crc','size','version','truncated','broken_varint'])
def test_uncommitted_or_unsupported_mmkv_is_never_searched_for_strings(change):
    raw,crc=mmkv();raw=bytearray(raw);crc=bytearray(crc)
    if change=='crc':raw[-1]^=1
    if change=='size':struct.pack_into('<I',crc,28,len(raw))
    if change=='version':struct.pack_into('<I',crc,4,99)
    if change=='truncated':raw=raw[:12]
    if change=='broken_varint':
        raw=bytearray(struct.pack('<I',5)+b'\xff'*5)
        struct.pack_into('<I',crc,28,5);struct.pack_into('<I',crc,0,zlib.crc32(raw[4:])&0xffffffff)
    with pytest.raises(ValueError):parse_mmkv(bytes(raw),bytes(crc))


@pytest.mark.parametrize('change',['format','selected','same_id','row_type','status','no_success'])
def test_load_records_require_selected_ids_and_consistent_explicit_types(change):
    data=loads();row=data['INTER']['low']['suc'][0]
    if change=='format':row['ad_format']='REWARD'
    if change=='selected':row['adUnitId']='d123456789abcdef'
    if change=='same_id':data['REWARD']['low']['suc'][0]['adUnitId']=INTER
    if change=='row_type':data['INTER']['low']['suc']=[None]
    if change=='status':row['load_status']=True
    if change=='no_success':row['load_status']=0
    raw,crc=mmkv(cache_entries(data))
    if change=='no_success':
        assert INTER not in typed_load_history(parse_mmkv(raw,crc))['loaded']
    else:
        with pytest.raises(ValueError):typed_load_history(parse_mmkv(raw,crc))


def test_evidence_fills_primary_only_and_still_blocks_unverified_auto_submission(tmp_path):
    from automation_adaptation import detection_field_issue,build_aggregation_assessment,validate_backend_fields
    from adb_pusher import build_backend_url
    source=fields();before=deepcopy(source);raw,crc=mmkv()
    result=apply_bucket_evidence(source,read_bucket_strategies(apk(tmp_path)),
        typed_load_history(parse_mmkv(raw,crc)),{'non_max':False,'mediation_signal':True},package=PKG)
    assert source==before and result['最终判断'].startswith('MAX聚合')
    assert result['插屏聚合id']==INTER and result['激励视频聚合id']==REWARD
    assert result['_max_prefs_pending_validation']
    assert detection_field_issue(result)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(result)['auto_submit']
    assert validate_backend_fields(result,PKG,allow_missing_af_key=True)
    url=build_backend_url(result,PKG)
    assert 'aggr_platform=max' in url and INTER in url and REWARD in url
    from firebase_ad_config import parameter_evidence_rows
    assert '真实展示未验证' in str(parameter_evidence_rows(result))


@pytest.mark.parametrize('extra', [
    {'_topon_config_candidate':True}, {'_max_non_max_evidence':True},
    {'最终判断':'AdMob聚合'}, {'插屏聚合id':'d123456789abcdef'},
])
def test_conflicting_platform_or_existing_values_are_not_overwritten(tmp_path,extra):
    raw,crc=mmkv();source=fields(**extra);before=deepcopy(source)
    with pytest.raises(ValueError):apply_bucket_evidence(source,read_bucket_strategies(apk(tmp_path)),
        typed_load_history(parse_mmkv(raw,crc)),{'non_max':False,'mediation_signal':True},package=PKG)
    assert source==before


def runner_for(tmp_path,*,changed_crc=False,foreign_owner=False,changed_apk=False):
    data=apk(tmp_path).read_bytes();raw,crc=mmkv();calls=[];counts={'crc':0,'identity':0,'stat':0}
    root=ET.Element('map');ET.SubElement(root,'string',name='com.applovin.sdk.mediation.signal_providers').text=json.dumps({'signal_providers':[{'name':'ADMOB'}]})
    prefs=ET.tostring(root)
    def run(cmd,**kwargs):
        calls.append(cmd);assert kwargs['timeout']<=15
        if cmd[-1]=='get-serialno':return CompletedProcess(cmd,0,SERIAL,'')
        assert cmd[:3]==['adb','-s',SERIAL]
        value=''
        if '--uid' in cmd:
            counts['identity']+=1
            value='package:'+('com.foreign.app' if foreign_owner and counts['identity']>1 else PKG)+' uid:'+UID
        elif 'path' in cmd:value='package:/data/app/test/base.apk'
        elif 'stat' in cmd:
            counts['stat']+=1;value=f'{len(data)}:1:{3 if changed_apk and counts["stat"]>1 else 2}'
        elif 'pull' in cmd:Path(cmd[-1]).write_bytes(data)
        elif 'head' in cmd:
            if cmd[-1].endswith('.crc'):
                counts['crc']+=1;value=crc+(b'!' if changed_crc and counts['crc']>1 else b'')
            elif cmd[-1].endswith('/J_AD'):value=raw
            else:value=prefs
        else:raise AssertionError(cmd)
        return CompletedProcess(cmd,0,value,'')
    return run,calls


def test_device_probe_reuses_apk_and_rechecks_live_owner(tmp_path):
    from apk_read_session import ApkReadSession
    run,calls=runner_for(tmp_path)
    with ApkReadSession() as session:
        for _ in range(2):
            result=supplement_max_bucket_config(fields(),'adb',UID,runner=run,session=session,
                manifest_reader=lambda *_a,**_kw:{'ok':True,'text':'<manifest package="'+PKG+'"/>'})
            assert result['_max_bucket_lookup']['status']=='typed_configuration_confirmed'
            assert result['_max_bucket_config']['package']==PKG
        assert session.downloads==1 and session.hits==1
    assert sum('pull' in c for c in calls)==1
    assert sum('--uid' in c for c in calls)==4


def test_real_extractor_invokes_new_probe_and_keeps_review_gate(monkeypatch,tmp_path):
    import adb_pusher as a
    import max_bucket_config as m
    from automation_adaptation import detection_field_issue
    run,_=runner_for(tmp_path)
    reader=lambda *_a,**_kw:{'ok':True,'text':'<manifest package="'+PKG+'"/>'}
    applied=[]
    real=m.supplement_max_bucket_config
    def supplement(f,adb,uid,**_kw):
        result=real(f,'adb',uid,runner=run,manifest_reader=reader);applied.append(result);return result
    monkeypatch.setattr(m,'supplement_max_bucket_config',supplement)
    monkeypatch.setattr(a,'get_adb_path',lambda:'adb')
    monkeypatch.setattr(a.subprocess,'run',lambda *_a,**_kw:CompletedProcess([],0,'report',''))
    monkeypatch.setattr(a,'parse_autodetector_fields',lambda _lines:fields())
    for name in ('probe_installed_apk','supplement_admob_preferences','supplement_family_config',
                 'supplement_tradplus_config','supplement_topon_apk','supplement_max_preferences',
                 'apply_topon_preset_candidates','supplement_admob_assets','supplement_firebase_ad_config',
                 'supplement_tradplus_apk','supplement_applovin_sdk_key_static','supplement_af_key',
                 'supplement_initial_activity'):
        monkeypatch.setattr(a,name,lambda f,*_a,**_kw:f)
    result=a.extract_logcat_fields(uid=UID)
    assert len(applied)==1 and result['插屏聚合id']==INTER
    assert result['激励视频聚合id']==REWARD
    assert detection_field_issue(result)[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert 'max_bucket_config' in {r['stage'] for r in result['_device_supplement_timings']}
    applied.clear();a.extract_logcat_fields(uid=UID,include_device_supplements=False)
    assert not applied


@pytest.mark.parametrize('options', [{'changed_crc':True},{'foreign_owner':True},{'changed_apk':True}])
def test_changed_device_data_is_not_applied(tmp_path,options):
    run,_=runner_for(tmp_path,**options)
    result=supplement_max_bucket_config(fields(),'adb',UID,runner=run,
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':'<manifest package="'+PKG+'"/>'})
    assert not result.get('插屏聚合id') and result['_max_bucket_lookup']['reason']


@pytest.mark.parametrize('extra',[{'_autodetector_report_complete':False},
    {'SDK列表':[]},{'最终判断':'LevelPlay聚合'}, {'_runtime_code':'APP_CRASHED'},
    {'_foreground_review_required':{'status':'other_foreground'}},
    {'_network_blocking_dialog':{'confirmed':True}},
    {'插屏聚合id':INTER,'激励视频聚合id':REWARD}])
def test_unrelated_complete_or_failed_results_do_not_add_device_queries(extra):
    def no_calls(*_a,**_kw):raise AssertionError('unexpected device read')
    source=fields(**extra)
    assert supplement_max_bucket_config(source,'adb',UID,runner=no_calls,manifest_reader=no_calls) is source


def test_device_timeout_and_wrong_manifest_fail_soft(tmp_path):
    run,_=runner_for(tmp_path)
    result=supplement_max_bucket_config(fields(),'adb',UID,runner=run,
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':'<manifest package="com.foreign.app"/>'})
    assert not result.get('插屏聚合id')
    def timeout(*_a,**_kw):raise TimeoutExpired('offline-read',1)
    assert supplement_max_bucket_config(fields(),'adb',UID,runner=timeout,manifest_reader=timeout)['_max_bucket_lookup']['reason']


def test_missing_cache_does_not_recover_old_ids_or_erase_existing_fields(tmp_path):
    run,_=runner_for(tmp_path)
    def missing(cmd,**kw):
        if 'head' in cmd:return CompletedProcess(cmd,0,b'head: No such file or directory','')
        return run(cmd,**kw)
    source=fields(af_key='existing-candidate');before=deepcopy(source)
    result=supplement_max_bucket_config(source,'adb',UID,runner=missing,
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':'<manifest package="'+PKG+'"/>'})
    assert source==before and result['af_key']==source['af_key']
    assert not result.get('插屏聚合id') and not result.get('_max_bucket_config')
    assert 'configuration_file_unavailable' in result['_max_bucket_lookup']['reason']


def native_stack(pid='123', tid='456', tag='ChimeraApkLoader', stamp='18:38:11.267'):
    return [f'11-06 {stamp} {pid} {tid} E {tag}: at com.applovin.mediation.adapters.GoogleMediationAdapter.initialize(SourceFile:31)',
            f'11-06 {stamp} {pid} {tid} E {tag}: at com.applovin.impl.mediation.h.a(SourceFile:9)']


def detector_anchor(pid='123', stamp='18:38:56.929'):
    return f'11-06 {stamp} {pid} 999 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台'


def test_native_max_stack_requires_current_detector_process_and_time_window():
    from max_bucket_config import current_max_adapter_evidence
    f=fields(_detector_pid='123')
    lines=native_stack()+[detector_anchor()]
    assert current_max_adapter_evidence(lines,f)==native_stack()
    assert current_max_adapter_evidence('\n'.join(lines),f)==native_stack()
    assert current_max_adapter_evidence(lines,fields())==[]


@pytest.mark.parametrize('case', ['foreign_pid','different_thread','different_tag','stale','future',
    'plugin_tag','plugin_summary','message_quote','no_caller','intervening_row','missing_anchor','latest_session',
    'prior_round_within_window','new_round_started'])
def test_non_native_or_unscoped_stack_never_confirms_max(case):
    from max_bucket_config import current_max_adapter_evidence
    lines=native_stack();anchor=detector_anchor()
    if case=='foreign_pid':lines=native_stack(pid='777')
    if case=='different_thread':lines[1]=lines[1].replace('123 456','123 888')
    if case=='different_tag':lines[1]=lines[1].replace('ChimeraApkLoader','DynamitePackage')
    if case=='stale':lines=native_stack(stamp='18:30:11.267')
    if case=='future':lines=native_stack(stamp='18:39:11.267')
    if case=='plugin_tag':lines=native_stack(tag='[ZG:I]')
    if case=='plugin_summary':lines=[s.replace('at com.','ZGSDK.AutoDetector: at com.') for s in lines]
    if case=='message_quote':lines[0]=lines[0].replace(': at ',': exception mentions at ')
    if case=='no_caller':lines=lines[:1]
    if case=='intervening_row':lines.insert(1,'11-06 18:38:11.267 123 456 I Other: unrelated message')
    if case=='missing_anchor':anchor=''
    if case=='latest_session':lines.append(anchor);anchor=detector_anchor(stamp='18:48:56.929')
    if case=='prior_round_within_window':lines.append(detector_anchor(stamp='18:38:15.000'))
    if case=='new_round_started':lines.append('11-06 18:38:15.000 123 999 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...')
    assert current_max_adapter_evidence(lines+[anchor],fields(_detector_pid='123'))==[]


def no_strategy_runner(tmp_path, *, history=False, invalid_strategy=False):
    run,calls=runner_for(tmp_path)
    path=apk(tmp_path,rows=[] if not invalid_strategy else [strategy(),[{'ad_info':{}}]])
    data=path.read_bytes()
    raw,crc=mmkv(cache_entries() if history else cache_entries()[:1])
    def wrapped(cmd,**kw):
        if 'pull' in cmd:
            calls.append(cmd);Path(cmd[-1]).write_bytes(data)
            return CompletedProcess(cmd,0,'','')
        if 'stat' in cmd:
            calls.append(cmd);return CompletedProcess(cmd,0,f'{len(data)}:1:2','')
        if 'head' in cmd and cmd[-1].endswith(('/J_AD','.crc')):
            calls.append(cmd);return CompletedProcess(cmd,0,crc if cmd[-1].endswith('.crc') else raw,'')
        return run(cmd,**kw)
    return wrapped,calls


def test_no_bucket_still_preserves_candidates_and_does_not_guess_formats(tmp_path):
    from automation_adaptation import detection_field_issue,build_aggregation_assessment
    from firebase_ad_config import parameter_evidence_rows
    from adb_pusher import build_backend_url
    run,calls=no_strategy_runner(tmp_path)
    result=supplement_max_bucket_config(fields(_detector_pid='123'),'adb',UID,runner=run,
        lines=native_stack()+[detector_anchor()],
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':f'<manifest package="{PKG}"/>'})
    assert result['最终判断'].startswith('MAX聚合')
    assert not result.get('插屏聚合id') and not result.get('激励视频聚合id')
    assert set(result['_max_cache_evidence']['candidate_ids'])=={INTER,REWARD,BANNER}
    assert result['_max_bucket_lookup']['strategy_status']=='no_bucket_strategy'
    assert result['_max_bucket_lookup']['history_status']=='typed_load_history_missing'
    assert result['_max_bucket_lookup']['status']=='untyped_candidates_preserved'
    assert '类型待确认' in str(parameter_evidence_rows(result))
    assert 'APK无明文分组策略' in result['_max_prefs_read']
    assert '广告位候选缺少' in detection_field_issue(result)[1]
    assert not build_aggregation_assessment(result)['auto_submit']
    from automation_adaptation import format_aggregation_fields
    text=format_aggregation_fields(result)
    assert INTER in text and "类型待确认，不自动回填" in text
    from automation_adaptation import format_detection_review_evidence
    assert INTER in format_detection_review_evidence(result)
    assert INTER not in build_backend_url(result,PKG)
    assert REWARD not in build_backend_url(result,PKG)
    assert any(c[-1].endswith('/J_AD') for c in calls)


def test_candidates_without_runtime_do_not_promote_sdk_key_to_main_platform(tmp_path):
    from automation_adaptation import detection_field_issue,build_aggregation_assessment
    run,_=no_strategy_runner(tmp_path)
    result=supplement_max_bucket_config(fields(),'adb',UID,runner=run,
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':f'<manifest package="{PKG}"/>'})
    assert result['最终判断']=='未检测到主要聚合平台'
    assert not result['_max_cache_evidence']['platform_confirmed']
    assert '主要聚合及广告类型尚未确认' in detection_field_issue(result)[1]
    assert not build_aggregation_assessment(result)['auto_submit']


@pytest.mark.parametrize('matching_pid', [True, False])
def test_fresh_max_initialization_requires_current_process_identity(tmp_path, monkeypatch, matching_pid):
    launch = 1794909549642
    response = launch + 12000
    root = ET.Element('map')
    ET.SubElement(root, 'long', name='com.applovin.sdk.last_launch_timestamp', value=str(launch))
    classes = ['GoogleMediationAdapter', 'FacebookMediationAdapter']
    for key in ('auto_init_adapters', 'signal_providers'):
        value = {'status': 200, 'mcode': f'2!v3!123.{response}!token',
                 key: [{'class': 'com.applovin.mediation.adapters.'+c} for c in classes]}
        ET.SubElement(root, 'string', name='com.applovin.sdk.mediation.'+key).text=json.dumps(value)
    raw = ET.tostring(root)
    run, _ = no_strategy_runner(tmp_path)
    def wrapped(cmd, **kw):
        if 'head' in cmd and cmd[-1].endswith('.xml'):
            return CompletedProcess(cmd, 0, raw, '')
        if 'pidof' in cmd:
            return CompletedProcess(cmd, 0, '123' if matching_pid else '9999', '')
        return run(cmd, **kw)
    monkeypatch.setattr('max_bucket_config.time.time', lambda: (response+10000)/1000)
    result = supplement_max_bucket_config(fields(_detector_pid='123'), 'adb', UID, runner=wrapped,
        manifest_reader=lambda *_a, **_kw: {'ok':True,'text':f'<manifest package="{PKG}"/>'})
    assert result['_max_cache_evidence']['platform_confirmed'] is matching_pid
    assert bool(result['_max_cache_evidence'].get('initialization_evidence')) is matching_pid
    assert not result.get('插屏聚合id') and not result.get('激励视频聚合id')


def test_typed_cache_without_bucket_requires_independent_platform_proof(tmp_path):
    run,_=no_strategy_runner(tmp_path,history=True)
    reader=lambda *_a,**_kw:{'ok':True,'text':f'<manifest package="{PKG}"/>'}
    unknown=supplement_max_bucket_config(fields(),'adb',UID,runner=run,manifest_reader=reader)
    assert not unknown.get('插屏聚合id') and not unknown.get('激励视频聚合id')
    result=supplement_max_bucket_config(fields(_detector_pid='123'),'adb',UID,runner=run,
        manifest_reader=reader,lines=native_stack()+[detector_anchor()])
    assert result['插屏聚合id']==INTER and result['激励视频聚合id']==REWARD
    assert BANNER not in result['插屏聚合id']+result['激励视频聚合id']
    assert result['_max_bucket_lookup']['status']=='typed_cache_candidates_preserved'
    assert '类型待确认' not in result['最终判断']
    from automation_adaptation import build_aggregation_assessment,detection_field_issue
    assert not build_aggregation_assessment(result)['auto_submit']
    assert '当前生效策略与真实展示' in detection_field_issue(result)[1]


def test_conflicting_apk_groups_keep_untyped_candidates_but_no_typed_fallback(tmp_path):
    run,_=no_strategy_runner(tmp_path,history=True,invalid_strategy=True)
    result=supplement_max_bucket_config(fields(_detector_pid='123'),'adb',UID,runner=run,
        lines=native_stack()+[detector_anchor()],
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':f'<manifest package="{PKG}"/>'})
    assert result['_max_cache_evidence']['candidate_ids']
    assert not result.get('插屏聚合id') and not result.get('激励视频聚合id')
    assert '冲突或不支持' in result['_max_prefs_read']


@pytest.mark.parametrize('extra', [{'_tradplus_sdk_candidate':True},{'_topon_config_candidate':True},
    {'_max_non_max_evidence':True},{'最终判断':'AdMob聚合'}])
def test_cache_does_not_override_other_mediation_evidence(extra):
    from max_bucket_config import apply_cache_candidates
    with pytest.raises(ValueError):
        apply_cache_candidates(fields(**extra),[INTER],{'non_max':False,'mediation_signal':True},
                               package=PKG,runtime_evidence=native_stack())


@pytest.mark.parametrize('pref', [{'non_max':True,'mediation_signal':True},
                                  {'non_max':False,'mediation_signal':False}])
def test_cache_candidates_require_key_owned_mediation_configuration(pref):
    from max_bucket_config import apply_cache_candidates
    with pytest.raises(ValueError):
        apply_cache_candidates(fields(),[INTER],pref,package=PKG,runtime_evidence=native_stack())


def test_canonical_selection_lists_conflict_or_deletion_is_not_a_valid_candidate():
    from max_bucket_config import selected_max_ids
    for entries in [[('key_max_selective_ids',string(INTER)),('rn_key_max_selective_ids',string(REWARD))],
                    [('key_max_selective_ids',string(INTER)),('key_max_selective_ids',b'')],
                    [('key_max_selective_ids',string('not-a-unit'))]]:
        raw,crc=mmkv(entries)
        with pytest.raises(ValueError):selected_max_ids(parse_mmkv(raw,crc))


def test_existing_fields_are_not_replaced_by_cached_typed_ids():
    from max_bucket_config import apply_cache_candidates
    original=fields(最终判断='MAX聚合',插屏聚合id='d123456789abcdef')
    result=apply_cache_candidates(original,[INTER,REWARD],{'non_max':False,'mediation_signal':True},
        package=PKG,runtime_evidence=[],history={'loaded':[INTER,REWARD],
        'types':{INTER:'插屏聚合id',REWARD:'激励视频聚合id'}})
    assert result['插屏聚合id']==original['插屏聚合id']
    assert result['激励视频聚合id']==REWARD
    assert not original.get('_max_cache_evidence')


def test_unresolved_lookup_reason_survives_and_is_visible(tmp_path):
    run,_=no_strategy_runner(tmp_path)
    def missing(cmd,**kw):
        if 'head' in cmd:return CompletedProcess(cmd,0,b'head: No such file','')
        return run(cmd,**kw)
    result=supplement_max_bucket_config(fields(),'adb',UID,runner=missing,
        manifest_reader=lambda *_a,**_kw:{'ok':True,'text':f'<manifest package="{PKG}"/>'})
    assert result['_max_bucket_lookup']['reason']
    assert '不能据此判定没有广告位' in result['_max_prefs_read']


@pytest.mark.parametrize('case', [
    'current', 'overlap', 'missing_start', 'foreign_pid', 'wrong_format', 'other_key', 'prior_round', 'admob',
])
def test_unity_apk_defaults_require_matching_current_typed_logs(tmp_path, case):
    fallback, _ = no_strategy_runner(tmp_path)
    path = tmp_path / 'unity.apk'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('assets/bin/Data/' + 'a' * 32,
                   f'Unity TextAsset\nmaxm_ids,string,maxm_b={BANNER};maxm_f={INTER};'
                   f'maxm_v={REWARD};app_key={KEY},All Current Users,\n')
    data = path.read_bytes()

    def run(cmd, **kwargs):
        if 'pull' in cmd:
            Path(cmd[-1]).write_bytes(data)
            return CompletedProcess(cmd, 0, '', '')
        if 'stat' in cmd:
            return CompletedProcess(cmd, 0, f'{len(data)}:1:2', '')
        if 'head' in cmd:
            return CompletedProcess(cmd, 0, b'head: No such file', b'')
        return fallback(cmd, **kwargs)

    verdict = 'AdMob聚合' if case == 'admob' else 'MAX聚合（强关系证据确认）'
    source = fields(最终判断=verdict, 应用类型='Unity', _detector_pid='123', _detector_package=PKG)
    if case == 'overlap':
        source.update(插屏聚合id=f'{INTER}, {REWARD}', 激励视频聚合id=REWARD)
    if case == 'other_key':
        source['SDK列表'][0]['key'] = 'Z' + KEY[1:]
    start = '11-10 17:27:00.100 123 345 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...'
    final = f'11-10 17:27:40.700 123 345 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: {verdict}'
    prefix = f'11-10 17:27:42.048 {999 if case == "foreign_pid" else 123} 456 D AppLovinSdk: '
    inventory = [prefix + 'Identifier - ' + INTER, prefix + 'Format     - INTER',
                 prefix + 'Identifier - ' + REWARD,
                 prefix + ('Format     - BANNER' if case == 'wrong_format' else 'Format     - REWARDED')]
    lines = [*inventory, start, final] if case == 'prior_round' else [start, final, *inventory]
    if case == 'missing_start':
        lines.remove(start)
    result = supplement_max_bucket_config(source, 'adb', UID, runner=run, lines=lines,
        manifest_reader=lambda *_a, **_kw: {'ok': True, 'text': f'<manifest package="{PKG}"/>'})
    if case in {'current', 'overlap', 'missing_start'}:
        assert (result['插屏聚合id'], result['激励视频聚合id']) == (INTER, REWARD)
        assert result['_max_prefs_pending_validation']
    else:
        assert not result.get('插屏聚合id') and not result.get('激励视频聚合id')


def test_bucket_reads_directly_when_su_is_missing(tmp_path):
    run, _ = runner_for(tmp_path)
    direct_reads = []

    def without_su(cmd, **kwargs):
        if 'head' in cmd:
            if 'su' in cmd:
                return CompletedProcess(cmd, 0, b'/system/bin/sh: su: inaccessible or not found\n', b'')
            direct_reads.append(cmd[-1])
        return run(cmd, **kwargs)

    result = supplement_max_bucket_config(fields(), 'adb', UID, runner=without_su,
        manifest_reader=lambda *_a, **_kw: {'ok': True, 'text': f'<manifest package="{PKG}"/>'})
    assert len(direct_reads) == 4
    assert result['_max_bucket_lookup']['status'] == 'typed_configuration_confirmed'
    assert (result['插屏聚合id'], result['激励视频聚合id']) == (INTER, REWARD)
