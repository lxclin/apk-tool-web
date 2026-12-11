from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import subprocess
import threading

import pytest

from launch_diagnostics import (collect_launch_failure_diagnostics, scoped_system_records,
                                summarize_launch_attempt, format_launch_diagnostics)

PACKAGE = 'com.example.game'
NOW = 1792128000.0


def entry(message, *, tag='ActivityTaskManager', pid=100, when=NOW-5, level='E'):
    return f'{when:.3f} {pid} {pid} {level} {tag}: {message}'


def fake_runner(logs='', *, state='device', pids='', launcher=None, clock_output=None):
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs['timeout']))
        assert 0 < kwargs['timeout'] <= 2.5
        if args[-1] == 'get-serialno':
            out, code = 'original-device', 0
        elif args[-1] == 'get-state':
            out, code = state, 0 if state == 'device' else 1
        elif 'date' in args:
            out, code = clock_output if clock_output is not None else str(int(NOW)), 0
        elif 'logcat' in args:
            out, code = logs, 0
        elif 'pidof' in args:
            out, code = pids, 0 if pids else 1
        elif 'resolve-activity' in args:
            out, code = launcher if launcher is not None else PACKAGE+'/.HomeActivity', 0
        elif 'path' in args:
            out, code = 'package:/data/app/target/base.apk', 0
        elif 'window' in args:
            out, code = 'mCurrentFocus=Window{abc u0 com.android.permissioncontroller/.GrantPermissionsActivity}', 0
        else:
            raise AssertionError(args)
        return SimpleNamespace(returncode=code, stdout=out, stderr='')
    return run, calls


def collect(run, **kwargs):
    return collect_launch_failure_diagnostics('adb', PACKAGE, started_at=NOW-20,
        runner=run, wall_clock=lambda: NOW, **kwargs)


def test_failed_launch_collects_target_system_events_and_resolved_entry():
    logs = '\n'.join([
        entry('Permission Denial: starting Intent { cmp=com.example.game/.HomeActivity dat=https://host/?access_token=private-secret } not exported'),
        entry('Permission Denial: starting Intent { cmp=com.other/.Main }'),
        entry('Permission Denial: starting Intent { cmp=com.example.game.evil/.Main }'),
        entry('Permission Denial: starting Intent { cmp=com.example.game/.HomeActivity }', when=NOW-50),
    ])
    run, calls = fake_runner(logs)
    result = collect(run)
    assert result['reason_code'] == 'PERMISSION_DENIED'
    assert result['resolved_launchers'] == [PACKAGE+'/.HomeActivity']
    assert result['process_state'] == 'not_observed'
    assert result['foreground']['package'] == 'com.android.permissioncontroller'
    assert result['time_verified']
    assert result['time_window']['scope'] == 'current_launch'
    assert len(result['system_events']) == 1
    serialized = json.dumps(result)
    assert 'private-secret' not in serialized and 'com.other' not in serialized and 'evil' not in serialized
    assert all(args[:3] == ['adb', '-s', 'original-device'] for args, _ in calls[1:])
    assert not any('monkey' in args or 'force-stop' in args or 'tap' in args for args, _ in calls)


def test_unrelated_intent_extras_and_urls_cannot_claim_target_ownership():
    logs = '\n'.join([
        entry('Permission Denial: Intent { cmp=com.other/.Home extras={note=cmp=com.example.game/.Home}}'),
        entry('Permission Denial: Intent { dat=https://host/?cmp=com.example.game/.Home }'),
    ])
    run, _ = fake_runner(logs)
    result = collect(run)
    assert result['system_events'] == []
    assert result['reason_code'] == 'SYSTEM_DIALOG_FOREGROUND'


def test_running_target_can_still_be_blocked_by_permission_activity():
    run, _ = fake_runner(pids='77')
    result = collect(run)
    assert result['process_state'] == 'running'
    assert result['reason_code'] == 'SYSTEM_DIALOG_FOREGROUND'


@pytest.mark.parametrize('tag,message', [
    ('am_crash', '[0,42,com.example.game,123,java.lang.RuntimeException,failed]'),
    ('AndroidRuntime', 'FATAL EXCEPTION: main\n'+entry('Process: com.example.game, PID: 42', tag='AndroidRuntime', pid=42)),
])
def test_current_owned_crash_can_be_confirmed(tag, message):
    logs = entry(message, tag=tag, pid=42)
    run, _ = fake_runner(logs)
    result = collect(run)
    assert result['reason_code'] == 'TARGET_CRASH_CONFIRMED'
    assert result['crash_evidence']['crashed']


