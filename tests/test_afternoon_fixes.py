from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading

import pytest

from replay_activity import ReplayActivityEvidence, main_process_pid, CODE
from ad_replay import _replay_launch_diagnostics, build_replay_failure_comment

START=datetime(2026,10,23,12,0,0).timestamp()


def line(seconds,pid=123):
    stamp=datetime.fromtimestamp(START)+timedelta(seconds=seconds)
    return f'{stamp:%m-%d %H:%M:%S}.000 {pid} {pid+1} E [ZG:E] : ZGSDK.scheduledAds: start task failed: currentActivity = null'


def evidence():
    ev=ReplayActivityEvidence(START)
    for sec in [5,15,25,45]:ev.feed(line(sec))
    return ev


def states(request=False,display=False):
    return [SimpleNamespace(request_observed=request,displayed=display)]


def test_repeated_current_main_activity_absence_is_only_a_candidate():
    ev=evidence()
    assert list(ev.candidates(START+46,46,states()))==['123']
    assert not ev.candidates(START+44,44,states())
    assert not ev.candidates(START+60,60,states())


@pytest.mark.parametrize('requested,display',[(True,False),(False,True),(True,True)])
def test_requests_and_displays_protect_successful_or_inflight_replay(requested,display):
    assert not evidence().candidates(START+46,46,states(requested,display))


def test_old_tail_repeated_line_short_burst_and_quoted_text_do_not_qualify():
    for logs in [[line(-3),line(-2),line(-1)], [line(45)]*10,
                 [line(40),line(41),line(42)], ['{"text":"'+line(45)+'"}']*5]:
        ev=ReplayActivityEvidence(START)
        for item in logs:ev.feed(item)
        assert not ev.candidates(START+46,46,states())


def test_main_process_pid_must_be_exact_and_unique():
    run=Mock(return_value=SimpleNamespace(returncode=0,stdout='PID NAME\n123 com.demo:remote\n124 com.demo\n'))
    assert main_process_pid('adb','com.demo',runner=run)=='124'
    assert '124' not in evidence().candidates(START+46,46,states())
    run.return_value.stdout='PID NAME\n123 com.demo\n124 com.demo\n'
    assert main_process_pid('adb','com.demo',runner=run)==''
    run.return_value.stdout='PID NAME\n123 com.demo:remote\n'
    assert main_process_pid('adb','com.demo',runner=run)==''


def test_unreadable_process_list_cannot_confirm_environment_failure():
    assert main_process_pid('adb','com.demo',runner=Mock(side_effect=OSError()))==''


def test_launch_diagnostics_use_this_attempt_and_do_not_invent_crash():
    original={'ok':False,'code':'APP_LAUNCH_NOT_CONFIRMED','message':'not started'}
    details={'status':'collected','time_verified':True,'reason_code':'UNKNOWN','process_state':'not_observed'}
    with patch('ad_replay.collect_launch_failure_diagnostics',return_value=details)as collect:
        result=_replay_launch_diagnostics(original,'com.demo',START,[{'method':'monkey'}],threading.Event(),None)
    assert result['code']=='APP_LAUNCH_NOT_CONFIRMED' and result['launch_diagnostics']==details
    assert collect.call_args.kwargs['started_at']==START
    assert collect.call_args.kwargs['budget_seconds']==5
    assert 'launch_diagnostics' not in original


@pytest.mark.parametrize('reason',['NO_LAUNCHER','ACTIVITY_NOT_FOUND','PERMISSION_DENIED'])
def test_deterministic_replay_startup_problem_becomes_environment_review(reason):
    with patch('ad_replay.collect_launch_failure_diagnostics',return_value={'reason_code':reason}):
        result=_replay_launch_diagnostics({'ok':False,'code':'LAUNCH_FAILED'},'com.demo',START,[],threading.Event(),None)
    assert result['code']=='APP_LAUNCH_ENTRY_REVIEW'


