from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from adb_pusher import parse_autodetector_fields
from automation_adaptation import detect_aggregation_with_one_retry
from automation_timing import ElapsedBudget, operation_timeout


def pending():
    return {'ok': True, '最终判断': '', '_topon_config_candidate': True}


def complete():
    return {'ok': True, '最终判断': 'MAX聚合（强关系证据确认）',
            '初始Activity': 'com.example.MainActivity', '归因平台': 'Adjust',
            'SDK列表': [{'名称': 'AppLovin', 'key': 'example-key'}],
            '插屏聚合id': '094ea31ef0511830', '激励视频聚合id': '63cbdf4b1e7908b6',
            '_autodetector_report_complete': True}


def run(reader, **kwargs):
    return detect_aggregation_with_one_retry('com.example', pending, first_fields=pending(),
        restart_app=lambda _: (True, 'restarted'), wait_seconds=0, sleep=lambda _: None,
        final_extract_fields=reader, **kwargs)


def test_late_complete_report_at_16_seconds_recovers_without_old_fields():
    reader = Mock(side_effect=[pending() for _ in range(8)] + [complete()])
    result = run(reader)
    assert result['ok']
    assert result['code'] == 'AGGREGATION_TYPE_DETECTED_AFTER_FINAL_READ'
    assert result['fields']['_late_detection_recovered']
    assert '_topon_config_candidate' not in result['fields']
    assert reader.call_count == 9


def test_no_complete_report_stops_with_original_issue_after_bounded_reads():
    reader = Mock(return_value=pending())
    result = run(reader)
    assert not result['ok']
    assert result['code'] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert 1 <= reader.call_count <= 11


def test_candidate_without_complete_footer_cannot_be_promoted():
    fields = complete()
    fields.pop('_autodetector_report_complete')
    result = run(lambda: fields)
    assert not result['ok']


def test_complete_but_missing_af_key_is_still_blocked():
    fields = complete()
    fields['归因平台'] = 'AppsFlyer'
    result = run(lambda: fields)
    assert not result['ok']
    assert result['code'] == 'AF_KEY_EMPTY'


def test_cancellation_during_final_read_wins_over_complete_result():
    stop = Event()
    def read():
        stop.set()
        return complete()
    result = run(read, stop_event=stop)
    assert result['code'] == 'AUTOMATION_STOPPED'


def test_crash_during_final_read_wins_over_complete_result():
    crashed = False
    def read():
        nonlocal crashed
        crashed = True
        return complete()
    result = run(read, runtime_check=lambda: {'ok': False, 'code': 'APP_CRASHED'} if crashed else {})
    assert result['code'] == 'APP_CRASHED'


def test_device_error_does_not_promote_or_reuse_previous_fields():
    result = run(lambda: {'ok': False, '_runtime_code': 'DEVICE_OFFLINE', 'error': 'offline'})
    assert result['code'] == 'DEVICE_OFFLINE'


def test_complete_normal_result_does_not_call_final_reader():
    reader = Mock()
    result = detect_aggregation_with_one_retry('com.example', lambda: complete(),
                                               final_extract_fields=reader)
    assert result['ok']
    reader.assert_not_called()


def test_pathescape_archived_late_report_recovers():
    path = Path('automation_logs/2026-10-20/105410_com.pathescape.brainpuzzle_f363ac0a5be7.logcat.log')
    if not path.exists():
        pytest.skip('Local diagnostic archive is not distributed')
    lines = path.read_text().splitlines()
    before = parse_autodetector_fields([line for line in lines if line[:18] <= '10-20 10:57:23.999'])
    after = parse_autodetector_fields(lines)
    reader = Mock(side_effect=[before] * 8 + [after])
    result = run(reader)
    # Log-only final reads preserve the late report, but a detector Key label
    # must not regain submit permission without independent source evidence.
    assert not result['ok'] and result['code'] == 'AF_KEY_EMPTY'
    assert result['fields']['_af_key_status'] == 'candidate'
    assert result['fields']['插屏聚合id'] == '094ea31ef0511830'
    assert result['fields']['激励视频聚合id'] == '63cbdf4b1e7908b6'
    assert result['fields']['_late_detection_recovered']


def test_gui_final_read_uses_current_uid_archive_and_skips_device_supplements(monkeypatch):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._cached_uid = '10159'
    app._automation_report_path = ''
    app._automation_raw_log_archive = Mock(uid='10159')
    app._automation_raw_log_archive.detection_lines.return_value = ['current round']
    app._automation_record_archive_events = Mock()
    reader = Mock(return_value=complete())
    monkeypatch.setattr('gui.extract_logcat_fields', reader)
    app._automation_extract_logcat_fields(final_only=True)
    options = reader.call_args.kwargs
    assert options['uid'] == '10159'
    assert options['captured_lines'] == ['current round']
    assert options['include_device_supplements'] is False
    assert options['attempts'] == 1
    assert options['timeout_seconds'] == 4


def test_complete_footer_is_preserved_when_runtime_check_crosses_window():
    now = [0.]
    reads = Mock(return_value=complete())
    checks = [0]
    def runtime():
        checks[0] += 1
        if reads.called:
            now[0] += 24
        return {'ok': True}
    result = run(reads, clock=lambda: now[0], wall_clock=lambda: now[0], runtime_check=runtime)
    assert result['ok'] and result['fields']['_late_detection_recovered']
    assert reads.call_count == 1


