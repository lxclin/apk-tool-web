"""Positive/negative regressions from the Oct 29/30 confirmed runtime issues."""
import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from crash_rules import classify_crash_log
from sdk_runtime_guard import annotate_topon_load_mode, verify_topon_load_mode_owner
from automation_adaptation import detection_field_issue, detect_aggregation_with_one_retry
from tests.test_new_log_runtime_issues import event, manual, rejection, timeout, UNIT
from permission_recovery import permission_owner

PACKAGE = 'com.example.target'


@pytest.mark.parametrize('body', [
    f'Load /data/app/{PACKAGE}/lib/arm64/libverbanr.so using ns: ok',
    f'Load /data/app/{PACKAGE}/libANR.so: ok',
    f'{PACKAGE} configured ANR observer successfully',
])
def test_library_and_incidental_anr_names_are_not_system_anr(body):
    result = classify_crash_log('10-29 14:13:11.926 29816 29816 D nativeloader: '+body, PACKAGE)
    assert not result['crashed'] and result['rule_id'] == '' and result['crash_type'] == ''


@pytest.mark.parametrize('line', [
    f'I am_anr: [0,1234,{PACKAGE},123,Input dispatching timed out]',
    f'E ActivityManager: ANR in {PACKAGE} (pid 1234)',
    f'E ActivityManager: Application Not Responding: {PACKAGE}',
    f'W InputDispatcher: {PACKAGE}/.MainActivity is not responding: input dispatching timed out',
])
def test_authoritative_target_anr_is_still_detected(line):
    result = classify_crash_log(line, PACKAGE)
    assert result['rule_id'] == 'ANR' and result['crash_type'] == 'ANR'
    assert not result['crashed']  # ANR is recorded separately from a fatal crash.


@pytest.mark.parametrize('line', [
    f'E ActivityManager: ANR in {PACKAGE}.other (pid 1234)',
    f'I am_anr: [0,1234,{PACKAGE}.other,123,Input dispatching timed out]',
    f'E SomeSdk: ANR in {PACKAGE}',
])
def test_other_subject_or_untrusted_tag_cannot_create_target_anr(line):
    assert classify_crash_log(line, PACKAGE)['rule_id'] == ''


def fields():
    return {'最终判断':'TopOn聚合（自动化检测确认）', '插屏聚合id':UNIT,
            '_detector_package':PACKAGE, '_detector_pid':'1234', '归因平台':'Adjust',
            '初始Activity':PACKAGE+'.MainActivity'}


def owner_runner(package=PACKAGE, pid='1234', rc=0):
    return Mock(side_effect=lambda args: SimpleNamespace(returncode=rc, stdout=(
        'package:'+package+' uid:10001\n' if 'packages' in args else pid)))


def test_rejected_call_without_request_failure_only_warns_and_does_not_query_device():
    f = annotate_topon_load_mode(fields(), [event(),manual(),rejection()], '1234')
    run = owner_runner()
    verify_topon_load_mode_owner(f, '10001', run)
    assert f['_topon_load_mode'][0]['status'] == 'rejected_call_pending_result'
    assert '结果仍待确认' in f['TopOn加载方式']
    assert (detection_field_issue(f) or ('',))[0] != 'DETECTION_SDK_ENVIRONMENT_REVIEW'
    run.assert_not_called()


def test_complete_current_failure_stops_before_restart_or_backend_submission():
    f = annotate_topon_load_mode(fields(), [event(),manual(),rejection(),timeout()], '1234')
    verify_topon_load_mode_owner(f, '10001', owner_runner())
    assert detection_field_issue(f)[0] == 'DETECTION_SDK_ENVIRONMENT_REVIEW'
    extract, restart = Mock(), Mock()
    result = detect_aggregation_with_one_retry(PACKAGE, extract, first_fields=f, restart_app=restart)
    assert result['code'] == 'DETECTION_SDK_ENVIRONMENT_REVIEW' and not result['ok']
    extract.assert_not_called(); restart.assert_not_called()
    assert f['插屏聚合id'] == UNIT


@pytest.mark.parametrize('run', [owner_runner(pid='4321'),owner_runner(pid='1234 4321'),
    owner_runner(package='com.other'),owner_runner(rc=1),
    Mock(return_value=SimpleNamespace(returncode=0,stdout=f'package:{PACKAGE} uid:10001\npackage:com.other uid:10001')),
    Mock(side_effect=subprocess.TimeoutExpired('adb',1))])
def test_stale_ambiguous_or_unreadable_device_cannot_enable_preflight_block(run):
    f = annotate_topon_load_mode(fields(), [event(),manual(),rejection(),timeout()], '1234')
    verify_topon_load_mode_owner(f, '10001', run)
    assert (detection_field_issue(f) or ('',))[0] != 'DETECTION_SDK_ENVIRONMENT_REVIEW'


