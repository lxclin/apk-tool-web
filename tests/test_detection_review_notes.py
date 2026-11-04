"""Capture failures must identify the cause and never become empty-ad verdicts."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess

import pytest

from detection_review_notes import archive_failure, supplement_failure, LOG_CODE, SUPPLEMENT_CODE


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
    assert app._automation_comment_review.call_args.args[2] == '自动化检测异常'
