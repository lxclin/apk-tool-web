import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ad_replay import AdReplayEvaluator, ReplayExpectation, build_replay_failure_comment
from replay_configuration import ReplayConfiguration, CODE

OLD = 'ca-app-pub-1111111111111111/1111111111'
NEW = 'ca-app-pub-1111111111111111/2222222222'
REWARD = 'ca-app-pub-1111111111111111/3333333333'
EX = ReplayExpectation.from_values(OLD, '', 'AdMob聚合')


def row(text, pid='1234'):
    return f'10-28 17:38:25.417 {pid} 1235 D [ZG:D]  : {text}'


def config(units=None, pid='1234', platform='admob'):
    return row('ZGSDK.http: onSuccess: '+json.dumps({'message':'ok','data':{
        'mediation_platform':platform,'ad_units':units if units is not None else [{'id':NEW,'ad_type':'interstitial'}]}}), pid)


def event(status='load_start', unit=NEW, pid='1234', kind='interstitial', platform='ADMOB'):
    return row('ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'status':status,'adUnitId':unit,'adType':kind,'platform':platform,'session_id':'one'}),pid)


def result():
    return AdReplayEvaluator(EX).result(timed_out=True)


def test_config_and_request_same_main_pid_detect_change_without_adopting_id():
    guard=ReplayConfiguration(EX)
    guard.observe(config());guard.observe(event())
    original=result(); changed=guard.mismatch(original,'1234',complete_only=True)
    assert changed['code']==CODE and not changed['ok']
    assert changed['configuration_mismatch'][0]['requested_id']==NEW
    assert changed['interstitial']['expected_ids']==[OLD]
    assert 'configuration_mismatch' not in original
    assert 'REPLAY_ENVIRONMENT_REVIEW' in build_replay_failure_comment('com.example',changed)


@pytest.mark.parametrize('logs,pid',[
    ([config()], '1234'),
    ([event()], '1234'),
    ([config(),event(pid='2222')], '1234'),
    ([config(),event()], '2222'),
    ([config(platform='max'),event()], '1234'),
    ([config(),event(platform='MAX')], '1234'),
    ([config(),event(kind='reward')], '1234'),
    ([config(),event(unit=OLD)], '1234'),
    ([config(),event()], ''),
    ([config()[:-5],event()], '1234'),
    ([config([{'id':OLD,'ad_type':'interstitial'},{'id':NEW,'ad_type':'interstitial'}]),event()], '1234'),
    (['ZGSDK.AutoDetector: '+config(),event()], '1234'),
])
def test_no_early_stop_from_incomplete_or_other_owner_evidence(logs,pid):
    guard=ReplayConfiguration(EX)
    for line in logs:guard.observe(line)
    original=result()
    assert guard.mismatch(original,pid,complete_only=True) is original


def test_partial_log_can_explain_timeout_but_never_prove_success():
    guard=ReplayConfiguration(EX);guard.observe(event())
    changed=guard.mismatch(result(),'1234')
    assert changed['code']==CODE and not changed['ok']
    assert changed['configuration_mismatch'][0]['complete_config'] is False


@pytest.mark.parametrize('state',[{'displayed':True},{'request_observed':True}])
def test_matching_target_request_or_display_wins_over_rotated_units(state):
    guard=ReplayConfiguration(EX);guard.observe(config());guard.observe(event())
    original=result();original['interstitial'].update(state)
    assert guard.mismatch(original,'1234') is original


def test_live_listener_stops_before_timeout_and_closes_logcat(monkeypatch):
    import ad_replay
    proc=Mock(stdout=io.StringIO(config()+'\n'+event()+'\n'));proc.poll.return_value=None
    monitor=Mock();monitor.poll.return_value={'ok':True};monitor.observe_log_line.return_value=None
    monkeypatch.setattr(ad_replay,'start_logcat_stream',lambda *a:proc)
    monkeypatch.setattr(ad_replay,'stop_logcat_stream',stop:=Mock())
    monkeypatch.setattr(ad_replay,'PackageRuntimeMonitor',lambda *a,**k:monitor)
    monkeypatch.setattr(ad_replay,'force_stop_app',lambda *a:(True,'ok'))
    monkeypatch.setattr(ad_replay.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(ad_replay,'main_process_pid',lambda *a:'1234')
    actual=ad_replay.run_ad_replay_check('com.example','10001',EX,timeout_seconds=10)
    assert actual['code']==CODE and actual['elapsed_seconds']<10
    stop.assert_called_once_with(proc)


def test_current_pid_probe_pins_device(monkeypatch):
    from adb_pusher import bound_adb_serial
    from replay_activity import main_process_pid
    run=Mock(return_value=SimpleNamespace(returncode=0,stdout='1234 com.example'))
    with bound_adb_serial('device-one'):
        assert main_process_pid('adb','com.example',runner=run)=='1234'
    assert run.call_args.args[0][:3]==['adb','-s','device-one']


@pytest.mark.parametrize('payload',[
    [], {'message':'ok','data':[]},
    {'message':'ok','data':{'mediation_platform':'admob','ad_units':[{'id':NEW,'ad_type':[]}]}}
])
def test_malformed_config_does_not_break_listener(payload):
    guard=ReplayConfiguration(EX)
    guard.observe(row('ZGSDK.http: onSuccess: '+json.dumps(payload)))
    guard.observe(event())
    original=result()
    assert guard.mismatch(original,'1234',complete_only=True) is original


def test_gui_routes_configuration_drift_to_review_without_business_failure():
    from gui import APKToolApp
    from ad_replay import accept_single_format_replay
    app=object.__new__(APKToolApp)
    app._automation_current_package_name=lambda:'com.example'
    app._automation_comment_review=Mock()
    guard=ReplayConfiguration(EX);guard.observe(config());guard.observe(event())
    changed=guard.mismatch(result(),'1234',complete_only=True)
    assert accept_single_format_replay(changed) is changed
    assert app._automation_handle_replay_environment(changed)
    args=app._automation_comment_review.call_args.args
    assert args[0]=='REPLAY_ENVIRONMENT_REVIEW' and NEW in args[1] and OLD in args[1]


def test_report_preserves_environment_restore_and_drift_without_raw_ids():
    from automation_diagnostics import replay_snapshot
    source={'ok':False,'code':CODE,'replay_environment':'single_package_compatibility',
            'compatibility_success':False,'normal_environment_verified':False,
            'admob_compatibility':{'attempted':True,'restored':True,'observed_formats':['rewarded']},
            'configuration_mismatch':[{'ad_type':'interstitial','pid':'1234','complete_config':True,
                                       'expected_ids':[OLD],'requested_id':NEW}]}
    saved=replay_snapshot(source,round_number=1)
    assert saved['replay_environment']=='single_package_compatibility'
    assert saved['admob_compatibility']['restored'] and not saved['normal_environment_verified']
    assert saved['configuration_mismatch'][0]['complete_config']
    assert OLD not in json.dumps(saved) and NEW not in json.dumps(saved)
