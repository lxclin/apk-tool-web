from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from automation_errors import specific_review_status, is_specific_review_status
from foreground_state import foreground_review_message
from auto_asana.main import (AsanaPrecheckTask, classify_precheck_workflow_stages,
                             reset_automation_failed_tasks_for_date)
from daily_summary import DailyComment, classify_task_comments


@pytest.mark.parametrize(('check', 'expected'), [
    ({'status': 'other_foreground'}, '检测时进入其他应用'),
    ({'status': 'focus_changed'}, '检测页面切换'),
    ({'status': 'focus_ambiguous'}, '当前页面信息冲突'),
    ({'status': 'focus_unavailable'}, '当前页面信息读取失败'),
    ({'status': 'cancelled'}, '页面检查已取消'),
    ({'status': 'invalid_package'}, '目标包名无效'),
    ({'status': 'other_foreground', 'samples': [{'package': 'com.android.permissioncontroller'}]},
     '系统权限弹窗阻挡检测'),
    ({'status': 'other_foreground', 'launch_diagnosis': True,
      'samples': [{'package': 'com.android.vending'}]}, '启动后停留Google Play'),
])
def test_foreground_reason_matches_live_gui_and_asana_refresh(check, expected):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_fields = {'_foreground_review_required': check}
    app._automation_current_package_name = lambda: 'com.example.app'
    app._automation_comment_review = Mock()
    app._automation_complete_foreground_review_sync()
    code, message, status = app._automation_comment_review.call_args.args
    assert code == 'APP_FOREGROUND_NOT_CONFIRMED' and status == expected
    assert '自动化检测异常' not in message
    restored = classify_precheck_workflow_stages([
        {'text': f'【APK Tool 自动化适配：{code}】\n{message}'}])
    assert restored.workflow_status == expected
    assert restored.final_business_status == expected
    assert is_specific_review_status(expected)


@pytest.mark.parametrize(('reason', 'expected'), [
    ('检测期间页面发生切换，无法完成本轮检测', '检测页面切换'),
    ('系统权限弹窗占用前台，目标应用尚未进入检测页面', '系统权限弹窗阻挡检测'),
    ('启动检查时显示Google Play页面，尚未确认目标应用持续运行', '启动后停留Google Play'),
    ('ADB未读到有效的当前页面信息', '当前页面信息读取失败'),
])
@pytest.mark.parametrize('marker', ['页面预检', '自动化适配'])
def test_legacy_comments_restore_specific_reason_instead_of_banned_status(reason, expected, marker):
    text = f'【APK Tool {marker}：APP_FOREGROUND_NOT_CONFIRMED】\n自动化检测异常：{reason}，需人工检查'
    state = classify_precheck_workflow_stages([{'text': text}])
    assert state.workflow_status == expected
    assert state.terminal  # Keep the original retry/decision policy.


def test_unrelated_log_appendix_cannot_change_foreground_reason():
    text = '自动化检测异常：ADB未读到有效的当前页面信息\n关键日志：系统权限弹窗占用前台'
    assert specific_review_status('APP_FOREGROUND_NOT_CONFIRMED', text) == '当前页面信息读取失败'


def test_mixed_foreground_owners_are_not_a_confirmed_permission_block():
    check = {'status': 'other_foreground', 'samples': [
        {'package': 'com.android.permissioncontroller'}, {'package': 'com.other'}]}
    assert specific_review_status('APP_FOREGROUND_NOT_CONFIRMED', fields={
        '_foreground_review_required': check}) == '检测时进入其他应用'


def test_permission_block_survives_pending_device_supplements():
    from automation_adaptation import detect_aggregation_with_one_retry
    from foreground_state import apply_foreground_review

    focus = {'package': 'com.android.permissioncontroller', 'activity': '.permission.ui.GrantPermissionsActivity'}
    check = {'status': 'other_foreground', 'samples': [focus, focus]}
    blocked = apply_foreground_review({'fields': {
        '_device_supplements_deferred': True, '_autodetector_report_complete': False,
    }}, check)
    fields = dict(blocked['fields'], ok=False, error=blocked['message'])
    supplement = Mock(return_value={'ok': True, '_autodetector_report_complete': False})
    result = detect_aggregation_with_one_retry('com.example.app', Mock(), first_fields=fields,
                                               final_supplement_fields=supplement)
    assert result['code'] == 'APP_FOREGROUND_NOT_CONFIRMED'
    assert result['message'].startswith('系统权限弹窗阻挡检测')
    supplement.assert_not_called()