@pytest.mark.parametrize('updates', [{'插屏聚合id':'nOtherUnit'},{'_detector_package':'com.other'},
    {'最终判断':'MAX聚合'},{'_aggregation_evidence_conflict':'mixed'}])
def test_changed_fields_invalidate_previously_verified_mode_failure(updates):
    f = annotate_topon_load_mode(fields(), [event(),manual(),rejection(),timeout()], '1234')
    verify_topon_load_mode_owner(f, '10001', owner_runner())
    f.update(updates)
    assert (detection_field_issue(f) or ('',))[0] != 'DETECTION_SDK_ENVIRONMENT_REVIEW'


def test_new_request_and_success_clear_previous_failed_call():
    for ending in ([event(at=51,session='new'),manual(at=51.01),rejection(at=51.02)],
                   [event('load_success',at=51)]):
        f=annotate_topon_load_mode(fields(),[event(),manual(),rejection(),timeout(),*ending],'1234')
        assert all(r['status'] != 'confirmed_failed_call' for r in f.get('_topon_load_mode',[]))
        assert not f.get('_topon_load_mode_current_verified')


def test_wrong_pid_primary_and_apk_presence_cannot_produce_mode_evidence():
    for f,pid in [(fields(),'4321'),({**fields(),'最终判断':'MAX聚合'},'1234')]:
        annotate_topon_load_mode(f,[event(),manual(),rejection(),timeout()],pid)
        assert '_topon_load_mode' not in f
    f=annotate_topon_load_mode(fields(),['TUInterstitialAutoAd.init; auto_load class present'],'1234')
    assert '_topon_load_mode' not in f


def dump(package=PACKAGE,uid='10001',token='abc',controller='com.android.permissioncontroller'):
    comp=controller+'/com.android.permissioncontroller.permission.ui.GrantPermissionsActivity'
    return (f'  topResumedActivity=ActivityRecord{{{token} u0 {comp} t22}}\n'
            f'    * Hist #0: ActivityRecord{{{token} u0 {comp} t22}}\n'
            f'      launchedFromUid={uid} launchedFromPackage={package} launchedFromFeature=null\n')


@pytest.mark.parametrize('controller',['com.android.permissioncontroller','com.google.android.permissioncontroller'])
def test_permission_owner_requires_same_resumed_activity_caller(controller):
    assert permission_owner(dump(controller=controller),PACKAGE,'10001') == {
        'activity_token':'abc','package':PACKAGE,'uid':'10001'}


@pytest.mark.parametrize('text', [dump(package='com.other'),dump(uid='10002'),
    dump().replace('* Hist #0: ActivityRecord{abc','* Hist #0: ActivityRecord{other'),
    dump().replace('topResumedActivity','lastResumedActivity'),
    dump()+dump(token='def'),
    dump(package='com.other')+'    * Hist #1: ActivityRecord{def u0 com.example/.Main}\n'
        f'      launchedFromUid=10001 launchedFromPackage={PACKAGE}\n'])
def test_unrelated_ambiguous_or_unfocused_permission_owner_is_not_authorization(text):
    assert permission_owner(text,PACKAGE,'10001') is None


def test_permission_retry_rechecks_owner_and_never_taps_after_owner_change(monkeypatch):
    import adb_pusher as adb
    run=Mock(side_effect=[SimpleNamespace(returncode=0,stdout=dump()),
                         SimpleNamespace(returncode=0,stdout=dump(token='new'))])
    monkeypatch.setattr(adb,'_run_adb',run)
    monkeypatch.setattr(adb,'collect_device_ui_nodes',Mock(return_value=[]))
    monkeypatch.setattr(adb,'dismiss_notification_permission_dialog',tap:=Mock())
    result=adb.retry_owned_notification_permission(PACKAGE,'10001')
    assert result['code']=='PERMISSION_OWNER_CHANGED'
    tap.assert_not_called()


def test_verified_permission_retry_uses_only_existing_notification_action(monkeypatch):
    import adb_pusher as adb
    monkeypatch.setattr(adb,'_run_adb',Mock(return_value=SimpleNamespace(returncode=0,stdout=dump())))
    monkeypatch.setattr(adb,'collect_device_ui_nodes',Mock(return_value=[{'text':'example'}]))
    monkeypatch.setattr(adb,'dismiss_notification_permission_dialog',tap:=Mock(return_value={'dismissed':True}))
    assert adb.retry_owned_notification_permission(PACKAGE,'10001')['owner_verified']
    tap.assert_called_once_with([{'text':'example'}])


