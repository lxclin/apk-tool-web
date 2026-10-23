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
    assert guard.finished
    app._automation_run_command_with_retry_sync.assert_not_called()
    assert not guard.due(60, has_evidence=False)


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
    assert guard.finished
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
