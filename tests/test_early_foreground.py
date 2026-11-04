import threading
from unittest.mock import MagicMock

import pytest

from foreground_state import EarlyForegroundGuard
from gui import APKToolApp


def check(package='com.android.vending', status='other_foreground'):
    return {'confirmed': status == 'target_foreground', 'status': status,
            'samples': [{'status': status, 'package': package}] * 2}


def app_for(monkeypatch, results):
    app = object.__new__(APKToolApp)
    app._automation_stop_event = threading.Event()
    app._automation_report_event = MagicMock()
    app._automation_log = MagicMock()
    app._safe_after = lambda _delay, fn, *args: fn(*args)
    app._automation_run_command_with_retry_sync = MagicMock()
    probe = MagicMock(side_effect=results)
    monkeypatch.setattr('gui.probe_foreground_state', probe)
    monkeypatch.setattr('gui.get_adb_path', lambda: 'adb')
    return app, probe


def test_early_check_skips_startup_and_known_mediation(monkeypatch):
    app, probe = app_for(monkeypatch, [])
    guard = EarlyForegroundGuard()
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, 14) is None
    for fields in ({'最终判断': 'AdMob聚合'}, {'插屏聚合id': 'inter-1'}):
        assert app._automation_check_early_foreground_sync('com.demo', fields, guard, 30) is None
    probe.assert_not_called()


def test_stalled_play_page_reopens_once_then_preserves_fields_for_review(monkeypatch):
    app, probe = app_for(monkeypatch, [check(), check()])
    guard = EarlyForegroundGuard()
    fields = {'归因平台': 'Adjust', '完整日志': 'partial log'}
    assert app._automation_check_early_foreground_sync('com.demo', fields, guard, 15) is None
    app._automation_run_command_with_retry_sync.assert_called_once()
    kwargs = app._automation_run_command_with_retry_sync.call_args.kwargs
    assert kwargs['attempts'] == 1 and kwargs['timeout'] == 8
    assert not guard.due(22, has_evidence=False)
    result = app._automation_check_early_foreground_sync('com.demo', fields, guard, guard.next_check)
    assert result['ok'] is False
    assert result['_runtime_code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert result['_foreground_review_required']['status'] == 'other_foreground'
    assert result['归因平台'] == 'Adjust' and fields == {'归因平台': 'Adjust', '完整日志': 'partial log'}
    assert probe.call_count == 2
    app._automation_run_command_with_retry_sync.assert_called_once()
    assert guard.finished


@pytest.mark.parametrize('state', ['target_foreground', 'focus_changed', 'focus_unavailable', 'focus_ambiguous'])
def test_uncertain_or_target_focus_does_not_end_detection_early(monkeypatch, state):
    app, probe = app_for(monkeypatch, [check(status=state)])
    guard = EarlyForegroundGuard()
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, 15) is None
    assert not guard.finished
    app._automation_run_command_with_retry_sync.assert_not_called()
    assert not guard.due(29, has_evidence=False)
    assert guard.due(30, has_evidence=False)


def test_different_foreign_packages_are_not_stable_evidence(monkeypatch):
    unstable = check()
    unstable['samples'] = [{'status': 'other_foreground', 'package': 'com.android.vending'},
                           {'status': 'other_foreground', 'package': 'com.android.launcher'}]
    app, _ = app_for(monkeypatch, [unstable])
    assert app._automation_check_early_foreground_sync('com.demo', {}, EarlyForegroundGuard(), 15) is None
    app._automation_run_command_with_retry_sync.assert_not_called()


def test_success_after_reopen_resumes_detection(monkeypatch):
    app, probe = app_for(monkeypatch, [check(), check('com.demo', 'target_foreground')])
    guard = EarlyForegroundGuard()
    app._automation_check_early_foreground_sync('com.demo', {}, guard, 15)
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, guard.next_check) is None
    assert not guard.finished
    assert probe.call_count == 2


def test_recovered_parameters_skip_second_probe(monkeypatch):
    app, probe = app_for(monkeypatch, [check()])
    guard = EarlyForegroundGuard()
    app._automation_check_early_foreground_sync('com.demo', {}, guard, 15)
    assert app._automation_check_early_foreground_sync('com.demo', {'最终判断': 'MAX聚合'}, guard, 40) is None
    assert probe.call_count == 1


def test_cancellation_during_probe_never_reopens(monkeypatch):
    app, probe = app_for(monkeypatch, [check(status='cancelled')])
    with pytest.raises(RuntimeError, match='用户已停止'):
        app._automation_check_early_foreground_sync('com.demo', {}, EarlyForegroundGuard(), 15)
    app._automation_run_command_with_retry_sync.assert_not_called()


