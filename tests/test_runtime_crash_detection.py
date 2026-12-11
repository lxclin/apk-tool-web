"""Regression coverage for G99 crashes hidden by a surviving/restarted process."""
from types import SimpleNamespace
from unittest.mock import Mock
import io

import pytest

import adb_pusher
import automation_adaptation
import ad_replay
from automation_adaptation import detect_aggregation_with_one_retry


PACKAGE = 'com.stoneage.privatesub'
NOW = 1794474470.5


def native_crash(when=NOW, package=PACKAGE):
    return '\n'.join(
        f'{when:.3f} 24750 24750 F DEBUG: {message}'
        for message in (
            '*** *** *** ***',
            f'pid: 23836, tid: 24067, name: Thread-22 >>> {package} <<<',
            'signal 11 (SIGSEGV), code 2 (SEGV_ACCERR), fault addr 0xfef10000',
            'backtrace:',
            '#00 pc 00061a70 libgdx-miniaudio.so (ma_channel_converter_process_pcm_frames+4636)',
        )
    )


@pytest.fixture
def device(monkeypatch):
    logs = Mock(return_value=native_crash())
    monkeypatch.setattr(adb_pusher, '_read_crash_logcat', logs)
    monkeypatch.setattr(adb_pusher.time, 'time', lambda: NOW)
    monkeypatch.setattr(adb_pusher, '_run_adb', Mock(return_value=SimpleNamespace(
        returncode=0, stdout=str(NOW), stderr='')))
    monkeypatch.setattr(adb_pusher, '_is_app_process_running', Mock(return_value=True))
    monkeypatch.setattr(adb_pusher.PackageRuntimeMonitor, '_poll_anr', Mock(return_value=None))
    return logs


@pytest.mark.parametrize('uptime', [86, 89, 169])
def test_g99_native_crash_detected_even_with_live_process(device, uptime):
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - uptime)
    result = monitor.poll()
    assert result['code'] == 'APP_CRASHED'
    assert result['crashed'] is True
    assert result['crash_type'] == 'NATIVE_CRASH'
    assert 'SIGSEGV' in result['summary']


def test_java_crash_detected_after_process_restarts_between_polls(device):
    device.return_value = ''
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    assert monitor.poll()['code'] == 'APP_RUNNING'
    device.return_value = '\n'.join((
        f'{NOW} 23836 23836 E AndroidRuntime: FATAL EXCEPTION: main',
        f'{NOW} 23836 23836 E AndroidRuntime: Process: {PACKAGE}, PID: 23836',
        f'{NOW} 23836 23836 E AndroidRuntime: java.lang.NullPointerException',
    ))
    assert monitor.poll()['code'] == 'APP_CRASHED'


def test_confirmed_crash_survives_log_rotation_until_explicit_reset(device):
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    first = monitor.poll()
    assert first['code'] == 'APP_CRASHED'
    device.return_value = ''
    # Callers cannot mutate the stored verdict and erase a confirmed crash.
    first['code'] = 'APP_RUNNING'
    assert monitor.poll()['code'] == 'APP_CRASHED'
    assert device.call_count == 1
    monitor.reset(launch_started_at=NOW)
    assert monitor.poll()['code'] == 'APP_RUNNING'


@pytest.mark.parametrize('logs', [
    native_crash(NOW - 1000),
    native_crash(package=PACKAGE + '.other'),
    '',
])
def test_old_or_other_package_crash_does_not_fail_current_running_app(device, logs):
    device.return_value = logs
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    assert monitor.poll()['code'] == 'APP_RUNNING'


def test_confirmed_crash_takes_priority_over_anr_wait(device, monkeypatch):
    monkeypatch.setattr(adb_pusher.PackageRuntimeMonitor, '_poll_anr',
                        Mock(return_value={'ok': True, 'code': 'APP_ANR_RECOVERY_WAIT'}))
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    assert monitor.poll()['code'] == 'APP_CRASHED'


def test_g99_detection_reports_real_native_crash_without_retry(device):
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    restart = Mock()
    result = detect_aggregation_with_one_retry(
        PACKAGE, lambda: {'ok': True}, restart_app=restart,
        initial_wait_seconds=5, sleep=lambda seconds: None, runtime_check=monitor.poll,
    )
    assert result['ok'] is False
    assert result['code'] == 'APP_CRASHED'
    assert result['runtime']['crash_type'] == 'NATIVE_CRASH'
    restart.assert_not_called()


@pytest.mark.parametrize('first_snapshot', [False, True])
def test_complete_detection_report_cannot_hide_native_crash(device, monkeypatch, first_snapshot):
    monkeypatch.setattr(automation_adaptation, 'detection_field_issue', lambda fields: None)
    monitor = adb_pusher.PackageRuntimeMonitor(PACKAGE, launch_started_at=NOW - 90)
    fields = {'ok': True, '_autodetector_report_complete': True}
    restart = Mock()
    result = detect_aggregation_with_one_retry(
        PACKAGE, lambda: dict(fields), first_fields=dict(fields) if first_snapshot else None,
        restart_app=restart, runtime_check=monitor.poll,
    )
    assert result['ok'] is False
    assert result['code'] == 'APP_CRASHED'
    restart.assert_not_called()


def test_replay_success_callback_is_checked_for_native_crash(device, monkeypatch):
    proc = Mock(stdout=io.StringIO(
        'ZGSDK.mediationEvent: {"status":"display_success","platform":"MAX",'
        '"adUnitId":"inter-1","adType":"interstitial","session_id":"s-1"}\n'))
    proc.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *args: proc)
    stop_stream = Mock()
    monkeypatch.setattr(ad_replay, 'stop_logcat_stream', stop_stream)
    monkeypatch.setattr(ad_replay, 'force_stop_app', lambda package: (True, 'ok'))
    monkeypatch.setattr(ad_replay.subprocess, 'run', Mock(return_value=SimpleNamespace(
        returncode=0, stdout='', stderr='')))
    result = ad_replay.run_ad_replay_check(
        PACKAGE, '10406', ad_replay.ReplayExpectation.from_values('inter-1', ''),
        timeout_seconds=10,
    )
    assert result['ok'] is False
    assert result['code'] == 'APP_CRASHED'
    assert result['interstitial']['displayed'] is True
    assert result['runtime']['crash_type'] == 'NATIVE_CRASH'
    stop_stream.assert_called_once_with(proc)


def test_crash_reader_uses_bound_g99_and_includes_system_owned_dumps(monkeypatch):
    monkeypatch.setattr(adb_pusher, 'get_adb_path', lambda: '/test/adb')
    runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=native_crash(), stderr=''))
    monkeypatch.setattr(adb_pusher.subprocess, 'run', runner)
    with adb_pusher.bound_adb_serial('W4EEPZLVYL7PRK5H'):
        logs = adb_pusher._read_crash_logcat()
    assert 'SIGSEGV' in logs
    command = runner.call_args.args[0]
    assert command[:3] == ['/test/adb', '-s', 'W4EEPZLVYL7PRK5H']
    buffers = [command[index + 1] for index, value in enumerate(command) if value == '-b']
    assert buffers == ['crash', 'events', 'system']
    assert '--uid' not in command
