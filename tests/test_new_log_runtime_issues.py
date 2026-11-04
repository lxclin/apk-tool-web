import io,json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ad_replay import ReplayExpectation,AdReplayEvaluator,accept_single_format_replay,build_replay_failure_comment
from sdk_runtime_guard import TopOnLoadModeEvidence,LOAD_MODE_CODE
from automation_adaptation import detection_field_issue,TRADPLUS_AD_IDS_EMPTY_CODE

UNIT='n1234567890abc';OTHER='n1234567890def'
EX=ReplayExpectation.from_values(UNIT,'','TopOn聚合')


def row(body,at=20,pid='1234',tag='[ZG:D]',level='D'):
    return f'10-29 12:42:{at:06.3f} {pid} 9999 {level} {tag} : {body}'


def event(status='load_start',at=20,pid='1234',unit=UNIT,kind='interstitial',platform='TOPON',session='one',**extra):
    return row('ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'status':status,'platform':platform,'adUnitId':unit,'adType':kind,'session_id':session,**extra}),at,pid)


def manual(at=20.004,pid='1234',unit=UNIT):
    return row('ZGSDK.TopOn: load interstitial, adUnitId = '+unit,at,pid)


def rejection(at=20.017,pid='1234',unit=UNIT,tag='tpn_thinkup'):
    return row('PlacementId('+unit+') the load api calls are not allowed in Auto-load mode',at,pid,tag,'E')


def timeout(kind='interstitial'):
    return event('load_failed',at=50,kind=kind,errorCode=-1,errorMessage='Interstitial ad load timed out')


def check(lines,ex=EX,finish=True):
    guard=TopOnLoadModeEvidence(ex);findings=[]
    for line in [*lines,*([timeout()] if finish else [])]:
        if result:=guard.observe(line):findings.append(result)
    return findings


def test_exact_native_rejection_matches_fresh_plugin_request():
    issues=check([event(),manual(),rejection()])
    assert len(issues)==1
    assert issues[0]['pid']=='1234' and issues[0]['ad_unit_id']==UNIT and issues[0]['session_id']=='one'


@pytest.mark.parametrize('lines',[
    [manual(),rejection()], [event(),rejection()],
    [event(platform='MAX'),manual(),rejection()],
    [event(kind='reward'),manual(),rejection()],
    [event(session=''),manual(),rejection()],
    [event(unit=OTHER),manual(),rejection()],
    [event(),manual(unit=OTHER),rejection()],
    [event(),manual(),rejection(unit=OTHER)],
    [event(),manual(),rejection(pid='2222')],
    [event(),manual(pid='2222'),rejection()],
    [event(),manual(),rejection(at=24)],
    [event(),rejection(),manual()],
    [event(),manual(),rejection(tag='SomeApp')],
    [event(),manual(),event('load_success',at=20.010),rejection()],
    [event(),manual(),event('load_failed',at=20.010),rejection()],
])
def test_unrelated_old_or_resolved_evidence_does_not_end_replay(lines):
    assert not check(lines)


def test_embedded_sdk_in_other_mediation_does_not_change_primary_verdict():
    assert not check([event(),manual(),rejection()],ReplayExpectation.from_values(UNIT,'','MAX聚合'))


def test_same_guard_supports_fresh_rewarded_call_without_assuming_interstitial():
    ex=ReplayExpectation.from_values('',UNIT,'TopOn聚合')
    load=row('ZGSDK.TopOn: load rewarded, adUnitId = '+UNIT,20.004)
    assert check([event(kind='reward'),load,rejection(),timeout('reward')],ex,finish=False)[0]['ad_type']=='rewarded'


def run_fake(monkeypatch,lines,pid='1234'):
    import ad_replay
    proc=Mock(stdout=io.StringIO('\n'.join(lines)+'\n'));proc.poll.return_value=None
    monitor=Mock();monitor.poll.return_value={'ok':True};monitor.observe_log_line.return_value=None
    monkeypatch.setattr(ad_replay,'start_logcat_stream',lambda *a:proc)
    monkeypatch.setattr(ad_replay,'stop_logcat_stream',stop:=Mock())
    monkeypatch.setattr(ad_replay,'PackageRuntimeMonitor',lambda *a,**k:monitor)
    monkeypatch.setattr(ad_replay,'force_stop_app',lambda *a:(True,'ok'))
    monkeypatch.setattr(ad_replay.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(ad_replay,'main_process_pid',lambda *a:pid)
    result=ad_replay.run_ad_replay_check('com.example','10001',EX,timeout_seconds=10)
    stop.assert_called_once_with(proc)
    return result


def test_live_guard_stops_before_timeout_and_preserves_params(monkeypatch):
    result=run_fake(monkeypatch,[event(),manual(),rejection(),timeout()])
    assert result['code']==LOAD_MODE_CODE and not result['ok'] and result['elapsed_seconds']<10
    assert result['interstitial']['expected_ids']==[UNIT] and result['interstitial']['request_observed']
    assert not result['runtime']['crashed']
    assert accept_single_format_replay(result) is result
    text=build_replay_failure_comment('com.example',result)
    assert 'REPLAY_ENVIRONMENT_REVIEW' in text and 'Auto-load' in text
    assert '关键运行时日志' in text and '广告回放监听超时' not in text


def test_wrong_current_main_pid_cannot_promote_rejection(monkeypatch):
    result=run_fake(monkeypatch,[event(),manual(),rejection(),timeout(),event('load_success'),event('display_success')],pid='2222')
    assert result['ok'] and result['code']=='AGGREGATION_REPLAY_SUCCESS'


def tradplus():
    return {'最终判断':'TradPlus聚合（日志与配置综合分析确认）',
        '_autodetector_final_verdict':'TradPlus聚合（日志与配置综合分析确认）',
        '_autodetector_report_complete':True,'归因平台':'Adjust',
        '_tradplus_explicit_pending_validation':True,'_tradplus_untyped_candidates':['A'*32],
        '_tradplus_explicit_evidence':'TradPlus 原生日志 unitId 候选；尚未确认插屏或激励类型，不自动回填',
        '插屏聚合id':'','激励视频聚合id':''}


def test_confirmed_tradplus_untyped_native_ids_are_not_automation_failure():
    fields=tradplus();before=json.dumps(fields,sort_keys=True)
    assert detection_field_issue(fields)[0]==TRADPLUS_AD_IDS_EMPTY_CODE
    assert json.dumps(fields,sort_keys=True)==before


@pytest.mark.parametrize('extra',[
    {'_autodetector_report_complete':False}, {'_device_supplements_deferred':True},
    {'_autodetector_final_verdict':''}, {'最终判断':'待确认（TradPlus候选）'},
    {'_tradplus_untyped_candidates':[]}, {'_tradplus_explicit_candidates':{'插屏聚合id':['A'*32]}},
    {'_tradplus_explicit_evidence':'tpInterludeSlotId；主聚合待确认'},
    {'_aggregation_evidence_conflict':'other platform'}, {'_runtime_code':'APP_CRASHED'},
])
def test_other_pending_or_unsafe_tradplus_sources_do_not_take_terminal_shortcut(extra):
    assert detection_field_issue({**tradplus(),**extra})[0]!=TRADPLUS_AD_IDS_EMPTY_CODE


def test_native_warning_alone_keeps_observing_for_recovery():
    assert not check([event(),manual(),rejection()],finish=False)
    assert not check([event(),manual(),rejection(),event('load_success'),timeout()])


def test_other_session_failure_cannot_prove_mode_issue():
    failed=event('load_failed',at=50,session='other',errorCode=-1,errorMessage='Interstitial ad load timed out')
    assert not check([event(),manual(),rejection(),failed])


def test_mode_diagnostic_summary_keeps_scope_without_raw_unit_or_session():
    from automation_diagnostics import replay_snapshot
    issue=check([event(),manual(),rejection()])[0]
    result=replay_snapshot({'ok':False,'code':LOAD_MODE_CODE,
        'runtime':{'load_mode_incompatibility':issue}},round_number=1)
    assert result['load_mode_incompatibility']['pid']=='1234'
    assert UNIT not in json.dumps(result) and 'session_id' not in json.dumps(result)
