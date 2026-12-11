import sys
import time
import threading
from unittest.mock import Mock, patch

import pytest

from automation_timing import ElapsedBudget, StageTimeline, detection_review


class Clock:
    def __init__(self):
        self.mono = self.wall = 0
    def advance(self, seconds):
        self.mono += seconds
        self.wall += seconds


def test_budget_counts_io_and_sleep_without_double_counting():
    clock = Clock()
    budget = ElapsedBudget(60, clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    clock.advance(20)  # Device/API work, not just time.sleep.
    budget.slept(5)
    clock.advance(5)
    assert budget.elapsed == 25
    clock.advance(40)
    assert budget.remaining == 0
    assert budget.elapsed == 65


def test_budget_observes_wall_gap_and_excludes_explicit_pause():
    clock = Clock()
    timeline = StageTimeline(clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    budget = ElapsedBudget(60, clock=lambda: clock.mono, wall_clock=lambda: clock.wall,
                           paused=timeline.paused_seconds)
    clock.advance(10)
    timeline.pause()
    clock.advance(600)
    timeline.resume()
    assert budget.elapsed == 10
    clock.wall += 100  # Sleep/clock gap without a user pause.
    assert budget.elapsed == 110
    state = timeline.snapshot()
    assert state['paused_seconds'] == 600
    assert state['wall_monotonic_gap_seconds'] == 100


def test_stage_countdowns_do_not_fragment_phase_and_pause_is_recorded():
    clock = Clock()
    timeline = StageTimeline(clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    timeline.transition('ADB 6/6：等待 90 秒')
    clock.advance(5)
    assert timeline.transition('ADB 6/6：等待 85 秒') is None
    timeline.pause()
    clock.advance(100)
    timeline.resume()
    previous = timeline.transition('回填 Asana')
    assert previous['phase'] == 'ADB 6/6'
    assert previous['phase_active_seconds'] == 5
    assert previous['paused_seconds'] == 100


def af_missing_fields():
    return {'ok': True, '最终判断': 'LevelPlay聚合', '插屏聚合id': 'u8kfa46e2grbxdze',
            '激励视频聚合id': 'idimppc72a4pvahy', '归因平台': 'AppsFlyer', 'af_key': ''}


def test_retry_budget_includes_slow_extraction_and_preserves_ids():
    from automation_adaptation import detect_aggregation_with_one_retry
    clock = Clock()
    calls = []
    def extract():
        calls.append(1)
        clock.advance(40)
        return af_missing_fields()
    result = detect_aggregation_with_one_retry('com.example', extract, first_fields=af_missing_fields(),
        restart_app=lambda _: (True, 'restarted'), wait_seconds=60, grace_seconds=0,
        sleep=clock.advance, clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    assert result['code'] == 'DETECTION_STAGE_TIMEOUT'
    assert len(calls) == 2
    assert result['fields']['插屏聚合id'] == 'u8kfa46e2grbxdze'
    assert result['fields']['_detection_timing']['elapsed_seconds'] == 85


def test_first_extraction_wall_gap_is_reviewable_not_empty_or_white():
    from automation_adaptation import detect_aggregation_with_one_retry
    clock = Clock()
    def extract():
        clock.wall += 120
        return af_missing_fields()
    result = detect_aggregation_with_one_retry('com.example', extract, initial_wait_seconds=60,
        clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    assert result['code'] == 'DETECTION_STAGE_TIMEOUT'
    assert result['attempts'] == 1


def test_timely_missing_field_keeps_original_review_reason():
    from automation_adaptation import detect_aggregation_with_one_retry
    clock = Clock()
    result = detect_aggregation_with_one_retry('com.example', af_missing_fields, first_fields=af_missing_fields(),
        restart_app=lambda _: (True, 'restarted'), wait_seconds=10, grace_seconds=0,
        sleep=clock.advance, clock=lambda: clock.mono, wall_clock=lambda: clock.wall)
    assert result['code'] == 'AF_KEY_EMPTY'
    assert not result['fields'].get('_detection_environment_review')


@pytest.mark.parametrize('code,status', [('DETECTION_STAGE_TIMEOUT', '检测超时待复检'),
                                        ('DETECTION_LOG_INCOMPLETE', '日志采集异常')])
def test_detection_review_blocks_writes_and_survives_refresh(code, status):
    from automation_adaptation import (detection_field_issue, non_game_empty_backend_note,
        is_suspected_white_package, build_aggregation_assessment, reconcile_detection_result)
    from auto_asana.main import classify_precheck_workflow_stages, RESETTABLE_PRECHECK_STATUSES
    result = detection_review({'应用类型': 'Native', '_google_play_installs': 10000}, code, '待复检')
    assert not non_game_empty_backend_note(result['fields'])
    assert not is_suspected_white_package(result['fields'])
    assert not build_aggregation_assessment(result['fields'])['auto_submit']
    assert detection_field_issue(result['fields'])[0] == code
    assert reconcile_detection_result(result)['code'] == code
    restored = classify_precheck_workflow_stages([{'text': f'【APK Tool 自动化适配：{code}】\n待复检',
                                                  'resource_subtype': 'comment_added'}])
    assert restored.workflow_status == status
    assert status in RESETTABLE_PRECHECK_STATUSES


def test_desktop_timeout_exposes_admob_candidates_and_missing_attribution():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_set_status = Mock()
    app._automation_finish_report = Mock()
    app._automation_log = Mock()
    app._automation_precheck_item_id = 'row'
    app._set_precheck_task_status = Mock()
    app._automation_current_task_gid = lambda: ''
    app._automation_current_package_name = lambda: 'com.demo.reader'
    ids = ['ca-app-pub-7014177804865160/1566632996',
           'ca-app-pub-7014177804865160/2391082665']
    result = detection_review({
        '最终判断': 'AdMob聚合（目标包聚合配置候选，待验证）',
        '插屏聚合id': ', '.join(ids),
        '归因平台': '未找到',
        '_admob_prefs_pending_validation': True,
        '_admob_prefs_app_id': 'ca-app-pub-7014177804865160~7858114224',
    }, 'DETECTION_STAGE_TIMEOUT', '首次检测超出预算')

    assert app._automation_complete_detection_review_sync(result) is False
    app._automation_set_status.assert_called_once_with(
        '检测超时待复检 · AdMob 候选待验证 · 归因未确认 · af_key 未提取', '#ef6c00')
    app._set_precheck_task_status.assert_called_once_with('row', '检测超时待复检')
    outcome, code, message = app._automation_finish_report.call_args.args
    assert (outcome, code) == ('needs_review', 'DETECTION_STAGE_TIMEOUT')
    assert 'AdMob 插屏候选（2 个）' in message
    assert all(ad_id in message for ad_id in ids)
    assert 'AdMob App ID：ca-app-pub-7014177804865160~7858114224' in message


def command_app():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_wait_if_paused = lambda: True
    app._automation_stop_event = threading.Event()
    app._cmd_display = lambda _: 'test-child'
    app._automation_log = Mock()
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    return app


@pytest.mark.parametrize('code', [
    'import os,time;os.write(1,b"partial-without-newline");time.sleep(30)',
    'import os,time;os.close(1);os.close(2);time.sleep(30)',
])
def test_command_timeout_survives_partial_line_or_early_stdout_close(code):
    app = command_app()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match='命令超时'):
        app._automation_run_command_sync([sys.executable, '-c', code], timeout=0.2)
    assert time.monotonic() - started < 2


def test_nonblocking_command_preserves_utf8_and_final_partial_line():
    app = command_app()
    code = 'import os,time;os.write(1,b"\\xe4");time.sleep(.02);os.write(1,b"\\xb8\\xad\\nend")'
    assert app._automation_run_command_sync([sys.executable, '-c', code], timeout=3) == '中\nend'


def test_incomplete_archive_cannot_enter_white_terminal_or_call_device_probe():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_raw_log_archive = Mock()
    app._automation_raw_log_archive.snapshot.return_value = {'status': 'recording', 'had_interruptions': True}
    app._automation_report_event = Mock()
    with patch('gui.probe_foreground_state') as foreground, patch('gui.fetch_google_play_install_count') as downloads:
        result = app._automation_apply_suspected_white_package_rule_sync({
            'ok': False, 'code': 'AGGREGATION_TYPE_EMPTY', 'attempts': 2,
            'fields': {'应用类型': 'Native', '_google_play_installs': 10000}})
    assert result['code'] == 'DETECTION_LOG_INCOMPLETE'
    foreground.assert_not_called()
    downloads.assert_not_called()


def fake_budget_factory(clock):
    return lambda seconds, **kwargs: ElapsedBudget(seconds, clock=lambda: clock.mono,
                                                   wall_clock=lambda: clock.wall)


def test_adb_calls_share_budget_and_stop_when_exhausted():
    import subprocess
    from automation_timing import operation_budget
    from adb_pusher import _run_adb
    clock = Clock()
    with patch('automation_timing.ElapsedBudget', side_effect=fake_budget_factory(clock)), \
         patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run') as run:
        with operation_budget(30):
            clock.advance(25)
            _run_adb(['devices'], timeout=15)
            assert run.call_args.kwargs['timeout'] == 5
            clock.advance(5)
            with pytest.raises(subprocess.TimeoutExpired):
                _run_adb(['devices'], timeout=15)
        _run_adb(['devices'], timeout=15)  # Context is restored after the stage.
        assert run.call_args.kwargs['timeout'] == 15


def test_late_play_result_is_reviewable_and_does_not_confirm_no_ads():
    from adb_pusher import run_google_play_precheck
    clock = Clock()
    def late_page():
        clock.advance(61)
        return ['Install', 'Contains ads']
    with patch('automation_timing.ElapsedBudget', side_effect=fake_budget_factory(clock)), \
         patch('adb_pusher.check_device', return_value=True), \
         patch('adb_pusher.open_google_play_page', return_value=(True, 'opened', 'com.example')), \
         patch('adb_pusher.collect_device_ui_texts', side_effect=late_page), \
         patch('adb_pusher.collect_device_ocr_text') as ocr:
        result = run_google_play_precheck('com.example', interval_seconds=0, timeout_seconds=60)
    assert result['code'] == 'UNKNOWN'
    assert result['precheck_timed_out']
    assert result['continue_adaptation'] is None
    ocr.assert_not_called()


def test_both_play_attempts_share_one_budget_and_timeout_skips_more_retries():
    from gui import APKToolApp
    clock = Clock()
    app = object.__new__(APKToolApp)
    app._automation_set_batch_stage = Mock()
    app._automation_report_event = Mock()
    def inspect(*args, **kwargs):
        clock.advance(130)
        return {'code': 'UNKNOWN', 'package_name': 'com.example'}
    app._run_precheck_for_connected_device = Mock(side_effect=inspect)
    with patch('automation_timing.ElapsedBudget', side_effect=fake_budget_factory(clock)), patch('gui.time.sleep') as sleep:
        result = app._run_precheck_with_unknown_retry('com.example')
    assert result['precheck_timed_out']
    assert result['code'] == 'UNKNOWN'
    app._run_precheck_for_connected_device.assert_called_once()
    sleep.assert_not_called()