def test_permission_retry_read_timeout_never_attempts_action(monkeypatch):
    import adb_pusher as adb
    monkeypatch.setattr(adb,'_run_adb',Mock(side_effect=subprocess.TimeoutExpired('adb',2)))
    monkeypatch.setattr(adb,'collect_device_ui_nodes',nodes:=Mock())
    assert adb.retry_owned_notification_permission(PACKAGE,'10001')['code']=='PERMISSION_RECOVERY_READ_FAILED'
    nodes.assert_not_called()


def test_permission_recovery_deadline_includes_ui_read_and_owner_recheck(monkeypatch):
    import automation_timing as timing
    import adb_pusher as adb
    now=[0]
    timer=timing.ElapsedBudget(8,clock=lambda:now[0],wall_clock=lambda:now[0])
    monkeypatch.setattr(timing,'ElapsedBudget',lambda seconds:timer)
    def run(args,timeout):
        timing.operation_timeout(timeout)
        return SimpleNamespace(returncode=0,stdout=dump())
    def slow_ui():
        now[0]=9
        return []
    monkeypatch.setattr(adb,'_run_adb',run)
    monkeypatch.setattr(adb,'collect_device_ui_nodes',slow_ui)
    monkeypatch.setattr(adb,'dismiss_notification_permission_dialog',tap:=Mock())
    assert adb.retry_owned_notification_permission(PACKAGE,'10001')['code']=='PERMISSION_RECOVERY_READ_FAILED'
    tap.assert_not_called()


def test_owned_media_permission_is_not_automatically_denied(monkeypatch):
    import adb_pusher as adb
    monkeypatch.setattr(adb,'_run_adb',Mock(return_value=SimpleNamespace(returncode=0,stdout=dump())))
    monkeypatch.setattr(adb,'collect_device_ui_nodes',Mock(return_value=[
        {'text':'Allow app to access photos and videos?','enabled':True},
        {'text':"Don't allow",'resource_id':'com.android.permissioncontroller:id/permission_deny_button',
         'enabled':True,'bounds':(0,0,100,100)}]))
    monkeypatch.setattr(adb,'_tap_ui_node',tap:=Mock())
    assert adb.retry_owned_notification_permission(PACKAGE,'10001')['code']=='NO_NOTIFICATION_PERMISSION_DIALOG'
    tap.assert_not_called()


@pytest.mark.parametrize('when',['before_read','during_owner_read','during_ui','during_owner_recheck'])
def test_stop_during_permission_recovery_never_taps(monkeypatch,when):
    import adb_pusher as adb
    stopped=threading.Event()
    calls=[]
    if when=='before_read':
        stopped.set()
    def run(args,timeout):
        calls.append(args)
        if when=='during_owner_read' and len(calls)==1:
            stopped.set()
        if when=='during_owner_recheck' and len(calls)==2:
            stopped.set()
        return SimpleNamespace(returncode=0,stdout=dump())
    def ui():
        assert when!='during_owner_read'
        if when=='during_ui':
            stopped.set()
        return []
    monkeypatch.setattr(adb,'_run_adb',run)
    monkeypatch.setattr(adb,'collect_device_ui_nodes',ui)
    monkeypatch.setattr(adb,'dismiss_notification_permission_dialog',tap:=Mock())
    assert adb.retry_owned_notification_permission(PACKAGE,'10001',stop_event=stopped)['code']=='PERMISSION_RECOVERY_CANCELLED'
    tap.assert_not_called()
    if when=='before_read':
        assert not calls


def test_permission_read_failure_records_stage_without_exporting_raw_error(monkeypatch):
    import adb_pusher as adb
    monkeypatch.setattr(adb, '_run_adb', Mock(return_value=SimpleNamespace(
        returncode=0, stdout=dump())))
    monkeypatch.setattr(adb, 'collect_device_ui_nodes', Mock(side_effect=OSError('private detail')))
    result = adb.retry_owned_notification_permission(PACKAGE, '10001')
    assert result['code'] == 'PERMISSION_RECOVERY_READ_FAILED'
    assert result['stage'] == 'ui_snapshot'
    assert result['error_type'] == 'OSError'
    assert 'private detail' not in str(result)


def test_snapshot_does_not_export_unit_session_or_raw_error():
    from automation_diagnostics import field_snapshot
    f=annotate_topon_load_mode(fields(),[event(),manual(),rejection(),timeout()],'1234')
    snap=field_snapshot(f)
    assert snap['topon_load_mode']=={'confirmed_failed_call':1}
    assert UNIT not in json.dumps(snap) and 'session_id' not in json.dumps(snap)