def test_stop_success_low_budget_and_diagnostic_error_are_safe():
    stop=threading.Event();stop.set()
    with patch('ad_replay.collect_launch_failure_diagnostics')as collect:
        result={'ok':False,'code':'LAUNCH_FAILED'}
        assert _replay_launch_diagnostics(result,'com.demo',START,[],stop,None)is result
        assert _replay_launch_diagnostics({'ok':True},'com.demo',START,[],threading.Event(),None)=={'ok':True}
        low=_replay_launch_diagnostics(result,'com.demo',START,[],threading.Event(),SimpleNamespace(remaining=.5))
        collect.assert_not_called()
        assert low['launch_diagnostics']['status']=='unavailable'
    with patch('ad_replay.collect_launch_failure_diagnostics',side_effect=OSError()):
        result=_replay_launch_diagnostics({'ok':False,'code':'LAUNCH_FAILED'},'com.demo',START,[],threading.Event(),None)
        assert result['code']=='LAUNCH_FAILED'


def test_activity_environment_comment_is_not_no_ad_or_crash():
    comment=build_replay_failure_comment('com.demo',{'ok':False,'code':CODE,'message':'插件Activity不可用',
                                            'runtime':{'summary':'currentActivity = null','crashed':False}})
    assert 'REPLAY_ENVIRONMENT_REVIEW' in comment
    assert 'currentActivity = null' in comment


def terminal_app(fields):
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_fields=fields
    app._automation_current_package_name=lambda:'net.ib.android.smcard'
    app._automation_stop_event=threading.Event()
    app._automation_precheck_item_id=''
    app._safe_after=lambda _delay,fn,*args:fn(*args)
    for name in ['_automation_log','_automation_set_status','_automation_comment_business_outcome','_automation_write_sheet_outcome_sync']:
        setattr(app,name,Mock())
    app._automation_clear_inferred_backend_sync=Mock(return_value={'ok':True})
    return app


@pytest.mark.parametrize('attribution',['未找到','','AppsFlyer, Adjust'])
def test_unknown_attribution_empty_high_installs_terminal_can_write_note(attribution):
    from automation_adaptation import update_asana_aggregation_notes
    fields={'应用类型':'Native','最终判断':'未检测到主要聚合平台','归因平台':attribution,
            '_google_play_installs':10_000_000}
    app=terminal_app(fields);client=Mock()
    app._automation_fill_asana_sync=lambda **kwargs:update_asana_aggregation_notes(client,'task','',fields,**kwargs)
    app._automation_complete_non_game_empty_detection_sync('empty')
    assert app._automation_task_outcome=='not_adapted'
    assert '1000w' in client.tasks.update_task.call_args.args[1]['notes']


def test_normal_submission_and_known_unsupported_attribution_stay_blocked():
    from automation_adaptation import update_asana_aggregation_notes
    fields={'应用类型':'Native','最终判断':'未检测到主要聚合平台','归因平台':'未找到','_google_play_installs':10_000_000}
    with pytest.raises(ValueError):update_asana_aggregation_notes(Mock(),'task','',fields,allow_missing_aggregation=True)
    fields['归因平台']='Tenjin'
    app=terminal_app(fields)
    app._automation_fill_asana_sync=lambda **kwargs:update_asana_aggregation_notes(Mock(),'task','',fields,**kwargs)
    with pytest.raises(ValueError):app._automation_complete_non_game_empty_detection_sync('empty')
    app._automation_clear_inferred_backend_sync.assert_not_called()


def test_system_permission_page_is_named_without_clicking_or_guessing_crash():
    from foreground_state import foreground_review_message
    msg=foreground_review_message({'status':'other_foreground','samples':[{'package':'com.android.permissioncontroller'}]})
    assert '系统权限弹窗' in msg
    assert '闪退' not in msg and '暂不适配' not in msg


