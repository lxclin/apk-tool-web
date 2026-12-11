from contextlib import contextmanager
from threading import Event
from unittest.mock import Mock, patch
from types import SimpleNamespace
import io,json
import pytest

from gui import APKToolApp
from replay_rotation_policy import BUDGET_REVIEW, ROTATION_REVIEW, failure_kind, current_budget, rotation_budget
from ad_replay import AdReplayEvaluator, ReplayExpectation, accept_single_format_replay, run_ad_replay_check


class Budget:
    limit=360
    elapsed=0
    @property
    def remaining(self):return max(0,self.limit-self.elapsed)
    def snapshot(self):return {'budget_seconds':self.limit,'elapsed_seconds':self.elapsed}


def result(kind='', **overrides):
    state={'required':True,'displayed':False,'request_observed':True,'errors':['Not Ready']}
    if kind=='no_fill':state.update(errors=['No Fill'],last_failure_code='3',last_failure_platform='admob',last_failure_reason='No fill.')
    if kind=='internal':state.update(errors=['广告加载或展示失败'],last_failure_code='0',last_failure_platform='admob',last_failure_reason='Internal error.')
    return dict({'ok':False,'code':'REPLAY_TIMEOUT','interstitial':state,'rewarded':{'required':False,'displayed':False}},**overrides)


def app(results):
    a=object.__new__(APKToolApp)
    a._automation_replay_id_candidates={'interstitial':['a','b','c','d','e']}
    a._automation_stop_event=Event()
    a._automation_fields={'插屏聚合id':'a'}
    a._automation_context_version=1
    for name in ['_automation_report_event','_safe_after','_automation_log','_automation_render_fields','_automation_fill_asana_sync']:
        setattr(a,name,Mock())
    a._automation_submit_backend_sync=Mock(return_value={'ok':True})
    a._automation_replay_sync=Mock(side_effect=results)
    return a


def test_three_rounds_stop_without_submitting_fourth_round_and_preserve_candidates():
    a=app([result()]*3)
    r=a._automation_replay_with_id_rotation_sync()
    assert r['code']==BUDGET_REVIEW and r['rotation']['rounds']==3
    assert a._automation_replay_sync.call_count==3
    assert a._automation_submit_backend_sync.call_count==1
    assert r['rotation']['remaining_candidates']['interstitial']==['c','d','e']
    assert a._automation_fields['插屏聚合id']=='b'


def test_replay_pauses_before_submitting_next_candidate():
    a = app([])
    a._automation_pause_event = Event()

    def replay(**_):
        a._automation_pause_event.set()
        return result('no_fill')

    def wait():
        a._automation_submit_backend_sync.assert_not_called()
        a._automation_replay_sync.assert_called_once()
        a._automation_stop_event.set()
        return False

    a._automation_replay_sync.side_effect = replay
    a._automation_wait_if_paused = Mock(side_effect=wait)
    outcome = a._automation_replay_with_id_rotation_sync()
    assert outcome['code'] == 'REPLAY_CANCELLED'
    a._automation_wait_if_paused.assert_called_once()


def test_max_diagnostics_survive_later_empty_rounds_without_changing_verdict():
    first = result(max_load_diagnostics=[{'pid': '123', 'ad_unit_id': 'a'}],
                   max_scheduler_blocks=[{'pid': '123', 'count': 3}])
    a = app([first, result(), result()])
    r = a._automation_replay_with_id_rotation_sync()
    assert not r['ok'] and r['code'] == BUDGET_REVIEW
    assert r['max_load_diagnostics'] == [{'pid': '123', 'ad_unit_id': 'a', 'round': 1}]
    assert r['max_scheduler_blocks'] == [{'pid': '123', 'count': 3, 'round': 1}]


def test_six_minute_shared_budget_counts_slow_calls_not_only_sleep():
    budget=Budget()
    a=app([])
    def replay(**kwargs):
        budget.elapsed+=360
        return result()
    a._automation_replay_sync.side_effect=replay
    r=APKToolApp._automation_replay_with_id_rotation_bounded_sync(a,budget)
    assert r['code']==BUDGET_REVIEW
    a._automation_replay_sync.assert_called_once()
    a._automation_submit_backend_sync.assert_not_called()
    assert a._automation_fields['插屏聚合id']=='a'


@pytest.mark.parametrize('kind',['no_fill','internal'])
def test_known_failure_moves_to_next_id_once_then_reviews_repeated_distinct_ids(kind):
    a=app([result(kind),result(kind)])
    r=a._automation_replay_with_id_rotation_sync()
    assert r['code']==ROTATION_REVIEW
    assert a._automation_replay_sync.call_count==2
    assert a._automation_fields['插屏聚合id']=='b'
    a._automation_submit_backend_sync.assert_called_once()