@pytest.mark.parametrize('logs', [
    entry('[0,42,com.example.game.evil,123,exception]', tag='am_crash'),
    entry('[0,42,com.example.game,123,exception]', tag='am_crash', when=NOW-100),
    entry('FATAL EXCEPTION: main', tag='AndroidRuntime', pid=99) + '\n' +
        entry('Process: com.example.game, PID: 42', tag='AndroidRuntime', pid=99),
    entry('FATAL EXCEPTION: main', tag='AndroidRuntime', pid=42) + '\n' +
        entry('RuntimeException: copied Process: com.example.game, PID: 42', tag='AndroidRuntime', pid=42),
])
def test_stale_other_package_or_mismatched_pid_never_confirms_crash(logs):
    run, _ = fake_runner(logs)
    result = collect(run)
    assert not result.get('crash_evidence', {}).get('crashed')
    assert result['reason_code'] != 'TARGET_CRASH_CONFIRMED'


def test_missing_launch_time_keeps_crash_as_unverified_clue():
    raw = entry('[0,42,com.example.game,123,exception]', tag='am_crash')
    run, _ = fake_runner(raw)
    result = collect_launch_failure_diagnostics('adb', PACKAGE, runner=run, wall_clock=lambda: NOW)
    assert not result['time_verified']
    assert result['system_events']
    assert not result.get('crash_evidence', {}).get('crashed')


def test_device_clock_offset_does_not_hide_current_events():
    device_now = NOW + 10000
    run, _ = fake_runner(entry('[0,42,com.example.game,123,exception]', tag='am_crash', when=device_now-5),
                         clock_output=str(int(device_now)))
    result = collect(run)
    assert result['crash_evidence']['crashed']


def test_start_then_exit_is_not_a_crash_and_running_process_wins():
    logs = '\n'.join([
        entry('[0,42,10123,com.example.game,activity,com.example.game/.Home]', tag='am_proc_start', when=NOW-10),
        entry('[0,42,com.example.game,1,2]', tag='am_proc_died'),
    ])
    run, _ = fake_runner(logs)
    result = collect(run)
    assert result['reason_code'] == 'PROCESS_EXIT_WITHOUT_CRASH'
    assert not result.get('crash_evidence', {}).get('crashed')
    run, _ = fake_runner(logs + '\n' + entry('[0,42,com.example.game,123,exception]', tag='am_crash'), pids='77')
    assert collect(run)['reason_code'] == 'PROCESS_NOW_RUNNING'


@pytest.mark.parametrize('state,code', [('offline','ADB_OFFLINE'),('unauthorized','ADB_UNAUTHORIZED')])
def test_unavailable_original_device_does_not_query_a_different_device(state, code):
    run, calls = fake_runner(state=state)
    result = collect(run, device_serial='original-device')
    assert result['device_code'] == code
    assert len(calls) == 1
    assert calls[0][0] == ['adb', '-s', 'original-device', 'get-state']


def test_total_budget_and_cancellation_are_bounded():
    elapsed = [0.0]
    calls = []
    def slow(args, **kwargs):
        assert 0 < kwargs['timeout'] <= 10-elapsed[0]
        elapsed[0] += kwargs['timeout']
        calls.append(args)
        if args[-1] == 'get-state':
            return SimpleNamespace(returncode=0, stdout='device', stderr='')
        if 'date' in args:
            return SimpleNamespace(returncode=0, stdout=str(NOW), stderr='')
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    result = collect_launch_failure_diagnostics('adb', PACKAGE, started_at=NOW-20,
        device_serial='original-device', runner=slow, clock=lambda: elapsed[0], wall_clock=lambda: NOW)
    assert result['timing']['elapsed_seconds'] <= 10
    stop = threading.Event(); stop.set()
    runner = Mock()
    result = collect_launch_failure_diagnostics('adb', PACKAGE, stop_event=stop, runner=runner)
    assert result['status'] == 'cancelled'
    runner.assert_not_called()