@pytest.mark.parametrize(('change', 'expected'), [
    ({'platform_changed': True, 'earlier_platform': 'MAX', 'current_platform': 'AdMob'}, '复检聚合类型变化'),
    ({'lost_formats': ['插屏聚合id']}, '复检广告ID缺失'),
    ({'platform_changed': True, 'earlier_platform': 'MAX', 'current_platform': 'AdMob',
      'lost_formats': ['插屏聚合id']}, '复检聚合类型变化且广告ID缺失'),
])
def test_retry_change_keeps_its_actual_cause_through_comment_restore(change, expected):
    from detection_history import review_message
    fields = {'_detection_retry_regression': change}
    message = review_message(fields)
    assert specific_review_status('DETECTION_RETRY_CHANGED', message, fields) == expected
    state = classify_precheck_workflow_stages([
        {'text': '【APK Tool 自动化适配：DETECTION_RETRY_CHANGED】\n' + message}])
    assert state.workflow_status == expected and state.final_business_status == expected
    assert classify_task_comments('com.demo', [DailyComment(
        '【APK Tool 自动化适配：DETECTION_RETRY_CHANGED】\n' + message)])['aggregation_state'] == 'review'


@pytest.mark.parametrize('status', ['系统权限弹窗阻挡检测', '检测页面切换',
                                  '复检广告ID缺失', '预检程序异常：AttributeError: bad value'])
def test_precise_status_remains_resettable_without_rewriting_history(status):
    task = AsanaPrecheckTask('task', 'com.demo', 'com.demo', '', '', workflow_status=status)
    client = SimpleNamespace(stories=SimpleNamespace(create_comment=Mock()))
    with patch('auto_asana.main.get_asana_tasks_for_date', return_value={'tasks': [task]}):
        result = reset_automation_failed_tasks_for_date(client, 'project', {'task'})
    assert result['reset_gids'] == {'task'}
    assert result['tasks'][0].workflow_status == '待处理'


def test_precheck_program_exception_keeps_error_type_and_detail_in_restored_state():
    text = '【APK Tool 自动化适配：PRECHECK_TASK_EXCEPTION】\n预检程序异常：AttributeError: invalid decode'
    state = classify_precheck_workflow_stages([{'text': text}])
    assert state.workflow_status == '预检程序异常：AttributeError: invalid decode'
    assert classify_task_comments('com.demo', [DailyComment(text)])['aggregation_state'] == 'review'


def test_later_success_still_overrides_foreground_review():
    state = classify_precheck_workflow_stages([
        {'text': '【APK Tool 自动化适配：APP_FOREGROUND_NOT_CONFIRMED】\n检测页面切换'},
        {'text': '【APK Tool 自动化适配：AGGREGATION_REPLAY_SUCCESS】\n聚合适配完成'},
    ])
    assert state.workflow_status == '聚合适配成功'


@pytest.mark.parametrize(('check', 'expected'), [
    ({'status': 'focus_changed'}, '检测页面切换'),
    ({'status': 'other_foreground', 'samples': [{'package': 'com.android.permissioncontroller'}]},
     '系统权限弹窗阻挡检测'),
    ({'status': 'other_foreground', 'launch_diagnosis': True,
      'samples': [{'package': 'com.android.vending'}]}, '启动后停留Google Play'),
])
def test_shared_desktop_web_precheck_conversion_uses_the_same_reason(check, expected):
    from auto_asana.main import build_precheck_asana_comment
    from batch_progress import BatchProgress, batch_status_hint
    from daily_summary import render_daily_summary
    from datetime import date
    from workflow_engine import precheck_comment_result, precheck_task_status
    launch = dict(code='APP_FOREGROUND_NOT_CONFIRMED', ok=False,
                  message=foreground_review_message(check), fields={'_foreground_review_required': check})
    assert precheck_task_status({'launch_result': launch}) == expected
    assert precheck_task_status({'launch_result': {**launch, 'fields': {}}}) == expected
    result = {'package_name': 'com.demo', 'launch_result': launch}
    task = SimpleNamespace(package_name='com.demo', gid='task')
    operation = BatchProgress()
    operation.add([('', task)])
    operation.precheck(task, result)
    assert operation.counts()['needs_review'] == 1
    assert operation.counts()['pending'] == 0
    assert f'待人工检查：com.demo（{expected}）' in batch_status_hint(operation.state())['text']
    comment = build_precheck_asana_comment(precheck_comment_result(result))
    state = classify_precheck_workflow_stages([{'text': comment}])
    assert state.workflow_status == expected
    daily = classify_task_comments('com.demo', [DailyComment(comment)])
    assert daily['aggregation_state'] == 'review'
    summary = render_daily_summary(date(2026, 11, 19), [], [], [], reviews=[
        {'package_name': 'com.demo', 'reason': daily['aggregation_reason']},
    ])
    assert f'1个待人工检查\ncom.demo：{expected}' in summary


def test_absent_historical_detail_does_not_invent_a_page_read_failure():
    assert specific_review_status('APP_FOREGROUND_NOT_CONFIRMED') == '页面检查原因未记录'
    assert specific_review_status('APP_FOREGROUND_NOT_CONFIRMED', '前台状态未确认，待复检') == '页面检查原因未记录'
