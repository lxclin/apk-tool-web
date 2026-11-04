from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from adb_pusher import parse_autodetector_fields
from automation_adaptation import detect_aggregation_with_one_retry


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
    assert 1 <= reader.call_count <= 10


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