def test_command_summary_records_exit_and_redacts_secrets():
    result = summarize_launch_attempt('命令失败 (exit=1)：\nError: Permission Denial password=secret-value\nhttps://host/?token=hidden',
                                     started_at=NOW-10, ended_at=NOW, error=True)
    assert result['returncode'] == 1
    assert result['findings'] == ['PERMISSION_DENIED']
    assert 'secret-value' not in json.dumps(result)
    assert 'hidden' not in json.dumps(result)


def app():
    from gui import APKToolApp
    a = object.__new__(APKToolApp)
    a._automation_current_package_name = lambda: PACKAGE
    a._automation_report_path = 'run.json'
    a._automation_launch_started_at = NOW-20
    a._automation_stop_event = threading.Event()
    a._automation_report_event = Mock()
    a._automation_finish_report = Mock()
    a._automation_comment_review = Mock()
    a._automation_set_status = Mock()
    a._automation_log = Mock()
    a._safe_after = lambda _delay, callback, *args: callback(*args)
    return a


def failure():
    return {'ok': False, 'code': 'APP_LAUNCH_NOT_CONFIRMED', 'message': '未观察到目标进程',
            'fields': {'插屏聚合id': 'existing-id'}}


def test_gui_collects_once_and_preserves_existing_fields():
    a = app()
    run, _ = fake_runner()
    details = collect(run)
    with patch('gui.collect_launch_failure_diagnostics', return_value=details) as probe:
        first = a._automation_enrich_launch_failure_sync(failure())
        second = a._automation_enrich_launch_failure_sync(failure())
    probe.assert_called_once()
    assert first['fields']['插屏聚合id'] == second['fields']['插屏聚合id'] == 'existing-id'
    assert first['fields']['_launch_diagnostics'] == details
    assert '解析入口' in first['message']


@pytest.mark.parametrize('result', [{'ok': True, 'code': 'AGGREGATION_TYPE_DETECTED'},
                                  {'ok': False, 'code': 'AGGREGATION_TYPE_EMPTY'}])
def test_normal_or_empty_parameter_results_do_not_probe(result):
    a = app()
    with patch('gui.collect_launch_failure_diagnostics') as probe:
        assert a._automation_enrich_launch_failure_sync(result) == result
    probe.assert_not_called()


def test_gui_offline_device_stops_without_business_comment_or_backend_write():
    a = app()
    a._automation_comment_failure = Mock()
    a._automation_submit_backend_sync = Mock()
    a._automation_comment_review = Mock()
    with patch('gui.collect_launch_failure_diagnostics', return_value={
        'status': 'device_unavailable', 'device_code': 'ADB_OFFLINE'}):
        result = a._automation_enrich_launch_failure_sync(failure())
    assert result['code'] == 'ADB_OFFLINE'
    assert a._automation_handle_launch_device_failure_sync(result)
    assert a._automation_stop_event.is_set()
    a._automation_finish_report.assert_called_once()
    a._automation_comment_failure.assert_not_called()
    a._automation_submit_backend_sync.assert_not_called()


@pytest.mark.parametrize('verified,running,expected', [(True,False,'APP_CRASHED'),
                                                     (False,False,'APP_LAUNCH_NOT_CONFIRMED'),
                                                     (True,True,'APP_LAUNCH_NOT_CONFIRMED')])
def test_gui_crash_upgrade_requires_current_time_scope_and_no_running_process(verified,running,expected):
    a = app()
    details = {'time_verified': verified, 'process_state': 'running' if running else 'not_observed',
               'crash_evidence': {'crashed': True, 'rule_id': 'JAVA_UNKNOWN', 'summary': 'target fatal'}}
    with patch('gui.collect_launch_failure_diagnostics', return_value=details):
        result = a._automation_enrich_launch_failure_sync(failure())
    assert result['code'] == expected


def test_gui_unreadable_process_state_cannot_upgrade_to_terminal_crash():
    a = app()
    details = {'time_verified': True, 'process_state': 'unavailable', 'crash_evidence': {'crashed': True}}
    with patch('gui.collect_launch_failure_diagnostics', return_value=details):
        result = a._automation_enrich_launch_failure_sync(failure())
    assert result['code'] == 'APP_LAUNCH_NOT_CONFIRMED'