def test_final_boundary_read_recovers_footer_that_arrived_during_last_sleep():
    reads = Mock(side_effect=[pending()] * 10 + [complete()])
    result = run(reads)
    assert result['ok'] and reads.call_count == 11


def stalled(phase='smart_log_analysis', **fields):
    return {'ok': True, '_autodetector_report_complete': False, '_detector_pid': '123',
            '_detector_progress': {'phase': phase, 'pid': '123'}, **fields}


@pytest.mark.parametrize('remaining, expected_window', [(3, 3), (22, 4)])
def test_stalled_detector_final_reads_stay_in_current_phase_budget(remaining, expected_window):
    now = [0.0]
    clock = lambda: now[0]
    phase = ElapsedBudget(90, clock=clock, wall_clock=clock)
    now[0] = 90 - remaining
    started = now[0]
    read_times = []
    supplement = Mock()

    def read():
        read_times.append(now[0] - started)
        assert 0 < operation_timeout(30) <= min(4, 90 - now[0])
        return stalled()

    result = detect_aggregation_with_one_retry('com.example', Mock(),
        first_fields=stalled(_detector_short_settle=True, _device_supplements_deferred=True),
        final_extract_fields=read, final_supplement_fields=supplement, initial_phase_budget=phase,
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds), clock=clock, wall_clock=clock)
    assert result['code'] == 'DETECTION_REPORT_INCOMPLETE'
    assert read_times == [0, 2] and now[0] - started == expected_window
    supplement.assert_not_called()


def test_fresh_detector_progress_extends_short_settle_and_accepts_footer():
    now = [0.0]
    clock = lambda: now[0]
    phase = ElapsedBudget(90, clock=clock, wall_clock=clock)
    now[0] = 70
    reader = Mock(side_effect=[stalled('runtime_detection')] * 3 + [complete()])
    result = detect_aggregation_with_one_retry('com.example', Mock(),
        first_fields=stalled(_detector_short_settle=True), final_extract_fields=reader,
        initial_phase_budget=phase, sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        clock=clock, wall_clock=clock)
    assert now[0] == 76 and result['ok'] and result['fields']['_late_detection_recovered']


@pytest.mark.parametrize('same_pid', [True, False])
def test_complete_footer_at_deadline_gets_bounded_supplements_for_same_process(same_pid):
    now = [0.0]
    clock = lambda: now[0]
    phase = ElapsedBudget(90, clock=clock, wall_clock=clock)
    now[0] = 90
    initial = dict(complete(), _device_supplements_deferred=True, _detector_pid='123')
    def read():
        assert 10 < operation_timeout(30) <= 12
        return dict(complete(), _detector_pid='123' if same_pid else '456')

    supplement = Mock(side_effect=read)
    result = detect_aggregation_with_one_retry('com.example', Mock(),
        first_fields=initial,
        final_supplement_fields=supplement, initial_phase_budget=phase, clock=clock, wall_clock=clock)
    assert result['ok'] is same_pid
    assert result['fields']['插屏聚合id'] == complete()['插屏聚合id']
    if not same_pid:
        assert result['code'] == 'DETECTION_SUPPLEMENT_FAILED'
        assert '同一进程' in result['message']
    supplement.assert_called_once()


def test_retry_switches_to_log_only_and_complete_footer_gets_a_separate_supplement_budget():
    now = [0.0]
    clock = lambda: now[0]
    calls = []

    def read(label, value, budget):
        calls.append((label, now[0]))
        assert 0 < operation_timeout(30) <= budget
        return value

    result = detect_aggregation_with_one_retry('com.example',
        lambda: read('regular', stalled(), 20 - now[0] - 12),
        first_fields={'ok': True, '最终判断': ''}, restart_app=lambda _: (True, 'restarted'),
        final_extract_fields=lambda: read('log_only', dict(complete(), _device_supplements_deferred=True)
            if now[0] >= 15 else stalled(), 4),
        final_supplement_fields=lambda: read('supplement', complete(), 12),
        initial_phase_budget=ElapsedBudget(90, clock=clock, wall_clock=clock),
        wait_seconds=20, grace_seconds=0, poll_seconds=5,
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds), clock=clock, wall_clock=clock)
    assert result['ok'] and result['attempts'] == 2
    assert calls == [('regular', 0), ('regular', 5), ('log_only', 10), ('log_only', 15), ('supplement', 15)]


@pytest.mark.parametrize('failure', ['stop', 'crash', 'offline', 'truncated'])
def test_boundary_read_still_requires_complete_current_report_and_live_process(failure):
    stop = Event(); reads = [0]
    def read():
        reads[0] += 1
        if reads[0] <= 10:
            return pending()
        if failure == 'stop':
            stop.set()
        if failure == 'offline':
            return {'ok': False, '_runtime_code': 'ADB_OFFLINE', 'error': 'offline'}
        return pending() if failure == 'truncated' else complete()
    runtime = lambda: {'ok': False, 'code': 'APP_CRASHED'} if failure == 'crash' and reads[0] > 10 else {'ok': True}
    result = run(read, stop_event=stop, runtime_check=runtime)
    expected = {'stop': 'AUTOMATION_STOPPED', 'crash': 'APP_CRASHED',
                'offline': 'ADB_OFFLINE', 'truncated': 'AGGREGATION_RESULT_INCOMPLETE'}
    assert not result['ok'] and result['code'] == expected[failure]
    assert reads[0] == 11
