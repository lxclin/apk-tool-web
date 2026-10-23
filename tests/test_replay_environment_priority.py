import copy
import threading
from unittest.mock import Mock

import pytest

from gui import APKToolApp, REPLAY_ENVIRONMENT_FAILURE_CODES


def replay(code, *, ok=False, both=True):
    return {'code':code,'ok':ok,'message':'测试回放结果',
        'interstitial':{'required':True,'displayed':True},
        'rewarded':{'required':True,'displayed':both},
        'admob_compatibility':{'attempted':True,'restored':code!='ADMOB_COMPAT_RESTORE_FAILED'}}


def app_for(result, *, multiple=True):
    app=object.__new__(APKToolApp)
    app._automation_stop_event=threading.Event()
    app._automation_replay_id_candidates={
        'interstitial':['inter-1','inter-2'] if multiple else ['inter-1'],
        'rewarded':['reward-1']}
    app._automation_fields={'插屏聚合id':'inter-1','激励视频聚合id':'reward-1'}
    app._automation_context_version=1
    app._automation_replay_sync=Mock(return_value=result)
    for name in ('_automation_report_event','_safe_after','_automation_log',
                 '_automation_submit_backend_sync','_automation_fill_asana_sync'):
        setattr(app,name,Mock())
    return app


@pytest.mark.parametrize('code',sorted(REPLAY_ENVIRONMENT_FAILURE_CODES | {
    'REPLAY_CANCELLED','AGGREGATION_TYPE_CHANGED_DURING_REPLAY','APP_CRASHED','UNKNOWN_FAILURE'}))
@pytest.mark.parametrize('both',[False,True])
@pytest.mark.parametrize('multiple',[False,True])
def test_failure_or_restricted_display_never_becomes_normal_success(code,both,multiple):
    original=replay(code,both=both);snapshot=copy.deepcopy(original)
    app=app_for(original,multiple=multiple)
    result=app._automation_replay_with_id_rotation_sync()
    assert result['ok'] is False
    assert result['code']==code
    assert result['interstitial']['displayed'] is True
    assert result['rewarded']['displayed'] is both
    assert result['admob_compatibility']==snapshot['admob_compatibility']
    assert original==snapshot
    app._automation_replay_sync.assert_called_once()
    app._automation_submit_backend_sync.assert_not_called()
    app._automation_fill_asana_sync.assert_not_called()


@pytest.mark.parametrize('code',sorted(REPLAY_ENVIRONMENT_FAILURE_CODES | {'REPLAY_CANCELLED'}))
def test_restricted_code_outranks_inconsistent_success_flag(code):
    original=replay(code,ok=True)
    result=app_for(original)._automation_replay_with_id_rotation_sync()
    assert result['ok'] is False and result['code']==code
    assert original['ok'] is True


def test_normal_and_partial_success_are_preserved():
    result=app_for(replay('AGGREGATION_REPLAY_SUCCESS',ok=True))._automation_replay_with_id_rotation_sync()
    assert result['ok'] is True and result['code']=='AGGREGATION_REPLAY_SUCCESS'
    result=app_for(replay('REPLAY_TIMEOUT',both=False))._automation_replay_with_id_rotation_sync()
    assert result['ok'] is True and result['code']=='AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert result['rewarded']['displayed'] is False


def test_later_retry_restriction_also_stops_without_new_ids():
    first={'ok':False,'code':'REPLAY_TIMEOUT','interstitial':{
        'required':True,'displayed':False,'errors':['Not Ready']},
        'rewarded':{'required':True,'displayed':False,'errors':['Not Ready']}}
    app=app_for(first)
    app._automation_replay_sync.side_effect=[first,replay('ADMOB_COMPAT_RESTORE_FAILED')]
    result=app._automation_replay_with_id_rotation_sync()
    assert result['code']=='ADMOB_COMPAT_RESTORE_FAILED' and not result['ok']
    assert app._automation_replay_sync.call_count==2
    app._automation_submit_backend_sync.assert_not_called()


def test_stop_after_display_preserves_cancellation_and_restore_failure_priority():
    for code,expected in [('AGGREGATION_REPLAY_SUCCESS','REPLAY_CANCELLED'),
                          ('ADMOB_COMPAT_RESTORE_FAILED','ADMOB_COMPAT_RESTORE_FAILED')]:
        app=app_for({})
        def run(**kwargs):
            app._automation_stop_event.set()
            return replay(code,ok=code=='AGGREGATION_REPLAY_SUCCESS')
        app._automation_replay_sync.side_effect=run
        result=app._automation_replay_with_id_rotation_sync()
        assert result['code']==expected and result['ok'] is False


def test_cancel_before_first_attempt_does_not_run_replay():
    app=app_for({});app._automation_stop_event.set()
    result=app._automation_replay_with_id_rotation_sync()
    assert result['code']=='REPLAY_CANCELLED' and result['ok'] is False
    app._automation_replay_sync.assert_not_called()
