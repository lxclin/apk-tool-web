from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

from automation_adaptation import (has_finished_detection_snapshot, has_completed_detection_outcome,
    detect_aggregation_with_one_retry, detection_field_issue, validate_backend_fields)
from tests.test_oct26_confirmed_fixes import complete, detection_app
from tests.test_supplement_cadence import START, SCOPE
from supplement_cadence import SupplementCadence


def af_only():
    f=complete();f.update({'归因平台':'AppsFlyer', 'Appsflyer SDK Key':'', '_af_key_status':'missing'})
    return f


def test_finished_af_gate_is_not_submission_ready_or_replay_success():
    f=af_only();before=deepcopy(f)
    assert has_finished_detection_snapshot(f) and not has_completed_detection_outcome(f)
    assert detection_field_issue(f)[0]=='AF_KEY_EMPTY'
    assert validate_backend_fields(f,'com.example')
    assert f==before and not f.get('_af_key_missing_replay_verified')


@pytest.mark.parametrize('change',[
    {'_autodetector_report_complete':False}, {'ok':False},
    {'_runtime_code':'APP_CRASHED'}, {'_device_supplements_deferred':True},
    {'_detection_environment_review':True}, {'_supplement_cadence_deferred':True},
    {'_aggregation_evidence_conflict':'other platform'},
    {'_foreground_review_required':{'status':'other_foreground'}},
    {'_network_blocking_dialog':{'confirmed':True}},
    {'_max_prefs_pending_validation':True}, {'初始Activity':''},
    {'插屏聚合id':'','激励视频聚合id':''}, {'SDK列表':[]},
])
def test_unsafe_or_missing_non_af_fields_still_obey_timeout(change):
    assert not has_finished_detection_snapshot({**af_only(),**change})


def test_slow_first_and_retry_complete_af_results_return_specific_gate():
    now=[0];restart=Mock(return_value=(True,'restarted'))
    def extract():now[0]+=96;return af_only()
    result=detect_aggregation_with_one_retry('com.example',extract,restart_app=restart,
        initial_wait_seconds=90,wait_seconds=60,grace_seconds=30,
        clock=lambda:now[0],wall_clock=lambda:now[0],sleep=lambda _:None)
    assert result['code']=='AF_KEY_EMPTY' and result['attempts']==2
    assert result['fields']['_detection_retry_exhausted']
    assert not result['ok'] and not result['fields'].get('_detection_environment_review')
    restart.assert_called_once()


def test_gui_initial_timeout_does_not_mask_complete_af_gate(monkeypatch):
    # Reuse the existing controlled initial-reader fixture (no actual Tk/ADB).
    app=detection_app(monkeypatch,af_only())
    assert app._automation_prepare_detection_sync().get('_runtime_code')!='DETECTION_STAGE_TIMEOUT'


def test_unchanged_incomplete_positive_results_do_not_repeat_probes():
    now=[0];c=SupplementCadence(clock=lambda:now[0]);f={'最终判断':'MAX聚合','插屏聚合id':'abcdef1234567890'}
    calls=[]
    for moment in range(0,91,5):
        now[0]=moment
        if c.should_read(f,[START],scope=SCOPE):calls.append(moment)
    assert calls==[0,30,60,90]
    assert not hasattr(c,'fields')


def test_changed_id_or_completed_report_gets_immediate_source_checks():
    now=[0]
    c=SupplementCadence(clock=lambda:now[0])
    f={'最终判断':'MAX聚合','插屏聚合id':'abcdef1234567890'}
    assert c.should_read(f,[START],scope=SCOPE)
    assert not c.should_read(f,[START],scope=SCOPE)
    assert c.should_read({**f,'插屏聚合id':'abcdef1234567891'},[START],scope=SCOPE)
    full={**f,'_autodetector_report_complete':True}
    assert c.should_read(full,[START],scope=SCOPE)
    # v93: a newly complete report is immediate, an unchanged footer is not
    # permission to repeat expensive source checks on every poll.
    assert not c.should_read(full,[START],scope=SCOPE)
    now[0]=30
    assert c.should_read(full,[START],scope=SCOPE)


def attribution_app(result):
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_fields={'最终判断':'MAX聚合','归因平台':'SolarEngine'}
    app._automation_stop_event=threading.Event();app._automation_current_package_name=lambda:'com.example'
    app._safe_after=lambda _,fn,*args:fn(*args)
    for key in ('_automation_log','_automation_fill_asana_sync','_automation_mark_failed',
        '_automation_comment_failure','_automation_mark_not_adapted','_automation_write_sheet_outcome_sync'):
        setattr(app,key,Mock())
    app._automation_comment_business_outcome=Mock()
    app._automation_clear_inferred_backend_sync=Mock(return_value=result)
    return app


def test_attribution_report_not_finalized_before_backend_confirmation():
    app=attribution_app({'ok':False,'code':'BACKEND_CLEAR_CACHE_PENDING','message':'cache pending'})
    assert app._automation_complete_unsupported_attribution_sync('SolarEngine归因，暂不适配') is False
    app._automation_comment_business_outcome.assert_not_called()
    assert app._automation_comment_failure.call_args.args[0]=='BACKEND_CLEAR_CACHE_PENDING'
    app._automation_mark_not_adapted.assert_not_called()


def test_attribution_success_report_is_written_after_backend_confirmed():
    app=attribution_app({'ok':True})
    app._automation_comment_business_outcome.side_effect=lambda *a:app._automation_clear_inferred_backend_sync.assert_called_once()
    app._automation_complete_unsupported_attribution_sync('SolarEngine归因，暂不适配')
    assert app._automation_comment_business_outcome.call_args.args[0]=='UNSUPPORTED_ATTRIBUTION'
    app._automation_mark_not_adapted.assert_called_once()


def test_checkpoint_preserves_exact_not_adapted_code():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_finish_report=Mock();app._automation_checkpoint=None
    app._automation_last_result_code='ALL_NETWORK_NO_PACKAGE'
    app._automation_finish_checkpoint_task(0,success=False,outcome='not_adapted',message='全网无包，暂不适配')
    assert app._automation_finish_report.call_args.args[1]=='ALL_NETWORK_NO_PACKAGE'


@pytest.mark.parametrize('code,message',[
    ('ALL_NETWORK_NO_PACKAGE','本机无法下载，已检查可用渠道；全网无包，暂不适配'),
    ('NETWORK_BLOCKING_DIALOG','网络异常，暂不适配'),
    ('SUSPECTED_WHITE_PACKAGE','疑似白包，暂不适配'),
])
def test_queue_not_adapted_message_uses_actual_business_reason(code,message):
    from tests.test_batch_queue import Host, task, plan_for, services
    from batch_queue import run_batch_queue
    tasks=[task('one')];host=Host(tasks)
    def behavior(t,attempt):
        host._automation_task_outcome='not_adapted'
        host._automation_last_result_code=code;host._automation_last_result_message=message
        return False
    host.behavior=behavior
    run_batch_queue(host,plan_for(host,tasks),services(host))
    value=next(row[2] for row in host.trace if row[0]=='finished')
    assert value['message']==('全网无包，暂不适配' if code=='ALL_NETWORK_NO_PACKAGE' else message)
    if code!='SUSPECTED_WHITE_PACKAGE':assert '白包' not in value['message']
