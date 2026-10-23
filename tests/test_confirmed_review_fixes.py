from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json

import pytest
from automation_adaptation import detection_field_issue, detect_aggregation_with_one_retry
from ad_replay import build_replay_failure_comment
from replay_reporting import DisplayObservations, prior_display_matches, replay_timing_lines
from gui import APKToolApp

ROOT=Path(__file__).resolve().parents[1]
UNIT='ca-app-pub-1111111111111111/2222222222'


def fields(**kw):
    return {'最终判断':'TradPlus聚合','归因平台':'Tenjin','_tradplus_explicit_pending_validation':True,**kw}


@pytest.mark.parametrize('candidate', ['_tradplus_explicit_pending_validation','_max_prefs_pending_validation',
    '_admob_prefs_pending_validation','_admob_assets_pending_validation','_topon_presets_pending_validation'])
def test_explicit_other_attribution_outranks_unvalidated_candidates(candidate):
    assert detection_field_issue(fields(**{candidate:True}))[0]=='UNSUPPORTED_ATTRIBUTION'


@pytest.mark.parametrize('attribution',['AppsFlyer','Adjust','Tenjin, AppsFlyer','Singular, Adjust',''])
def test_supported_mixed_or_unknown_attribution_keeps_candidate_gate(attribution):
    assert detection_field_issue(fields(**{'归因平台':attribution}))[0]=='AGGREGATION_RESULT_INCOMPLETE'


@pytest.mark.parametrize('extra,code',[
    ({'_runtime_code':'INJECTION_NETWORK_REVIEW'},'INJECTION_NETWORK_REVIEW'),
    ({'_foreground_review_required':True},'APP_FOREGROUND_NOT_CONFIRMED'),
    ({'_detection_environment_code':'DETECTION_STAGE_TIMEOUT'},'DETECTION_STAGE_TIMEOUT'),
    ({'_network_blocking_dialog':{'confirmed':True}},'NETWORK_BLOCKING_DIALOG'),
    ({'_aggregation_evidence_conflict':'conflict'},'AGGREGATION_RESULT_INCOMPLETE'),
])
def test_environment_and_conflict_protections_still_outrank_attribution(extra,code):
    assert detection_field_issue(fields(**extra))[0]==code


def test_real_tenjin_candidate_now_terminal_without_restart():
    p=ROOT/'automation_reports/2026-10-22/124059_com.calculatorteam2024.devicesentinel_6b308f13e314.json'
    if not p.exists():pytest.skip('local archive unavailable')
    f=json.loads(p.read_text())['fields']
    restart=Mock()
    r=detect_aggregation_with_one_retry('com.demo',lambda:f,first_fields=f,initial_wait_seconds=0,restart_app=restart)
    assert r['code']=='UNSUPPORTED_ATTRIBUTION'
    assert 'Tenjin' in r['message']
    restart.assert_not_called()


def line(status,*,pid=123,unit=UNIT,sid='a',kind='interstitial',platform='ADMOB'):
    event={'status':status,'platform':platform,'adUnitId':unit,'adType':kind,'session_id':sid}
    return '10-22 14:23:22.100 '+f'{pid} {pid} D [ZG:D]  : ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps(event)


def chain(**kw):
    return [line(s,**kw) for s in ['load_start','load_success','display_start','display_success']]


def test_collects_frozen_complete_chain_only_and_deduplicates_callback():
    c=DisplayObservations()
    c.feed(line('display_success'))
    assert c.snapshot()==[]
    for l in chain():c.feed(l)
    saved=c.snapshot();c.feed(line('display_success'))
    assert len(saved)==len(c.snapshot())==1
    saved[0]['pid']='changed'
    assert c.snapshot()[0]['pid']=='123'


