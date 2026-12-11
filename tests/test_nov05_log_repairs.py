"""Current-launch attribution, SDK reasons and restart admission; no device IO."""
import json
from types import SimpleNamespace
from threading import Event
from unittest.mock import Mock

import pytest

import adb_pusher
from ad_replay import AdReplayEvaluator, ReplayExpectation, accept_single_format_replay
from gui import APKToolApp
from replay_configuration import ReplayConfiguration
from replay_reporting import replay_failure_detail, sdk_failure_message
from replay_rotation_policy import BUDGET_REVIEW, failure_kind, minimum_start_budget

NOW = 1793850000.5
PKG = 'com.example.game'
UNIT = 'ca-app-pub-1111111111111111/2222222222'


def crash(when=NOW + .1, pkg=PKG, pid=42):
    return f'{when:.3f} 100 101 I am_crash: [0,{pid},{pkg},123,java.lang.NullPointerException,null,44]'


def clock_and_logs(monkeypatch, logs, clock=str(NOW)):
    monkeypatch.setattr(adb_pusher.time, 'time', lambda: NOW)
    monkeypatch.setattr(adb_pusher, '_read_crash_logcat', lambda: logs)
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout=clock, stderr=''))
    monkeypatch.setattr(adb_pusher, '_run_adb', run)
    return run


@pytest.mark.parametrize('logs,expected', [
    (crash(NOW - 1000), False),  # Today's old events-buffer crash.
    (crash(), True),
    (crash(pkg=PKG + '.other'), False),
    (crash(NOW - 1000) + '\n' + crash(), True),
    ('E AndroidRuntime: FATAL EXCEPTION: main\nE AndroidRuntime: Process: '+PKG+', PID: 42', False),
    (f'{NOW+.1} 99 99 E AndroidRuntime: FATAL EXCEPTION: main\n'
     f'{NOW+.1} 42 42 E AndroidRuntime: Process: {PKG}, PID: 42', False),
])
def test_current_launch_requires_timestamp_and_owned_crash(monkeypatch, logs, expected):
    clock_and_logs(monkeypatch, logs)
    evidence = adb_pusher._current_launch_crash_evidence(PKG, NOW)
    assert evidence['crashed'] is expected


@pytest.mark.parametrize('clock', ['', 'Events injected: 1', '1793850000.%N'])
def test_unreadable_device_clock_cannot_confirm_crash(monkeypatch, clock):
    clock_and_logs(monkeypatch, crash(), clock)
    assert not adb_pusher._current_launch_crash_evidence(PKG, NOW)['crashed']


def test_device_clock_offset_and_reset_scope(monkeypatch):
    clock_and_logs(monkeypatch, crash(NOW + 3600 + .1), str(NOW + 3600))
    assert adb_pusher._current_launch_crash_evidence(PKG, NOW)['crashed']
    clock_and_logs(monkeypatch, crash(NOW - 1))
    monkeypatch.setattr(adb_pusher.PackageRuntimeMonitor, '_poll_anr', lambda s: None)
    monkeypatch.setattr(adb_pusher, '_is_app_process_running', lambda p: False)
    monitor = adb_pusher.PackageRuntimeMonitor(PKG)
    monitor.launch_started_at = NOW - 10
    assert monitor.poll()['code'] == 'APP_CRASHED'
    monitor.reset()
    assert monitor.poll()['code'] == 'APP_STARTING'


def test_crash_during_launch_command_remains_in_scope(monkeypatch):
    clock_and_logs(monkeypatch, crash(NOW - 1))
    monkeypatch.setattr(adb_pusher.PackageRuntimeMonitor, '_poll_anr', lambda s: None)
    monkeypatch.setattr(adb_pusher, '_is_app_process_running', lambda p: False)
    monitor = adb_pusher.PackageRuntimeMonitor(PKG, launch_started_at=NOW - 2)
    assert monitor.poll()['code'] == 'APP_CRASHED'
    monitor.reset(launch_started_at=NOW - 2)
    assert monitor.poll()['code'] == 'APP_CRASHED'