@pytest.mark.parametrize('main_pid,has_request,expected',[
    ('123',False,CODE), ('999',False,'REPLAY_NOT_TRIGGERED'),
    ('',False,'REPLAY_NOT_TRIGGERED'), ('123',True,'REPLAY_TIMEOUT'),
])
def test_replay_loop_only_stops_for_repeated_main_process_activity_failure(main_pid,has_request,expected):
    import json
    from contextlib import ExitStack
    from ad_replay import run_ad_replay_check,ReplayExpectation
    tick=[0.0]
    def mono():
        tick[0]+=1.0
        return tick[0]
    logs=[line(s)for s in [5,25,45]]
    if has_request:
        logs.append('ZGSDK.mediationEvent: '+json.dumps({'status':'load_start','platform':'MAX',
                    'adUnitId':'inter-1','adType':'interstitial','session_id':'current'}))
    proc=Mock();proc.stdout=Mock();proc.poll.return_value=None
    def reader(_proc,q):
        for item in logs:q.put(item)
        q.put(None)
    with ExitStack()as stack:
        stack.enter_context(patch('ad_replay.time.monotonic',side_effect=mono))
        stack.enter_context(patch('ad_replay.time.time',side_effect=lambda:START+tick[0]))
        stack.enter_context(patch('ad_replay.REPLAY_LOG_QUEUE_POLL_SECONDS',0))
        stack.enter_context(patch('ad_replay.force_stop_app',return_value=(True,'ok')))
        stack.enter_context(patch('ad_replay.get_adb_path',return_value='adb'))
        stack.enter_context(patch('ad_replay.start_logcat_stream',return_value=proc))
        stop=stack.enter_context(patch('ad_replay.stop_logcat_stream'))
        stack.enter_context(patch('ad_replay._start_logcat_reader',side_effect=reader))
        stack.enter_context(patch('ad_replay.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='',stderr='')))
        monitor=stack.enter_context(patch('ad_replay.PackageRuntimeMonitor'))
        monitor.return_value.poll.return_value={'ok':True}
        monitor.return_value.observe_log_line.return_value=None
        monitor.return_value.injection_warnings=[]
        probe=stack.enter_context(patch('ad_replay.main_process_pid',return_value=main_pid))
        result=run_ad_replay_check('com.demo','10000',ReplayExpectation.from_values('inter-1','','MAX聚合'),timeout_seconds=120)
    assert result['code']==expected
    assert not result['ok']
    if has_request:probe.assert_not_called()
    else:assert probe.call_count<=3
    stop.assert_called_once_with(proc)


def test_real_launch_failure_path_keeps_first_attempt_diagnostics():
    from contextlib import ExitStack
    from ad_replay import run_ad_replay_check,ReplayExpectation
    proc=Mock();proc.stdout=Mock()
    details={'status':'collected','queries':[{'operation':'device_state'}],'launch_attempts':[{'method':'monkey'}]}
    with ExitStack()as stack:
        stack.enter_context(patch('ad_replay.force_stop_app',return_value=(True,'ok')))
        stack.enter_context(patch('ad_replay.start_logcat_stream',return_value=proc))
        stack.enter_context(patch('ad_replay.stop_logcat_stream'))
        stack.enter_context(patch('ad_replay._start_logcat_reader'))
        stack.enter_context(patch('ad_replay.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='Events injected: 1',stderr='')))
        monitor=stack.enter_context(patch('ad_replay.PackageRuntimeMonitor'))
        monitor.return_value.poll.return_value={'ok':False,'code':'APP_LAUNCH_NOT_CONFIRMED','message':'no process'}
        collect=stack.enter_context(patch('ad_replay.collect_launch_failure_diagnostics',return_value=details))
        result=run_ad_replay_check('com.demo','10000',ReplayExpectation.from_values('inter-1','','AdMob聚合'),timeout_seconds=10)
    assert result['launch_diagnostics']==details
    assert collect.call_args.kwargs['attempts'][0]['command_completed']
    assert collect.call_args.kwargs['attempts'][0]['returncode']==0


def test_report_diagnostics_accept_replay_launch_evidence_but_not_empty_placeholder():
    from automation_diagnostics import analyze_reports
    report={'package_name':'com.demo','result_code':'APP_LAUNCH_NOT_CONFIRMED','events':[
        {'stage':'replay_launch_diagnostics','data':{'details':{'queries':[{'operation':'launcher'}],
            'launch_attempts':[{'method':'monkey'}]}}}]}
    assert not any(f['code']=='LAUNCH_FAILURE_WITHOUT_SYSTEM_EVIDENCE'for f in analyze_reports([report])['findings'])
    report['events'][0]['data']['details']={}
    assert any(f['code']=='LAUNCH_FAILURE_WITHOUT_SYSTEM_EVIDENCE'for f in analyze_reports([report])['findings'])


def test_activity_evidence_snapshot_keeps_reason_without_sdk_ids():
    from automation_diagnostics import replay_snapshot
    snap=replay_snapshot({'code':CODE,'runtime':{'pid':'123','activity_unavailable':{'count':4,'first':10,'last':45}},
                          '插屏聚合id':'private-ad-unit'},round_number=1)
    assert snap['activity_unavailable']['sample_count']==4
    assert snap['activity_unavailable']['pid']=='123'
    assert 'private-ad-unit' not in str(snap)


def test_saved_successful_max_sample_is_not_terminated_by_child_activity_warnings():
    from pathlib import Path
    from ad_replay import AdReplayEvaluator,ReplayExpectation
    root=Path(__file__).resolve().parents[1]
    path=root/'automation_logs/2026-10-23/105658_com.fliplandgames.arrowaway_d02b2b51d2a2.logcat.log'
    report=root/'automation_reports/2026-10-23/105658_com.fliplandgames.arrowaway_d02b2b51d2a2.json'
    if not path.exists() or not report.exists():pytest.skip('local archived success unavailable')
    import json
    fields=json.loads(report.read_text())['fields']
    ev=AdReplayEvaluator(ReplayExpectation.from_values(fields['插屏聚合id'],'','MAX聚合'))
    evidence=ReplayActivityEvidence(datetime(2026,10,23,10,58,48).timestamp())
    for entry in path.read_text().splitlines():
        evidence.feed(entry);ev.feed(entry)
    assert ev.states['interstitial'].displayed
    assert not evidence.candidates(datetime(2026,10,23,11,0,58).timestamp(),130,[ev.states['interstitial']])


@pytest.mark.parametrize('flag',['_aggregation_evidence_conflict','_topon_config_candidate','_foreground_review_required'])
def test_uncertain_empty_result_does_not_gain_terminal_write_exception(flag):
    fields={'应用类型':'Native','最终判断':'未检测到主要聚合平台','归因平台':'未找到',
            '_google_play_installs':10_000_000,flag:True}
    app=terminal_app(fields);app._automation_fill_asana_sync=Mock()
    assert app._automation_complete_non_game_empty_detection_sync('empty')is False
    app._automation_fill_asana_sync.assert_not_called()
    app._automation_clear_inferred_backend_sync.assert_not_called()


@pytest.mark.parametrize('timeout',[True,False])
def test_launch_command_failure_records_attempt_before_diagnosis(timeout):
    import subprocess
    from contextlib import ExitStack
    from ad_replay import run_ad_replay_check,ReplayExpectation
    proc=Mock();proc.stdout=Mock()
    with ExitStack()as stack:
        stack.enter_context(patch('ad_replay.force_stop_app',return_value=(True,'ok')))
        stack.enter_context(patch('ad_replay.start_logcat_stream',return_value=proc))
        close=stack.enter_context(patch('ad_replay.stop_logcat_stream'))
        stack.enter_context(patch('ad_replay.PackageRuntimeMonitor'))
        launch=stack.enter_context(patch('ad_replay.subprocess.run'))
        if timeout:launch.side_effect=subprocess.TimeoutExpired('adb',15)
        else:launch.return_value=SimpleNamespace(returncode=1,stdout='No activities found',stderr='')
        collect=stack.enter_context(patch('ad_replay.collect_launch_failure_diagnostics',return_value={'reason_code':'UNKNOWN'}))
        result=run_ad_replay_check('com.demo','10000',ReplayExpectation.from_values('inter-1','','AdMob聚合'),timeout_seconds=10)
    assert result['code']=='LAUNCH_FAILED'
    assert collect.call_args.kwargs['attempts'][0]['command_completed']is False
    close.assert_called_once_with(proc)
