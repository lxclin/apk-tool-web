from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from automation_report import AutomationReportStore
from gui import APKToolApp
from tests.test_replay_result_sync import FIELDS, PKG, RESULT, saved_job


def watching_app(tmp_path, monkeypatch):
    app = object.__new__(APKToolApp)
    state = dict(package=PKG, appid='app-one', mode='mediation_test_snow', now=0.0)
    app.pkg_entry = SimpleNamespace(get=lambda: state['package'])
    app.appid_entry = SimpleNamespace(get=lambda: state['appid'])
    app.task_uuid_var = SimpleNamespace(get=lambda: state['mode'])
    app._automation_running = False; app._automation_context_version = 1
    app._automation_report_store = AutomationReportStore(str(tmp_path/'reports'))
    p = app._automation_report_store.begin_task(package_name=PKG, appid='app-one', task_gid='task-one')
    app._automation_report_store.finish(p, status='needs_review', result_code='REPLAY_UNVERIFIED',
                                      data={'fields': FIELDS})
    app.manual_replay_status_var = Mock(); app._console_line = Mock()
    app._automation_access_allowed = lambda: True
    app._apply_verified_adb_replay_context = Mock()
    scheduled = []
    def after(delay, fn, *args):
        if delay: scheduled.append((fn, args))
        else: fn(*args)
    app._safe_after = after
    monkeypatch.setattr('gui.threading.Thread', lambda target, **kw: SimpleNamespace(start=target))
    monkeypatch.setattr('gui.get_app_uid', lambda _: (True, '10333'))
    monkeypatch.setattr('gui.get_adb_path', lambda: 'adb')
    monkeypatch.setattr('gui.time.monotonic', lambda: state['now'])
    return app, state, scheduled