def test_native_dump_keeps_same_dumper_stack_but_excludes_old_or_foreign_dump(monkeypatch):
    def dump(package, when):
        return '\n'.join(f'{when:.3f} 900 900 F DEBUG: {message}' for message in (
            '*** *** *** ***', f'pid: 42, tid: 42, name: main >>> {package} <<<',
            'signal 11 (SIGSEGV), code 1', 'backtrace:', '#00 pc 0000001 libgame.so'))
    clock_and_logs(monkeypatch, dump(PKG, NOW + .1))
    evidence = adb_pusher._current_launch_crash_evidence(PKG, NOW)
    assert evidence['crashed'] and evidence['crash_type'] == 'NATIVE_CRASH'
    clock_and_logs(monkeypatch, dump(PKG, NOW - 100) + '\n' + dump(PKG + '.other', NOW + .1))
    assert not adb_pusher._current_launch_crash_evidence(PKG, NOW)['crashed']


def test_current_task_removal_keeps_non_crash_lifecycle_reason(monkeypatch):
    clock_and_logs(monkeypatch, f'{NOW+.1} 100 100 I wm_destroy_activity: {PKG}/.MainActivity,finish-imm:remove-task')
    evidence = adb_pusher._current_launch_crash_evidence(PKG, NOW)
    assert not evidence['crashed'] and evidence['exit_reason'] == 'TASK_REMOVED'


@pytest.mark.parametrize('current,expected', [(False, 'LAUNCH_OK'), (True, 'APP_CRASHED')])
def test_precheck_final_crash_gate_uses_current_launch(monkeypatch, current, expected):
    clock_and_logs(monkeypatch, crash() if current else crash(NOW - 1000))
    monkeypatch.setattr(adb_pusher, 'is_package_installed', lambda p: True)
    monkeypatch.setattr(adb_pusher, 'launch_app_with_fallback', lambda *a, **k: {'ok': True})
    monkeypatch.setattr(adb_pusher, '_is_app_process_running', lambda p: True)
    monkeypatch.setattr(adb_pusher, 'dismiss_safe_interrupting_dialog', lambda: {'dismissed': False})
    monkeypatch.setattr(adb_pusher, 'detect_mandatory_google_login_screen', lambda p: {'required': False})
    ticks = iter([0, .1, 2])
    monkeypatch.setattr(adb_pusher.time, 'monotonic', lambda: next(ticks))
    result = adb_pusher.run_app_launch_precheck(PKG, observation_seconds=1, poll_interval_seconds=0)
    assert result['code'] == expected


@pytest.mark.parametrize('current', [False, True])
def test_precheck_missing_process_gate_cannot_reuse_old_crash(monkeypatch, current):
    import launch_diagnostics
    clock_and_logs(monkeypatch, crash() if current else crash(NOW - 1000))
    monkeypatch.setattr(adb_pusher, 'is_package_installed', lambda p: True)
    monkeypatch.setattr(adb_pusher, 'launch_app_with_fallback', lambda *a, **k: {'ok': True})
    running = iter([True, False, False])
    monkeypatch.setattr(adb_pusher, '_is_app_process_running', lambda p: next(running))
    monkeypatch.setattr(adb_pusher, 'dismiss_safe_interrupting_dialog', lambda: {'dismissed': False})
    monkeypatch.setattr(adb_pusher, 'detect_mandatory_google_login_screen', lambda p: {'required': False})
    monkeypatch.setattr(launch_diagnostics, 'collect_launch_failure_diagnostics', lambda *a, **k: {
        'status': 'complete', 'reason_code': 'UNKNOWN', 'process_state': 'not_observed'})
    ticks = iter([0, .1, .2, .3])
    monkeypatch.setattr(adb_pusher.time, 'monotonic', lambda: next(ticks))
    result = adb_pusher.run_app_launch_precheck(PKG, observation_seconds=10, poll_interval_seconds=0)
    assert not result['ok']
    assert result['code'] == ('APP_CRASHED' if current else 'APP_EXITED')


def event(message, *, platform='ADMOB', code=3, status='load_failed', unit=UNIT):
    return 'ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
        'platform': platform, 'adUnitId': unit, 'adType': 'interstitial',
        'status': status, 'errorCode': code, 'errorMessage': message, 'session_id': 'one'})