def test_single_id_nofill_does_not_immediately_retry():
    a=app([result('no_fill')]);a._automation_replay_id_candidates={'interstitial':['a']}
    r=a._automation_replay_with_id_rotation_sync()
    assert r['code']=='REPLAY_UNVERIFIED'
    a._automation_replay_sync.assert_called_once()


@pytest.mark.parametrize('state',[
    {'errors':['No Fill'],'request_in_flight':True},
    {'errors':['No Fill'],'last_request_status':'load_success'},
    {'errors':['No Fill'],'last_request_status':'load_start'},
    {'errors':['No Fill'],'last_failure_platform':'admob','last_failure_code':'2'},
    {'errors':['Internal error.']},
])
def test_stale_errors_inflight_requests_or_non_authoritative_internal_error_do_not_skip(state):
    assert failure_kind(state)==''


def test_budget_honors_user_cancel_and_environment_failures_even_with_display_flags():
    for code in ['LOGCAT_ENDED','ADMOB_COMPAT_RESTORE_FAILED','APP_CRASHED']:
        a=app([result(code=code,interstitial={'required':True,'displayed':True})])
        r=a._automation_replay_with_id_rotation_sync()
        assert not r['ok'] and r['code']==code
    a=app([]);a._automation_stop_event.set()
    assert a._automation_replay_with_id_rotation_sync()['code']=='REPLAY_CANCELLED'
    a._automation_replay_sync.assert_not_called()


def test_partial_display_at_budget_limit_remains_success_but_pending_platform_does_not():
    r={'ok':False,'code':BUDGET_REVIEW,'interstitial':{'required':True,'displayed':True},
       'rewarded':{'required':True,'displayed':False}}
    assert accept_single_format_replay(r)['code']=='AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert not accept_single_format_replay(dict(r,platform_confirmation_pending=True))['ok']


def event(status,code=0,message='',unit='a'):
    return 'ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'platform':'ADMOB','adType':'interstitial','adUnitId':unit,'status':status,
        'errorCode':code,'errorMessage':message,'session_id':'s1'})


def test_final_callback_records_error_kind_but_new_load_clears_decision():
    ev=AdReplayEvaluator(ReplayExpectation.from_values('a','','AdMob聚合'))
    ev.feed(event('load_failed',3,'No fill.'))
    assert failure_kind(ev.result()['interstitial'])=='no_fill'
    ev.feed(event('load_start'))
    assert failure_kind(ev.result()['interstitial'])==''
    ev.feed(event('load_success'))
    assert failure_kind(ev.result()['interstitial'])==''


def test_shared_context_resets_after_exception_and_nested_trial_does_not_get_new_budget():
    assert current_budget() is None
    with pytest.raises(ValueError):
        with rotation_budget() as outer:
            with rotation_budget() as inner:assert inner is outer
            raise ValueError()
    assert current_budget() is None


def test_budget_review_does_not_automatically_add_another_six_minute_retry():
    a=app([])
    a._automation_batch_active=True;a._automation_batch_attempt=0
    a._automation_current_package_name=Mock(return_value='com.example')
    a._automation_comment_failure=Mock();a._automation_comment_review=Mock()
    assert a._automation_handle_unverified_replay(result(code=BUDGET_REVIEW,message='预算已用尽'))
    a._automation_comment_failure.assert_not_called()
    assert '预算已用尽' in a._automation_comment_review.call_args.args[1]


def test_insufficient_shared_budget_does_not_stop_or_launch_phone():
    budget=Budget();budget.elapsed=355
    with patch('ad_replay.current_budget',return_value=budget),patch('ad_replay.force_stop_app') as stop:
        r=run_ad_replay_check('com.example','10001',ReplayExpectation.from_values('a','','AdMob聚合'))
    assert r['code']==BUDGET_REVIEW
    stop.assert_not_called()