@pytest.mark.parametrize('split', ['pid','sid','unit','kind','platform'])
def test_cannot_merge_identity_or_attempts(split):
    c=DisplayObservations()
    c.feed(line('load_start'))
    kw={'pid':456} if split=='pid' else {'sid':'other'} if split=='sid' else {'unit':UNIT[:-1]+'3'} if split=='unit' else {'kind':'reward'} if split=='kind' else {'platform':'MAX'}
    for s in ['load_success','display_start','display_success']:c.feed(line(s,**kw))
    assert c.snapshot()==[]


def test_failed_and_unordered_attempts_do_not_become_earlier_success():
    c=DisplayObservations()
    for s in ['load_start','load_success','display_failed','display_success']:c.feed(line(s))
    assert c.snapshot()==[]
    for s in ['load_start','display_start','display_success']:c.feed(line(s,sid='b'))
    assert c.snapshot()==[]


def test_storage_and_format_filter_bounded():
    c=DisplayObservations()
    for i in range(300):c.feed(line('load_start',sid=str(i)))
    assert len(c.attempts)==256
    for i in range(80):
        for l in chain(sid=str(i)):c.feed(l)
    assert len(c.snapshot())==64
    f={'最终判断':'AdMob聚合','插屏聚合id':UNIT}
    assert len(prior_display_matches(c.snapshot(),f))==16
    assert prior_display_matches(c.snapshot(),f|{'最终判断':'MAX聚合'})==[]
    assert prior_display_matches(c.snapshot(),f|{'插屏聚合id':'other'})==[]


def test_total_and_round_times_not_overwritten_by_last_listener():
    r={'elapsed_seconds':37.8,'replay_timing':{'total_elapsed_seconds':370.318,'rounds':[
        {'round':1,'listen_seconds':330,'execution_seconds':331.5,'code':'REPLAY_TIMEOUT'},
        {'round':2,'listen_seconds':37.8,'execution_seconds':38.818,'code':'REPLAY_BUDGET_REVIEW'}]}}
    text='\n'.join(replay_timing_lines(r))
    assert '回放累计耗时：370.318 秒' in text
    assert '第 2 轮：执行 38.818 秒，监听 37.8 秒' in text
    assert replay_timing_lines({'elapsed_seconds':12})==['本轮监听时间：12.0 秒']
    assert replay_timing_lines({'elapsed_seconds':float('nan')})==[]


def test_prior_success_never_promotes_failed_formal_replay():
    c=DisplayObservations()
    for l in chain():c.feed(l)
    r={'ok':False,'code':'REPLAY_UNVERIFIED','elapsed_seconds':37.8,
       'prior_display_evidence':c.snapshot(),'interstitial':{'required':True,'displayed':False,
       'last_failure_platform':'admob','last_failure_code':4,'last_failure_reason':'JavascriptEngine timeout'}}
    before=deepcopy(r);text=build_replay_failure_comment('com.demo',r)
    assert r==before and not r['ok'] and not r['interstitial']['displayed']
    assert '不计入本次正式回放通过判定' in text
    assert 'JavascriptEngine timeout' in text
    assert '插屏广告：未检测到真实展示' in text


def test_real_peekdial_early_display_is_retained_separately():
    p=ROOT/'automation_logs/2026-10-22/142218_com.peekdial.unseen.chat.read.message.private_768f9bc3361f.logcat.log'
    if not p.exists():pytest.skip('local archive unavailable')
    c=DisplayObservations()
    for l in p.read_text().splitlines():c.feed(l)
    rows=c.snapshot()
    assert len(rows)==1 and rows[0]['timestamp']=='10-22 14:23:22.931' and rows[0]['pid']=='26459'


def recorder_for(tmp_path,lines):
    from automation_log_archive import RawLogArchive
    r=RawLogArchive.__new__(RawLogArchive)
    r._lock=Lock();r._display_observations=DisplayObservations()
    r.path=tmp_path/'2026-10-23'/'run.logcat.log';r.package='com.demo'
    for l in lines:r._display_observations.feed(l)
    return r