def test_launch_command_failure_is_retained_for_diagnosis():
    a = app()
    a._automation_run_command_with_retry_sync = Mock(side_effect=RuntimeError('命令失败 (exit=1)：No activities found'))
    with patch('gui.build_open_app_cmd', return_value=['adb', 'shell', 'monkey']):
        with pytest.raises(RuntimeError):
            a._automation_launch_with_record_sync(PACKAGE, '启动应用')
    assert a._automation_launch_attempts[-1]['findings'] == ['NO_LAUNCHER']
    assert a._automation_launch_attempts[-1]['returncode'] == 1


def test_diagnostic_read_failure_cannot_replace_original_startup_result():
    a = app()
    with patch('gui.collect_launch_failure_diagnostics', side_effect=OSError('unavailable')):
        result = a._automation_enrich_launch_failure_sync(failure())
    assert result['code'] == 'APP_LAUNCH_NOT_CONFIRMED'
    assert result['fields']['插屏聚合id'] == 'existing-id'
    assert result['fields']['_launch_diagnostics']['status'] == 'unavailable'


def test_cancelled_launch_diagnostic_uses_existing_worker_stop_path():
    a = app()
    with patch('gui.collect_launch_failure_diagnostics', return_value={'status': 'cancelled'}):
        with pytest.raises(RuntimeError, match='用户已停止'):
            a._automation_enrich_launch_failure_sync(failure())


@pytest.mark.parametrize('offline', [False, True])
def test_batch_launch_diagnostics_reach_correct_failure_path_without_parameter_write(offline):
    from gui import APKToolApp
    a = app()
    a._automation_context_version = 1
    a._automation_save_checkpoint = Mock()
    a._automation_prepare_detection_sync = Mock(return_value={})
    a._automation_apply_manifest_attribution_fallback_sync = lambda result: result
    a._automation_render_fields = Mock()
    a._automation_set_batch_stage = Mock()
    a._automation_is_g99_confirmed_crash = Mock(return_value=False)
    a._automation_batch_device_profile = {}
    a._automation_mark_failed = Mock()
    a._automation_persist_detected_failure_fields_sync = Mock()
    a._automation_comment_failure = Mock()
    a._automation_submit_backend_sync = Mock()
    run, _ = fake_runner(state='offline' if offline else 'device')
    details = collect(run)
    with patch('gui.detect_aggregation_with_one_retry', return_value=failure()), \
         patch('gui.PackageRuntimeMonitor'), \
         patch('gui.collect_launch_failure_diagnostics', return_value=details):
        assert APKToolApp._automation_process_current_task_sync(a) is False
    a._automation_submit_backend_sync.assert_not_called()
    if offline:
        a._automation_comment_failure.assert_not_called()
        a._automation_persist_detected_failure_fields_sync.assert_not_called()
        assert a._automation_stop_event.is_set()
    else:
        a._automation_comment_failure.assert_not_called()
        assert a._automation_comment_review.call_args.args[0] == 'APP_FOREGROUND_NOT_CONFIRMED'
        assert '系统权限弹窗' in a._automation_comment_review.call_args.args[1]
        assert not a._automation_stop_event.is_set()