@pytest.mark.parametrize('message,code,platform,kind', [
    ('Received error HTTP response code: 500', 3, 'ADMOB', ''),
    ('No fill.', 3, 'ADMOB', 'no_fill'),
    ('Internal error.', 0, 'ADMOB', 'internal'),
    ('Attempting to show ad when another fullscreen ad is already showing', -23, 'MAX', ''),
])
def test_sdk_failure_keeps_explicit_reason_without_changing_success(monkeypatch, message, code, platform, kind):
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values(UNIT, '', platform))
    evaluator.feed(event(message, platform=platform, code=code, status='display_failed'))
    result = evaluator.result(timed_out=True)
    state = result['interstitial']
    assert state['last_failure_reason'] == message
    assert failure_kind(state) == kind
    assert not state['displayed'] and not result['ok']
    assert message in replay_failure_detail(state)
    evaluator.feed(event('', platform=platform, status='load_start'))
    assert not replay_failure_detail(evaluator.result()['interstitial'])


def test_sdk_reason_is_bounded_single_line_and_redacted():
    value = sdk_failure_message('bad\nBearer abcdef.secret\x00 access_token=secret123 ' + 'x' * 1000)
    assert len(value) <= 512 and '\n' not in value and '\x00' not in value
    assert 'abcdef.secret' not in value and 'secret123' not in value
    assert sdk_failure_message({'error': 'not a string'}) == ''


def test_other_unit_error_cannot_replace_target_reason():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values(UNIT, '', 'AdMob聚合'))
    evaluator.feed(event('real target error'))
    evaluator.feed(event('foreign error', unit='ca-app-pub-1111111111111111/3333333333'))
    assert evaluator.result()['interstitial']['last_failure_reason'] == 'real target error'


def test_partial_success_keeps_display_stage_and_sdk_reason_in_asana(monkeypatch):
    import gui
    a = object.__new__(APKToolApp)
    for name in ('_safe_after', '_automation_finish_report', '_automation_write_sheet_outcome_sync'):
        setattr(a, name, Mock())
    a._automation_current_task_gid = lambda: 'task-one'
    a._automation_current_package_name = lambda: PKG
    a._automation_asana_client = Mock()
    comment = Mock()
    monkeypatch.setattr(gui, 'add_automation_comment_once', comment)
    state = {'required': True, 'displayed': False, 'request_observed': True,
             'last_request_status': 'display_failed', 'last_failure_status': 'display_failed',
             'last_failure_reason': 'another fullscreen ad is already showing',
             'last_failure_platform': 'max', 'last_failure_code': '-23'}
    result = accept_single_format_replay({'ok': False, 'code': 'REPLAY_TIMEOUT',
        'interstitial': {'required': True, 'displayed': True}, 'rewarded': state})
    assert result['partial_success'] and '展示失败' in result['message']
    a._automation_comment_success(result)
    text = comment.call_args.args[3]
    assert '插屏广告：回放成功' in text and '激励视频：展示失败' in text
    assert '-23' in text and state['last_failure_reason'] in text


def config(delay=15000, *, pid='42', unit=UNIT, platform='admob'):
    return f'11-05 11:04:27.152 {pid} {pid} D [ZG:D] : ZGSDK.http: onSuccess: ' + json.dumps({
        'message': 'ok', 'data': {'mediation_platform': platform, 'ad_units': [
            {'ad_type': 'interstitial', 'id': unit, 'delayMillis': delay}]}})


def test_known_scheduler_delay_is_scoped_to_pid_platform_and_expected_unit():
    expectation = ReplayExpectation.from_values(UNIT, '', 'AdMob聚合')
    guard = ReplayConfiguration(expectation)
    guard.observe(config(80000))
    result = guard.with_startup_timing({}, '42')
    assert minimum_start_budget(result, {'interstitial'}) == 110
    assert not guard.with_startup_timing({}, '43')
    for line in (config(platform='max'), config(unit='ca-app-pub-1111111111111111/3333333333'),
                 config(delay=-1), config(delay=True), config(delay='80000')):
        other = ReplayConfiguration(expectation)
        other.observe(line)
        assert not other.with_startup_timing({}, '42')
    assert minimum_start_budget() == 45


