"""Regressions for complete-but-late detection and split S10 field saving."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from threading import Event
from unittest.mock import Mock

import pytest
import requests

from automation_adaptation import (has_completed_detection_outcome,
    detect_aggregation_with_one_retry, submit_precheck_blacklist_via_api,
    PRECHECK_BLACKLIST_REASONS)
from automation_timing import ElapsedBudget
from foreground_state import EarlyForegroundGuard


def complete():
    return {'ok': True, '最终判断': 'MAX聚合（强关系证据确认）',
            '初始Activity': 'com.example.Main', '归因平台': 'Adjust',
            '插屏聚合id': 'abcdef1234567890', '激励视频聚合id': 'abcdef1234567891',
            'SDK列表': [{'名称': 'AppLovin', 'key': 'test-sdk-key'}],
            '_autodetector_report_complete': True}


@pytest.mark.parametrize('extra', [
    {'_autodetector_report_complete': False}, {'ok': False},
    {'_runtime_code': 'APP_CRASHED'}, {'_device_supplements_deferred': True},
    {'_aggregation_evidence_conflict': 'conflict'},
    {'_foreground_review_required': {'status': 'other_foreground'}},
    {'_network_blocking_dialog': {'confirmed': True}},
    {'_max_prefs_pending_validation': True}, {'af_key': '', '归因平台': 'AppsFlyer'},
    {'插屏聚合id': '', '激励视频聚合id': ''},
])
def test_incomplete_or_unsafe_results_do_not_bypass_timeout(extra):
    assert not has_completed_detection_outcome({**complete(), **extra})


def test_complete_result_from_slow_first_read_is_accepted():
    now = [0]
    def extract():
        now[0] += 96
        return complete()
    restart = Mock()
    result = detect_aggregation_with_one_retry('com.example.game', extract,
        restart_app=restart, initial_wait_seconds=90,
        clock=lambda: now[0], wall_clock=lambda: now[0])
    assert result['ok'] and result['attempts'] == 1
    restart.assert_not_called()


def test_slow_complete_result_after_retry_keeps_success():
    now = [0]
    def extract():
        now[0] += 66
        return complete()
    result = detect_aggregation_with_one_retry('com.example.game', extract,
        first_fields={'ok': True, '最终判断': ''}, restart_app=lambda _: (True, ''),
        wait_seconds=60, grace_seconds=0, clock=lambda: now[0], wall_clock=lambda: now[0])
    assert result['ok'] and result['attempts'] == 2


def detection_app(monkeypatch, fields, runtime=None):
    import gui
    a = object.__new__(gui.APKToolApp)
    a._automation_stop_event = Event()
    a._automation_current_package_name = lambda: 'com.example.game'
    a._automation_current_appid = lambda: 'appid'
    for name in ['uid_var', 'config_path_var', 'work_dir_var']:
        setattr(a, name, Mock()); getattr(a, name).get.return_value = 'configured'
    for name in ['_automation_stop_active_logcat', '_safe_after', '_automation_set_batch_stage',
                 '_automation_log', '_automation_ensure_clash_vpn_sync', '_write_automation_task_config',
                 '_automation_run_command_with_retry_sync', '_automation_start_log_archive',
                 '_automation_launch_with_record_sync', '_automation_report_event']:
        setattr(a, name, Mock())
    a._automation_device_health_sync = lambda: SimpleNamespace(ok=True, checks=[])
    a._automation_wait_if_paused = lambda: True
    now = [0]
    monkeypatch.setattr(gui.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(gui, 'ElapsedBudget', lambda seconds, **kw: ElapsedBudget(
        seconds, wall_clock=lambda: now[0], **kw))
    monkeypatch.setattr(gui, 'get_app_bitness', lambda _: (True, '64'))
    monkeypatch.setattr(gui, 'get_app_uid', lambda _: (True, '10001'))
    monkeypatch.setattr(gui, 'clear_logcat_buffer', lambda: None)
    monkeypatch.setattr(gui, 'dismiss_safe_interrupting_dialog', lambda: {})
    monkeypatch.setattr(gui, 'PackageRuntimeMonitor', lambda *a, **k: SimpleNamespace(
        poll=lambda: runtime or {'ok': True}))
    def extract(*a, **kw):
        now[0] += 96
        return dict(fields)
    a._automation_extract_logcat_fields = extract
    return a


def test_actual_gui_loop_accepts_complete_result_before_timeout(monkeypatch):
    a = detection_app(monkeypatch, complete())
    result = a._automation_prepare_detection_sync()
    assert result['ok'] and result['插屏聚合id'] == complete()['插屏聚合id']
    assert not result.get('_detection_environment_review')


def test_runtime_crash_outranks_complete_late_fields(monkeypatch):
    a = detection_app(monkeypatch, complete(), {'ok': False, 'code': 'APP_CRASHED', 'message': 'crashed'})
    assert a._automation_prepare_detection_sync()['_runtime_code'] == 'APP_CRASHED'


def test_gui_incomplete_late_result_reports_detector_incomplete(monkeypatch):
    a = detection_app(monkeypatch, {**complete(), '_autodetector_report_complete': False})
    assert a._automation_prepare_detection_sync()['_runtime_code'] == 'DETECTION_REPORT_INCOMPLETE'


@pytest.mark.parametrize('same_pid,gaps,previous_at,shortens', [
    (False, [], 0, True), (True, [], 0, False),
    (False, [{}], 0, False), (False, [], -3601, False),
])
def test_batch_shortens_settle_only_for_recent_repeat_in_fresh_process(monkeypatch, same_pid, gaps, previous_at, shortens):
    from tests.test_late_detection_result import stalled
    import gui

    a = detection_app(monkeypatch, stalled())
    now = [0.0]
    clock = lambda: now[0]
    monkeypatch.setattr(gui.time, 'monotonic', clock)
    monkeypatch.setattr(gui.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(gui, 'ElapsedBudget', lambda seconds, **kw: ElapsedBudget(
        seconds, wall_clock=clock, **kw))
    a._automation_check_early_foreground_sync = Mock(return_value=None)
    a._automation_extract_logcat_fields = Mock(return_value=stalled())
    a._automation_batch_active = True
    a._automation_detector_stalls = {('com.example.game', '10001', 'example-device'):
        (('smart_log_analysis', None), '123' if same_pid else '321', previous_at)}
    a._automation_raw_log_archive = SimpleNamespace(package='com.example.game', uid='10001',
        snapshot=lambda: {'status': 'recording', 'device_serial': 'example-device', 'gaps': gaps})
    result = a._automation_prepare_detection_sync()
    assert now[0] >= 60
    assert bool(result.get('_detector_short_settle')) is shortens


@pytest.mark.parametrize('outcome', ['late_footer', 'still_progressing', 'quiet', 'static_only', 'other_pid'])
def test_initial_detector_only_extends_once_for_recent_same_process_progress(monkeypatch, outcome):
    from tests.test_late_detection_result import stalled
    import gui

    app = detection_app(monkeypatch, stalled())
    now = [0.0]
    clock = lambda: now[0]
    monkeypatch.setattr(gui.time, 'monotonic', clock)
    monkeypatch.setattr(gui.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(gui, 'ElapsedBudget', lambda seconds, **kwargs: ElapsedBudget(
        seconds, wall_clock=clock, **kwargs))
    app._automation_check_early_foreground_sync = Mock(return_value=None)
    final_reads = []

    def extract(*args, final_only=False, **kwargs):
        if now[0] > 90:
            final_reads.append(final_only)
        if outcome == 'late_footer' and now[0] >= 95:
            return dict(complete(), _detector_pid='123', _device_supplements_deferred=True)
        marker = min(int(now[0]), 0 if outcome == 'quiet' else 80 if outcome == 'late_footer' else 110)
        fields = stalled('static_analysis' if outcome == 'static_only' else 'runtime_detection')
        fields['_detector_progress'].update(at=str(marker), pid='432' if outcome == 'other_pid' else '123')
        return fields

    app._automation_extract_logcat_fields = extract
    result = app._automation_prepare_detection_sync()

    extensions = [call for call in app._automation_report_event.call_args_list
                  if call.args[0] == 'detector_progress_extension']
    if outcome in {'late_footer', 'still_progressing'}:
        assert len(extensions) == 1 and extensions[0].kwargs['details']['budget_seconds'] == 110
        assert final_reads and all(final_reads)
        assert 90 < now[0] <= 110
    else:
        assert not extensions and now[0] <= 90
    assert result['_autodetector_report_complete'] is (outcome == 'late_footer')


@pytest.mark.parametrize('step_started_at, footer_at, progressing, expected_budget, end_range', [
    (55, 115, False, 150, (115, 120)),
    (45, None, False, 150, (105, 110)),
    (15, None, False, 90, (75, 80)),
    (45, None, True, 150, (145, 150)),
])
def test_static_apk_scan_has_bounded_log_only_grace(
        monkeypatch, step_started_at, footer_at, progressing, expected_budget, end_range):
    from tests.test_late_detection_result import stalled
    import gui

    app = detection_app(monkeypatch, stalled())
    now = [0.0]
    clock = lambda: now[0]
    monkeypatch.setattr(gui.time, 'monotonic', clock)
    monkeypatch.setattr(gui.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(gui, 'ElapsedBudget', lambda seconds, **kwargs: ElapsedBudget(
        seconds, wall_clock=clock, **kwargs))
    app._automation_check_early_foreground_sync = Mock(return_value=None)
    late_reads = []

    def extract(*args, final_only=False, **kwargs):
        if now[0] >= 90:
            late_reads.append(final_only)
        if footer_at is not None and now[0] >= footer_at:
            return dict(complete(), _detector_pid='123', _device_supplements_deferred=True)
        if now[0] < step_started_at:
            return stalled()
        fields = stalled('static_analysis')
        fields['_detector_progress'].update(
            at=str(now[0] if progressing else step_started_at),
            static_step='TopOn APK调用取证', static_step_state='started',
            static_elapsed_seconds=10,
        )
        return fields

    app._automation_extract_logcat_fields = extract
    result = app._automation_prepare_detection_sync()

    extensions = [call.kwargs['details'] for call in app._automation_report_event.call_args_list
                  if call.args[0] == 'detector_progress_extension']
    assert app._automation_initial_detection_budget.limit == expected_budget
    if expected_budget == 150:
        assert len(extensions) == 1 and extensions[0]['static_step'] == 'TopOn APK调用取证'
        assert late_reads and all(late_reads)
    else:
        assert not extensions and not late_reads
    assert end_range[0] <= now[0] <= end_range[1]
    assert result['_autodetector_report_complete'] is (footer_at is not None)


def focus(package='com.example.game', status='target_foreground'):
    return {'confirmed': status == 'target_foreground', 'status': status,
            'samples': [{'package': package, 'status': status}] * 2}


def test_target_focus_does_not_disable_later_blocker_checks():
    guard = EarlyForegroundGuard()
    assert guard.observe(focus(), 15) == 'continue'
    assert guard.due(30, has_evidence=False)
    assert guard.observe(focus('com.other.game', 'other_foreground'), 30) == 'reopen'
    assert guard.observe(focus('com.other.game', 'other_foreground'), 38) == 'review'


def test_delayed_permission_dialog_ends_without_reopening_or_granting():
    guard = EarlyForegroundGuard()
    guard.observe(focus(), 15)
    assert guard.observe(focus('com.android.permissioncontroller', 'other_foreground'), 30) == 'review'
    assert not guard.reopened


def test_unknown_focus_checks_are_bounded_and_never_reject():
    guard = EarlyForegroundGuard()
    for elapsed in [15, 30, 45, 60, 75]:
        assert guard.due(elapsed, has_evidence=False)
        assert guard.observe(focus('', 'focus_unavailable'), elapsed) == 'continue'
    assert guard.finished and not guard.due(90, has_evidence=False)


def test_new_valid_evidence_skips_further_focus_probes():
    guard = EarlyForegroundGuard()
    guard.observe(focus(), 15)
    assert not guard.due(30, has_evidence=True)


class SplitBackend:
    """Real observed endpoint behavior: a2_open selects switch-only saving."""
    def __init__(self, *, second_error=None, persist_reason=True, concurrent=False, change_parameter=False):
        self.record = {'package_name': 'com.example.game', 'a2_open': True, 'block_ps': None,
                       'ps': 'manual note', 'aggr_platform': 'max', 'af_key': 'existing',
                       'is_adapted': False, 'assign': 'rain'}
        self.posts = []; self.cache_calls = 0; self.list_calls = 0
        self.second_error = second_error; self.persist_reason = persist_reason
        self.concurrent = concurrent; self.change_parameter = change_parameter
    def post(self, url, *, json, **kwargs):
        if url.endswith('/list'):
            self.list_calls += 1
            return response({'code': 200, 'data': {'data': [deepcopy(self.record)], 'total': 1}})
        self.posts.append(deepcopy(json))
        if 'a2_open' in json:
            self.record['a2_open'] = json['a2_open']
            if self.concurrent: self.record['ps'] = 'changed by operator'
        else:
            if self.persist_reason:
                self.record['block_ps'] = json['block_ps']; self.record['is_adapted'] = True
            if self.change_parameter: self.record['ps'] = 'server changed note'
            if self.second_error: raise self.second_error
        return response({'code': 200})
    def get(self, *args, **kwargs):
        self.cache_calls += 1
        return response({'code': 200, 'message': 'success'})


def response(body):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)


def run_backend(backend):
    return submit_precheck_blacklist_via_api({'code': 'IAP_ONLY', 'package_name': 'com.example.game'},
        api_url='https://backend.test/cp_adapt/list', x_token='x', token='t', session=backend,
        readback_attempts=1, readback_delay_seconds=0)


def test_split_save_persists_both_fields_and_reports_completion_marker_side_effect():
    b = SplitBackend(); result = run_backend(b)
    assert result['ok'] and result['a2_disable_verified'] and result['reason_verified']
    assert len(b.posts) == 2 and 'a2_open' not in b.posts[1]
    assert b.posts[1]['ps'] == 'manual note' and b.posts[1]['af_key'] == 'existing'
    assert b.cache_calls == 2 and b.list_calls == 3
    assert result['backend_completion_marker_changed'] and '不代表广告回放通过' in result['message']


@pytest.mark.parametrize('error', [requests.Timeout(), requests.ConnectionError()])
def test_ambiguous_reason_save_reads_without_repeating_write(error):
    b = SplitBackend(second_error=error); result = run_backend(b)
    assert result['ok'] and result['reason_submit_status'] in {'timeout', 'unconfirmed'}
    assert len(b.posts) == 2 and b.cache_calls == 2


def test_empty_reason_after_edit_is_partial_not_success():
    b = SplitBackend(persist_reason=False); result = run_backend(b)
    assert not result['ok'] and result['pending_steps'] == ['block_reason']
    assert len(b.posts) == 2


def test_concurrent_parameter_change_prevents_reason_edit():
    b = SplitBackend(concurrent=True); result = run_backend(b)
    assert not result['ok'] and result['reason_submit_status'] == 'skipped_record_changed'
    assert len(b.posts) == 1 and 'parameter_state' in result['pending_steps']


def test_changed_parameters_after_edit_cannot_be_reported_as_full_success():
    b = SplitBackend(change_parameter=True); result = run_backend(b)
    assert not result['ok'] and result['pending_steps'] == ['parameter_state']


def test_saved_bus_detection_is_usable_without_timeout_wrapper():
    root = Path(__file__).resolve().parents[1]
    files = list((root / 'automation_reports/2026-10-26').glob('*com.fc.bus.away.traffic.jam*'))
    if not files: pytest.skip('local archived report')
    fields = json.loads(files[0].read_text())['fields']
    # Reproduce the state immediately before the erroneous timeout wrapper.
    for k in list(fields):
        if k in {'error', '_runtime_code'} or k.startswith('_detection_environment'): fields.pop(k)
    fields['ok'] = True
    assert has_completed_detection_outcome(fields)