def test_early_command_failure_survives_as_structured_runtime_fields():
    a = app()
    run, _ = fake_runner()
    with patch('gui.collect_launch_failure_diagnostics', return_value=collect(run)):
        result = a._automation_failed_launch_fields_sync(RuntimeError('命令失败 (exit=1)：No activities found'))
    assert result['_runtime_code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert result['_launch_diagnostics']['resolved_launchers']
    assert result['ok'] is False


def test_structured_report_keeps_diagnostics_when_uid_log_is_empty(tmp_path):
    from automation_report import AutomationReportStore
    from log_transport import build_bundle, decode_bundle
    run, _ = fake_runner()
    details = collect(run)
    store = AutomationReportStore(str(tmp_path/'automation_reports'))
    path = store.begin_task(package_name=PACKAGE)
    store.finish(path, status='failed', result_code='APP_LAUNCH_NOT_CONFIRMED', message='启动未确认',
                 data={'fields': {'_launch_diagnostics': details}})
    bundle = decode_bundle(build_bundle(path, store.directory, client_id='a'*32, client_name='test'))
    assert bundle['report']['fields']['_launch_diagnostics']['resolved_launchers'] == [PACKAGE+'/.HomeActivity']
    assert bundle['log_status'] == 'missing'


def test_force_stop_is_observed_fact_without_inventing_caller_source():
    logs=entry('Force stopping '+PACKAGE+' appid=10001 user=0: from pid 3558',tag='ActivityManager')
    run,_=fake_runner(logs)
    result=collect(run)
    assert result['reason_code']=='SYSTEM_FORCE_STOP'
    assert result['forced_stop']['caller_pid']==3558
    assert '来源未确认' in result['reason']
    assert not result.get('tool_operation_match')
    assert not result.get('crash_evidence',{}).get('crashed')


def test_preparation_stop_cannot_explain_exit_after_a_new_start():
    logs='\n'.join([
        entry('Force stopping '+PACKAGE+' appid=10001 user=0: from pid 50',tag='ActivityManager',when=NOW-15),
        entry('[0,42,10001,'+PACKAGE+',activity]',tag='am_proc_start',when=NOW-10),
        entry('[0,42,'+PACKAGE+',0,0]',tag='am_proc_died',when=NOW-5),
    ])
    run,_=fake_runner(logs)
    result=collect(run)
    assert result['reason_code']=='PROCESS_EXIT_WITHOUT_CRASH'
    assert not result.get('forced_stop')


@pytest.mark.parametrize('tag,message',[
    ('ActivityManager','Force stopping '+PACKAGE+'.other appid=10001 user=0: from pid 50'),
    ('SomeSdk','Force stopping '+PACKAGE+' appid=10001 user=0: from pid 50'),
    ('am_kill','[0,42,'+PACKAGE+':worker,50,stop '+PACKAGE+' due to from pid 50,0]'),
    ('ActivityManager','Killing 42:'+PACKAGE+'/u0a1 (adj 50): low memory'),
])
def test_other_package_child_process_and_generic_kill_do_not_confirm_main_force_stop(tag,message):
    run,_=fake_runner(entry(message,tag=tag))
    assert collect(run)['reason_code']!='SYSTEM_FORCE_STOP'


def test_crash_remains_authoritative_even_with_a_subsequent_cleanup_stop():
    logs='\n'.join([
        entry('[0,42,'+PACKAGE+',123,java.lang.RuntimeException,failed]',tag='am_crash',when=NOW-8),
        entry('Force stopping '+PACKAGE+' appid=10001 user=0: from pid 50',tag='ActivityManager',when=NOW-5),
    ])
    run,_=fake_runner(logs)
    result=collect(run)
    assert result['reason_code']=='TARGET_CRASH_CONFIRMED'
    assert result['crash_evidence']['crashed']


def test_unverified_device_time_does_not_attribute_force_stop():
    run,_=fake_runner(entry('Force stopping '+PACKAGE+' user=0: from pid 50',tag='ActivityManager'),clock_output='not a clock')
    result=collect(run)
    assert not result['time_verified'] and result['reason_code']!='SYSTEM_FORCE_STOP'


def test_matching_tool_audit_is_labelled_as_time_association(monkeypatch):
    import launch_diagnostics
    match={'id':'audit-one','source':'gui.manual_force_stop','reason':'ADB按钮：强制停止',
           'association':'time_window_only'}
    lookup=Mock(return_value=match)
    monkeypatch.setattr(launch_diagnostics,'recent_stop_match',lookup)
    run,_=fake_runner(entry('Force stopping '+PACKAGE+' user=0: from pid 3558',tag='ActivityManager'))
    result=collect(run)
    assert result['reason_code']=='SYSTEM_FORCE_STOP'
    assert result['tool_operation_match']==match
    assert '时间关联，非调用身份确认' in result['reason']
    assert 'gui.manual_force_stop' in format_launch_diagnostics(result)
    lookup.assert_called_once_with(PACKAGE,'original-device',NOW-5,not_before=NOW-20)


def test_later_force_stop_does_not_hide_specific_launch_command_failure():
    logs=entry('Force stopping '+PACKAGE+' user=0: from pid 3558',tag='ActivityManager')
    run,_=fake_runner(logs)
    attempt=summarize_launch_attempt('Error type 3: Activity class does not exist',started_at=NOW-10,ended_at=NOW-9,error=True)
    result=collect(run,attempts=[attempt])
    assert result['reason_code']=='ACTIVITY_NOT_FOUND'