def test_gui_prior_evidence_requires_same_report_package_and_configuration(tmp_path):
    a=SimpleNamespace(_automation_raw_log_archive=recorder_for(tmp_path,chain()),
        _automation_report_path=str(tmp_path/'2026-10-23'/'run.json'),
        _automation_current_package_name=lambda:'com.demo',
        _automation_fields={'最终判断':'AdMob聚合','插屏聚合id':UNIT},_automation_report_event=Mock())
    assert len(APKToolApp._automation_prior_display_evidence_sync(a))==1
    a._automation_report_path=str(tmp_path/'2026-10-23'/'old.json')
    assert APKToolApp._automation_prior_display_evidence_sync(a)==[]
    a._automation_report_path=str(tmp_path/'2026-10-23'/'run.json')
    a._automation_current_package_name=lambda:'com.other'
    assert APKToolApp._automation_prior_display_evidence_sync(a)==[]


def test_round_timing_survives_retries_and_early_evidence_is_not_a_verdict():
    a=object.__new__(APKToolApp)
    a._automation_stop_event=Event();a._automation_context_version=1
    a._automation_replay_id_candidates={'interstitial':['first','second']}
    a._automation_fields={'插屏聚合id':'first'}
    for n in ['_automation_report_event','_safe_after','_automation_log','_automation_render_fields','_automation_fill_asana_sync']:
        setattr(a,n,Mock())
    a._automation_submit_backend_sync=Mock(return_value={'ok':True})
    budget=SimpleNamespace(elapsed=0,remaining=360,snapshot=lambda:{'elapsed_seconds':55,'budget_seconds':360})
    results=iter([{'ok':False,'code':'REPLAY_TIMEOUT','elapsed_seconds':10,'interstitial':{'required':True,'displayed':False,'errors':[]}},
                  {'ok':False,'code':'REPLAY_BUDGET_REVIEW','elapsed_seconds':4,'interstitial':{'required':True,'displayed':False}}])
    def replay(**kw):
        budget.elapsed+=25;budget.remaining-=25
        return next(results)
    a._automation_replay_sync=Mock(side_effect=replay)
    @contextmanager
    def timer(**kw):yield budget
    with patch('gui.rotation_budget',timer):r=a._automation_replay_with_id_rotation_sync()
    assert r['replay_timing']['total_elapsed_seconds']==50
    assert [x['listen_seconds'] for x in r['replay_timing']['rounds']]==[10,4]
    assert [x['execution_seconds'] for x in r['replay_timing']['rounds']]==[25,25]
    assert r['ok'] is False and r['elapsed_seconds']==4


def test_archive_stream_collects_observations_across_detector_window_reset(tmp_path):
    import subprocess,sys
    from automation_log_archive import RawLogArchive
    real_popen=subprocess.Popen
    payload='\n'.join(chain())+'\n'
    def child(*args,**kwargs):
        return real_popen([sys.executable,'-c','import sys;sys.stdout.write('+repr(payload)+')'],
                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    with patch('automation_log_archive.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='package:com.demo uid:10001\n')), \
         patch('automation_log_archive.subprocess.Popen',side_effect=child):
        r=RawLogArchive('adb','10001',tmp_path/'automation_reports'/'2026-10-23'/'run.json',
                        'com.demo',device_serial='test-device',recovery_delays=())
        r.thread.join(timeout=3)
        r.stop()
    assert len(r.display_observations())==1
    r.reset_detection_window()
    assert len(r.display_observations())==1
    assert 'display_success' in r.path.read_text()


def test_unavailable_prior_metadata_cannot_block_replay(tmp_path):
    r=recorder_for(tmp_path,chain());r.display_observations=Mock(side_effect=OSError('unavailable'))
    a=SimpleNamespace(_automation_raw_log_archive=r,_automation_report_path=str(tmp_path/'2026-10-23'/'run.json'),
                      _automation_current_package_name=lambda:'com.demo',_automation_fields={})
    assert APKToolApp._automation_prior_display_evidence_sync(a)==[]
