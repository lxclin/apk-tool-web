"""Bounded launch recovery and failure attribution, without devices or Tk."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
import subprocess
import threading

import pytest

import adb_pusher as adb
from launch_recovery import apply_launch_diagnostics, can_retry_explicit, device_error_code

PACKAGE = 'com.example.game'


def details(**updates):
    base = dict(status='collected', device_state='device', device_serial='original-device', install_state='installed',
                launcher_status='resolved', process_state='not_observed',
                reason_code='UNKNOWN')
    return {**base, **updates}


@pytest.mark.parametrize('message,expected', [
    ('命令失败 (exit=1)：adb: no devices/emulators found', 'ADB_NO_DEVICE'),
    ("adb: device 'original-device' not found", 'ADB_NO_DEVICE'),
    ('error: device offline', 'ADB_OFFLINE'),
    ('adb: device unauthorized', 'ADB_UNAUTHORIZED'),
    ('error: device unauthorized.', 'ADB_UNAUTHORIZED'),
    ('adb: more than one device/emulator', 'ADB_MULTIPLE_DEVICES'),
    ('AdMob: network offline', ''), ('SDK: device offline adapter status', ''),
    ('No Fill: network unavailable', ''), ('HTTP 401 unauthorized', ''),
    ("SDK: device 'adUnit' not found", ''),
])
def test_device_error_matching_is_not_generic_sdk_text(message, expected):
    assert device_error_code(message) == expected


@pytest.mark.parametrize('update', [
    {'device_code': 'ADB_OFFLINE'}, {'install_state': 'not_found'},
    {'device_serial': ''}, {'device_serial': 'offline'},
    {'launcher_status': 'unavailable'}, {'process_state': 'unavailable'},
    {'crash_evidence': {'crashed': True}}, {'status': 'cancelled'},
    {'reason_code': 'PLAY_INSTALL_SOURCE_REVIEW'}, {'reason_code': 'SYSTEM_FORCE_STOP'},
])
def test_uncertain_or_explicit_failure_does_not_authorize_relaunch(update):
    d = details(); d.update(update)
    assert not can_retry_explicit(d)


def test_explicit_retry_requires_installed_package_on_working_device():
    assert can_retry_explicit(details())


@pytest.mark.parametrize('verified,process,pids,expected', [
    (True, 'not_observed', [], 'APP_CRASHED'),
    (False, 'not_observed', [], 'LAUNCH_FAILED'),
    (True, 'unavailable', [], 'LAUNCH_FAILED'),
    (True, 'running', [99], 'LAUNCH_FAILED'),
])
def test_precheck_crash_upgrade_requires_this_launch_and_matching_process(verified, process, pids, expected):
    d = details(time_verified=verified, pids=pids, crash_evidence={'crashed':True,'pid':42})
    d['process_state'] = process
    result = apply_launch_diagnostics({'ok':False,'code':'LAUNCH_FAILED','fields':{}}, d)
    assert result['code'] == expected


def test_launch_device_error_does_not_depend_on_later_diagnostic_read(monkeypatch):
    from gui import APKToolApp
    a = precheck_app(); a._automation_stop_event = threading.Event()
    a._automation_enrich_launch_failure_sync = Mock(side_effect=AssertionError('No extra reads after explicit transport error'))
    result = a._automation_failed_launch_fields_sync(RuntimeError('adb: device offline'))
    assert result['_runtime_code'] == 'ADB_OFFLINE'


def test_precheck_blocker_status_survives_asana_refresh():
    from auto_asana.main import classify_precheck_workflow_stages
    comment = {'resource_subtype':'comment_added','text':'【APK Tool 页面预检：APP_FOREGROUND_NOT_CONFIRMED】\n启动检查时显示Google Play，需人工检查'}
    restored = classify_precheck_workflow_stages([comment])
    assert restored.workflow_status == '启动后停留Google Play'


@pytest.mark.parametrize('focus,reason,text', [
    ('com.android.vending', 'PLAY_STORE_FOREGROUND', 'Google Play'),
    ('com.android.permissioncontroller', 'SYSTEM_DIALOG_FOREGROUND', '系统权限弹窗'),
])
def test_blocker_is_explained_without_claiming_crash_or_erasing_parameters(focus, reason, text):
    original = {'ok': False, 'code': 'APP_LAUNCH_NOT_CONFIRMED', 'message': 'original details',
                'fields': {'插屏聚合id': 'old-id'}}
    d = details(reason_code=reason, foreground={'status': 'other_foreground', 'package': focus})
    result = apply_launch_diagnostics(original, d)
    assert result['code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert text in result['message'] and '人工检查：' in result['message']
    assert result['fields']['插屏聚合id'] == 'old-id'
    assert not original['fields'].get('_runtime_code')
    from automation_adaptation import validate_backend_fields
    assert validate_backend_fields(result['fields'], PACKAGE, allow_missing_af_key=True)


@pytest.fixture
def launch_phone(monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout='device' if args == ['get-state'] else 'Status: ok', stderr='')
    monkeypatch.setattr(adb, '_run_adb', run)
    monkeypatch.setattr(adb, 'is_package_installed', lambda _: True)
    monkeypatch.setattr(adb, 'resolve_app_launcher_components', lambda _: [PACKAGE+'/.MainActivity'])
    return calls


def test_explicit_recovery_never_repeats_monkey(launch_phone):
    result = adb.launch_app_with_fallback(PACKAGE, explicit_only=True)
    assert result['method'] == 'explicit_activity' and result['ok']
    assert launch_phone == [['get-state'], ['shell', 'am', 'start', '-W', '-n', PACKAGE+'/.MainActivity']]


@pytest.mark.parametrize('components', [[], ['com.other/.MainActivity'], [PACKAGE+'/.Main;reboot'],
                                      [PACKAGE+'/.Main\nother-command']])
def test_foreign_missing_or_invalid_launcher_is_not_executed(monkeypatch, launch_phone, components):
    monkeypatch.setattr(adb, 'resolve_app_launcher_components', lambda _: components)
    result = adb.launch_app_with_fallback(PACKAGE, explicit_only=True)
    assert not result['ok'] and launch_phone == [['get-state']]


def test_explicit_recovery_does_not_attempt_multiple_activities(monkeypatch, launch_phone):
    monkeypatch.setattr(adb, 'resolve_app_launcher_components', lambda _: [PACKAGE+'/.A', PACKAGE+'/.B'])
    adb.launch_app_with_fallback(PACKAGE, explicit_only=True)
    assert len(launch_phone) == 2


@pytest.mark.parametrize('state', ['offline', 'unauthorized'])
def test_explicit_recovery_does_not_start_on_unavailable_device(monkeypatch, state):
    run = Mock(return_value=SimpleNamespace(returncode=1, stdout=state, stderr=''))
    monkeypatch.setattr(adb, '_run_adb', run)
    with pytest.raises(RuntimeError, match='adb: device'):
        adb.launch_app_with_fallback(PACKAGE, explicit_only=True)
    assert run.call_count == 1


def precheck_app():
    from gui import APKToolApp
    a = object.__new__(APKToolApp)
    a._safe_after = Mock()
    return a


def test_precheck_second_attempt_changes_launch_method(monkeypatch):
    import gui
    a = precheck_app()
    run = Mock(side_effect=[{'ok': False, 'code': 'APP_FOREGROUND_NOT_CONFIRMED',
                            'launch_diagnostics': details()}, {'ok': True, 'code': 'LAUNCH_OK'}])
    monkeypatch.setattr(gui, 'run_app_launch_precheck', run)
    monkeypatch.setattr(gui.time, 'sleep', lambda _: None)
    result = a._launch_check_after_install_impl({'package_name': PACKAGE, 'install_result': {'ok': True}}, 20)
    assert run.call_count == 2 and run.call_args_list[1].kwargs['explicit_only']
    assert result['launch_result']['recovered_after_retry']


def test_recovery_side_effects_remain_bound_to_diagnosed_phone(monkeypatch):
    import gui
    a = precheck_app()
    a._automation_run_command_with_retry_sync = Mock()
    a._automation_reset_detection_log_window = Mock()
    observed = []
    a._automation_run_command_with_retry_sync.side_effect = lambda *a, **k: observed.append(adb._bound_device_serial.get())
    a._automation_launch_with_record_sync = lambda *a, **k: observed.append(adb._bound_device_serial.get())
    monkeypatch.setattr(gui, 'dismiss_safe_interrupting_dialog', lambda: observed.append(adb._bound_device_serial.get()))
    monkeypatch.setattr(gui, 'clear_logcat_buffer', lambda: observed.append(adb._bound_device_serial.get()))
    with adb.bound_adb_serial('different-phone'):
        a._automation_recover_launch_sync(PACKAGE, details())
        assert adb._bound_device_serial.get() == 'different-phone'
    assert observed == ['original-device'] * 4


def test_precheck_device_failure_stops_before_retry(monkeypatch):
    import gui
    a = precheck_app()
    run = Mock(return_value={'ok': False, 'code': 'ADB_OFFLINE', 'message': 'adb: device offline',
                            'launch_diagnostics': {'device_code': 'ADB_OFFLINE'}})
    monkeypatch.setattr(gui, 'run_app_launch_precheck', run)
    with pytest.raises(RuntimeError, match='设备体检未通过'):
        a._launch_check_after_install_impl({'package_name': PACKAGE, 'install_result': {'ok': True}}, 20)
    run.assert_called_once()


def test_generic_automation_disconnect_stops_queue_without_business_comment():
    from gui import APKToolApp
    a = precheck_app()
    a._automation_stop_event = threading.Event()
    a._automation_set_status = Mock(); a._automation_log = Mock()
    assert a._automation_handle_execution_exception(RuntimeError('adb: no devices/emulators found'))
    assert a._automation_stop_event.is_set() and a._automation_last_result_code == 'ADB_NO_DEVICE'


def test_precheck_disconnect_keeps_task_pending_without_cleanup_or_asana(monkeypatch):
    import gui
    a = precheck_app(); client = Mock()
    cleanup = Mock(); monkeypatch.setattr(gui, 'force_stop_app', cleanup)
    a._automation_log = Mock()
    assert not a._precheck_record_task_exception('row', SimpleNamespace(package_name=PACKAGE),
        RuntimeError('adb: device offline'), client)
    assert a._precheck_cancel_requested
    cleanup.assert_not_called(); assert not client.mock_calls


def test_batch_disconnect_preserves_original_device_reason_in_checkpoint():
    from gui import APKToolApp
    from tests.test_batch_queue import Host, task, plan_for, services
    from batch_queue import run_batch_queue
    tasks = [task('one'), task('two')]
    def fail(_task, _attempt):
        raise RuntimeError('adb: device offline')
    h = Host(tasks, behavior=fail)
    h._automation_handle_execution_exception = lambda exc: APKToolApp._automation_handle_execution_exception(h, exc)
    run_batch_queue(h, plan_for(h, tasks), services(h))
    h._automation_comment_failure.assert_not_called()
    assert h.operation.counts()['completed'] == 0
    assert not any(row[:2] == ('detect', 'two') for row in h.trace)
    saved = h._automation_checkpoint['interruption']
    assert saved['code'] == 'ADB_OFFLINE' and 'device offline' in saved['message']


def test_precheck_failure_collects_diagnostics_before_cleanup(monkeypatch):
    import launch_diagnostics
    calls = []
    monkeypatch.setattr(adb, 'is_package_installed', lambda _: True)
    monkeypatch.setattr(adb, '_run_adb', lambda args, **kw: calls.append(args) or SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(adb, 'launch_app_with_fallback', lambda *a, **k: {'ok': False, 'output': 'No activities found'})
    def collect(*args, **kwargs):
        assert calls == [['shell', 'am', 'force-stop', PACKAGE], ['logcat', '-c']]
        return details(reason_code='PLAY_STORE_FOREGROUND', foreground={'status':'other_foreground','package':'com.android.vending'})
    monkeypatch.setattr(launch_diagnostics, 'collect_launch_failure_diagnostics', collect)
    result = adb.run_app_launch_precheck(PACKAGE)
    assert result['code'] == 'APP_FOREGROUND_NOT_CONFIRMED' and '人工检查' in result['message']
    assert calls[-1] == ['shell', 'am', 'force-stop', PACKAGE]


def test_precheck_diagnostic_resolves_then_binds_original_device(monkeypatch):
    from tests.test_launch_diagnostics import fake_runner
    delegate, _ = fake_runner()
    observed = []
    def run(args, **kwargs):
        observed.append((list(args), adb._bound_device_serial.get()))
        if 'force-stop' in args or args == ['logcat', '-c']:
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        return delegate(['offline-adb', *args], **kwargs)
    monkeypatch.setattr(adb, 'is_package_installed', lambda _: True)
    monkeypatch.setattr(adb, 'get_adb_path', lambda: 'offline-adb')
    monkeypatch.setattr(adb, '_run_adb', run)
    monkeypatch.setattr(adb, 'launch_app_with_fallback', lambda *a, **k: {'ok':False,'output':'not launched'})
    result = adb.run_app_launch_precheck(PACKAGE)
    assert result['launch_diagnostics']['device_serial'] == 'original-device'
    assert any(args == ['get-state'] and serial == 'original-device' for args, serial in observed)
    assert adb._bound_device_serial.get() is None


def test_diagnostic_read_error_keeps_original_failure(monkeypatch):
    import launch_diagnostics
    monkeypatch.setattr(adb, 'is_package_installed', lambda _: True)
    monkeypatch.setattr(adb, '_run_adb', lambda *a, **kw: SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(adb, 'launch_app_with_fallback', lambda *a, **k: {'ok':False,'output':'No activities found'})
    monkeypatch.setattr(launch_diagnostics, 'collect_launch_failure_diagnostics', Mock(side_effect=OSError('read failed')))
    result = adb.run_app_launch_precheck(PACKAGE)
    assert result['code'] == 'LAUNCH_FAILED'
    assert result['launch_diagnostics']['status'] == 'unavailable'


def test_precheck_verified_crash_keeps_code_stack_and_fingerprint(monkeypatch):
    import launch_diagnostics
    monkeypatch.setattr(adb, 'is_package_installed', lambda _: True)
    monkeypatch.setattr(adb, '_run_adb', lambda *a, **kw: SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(adb, 'launch_app_with_fallback', lambda *a, **k: {'ok':False,'output':'launch failed'})
    d = details(time_verified=True, crash_evidence={'crashed':True, 'pid':42,
                'summary':'owned fatal', 'evidence_fingerprint':'example-fingerprint'})
    monkeypatch.setattr(launch_diagnostics, 'collect_launch_failure_diagnostics', lambda *a, **kw:d)
    result = adb.run_app_launch_precheck(PACKAGE)
    assert result['code'] == 'APP_CRASHED' and result['crashed']
    assert result['summary'] == 'owned fatal' and result['evidence_fingerprint'] == 'example-fingerprint'


def test_initial_recovery_preserves_first_process_parameters_as_history_only(monkeypatch):
    import gui
    from tests.test_oct26_confirmed_fixes import detection_app, complete
    f = dict(complete(), _autodetector_report_complete=True, _detector_package=PACKAGE, _detector_pid='123')
    a = detection_app(monkeypatch, f)
    a._automation_reset_detection_log_window = Mock()
    a._automation_extract_logcat_fields = Mock(side_effect=[f, {}])
    a._automation_enrich_launch_failure_sync = lambda result: dict(result, fields=dict(result['fields'], _launch_diagnostics=details()))
    monitor = SimpleNamespace(poll=lambda: {'ok':False, 'code':'APP_LAUNCH_NOT_CONFIRMED', 'message':'not observed'}, reset=Mock())
    monkeypatch.setattr(gui, 'PackageRuntimeMonitor', lambda *a, **k: monitor)
    result = a._automation_prepare_detection_sync()
    assert not result.get('插屏聚合id')
    history = result['_launch_detection_history']
    assert history[0]['parameters']['插屏聚合id'] == f['插屏聚合id']
    assert not result['ok']
    assert a._automation_launch_with_record_sync.call_args.kwargs['explicit']
    assert a._automation_launch_with_record_sync.call_count == 2
    from detection_history import evidence_lines
    assert any('不自动回填' in line for line in evidence_lines(result))
