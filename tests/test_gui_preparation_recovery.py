"""Exercise GUI orchestration with offline diagnostics, without a phone or Tk."""
from unittest.mock import Mock

import pytest

from tests.test_launch_recovery import details
from tests.test_oct26_confirmed_fixes import detection_app


def host(monkeypatch, diagnosis, runtime):
    import gui
    app = detection_app(monkeypatch, {'ok': True, '最终判断': ''}, runtime)
    app._automation_extract_logcat_fields = Mock(return_value={'ok': True, '最终判断': ''})
    app._automation_report_path = ''
    app._automation_launch_started_at = 100
    app._automation_launch_attempts = []
    app._automation_raw_log_archive = None
    monkeypatch.setattr(gui, 'get_adb_path', lambda: 'offline-adb')
    collect = Mock(return_value=diagnosis)
    monkeypatch.setattr(gui, 'collect_launch_failure_diagnostics', collect)
    return app, collect


@pytest.mark.parametrize('updates,expected', [
    ({'device_serial': ''}, 'APP_LAUNCH_NOT_CONFIRMED'),
    ({'install_state': 'not_found'}, 'APP_LAUNCH_NOT_CONFIRMED'),
    ({'launcher_status': 'unavailable'}, 'APP_LAUNCH_NOT_CONFIRMED'),
    ({'reason_code': 'SYSTEM_FORCE_STOP'}, 'APP_LAUNCH_NOT_CONFIRMED'),
    ({'device_code': 'ADB_OFFLINE'}, 'ADB_OFFLINE'),
    ({'time_verified': True, 'crash_evidence': {'crashed': True, 'pid': 42}}, 'APP_CRASHED'),
])
def test_gui_never_relaunches_when_required_launch_evidence_is_missing(monkeypatch, updates, expected):
    runtime = {'ok': False, 'code': 'APP_LAUNCH_NOT_CONFIRMED', 'message': '首次未发现进程'}
    app, collect = host(monkeypatch, details(**updates), runtime)
    app._automation_recover_launch_sync = Mock(side_effect=AssertionError('recovery not authorized'))
    result = app._automation_prepare_detection_sync()
    assert result['ok'] is False and result['_runtime_code'] == expected
    app._automation_recover_launch_sync.assert_not_called()
    # Only the initial launch occurred; the first attempt remains inspectable.
    app._automation_launch_with_record_sync.assert_called_once_with('com.example.game', '启动应用')
    assert [row['attempt'] for row in result['_launch_detection_history']] == [1]
    collect.assert_called_once()


@pytest.mark.parametrize('second_code', ['APP_LAUNCH_NOT_CONFIRMED', 'APP_CRASHED'])
def test_gui_recovery_stops_after_one_explicit_retry(monkeypatch, second_code):
    import gui
    from adb_pusher import _bound_device_serial
    first = {'ok': False, 'code': 'APP_LAUNCH_NOT_CONFIRMED', 'message': '首次未发现进程'}
    second = {'ok': False, 'code': second_code, 'message': '第二次仍未成功'}
    app, collect = host(monkeypatch, details(), first)
    poll = Mock(side_effect=[first, second]); reset = Mock()
    monkeypatch.setattr(gui, 'PackageRuntimeMonitor', lambda *_a, **_kw:
                        type('Monitor', (), {'poll': staticmethod(poll), 'reset': staticmethod(reset)})())
    launch_bindings = []
    app._automation_launch_with_record_sync.side_effect = lambda *_a, **_kw: launch_bindings.append(_bound_device_serial.get())
    result = app._automation_prepare_detection_sync()
    assert not result['ok'] and result['_runtime_code'] == second_code
    assert app._automation_launch_with_record_sync.call_count == 2
    assert app._automation_launch_with_record_sync.call_args.kwargs == {'explicit': True}
    assert launch_bindings[-1] == 'original-device'
    assert [row['attempt'] for row in result['_launch_detection_history']] == [1, 2]
    reset.assert_called_once()
    collect.assert_called_once()