def test_reopen_failure_still_requires_second_focus_check(monkeypatch):
    app, probe = app_for(monkeypatch, [check(), check()])
    app._automation_run_command_with_retry_sync.side_effect = RuntimeError('launch timeout')
    guard = EarlyForegroundGuard()
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, 15) is None
    result = app._automation_check_early_foreground_sync('com.demo', {}, guard, guard.next_check)
    assert result['_runtime_code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert probe.call_count == 2


def test_early_review_bypasses_detection_restart_and_business_submission(monkeypatch):
    from automation_adaptation import (detect_aggregation_with_one_retry,
        build_aggregation_assessment, is_suspected_white_package, reconcile_detection_result)
    app, _ = app_for(monkeypatch, [check(), check()])
    guard = EarlyForegroundGuard()
    app._automation_check_early_foreground_sync('com.demo', {}, guard, 15)
    fields = app._automation_check_early_foreground_sync('com.demo', {}, guard, guard.next_check)
    restart, extract = MagicMock(), MagicMock()
    result = detect_aggregation_with_one_retry('com.demo', extract,
                                               first_fields=fields, restart_app=restart)
    assert result['code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert result['attempts'] == 1
    restart.assert_not_called()
    extract.assert_not_called()
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert not is_suspected_white_package(fields)
    assert reconcile_detection_result(result)['code'] == 'APP_FOREGROUND_NOT_CONFIRMED'


def test_verified_notification_recovery_continues_detection_without_reopen(monkeypatch):
    app, probe = app_for(monkeypatch, [check('com.android.permissioncontroller'),
                                      check('com.demo', 'target_foreground')])
    app._cached_uid = '10001'
    recovery = MagicMock(return_value={'dismissed': True, 'owner_verified': True})
    monkeypatch.setattr('adb_pusher.retry_owned_notification_permission', recovery)
    guard = EarlyForegroundGuard()
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, 15) is None
    recovery.assert_called_once_with('com.demo', '10001', stop_event=app._automation_stop_event)
    assert probe.call_count == 2 and guard.permission_recovery_attempted and not guard.finished
    app._automation_run_command_with_retry_sync.assert_not_called()


def test_persistent_permission_recovery_is_bounded_once_and_never_called_crash(monkeypatch):
    app, probe = app_for(monkeypatch, [check('com.google.android.permissioncontroller')]*2)
    app._cached_uid = '10001'
    app._automation_enrich_launch_failure_sync = lambda result: result
    recovery = MagicMock(return_value={'dismissed': False, 'code': 'PERMISSION_OWNER_UNVERIFIED'})
    monkeypatch.setattr('adb_pusher.retry_owned_notification_permission', recovery)
    guard = EarlyForegroundGuard()
    result = app._automation_check_early_foreground_sync('com.demo', {}, guard, 15)
    assert result['_runtime_code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert '不能据此判定闪退' in result['error']
    assert guard.finished and guard.permission_recovery_attempted
    assert app._automation_check_early_foreground_sync('com.demo', {}, guard, 45) is None
    recovery.assert_called_once()
    assert probe.call_count == 2
    app._automation_run_command_with_retry_sync.assert_not_called()


def test_cancellation_after_permission_recovery_does_not_probe_or_submit(monkeypatch):
    app, probe = app_for(monkeypatch, [check('com.android.permissioncontroller')])
    def recover(*args, **kwargs):
        app._automation_stop_event.set()
        return {'dismissed': False}
    monkeypatch.setattr('adb_pusher.retry_owned_notification_permission', recover)
    with pytest.raises(RuntimeError, match='用户已停止'):
        app._automation_check_early_foreground_sync('com.demo', {}, EarlyForegroundGuard(), 15)
    assert probe.call_count == 1


def stolen_foreground(package='com.sqh.market', pids=(8649,)):
    return {'confirmed': False, 'status': 'other_foreground', 'samples': [
        {'status': 'other_foreground', 'source': 'activity', 'package': package,
         'activity': '.scripts.maintenance.AppMaintenanceDemoActivity',
         'pids': list(pids), 'process_state': 'running' if pids else 'not_observed'},
    ] * 2}


def test_restore_foreground_keeps_detection_after_a_third_party_steal(monkeypatch):
    app, probe = app_for(monkeypatch, [
        {'confirmed': True, 'status': 'target_foreground', 'samples': [
            {'status': 'target_foreground', 'source': 'activity', 'package': 'com.demo',
             'pids': [8649], 'process_state': 'running'}]},
    ])
    check = app._automation_restore_foreground_sync('com.demo', stolen_foreground())
    assert check['confirmed']
    app._automation_run_command_with_retry_sync.assert_called_once()
    args = app._automation_run_command_with_retry_sync.call_args.args[0]
    assert 'monkey' in args and 'force-stop' not in args and 'clear' not in ' '.join(args)
    event = app._automation_report_event.call_args
    assert event.args[0] == 'foreground_recovery'
    assert event.kwargs['details']['status'] == 'recovered'
    assert event.kwargs['details']['occupier'] == 'com.sqh.market'


def test_restore_foreground_gives_up_and_leaves_the_review_path(monkeypatch):
    app, probe = app_for(monkeypatch, [stolen_foreground(), stolen_foreground()])
    check = app._automation_restore_foreground_sync('com.demo', stolen_foreground())
    assert not check['confirmed']
    assert app._automation_run_command_with_retry_sync.call_count == 2
    assert [c.kwargs['details']['status'] for c in app._automation_report_event.call_args_list] == ['retry', 'retry']


def test_restore_foreground_does_nothing_when_the_process_is_gone(monkeypatch):
    app, probe = app_for(monkeypatch, [])
    check = app._automation_restore_foreground_sync('com.demo', stolen_foreground(pids=()))
    assert not check['confirmed']
    app._automation_run_command_with_retry_sync.assert_not_called()
    probe.assert_not_called()
