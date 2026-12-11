"""Capture failures must identify the cause and never become empty-ad verdicts."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess

import pytest

from detection_review_notes import archive_failure, supplement_failure, LOG_CODE, SUPPLEMENT_CODE


def test_detector_progress_tracks_current_pid_through_dynamic_tasks():
    from adb_pusher import parse_autodetector_fields
    from automation_adaptation import detection_field_issue
    from automation_diagnostics import field_snapshot
    from detection_review_notes import detector_stall_signature

    def log(second, text, pid='123'):
        return f'11-24 11:13:{second}.123 {pid} 456 D [ZG:D] : ZGSDK.{text}'

    lines = [log('01', 'AutoDetector: 开始聚合平台检测...'),
             log('02', 'AutoDetector: 开始智能日志分析...')]
    fields = parse_autodetector_fields(lines)
    assert detector_stall_signature(fields) == ('smart_log_analysis', None)
    assert '已开始智能日志分析' in detection_field_issue(fields)[1]
    lines.extend([log('03', 'AutoDetector: 执行动态运行时检测...'),
                  log('04', 'AutoMediaDetect: 异步任务完成，剩余待完成任务数: 1'),
                  log('05', 'AutoMediaDetect: 异步任务完成，剩余待完成任务数: 0', pid='999')])
    fields = parse_autodetector_fields(lines)
    assert detector_stall_signature(fields) == ('runtime_detection', 1)
    assert field_snapshot(fields)['detector_progress']['pending'] == 1
    assert '待完成异步任务 1 个' in detection_field_issue(fields)[1]
    lines.append(log('06', 'AutoMediaDetect: 异步任务完成，剩余待完成任务数: 0'))
    assert detector_stall_signature(parse_autodetector_fields(lines)) is None
    lines.extend([log('07', 'AutoDetector: 最终判断: 未检测到主要聚合平台'),
                  log('08', 'AutoDetector: 日志分析: 完成')])
    assert '_detector_progress' not in parse_autodetector_fields(lines)


def test_static_progress_names_last_subtask_and_times_only_matching_process():
    from adb_pusher import parse_autodetector_fields
    from automation_adaptation import detection_field_issue
    from automation_diagnostics import field_snapshot

    lines = [
        '11-24 23:59:55.000 123 456 D [ZG:D] : ZGSDK.AutoDetector: 开始聚合平台检测...',
        '11-24 23:59:58.000 123 456 D [ZG:D] : ZGSDK.AutoDetector: 执行静态分析检测...',
        '11-24 23:59:59.000 123 456 D [ZG:D] : ZGSDK.AutoMediaDetect: TopOn APK调用取证开始...',
        '11-25 00:00:00.500 123 456 D [ZG:D] : ZGSDK.AutoMediaDetect: TopOn APK调用取证完成: /private/path',
        '11-25 00:00:01.000 999 456 D [ZG:D] : ZGSDK.AutoMediaDetect: detectSDKFiles begin...',
    ]

    fields = parse_autodetector_fields(lines)
    progress = field_snapshot(fields)['detector_progress']
    assert progress['static_step'] == 'TopOn APK调用取证'
    assert progress['static_step_state'] == 'finished'
    assert progress['static_elapsed_seconds'] == 2.5
    assert progress['static_step_elapsed_seconds'] == 1.5
    note = detection_field_issue(fields)[1]
    assert 'TopOn APK调用取证（已结束）' in note and '1.5 秒' in note
    assert '/private/path' not in note


def test_incomplete_detector_with_archive_gaps_is_reported_as_capture_failure():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_raw_log_archive = Mock()
    app._automation_raw_log_archive.snapshot.return_value = {
        'status': 'recording', 'had_interruptions': True, 'gaps': [{}]}
    app._automation_report_event = Mock()
    fields = {'_detector_progress': {'phase': 'smart_log_analysis'}}
    result = app._automation_apply_suspected_white_package_rule_sync({
        'ok': False, 'code': 'DETECTION_REPORT_INCOMPLETE', 'fields': fields})
    assert result['code'] == LOG_CODE
    assert result['fields']['_detector_progress'] == fields['_detector_progress']


def test_art_abort_requires_current_detector_pid_and_matching_fatal_thread():
    from detection_review_notes import detector_art_lock_abort

    package = 'com.neverold.arrowpuzzle'
    start = '12-10 10:17:40.033 9854 9900 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...'
    lock = ('12-10 10:17:55.493 9854 9875 E old.arrowpuzzle: Lock level violation: '
            'holding "Jit code cache" while locking "large object map space lock"')
    fatal = '12-10 10:17:55.493 9854 9875 F old.arrowpuzzle: mutex-inl.h:152] Check failed: !bad_mutexes_held'
    assert detector_art_lock_abort([start, lock, fatal], package)['pid'] == '9854'
    assert detector_art_lock_abort([start, lock], package) is None
    assert detector_art_lock_abort([start, fatal], package) is None
    assert detector_art_lock_abort([start, lock, fatal.replace('9875', '9900')], package) is None
    assert detector_art_lock_abort([start, lock.replace('9854', '7000'),
                                    fatal.replace('9854', '7000')], package) is None
    assert detector_art_lock_abort([start, lock, fatal, start.replace('9854', '8888')
                                    .replace('10:17:40.033', '10:17:57.033')], package) is None


def test_art_abort_stops_detection_without_restart_or_asana_verdict():
    from automation_adaptation import detect_aggregation_with_one_retry
    from automation_errors import ART_RUNTIME_REVIEW_CODE, ART_RUNTIME_REVIEW_STATUS
    from gui import APKToolApp

    package = 'com.neverold.arrowpuzzle'
    lines = [
        '12-10 10:17:40.033 9854 9900 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...',
        '12-10 10:17:53.764 9854 9854 I [ZG:I] : ZGSDK.AutoDetector: 插屏广告单元ID列表: [0bbde0dd038d16bc]',
        '12-10 10:17:55.493 9854 9875 E old.arrowpuzzle: Lock level violation: ART lock order',
        '12-10 10:17:55.493 9854 9875 F old.arrowpuzzle: mutex-inl.h:152] Check failed: !bad_mutexes_held',
    ]
    app = object.__new__(APKToolApp)
    app._automation_active_package_name = package
    app._automation_current_package_name = Mock(return_value=package)
    app._automation_report_event = Mock()
    app._automation_comment_review = Mock()
    recorder = SimpleNamespace(package=package, uid='10123', device_serial='device-a',
        snapshot=lambda: {'status': 'recording', 'device_serial': 'device-a'})
    assert app._automation_art_runtime_fields(recorder, '10124', lines) is None
    fields = app._automation_art_runtime_fields(recorder, '10123', lines)
    assert fields['插屏聚合id'] == '0bbde0dd038d16bc'
    assert fields['_art_runtime_abort']['device_serial'] == 'device-a'
    extract = Mock(side_effect=AssertionError('ART abort must terminate the current detection'))
    runtime = Mock()
    result = detect_aggregation_with_one_retry(package, extract, first_fields=fields, runtime_check=runtime)
    assert result['code'] == ART_RUNTIME_REVIEW_CODE and result['attempts'] == 1
    runtime.assert_not_called()
    assert app._automation_complete_detection_review_sync(result) is False
    app._automation_comment_review.assert_called_once_with(
        ART_RUNTIME_REVIEW_CODE, result['message'] + '\n包名：' + package,
        ART_RUNTIME_REVIEW_STATUS, write_comment=False)


@pytest.mark.parametrize('archive,expected', [
    ({'status':'stream_ended','last_stream_reason':'ADB_STREAM_EOF'}, 'Logcat采集流已结束'),
    ({'status':'stream_ended','last_stream_reason':'ADB_DEVICE_OFFLINE'}, '原设备离线'),
    ({'status':'stream_ended','last_stream_reason':'ADB_DEVICE_UNAUTHORIZED'}, '原设备未授权'),
    ({'status':'write_failed'}, '写入失败'), ({'status':'finalize_failed'}, '归档失败'),
    ({'status':'size_limit_reached'}, '保存上限'),
    ({'last_stream_reason':'PACKAGE_UID_CHANGED'}, '对应关系发生变化'),
    ({'status':'recording','had_interruptions':True}, '虽已恢复'),
])
def test_capture_reason_is_specific_and_does_not_claim_no_ads(archive, expected):
    text = archive_failure(archive)
    assert expected in text and '人工检查：' in text
    assert '不能据此' in text and '日志采集待复检' not in text


def test_recovery_count_and_start_error_are_visible_and_secrets_redacted():
    text = archive_failure({'recovery_attempts':2,'max_recovery_attempts':2},
                           'OSError: api_token=secret-token https://private.example/path')
    assert '2/2' in text and 'OSError' in text
    assert 'secret-token' not in text and 'private.example' not in text


@pytest.mark.parametrize('code,status', [(LOG_CODE,'日志采集异常'),(SUPPLEMENT_CODE,'参数补查失败')])
def test_new_and_legacy_codes_restore_specific_retryable_status(code,status):
    from auto_asana.main import classify_precheck_workflow_stages, RESETTABLE_PRECHECK_STATUSES
    from daily_summary import classify_task_comments, DailyComment
    text = f'【APK Tool 自动化适配：{code}】\n' + archive_failure({'status':'stream_ended'})
    restored = classify_precheck_workflow_stages([{'resource_subtype':'comment_added','text':text}])
    assert restored.workflow_status == status and status in RESETTABLE_PRECHECK_STATUSES
    daily = classify_task_comments('com.example.game', [DailyComment(text)])
    assert daily['aggregation_state'] == 'review'


@pytest.mark.parametrize('code', [LOG_CODE,SUPPLEMENT_CODE])
def test_review_protects_all_terminal_and_submission_paths(code):
    from automation_timing import detection_review
    from automation_adaptation import detection_field_issue, is_suspected_white_package, non_game_empty_backend_note, build_aggregation_assessment, validate_backend_fields
    r = detection_review({'应用类型':'Native','_google_play_installs':10000},code,'具体原因')
    assert detection_field_issue(r['fields'])[0] == code
    assert not is_suspected_white_package(r['fields'])
    assert not non_game_empty_backend_note(r['fields'])
    assert not build_aggregation_assessment(r['fields'])['auto_submit']
    assert validate_backend_fields(r['fields'],'com.example.game',allow_missing_af_key=True)


def test_deferred_final_read_gets_one_short_retry_and_recovers_without_restart():
    from tests.test_supplement_cadence import detect, deferred, complete
    reader = Mock(side_effect=[deferred(),complete()])
    r = detect(reader)
    assert r['ok'] and reader.call_count == 2 and r['attempts'] == 1


def test_failed_final_read_is_not_mislabelled_as_log_capture():
    from tests.test_supplement_cadence import detect
    reader = Mock(return_value={'ok':False,'error':'配置归属冲突'})
    r = detect(reader)
    assert r['code'] == SUPPLEMENT_CODE and reader.call_count == 1
    assert '配置归属冲突' in r['message'] and '人工检查：' in r['message']


def test_retry_is_bounded_to_two_reads_and_does_not_merge_old_fields():
    from tests.test_supplement_cadence import detect, deferred
    reader = Mock(return_value=deferred())
    r = detect(reader)
    assert r['code'] == SUPPLEMENT_CODE and reader.call_count == 2
    assert r['fields']['_supplement_failure']['attempts'] == 2


def test_stop_before_short_retry_prevents_second_device_read():
    from threading import Event
    from tests.test_supplement_cadence import detect, deferred
    stop = Event(); reader = Mock(return_value=deferred())
    def progress(text):
        if '短复读' in text:
            stop.set()
    r = detect(reader, stop_event=stop, on_progress=progress)
    assert r['code'] == 'AUTOMATION_STOPPED' and reader.call_count == 1


def test_total_retry_budget_counts_both_reads_and_rejects_overdue_result(monkeypatch):
    import automation_timing
    from tests.test_supplement_cadence import detect, complete
    original = automation_timing.ElapsedBudget
    elapsed = [0.]
    monkeypatch.setattr(automation_timing, 'ElapsedBudget', lambda seconds: original(seconds,
                        clock=lambda:elapsed[0],wall_clock=lambda:elapsed[0]))
    allowances = []
    def read():
        allowances.append(automation_timing.operation_timeout(20))
        elapsed[0] += 7
        return {'ok':False,'_transient':True,'error':'read timeout'} if len(allowances)==1 else complete()
    r = detect(read)
    assert r['code'] == SUPPLEMENT_CODE
    assert allowances == [12,5]


def test_transient_timeout_exception_can_recover_but_device_disconnect_keeps_own_code():
    from tests.test_supplement_cadence import detect, complete
    reader = Mock(side_effect=[subprocess.TimeoutExpired('read',2),complete()])
    assert detect(reader)['ok']
    r = detect(Mock(return_value={'ok':False,'_runtime_code':'ADB_OFFLINE','error':'原设备离线','_transient':False}))
    assert r['code'] == 'ADB_OFFLINE'


def test_unhealthy_capture_keeps_original_device_binding_but_disables_cadence():
    from tests.test_supplement_cadence import gui_host
    from gui import APKToolApp
    from adb_pusher import _bound_device_serial
    app = gui_host(healthy=False)
    observed = []
    def read(**options):
        observed.append((_bound_device_serial.get(), 'supplement_gate' in options))
        return {'ok':True}
    with patch('gui.extract_logcat_fields', side_effect=read):
        APKToolApp._automation_extract_logcat_fields(app)
    assert observed == [('serial-1',False)]


def test_changed_uid_stops_reads_instead_of_using_old_capture_or_other_app():
    from tests.test_supplement_cadence import gui_host
    from gui import APKToolApp
    app = gui_host(healthy=False)
    app._automation_raw_log_archive.snapshot = lambda: {'status':'stream_ended','last_stream_reason':'PACKAGE_UID_CHANGED'}
    with patch('gui.extract_logcat_fields') as read:
        r = APKToolApp._automation_extract_logcat_fields(app)
    read.assert_not_called()
    assert r['_runtime_code'] == LOG_CODE and 'UID' in r['error']


@pytest.mark.parametrize('status', ['日志采集异常','参数补查失败'])
def test_failure_can_be_selected_again_without_hidden_status_exclusion(status):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app.precheck_task_tree = SimpleNamespace(get_children=lambda:['row'],item=lambda *_:{})
    app.precheck_task_tree.item = lambda *_: ('1','com.example.game','app-id',status)
    app._precheck_tasks = {'row':SimpleNamespace(package_name='com.example.game',completed=False)}
    app._precheck_task_is_blacklisted = lambda *_:False
    assert len(app._automation_eligible_precheck_tasks({'is_g99':False})) == 1


def test_unknown_review_code_no_longer_defaults_to_capture_failure():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_current_package_name = lambda:'com.example.game'
    app._automation_comment_review = Mock()
    app._automation_complete_detection_review_sync({'code':'OTHER_REVIEW','message':'other error'})
    assert app._automation_comment_review.call_args.args[2] == '工具执行异常：other error'