def test_inflight_grace_cannot_extend_shared_budget_and_log_reader_is_closed():
    budget=Budget()
    proc=Mock();proc.stdout=io.StringIO();proc.poll.return_value=None
    def reader(proc,q):
        q.put(event('load_start'))
        budget.elapsed=360
    with patch('ad_replay.current_budget',return_value=budget), \
         patch('ad_replay.force_stop_app',return_value=(True,'ok')), \
         patch('ad_replay.start_logcat_stream',return_value=proc), \
         patch('ad_replay.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout="",stderr="")), \
         patch('ad_replay._start_logcat_reader',side_effect=reader), \
         patch('ad_replay.PackageRuntimeMonitor') as monitor, \
         patch('ad_replay.stop_logcat_stream') as close:
        monitor.return_value.poll.return_value={'ok':True}
        monitor.return_value.observe_log_line.return_value=None
        r=run_ad_replay_check('com.example','10001',ReplayExpectation.from_values('a','','AdMob聚合'))
    assert r['code']==BUDGET_REVIEW
    assert r['interstitial']['request_in_flight']
    close.assert_called_once()


def test_loaded_candidate_priority_requires_current_process_and_same_platform():
    from replay_rotation_policy import prioritize_loaded_candidates
    def line(body,pid=42):return f'10-21 14:00:00.100 {pid} {pid} I [ZG:I] : '+body
    anchor=line('ZGSDK.AutoDetector: 最终判断: AdMob聚合')
    success=line(event('load_success',unit='b'))
    assert prioritize_loaded_candidates(('a','b'),'interstitial','admob',[anchor,success])==('b','a')
    assert prioritize_loaded_candidates(('a','b'),'interstitial','admob',[anchor,line(event('load_success',unit='b'),43)])==('a','b')
    assert prioritize_loaded_candidates(('a','b'),'interstitial','max',[anchor,success])==('a','b')
    assert prioritize_loaded_candidates(('a','b'),'rewarded','admob',[anchor,success])==('a','b')
    assert prioritize_loaded_candidates(('a','b'),'interstitial','admob',[success])==('a','b')
    assert prioritize_loaded_candidates(('a','b'),'interstitial','admob',[anchor,line('ZGSDK.AutoMediaDetect: '+event('load_success',unit='b'))])==('a','b')


def test_success_before_round_cap_is_not_replaced_by_review():
    r=result(ok=True,code='AGGREGATION_REPLAY_SUCCESS',interstitial={'required':True,'displayed':True})
    a=app([r])
    assert a._automation_replay_with_id_rotation_sync()['code']=='AGGREGATION_REPLAY_SUCCESS'
    a._automation_replay_sync.assert_called_once()


@pytest.mark.parametrize('name',['_automation_handle_inferred_replay_failure_sync','_automation_handle_inferred_max_replay_failure_sync'])
def test_budget_review_keeps_provisional_ids_instead_of_clearing_backend(name):
    a=app([])
    a._automation_clear_inferred_backend_sync=Mock()
    a._automation_handle_unverified_replay=Mock(return_value=True)
    before=dict(a._automation_fields)
    assert getattr(a,name)({'code':BUDGET_REVIEW,'ok':False}) is False
    a._automation_clear_inferred_backend_sync.assert_not_called()
    assert a._automation_fields==before


def test_cancel_outranks_budget_before_phone_commands():
    budget=Budget();budget.elapsed=360
    stop=Event();stop.set()
    with patch('ad_replay.current_budget',return_value=budget),patch('ad_replay.force_stop_app') as force:
        r=run_ad_replay_check('com.example','10001',ReplayExpectation.from_values('a','','AdMob聚合'),stop_event=stop)
    assert r['code']=='REPLAY_CANCELLED'
    force.assert_not_called()


def test_budget_review_preserves_previously_failed_rewarded_type_as_required():
    first=result(rewarded={'required':True,'displayed':False,'request_observed':True,'errors':['No Fill']})
    a=app([first,result(),result()])
    a._automation_replay_id_candidates['rewarded']=['r1']
    a._automation_fields['激励视频聚合id']='r1'
    r=a._automation_replay_with_id_rotation_sync()
    assert r['code']==BUDGET_REVIEW
    assert r['rewarded']['required'] and r['rewarded']['request_observed']
    assert not r['rewarded']['displayed'] and 'No Fill' in r['rewarded']['errors']


def test_prank_archived_nofill_callbacks_stop_after_two_distinct_candidates():
    from pathlib import Path
    from mediation_events import parse_mediation_event
    path=Path('automation_logs/2026-10-21/141659_com.prank.call.voice.changer.fun.simulator_52600faca97a.logcat.log')
    if not path.exists():path=Path(str(path)+'.partial')
    if not path.exists():pytest.skip('local diagnostic archive')
    failures={}
    for line in path.read_text(errors='replace').splitlines():
        event_data=parse_mediation_event(line)
        if (event_data and event_data.get('platform')=='ADMOB' and event_data.get('adType')=='interstitial'
                and event_data.get('status')=='load_failed' and event_data.get('errorCode')==3):
            failures.setdefault(event_data['adUnitId'],line)
    assert len(failures)>=2
    units=list(failures)[:2]
    results=[]
    for unit in units:
        ev=AdReplayEvaluator(ReplayExpectation.from_values(unit,'','AdMob聚合'))
        ev.feed(failures[unit]);results.append(ev.result(timed_out=True))
    a=app(results)
    a._automation_replay_id_candidates={'interstitial':units}
    a._automation_fields={'插屏聚合id':units[0]}
    r=a._automation_replay_with_id_rotation_sync()
    assert r['code']==ROTATION_REVIEW
    assert a._automation_replay_sync.call_count==2
    assert not r['interstitial']['displayed']