def test_early_failure_preserves_current_process_trigger_delay(monkeypatch):
    import ad_replay
    ticks = [0.0]
    def monotonic():
        ticks[0] += .5
        return ticks[0]
    monkeypatch.setattr(ad_replay.time, 'monotonic', monotonic)
    monkeypatch.setattr(ad_replay, 'current_budget', lambda: None)
    monkeypatch.setattr(ad_replay, 'REPLAY_LOG_QUEUE_POLL_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'force_stop_app', lambda p: (True, 'ok'))
    proc = Mock(); proc.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *a: proc)
    monkeypatch.setattr(ad_replay, 'stop_logcat_stream', Mock())
    monkeypatch.setattr(ad_replay.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=0, stdout='', stderr=''))
    monitor = Mock(); monitor.poll.return_value = {'ok': True}
    monitor.observe_log_line.return_value = None
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', lambda *a, **k: monitor)
    monkeypatch.setattr(ad_replay, 'main_process_pid', lambda *a: '42')
    def reader(proc, queue):
        queue.put(config(80000)); queue.put(event('No fill.'))
    monkeypatch.setattr(ad_replay, '_start_logcat_reader', reader)
    result = ad_replay.run_ad_replay_check(PKG, '12345',
        ReplayExpectation.from_values(UNIT, '', 'AdMob聚合'), timeout_seconds=120)
    assert result['early_terminal_failure']
    assert result['replay_startup_timing']['first_trigger_seconds_by_type'] == {'interstitial': 80}
    assert minimum_start_budget(result, {'interstitial'}) == 110


@pytest.mark.parametrize('remaining,delay', [(21.4, 15), (44, 15), (100, 80)])
def test_low_budget_does_not_publish_next_id_or_restart(remaining, delay):
    from tests.test_replay_rotation_budget import app, Budget, result
    budget = Budget()
    a = app([])
    def first(**kwargs):
        budget.elapsed = 360 - remaining
        return dict(result(), replay_startup_timing={
            'first_trigger_seconds_by_type': {'interstitial': delay}})
    a._automation_replay_sync.side_effect = first
    outcome = a._automation_replay_with_id_rotation_bounded_sync(budget)
    assert outcome['code'] == BUDGET_REVIEW
    assert a._automation_fields['插屏聚合id'] == 'a'
    a._automation_replay_sync.assert_called_once()
    a._automation_submit_backend_sync.assert_not_called()


def test_enough_budget_allows_next_round():
    from tests.test_replay_rotation_budget import app, Budget, result
    budget = Budget()
    success = result(ok=True, code='AGGREGATION_REPLAY_SUCCESS',
                     interstitial={'required': True, 'displayed': True})
    a = app([])
    def replay(**kwargs):
        budget.elapsed = 300
        return result() if a._automation_replay_sync.call_count == 1 else success
    a._automation_replay_sync.side_effect = replay
    assert a._automation_replay_with_id_rotation_bounded_sync(budget)['ok']
    assert a._automation_replay_sync.call_count == 2


def test_known_long_trigger_gets_enough_round_listening_time():
    from tests.test_replay_rotation_budget import app, Budget, result
    from automation_diagnostics import replay_snapshot
    budget = Budget()
    a = app([])
    timing = {'pid': '42', 'source': 'current_process_scheduler_config',
              'first_trigger_seconds_by_type': {'interstitial': 150}}
    def replay(**kwargs):
        budget.elapsed = 60
        if a._automation_replay_sync.call_count == 1:
            return dict(result(), replay_startup_timing=timing)
        return result(ok=True, code='AGGREGATION_REPLAY_SUCCESS',
                      interstitial={'required': True, 'displayed': True})
    a._automation_replay_sync.side_effect = replay
    assert a._automation_replay_with_id_rotation_bounded_sync(budget)['ok']
    assert 180 <= a._automation_replay_sync.call_args.kwargs['timeout_seconds'] <= 300
    snapshot = replay_snapshot(dict(result(), replay_startup_timing=timing), round_number=1)
    assert snapshot['replay_startup_timing'] == timing


@pytest.mark.parametrize('remaining', [20, 44])
def test_live_entry_rejects_low_budget_before_stopping_application(monkeypatch, remaining):
    import ad_replay
    monkeypatch.setattr(ad_replay, 'current_budget', lambda: SimpleNamespace(remaining=remaining))
    force_stop = Mock()
    monkeypatch.setattr(ad_replay, 'force_stop_app', force_stop)
    result = ad_replay.run_ad_replay_check(PKG, '12345', ReplayExpectation.from_values(UNIT, '', 'admob'))
    assert result['code'] == BUDGET_REVIEW and result['replay_not_started']
    force_stop.assert_not_called()


def test_cancel_precedes_start_admission():
    from ad_replay import run_ad_replay_check
    cancelled = Event(); cancelled.set()
    assert run_ad_replay_check(PKG, '12345', ReplayExpectation.from_values(UNIT, '', 'admob'),
                              stop_event=cancelled)['code'] == 'REPLAY_CANCELLED'
