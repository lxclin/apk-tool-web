"""Offline restart timeout regressions: command completion is not app state."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess

import pytest

from launch_recovery import confirmed_restart_after_timeout
from automation_adaptation import restart_app_for_aggregation_detection, detect_aggregation_with_one_retry
from auto_asana.main import automation_failure_status, classify_precheck_workflow_stages
from adb_pusher import bound_adb_serial

PACKAGE = 'com.example.game'
SERIAL = 'original-device'


def evidence(**extra):
    return dict(package_name=PACKAGE, device_serial=SERIAL, device_state='device',
        time_verified=True, status='partial', install_state='installed', process_state='running',
        pids=[71], foreground={'status':'target_foreground','package':PACKAGE},
        crash_evidence={'crashed':False}, system_events=[{'tag':'am_proc_start','subject_pid':71}], **extra)


@pytest.mark.parametrize('update', [
    {'package_name':'com.other.app'}, {'device_serial':'another-device'},
    {'device_code':'ADB_OFFLINE'}, {'time_verified':False}, {'pids':[]}, {'pids':[71,72]},
    {'foreground':{'status':'other_foreground','package':'com.android.vending'}},
    {'crash_evidence':{'crashed':True}}, {'system_events':[]},
    {'system_events':[{'tag':'am_proc_start','subject_pid':99}]},
    {'status':'cancelled'}, {'install_state':'unavailable'},
])
def test_uncertain_restart_cannot_be_recovered(update):
    data=evidence();data.update(update)
    assert not confirmed_restart_after_timeout(data,PACKAGE,SERIAL)


def restart_stubs(stack, diagnostics):
    stack.enter_context(patch('automation_adaptation.get_adb_path',return_value='adb'))
    commands=stack.enter_context(patch('automation_adaptation.subprocess.run',
        return_value=SimpleNamespace(returncode=0,stdout='',stderr='')))
    stack.enter_context(patch('device_operation_audit.run_audited',
        return_value=SimpleNamespace(returncode=0,stdout='',stderr='')))
    launch=stack.enter_context(patch('automation_adaptation.launch_app_with_fallback',
        side_effect=subprocess.TimeoutExpired('monkey',20)))
    inspect=stack.enter_context(patch('launch_diagnostics.collect_launch_failure_diagnostics',return_value=diagnostics))
    return commands,launch,inspect


@pytest.mark.parametrize('confirmed',[True,False])
def test_timeout_rechecks_original_device_and_only_recovers_proven_start(confirmed):
    from contextlib import ExitStack
    data=evidence()
    if not confirmed:data['system_events']=[]
    with ExitStack() as stack, bound_adb_serial(SERIAL):
        commands,launch,inspect=restart_stubs(stack,data)
        ok,message=restart_app_for_aggregation_detection(PACKAGE)
    assert ok is confirmed
    assert inspect.call_args.kwargs['device_serial']==SERIAL
    assert inspect.call_args.kwargs['started_at']>0
    assert all(c.args[0][:3]==['adb','-s',SERIAL] for c in commands.call_args_list)
    assert ('继续检测' in message) is confirmed


def test_stop_or_clear_timeout_does_not_claim_application_was_restarted():
    with bound_adb_serial(SERIAL), \
         patch('automation_adaptation.get_adb_path',return_value='adb'), \
         patch('device_operation_audit.run_audited',side_effect=subprocess.TimeoutExpired('force-stop',15)), \
         patch('launch_diagnostics.collect_launch_failure_diagnostics') as inspect:
        assert not restart_app_for_aggregation_detection(PACKAGE)[0]
    inspect.assert_not_called()


def test_recovered_restart_reads_fresh_fields_without_reusing_first_pass():
    from contextlib import ExitStack
    first={'ok':True,'最终判断':'MAX聚合','归因平台':'AppsFlyer','初始Activity':PACKAGE+'.Main',
        '插屏聚合id':'0123456789abcdef','SDK列表':[{'名称':'AppLovin','key':'max-key'}],
        '_af_key_status':'missing','_autodetector_report_complete':True}
    second=deepcopy(first);second.update(归因平台='Adjust',插屏聚合id='fedcba9876543210')
    read=Mock(return_value=second)
    with ExitStack() as stack, bound_adb_serial(SERIAL):
        restart_stubs(stack,evidence())
        result=detect_aggregation_with_one_retry(PACKAGE,read,first_fields=first,
            restart_app=restart_app_for_aggregation_detection,wait_seconds=0,sleep=lambda _:None)
    assert result['ok'] and result['attempts']==2
    assert result['fields']['插屏聚合id']=='fedcba9876543210'
    read.assert_called_once()


def test_live_and_historical_restart_failure_use_startup_review_status():
    message='重新启动应用超时\n启动诊断：目标进程已存在，启动结果需复检'
    assert automation_failure_status('AGGREGATION_RESTART_FAILED',message)=='启动待复检'
    stages=classify_precheck_workflow_stages([{'type':'comment','resource_subtype':'comment_added',
        'text':'【APK Tool 自动化适配：AGGREGATION_RESTART_FAILED】\n'+message}])
    assert stages.workflow_status=='启动待复检'
    assert stages.final_business_status=='启动待复检'


def test_diagnostic_read_error_remains_startup_review_not_tool_exception():
    from contextlib import ExitStack
    with ExitStack() as stack, bound_adb_serial(SERIAL):
        _,_,inspect=restart_stubs(stack,evidence())
        inspect.side_effect=OSError('device query unavailable')
        ok,message=restart_app_for_aggregation_detection(PACKAGE)
    assert not ok and '未确认' in message