def test_manual_display_is_automatically_synced_once_without_user_button(tmp_path, monkeypatch):
    app, state, callbacks = watching_app(tmp_path, monkeypatch)
    calls = []
    def verify(*args, diagnostics, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1: diagnostics.update(code='DISPLAY_NOT_CONFIRMED')
        else: return dict(RESULT)
    monkeypatch.setattr('gui.check_current_device_replay', verify)
    app._start_manual_replay_watch(PKG)
    watch = app._manual_replay_watch
    assert len(callbacks) == 1 and app._apply_verified_adb_replay_context.call_count == 0
    state['now'] = 5; fn, args = callbacks.pop(); fn(*args)
    app._apply_verified_adb_replay_context.assert_called_once()
    assert app._manual_replay_watch is None
    app._tick_manual_replay_watch(watch)
    assert len(calls) == 2


@pytest.mark.parametrize('change', ['package', 'appid', 'mode', 'version', 'automation', 'closing', 'stop'])
def test_watch_stops_on_context_change_and_never_continues_other_package(tmp_path, monkeypatch, change):
    app, state, callbacks = watching_app(tmp_path, monkeypatch)
    probe = Mock(return_value=None); monkeypatch.setattr('gui.check_current_device_replay', probe)
    app._start_manual_replay_watch(PKG)
    if change in {'package', 'appid', 'mode'}: state[change] = 'other'
    if change == 'version': app._automation_context_version += 1
    if change == 'automation': app._automation_running = True
    if change == 'closing': app._closing = True
    if change == 'stop': app._stop_manual_replay_watch()
    fn, args = callbacks.pop(); fn(*args)
    assert probe.call_count == 1
    assert app._manual_replay_watch is None
    app._apply_verified_adb_replay_context.assert_not_called()


def test_watch_is_bounded_and_repeated_extraction_does_not_extend_deadline(tmp_path, monkeypatch):
    app, state, callbacks = watching_app(tmp_path, monkeypatch)
    probe = Mock(return_value=None); monkeypatch.setattr('gui.check_current_device_replay', probe)
    app._start_manual_replay_watch(PKG); watch = app._manual_replay_watch
    state['now'] = 100; app._start_manual_replay_watch(PKG)
    assert app._manual_replay_watch is watch and watch['deadline'] == 300
    state['now'] = 300; fn, args = callbacks.pop(); fn(*args)
    assert app._manual_replay_watch is None and probe.call_count == 1
    assert '自动核验已结束' in app.manual_replay_status_var.set.call_args.args[0]


def test_late_callback_after_stop_or_timeout_cannot_sync(tmp_path, monkeypatch):
    app, state, _ = watching_app(tmp_path, monkeypatch)
    def verify(*args, **kwargs):
        state['now'] = 301
        return dict(RESULT)
    monkeypatch.setattr('gui.check_current_device_replay', verify)
    app._start_manual_replay_watch(PKG)
    app._apply_verified_adb_replay_context.assert_not_called()
    assert app._manual_replay_watch is None


def test_context_changed_while_device_read_is_in_flight_cannot_auto_sync(tmp_path, monkeypatch):
    app, state, _ = watching_app(tmp_path, monkeypatch)
    def verify(*args, **kwargs):
        state['package'] = 'com.some.other'
        return dict(RESULT)
    monkeypatch.setattr('gui.check_current_device_replay', verify)
    app._start_manual_replay_watch(PKG)
    app._apply_verified_adb_replay_context.assert_not_called()
    assert app._manual_replay_watch is None


def test_load_only_is_never_auto_synced_as_display(tmp_path, monkeypatch):
    app, _, callbacks = watching_app(tmp_path, monkeypatch)
    def verify(*args, diagnostics, **kwargs):
        diagnostics.update(code='DISPLAY_NOT_CONFIRMED')
        return None  # The current-device verifier rejects a load-only chain.
    monkeypatch.setattr('gui.check_current_device_replay', verify)
    app._start_manual_replay_watch(PKG)
    assert len(callbacks) == 1
    app._apply_verified_adb_replay_context.assert_not_called()


def test_manual_open_only_starts_watch_after_success_in_unchanged_replay_mode(tmp_path, monkeypatch):
    app, state, _ = watching_app(tmp_path, monkeypatch)
    app._run_command = Mock(); app._start_manual_replay_watch = Mock()
    app.status_label = Mock()
    app._current_command_proc = None
    app.automation_replay_timeout_var = Mock(get=Mock(return_value='120'))
    monkeypatch.setattr('gui.check_device', lambda: True)
    monkeypatch.setattr('gui.build_open_app_cmd', lambda pkg: ['adb', '-s', 'g99', 'open', pkg])
    recorder = Mock(path=tmp_path/'manual.logcat.log')
    recorder.snapshot.return_value = {'path': str(recorder.path) + '.partial'}
    recorder.stop.return_value = {'status': 'stopped', 'had_interruptions': False,
                                  'bytes': 500, 'path': str(recorder.path)}
    start_archive = Mock(return_value=recorder)
    monkeypatch.setattr('gui.RawLogArchive.for_manual_replay', start_archive)
    app._run_command.side_effect = lambda cmd, **options: start_archive.assert_called_once()
    app._on_open_app()
    app._start_manual_replay_watch.assert_not_called()
    assert start_archive.call_args.kwargs['device_serial'] == 'g99'
    callback = app._run_command.call_args.kwargs['on_success']
    callback()
    app._start_manual_replay_watch.assert_called_once()
    app._start_manual_replay_watch.reset_mock(); state['mode'] = 'test_snow'
    callback()
    app._start_manual_replay_watch.assert_not_called()
    app._run_command.call_args.kwargs['on_failure']()
    recorder.stop.assert_called_once()
    assert '_manual_replay_archive_run' not in app.__dict__


def test_manual_relaunch_finalizes_previous_archive_before_opening_another(tmp_path, monkeypatch):
    app, state, callbacks = watching_app(tmp_path, monkeypatch)
    app._run_command = Mock()
    app.status_label = Mock()
    app._current_command_proc = None
    app.automation_replay_timeout_var = Mock(get=Mock(return_value='120'))
    monkeypatch.setattr('gui.check_device', lambda: True)
    monkeypatch.setattr('gui.build_open_app_cmd', lambda pkg: ['adb', '-s', 'g99', 'open', pkg])
    first, second = [Mock(path=tmp_path/name) for name in ('first.logcat.log', 'second.logcat.log')]
    for recorder in (first, second):
        recorder.snapshot.return_value = {'path': str(recorder.path) + '.partial'}
        recorder.stop.return_value = {'status': 'stopped', 'had_interruptions': False,
                                      'bytes': 500, 'path': str(recorder.path)}
    start_archive = Mock(side_effect=[first, second])
    monkeypatch.setattr('gui.RawLogArchive.for_manual_replay', start_archive)
    app._on_open_app()
    app._on_open_app()
    first.stop.assert_called_once()
    second.stop.assert_not_called()
    assert app._manual_replay_archive_run['recorder'] is second
    assert app._run_command.call_count == 2
    # A timeout from the previous launch cannot close the new archive.
    callback, args = callbacks.pop(0)
    callback(*args)
    second.stop.assert_not_called()
    state['now'] = 121
    callback, args = callbacks.pop(0)
    callback(*args)
    second.stop.assert_called_once()


def test_failed_manual_launch_command_never_arms_watch(tmp_path, monkeypatch):
    app, _, _ = watching_app(tmp_path, monkeypatch)
    app._console_cmd = Mock(); app._cmd_display = lambda cmd: ' '.join(cmd)
    app.status_label = Mock(); app.root = Mock(); app._current_command_proc = None
    app._console_done = Mock(); app._set_stop_command_state = Mock()
    start_watch = Mock()
    monkeypatch.setattr('gui.run_stream', lambda cmd, on_line, on_done, **kwargs: on_done(1))
    app._run_command(['adb', 'open'], disable_buttons=False, on_success=start_watch)
    start_watch.assert_not_called()


def test_readonly_snapshot_is_scoped_to_manual_launch_time(tmp_path, monkeypatch):
    app, _, _ = watching_app(tmp_path, monkeypatch)
    probe = Mock(return_value=None); monkeypatch.setattr('gui.check_current_device_replay', probe)
    lower = time.time()+1
    app._start_manual_replay_watch(PKG, not_before=lower)
    assert probe.call_args.kwargs['not_before'] == lower


def test_saved_success_restores_sync_status_without_starting_another_replay(tmp_path, monkeypatch):
    app, _, _ = watching_app(tmp_path, monkeypatch)
    store, _, job = saved_job(tmp_path/'saved')
    app._automation_report_store = store
    probe = Mock(); monkeypatch.setattr('gui.check_current_device_replay', probe)
    app._start_manual_replay_watch(PKG)
    probe.assert_not_called()
    assert app._replay_sync_job['fingerprint'] == job['fingerprint']
    assert 'Asana待同步' in app.manual_replay_status_var.set.call_args.args[0]


def test_invalid_task_stops_instead_of_polling_forever(tmp_path, monkeypatch):
    app, state, callbacks = watching_app(tmp_path, monkeypatch)
    state['appid'] = ''
    app._start_manual_replay_watch(PKG)
    assert app._manual_replay_watch is None and callbacks == []
    assert '填写' in app.manual_replay_status_var.set.call_args.args[0]
