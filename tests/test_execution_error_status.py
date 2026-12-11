"""Tool exceptions remain actionable and cannot become APK business verdicts."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from automation_errors import execution_error_message, execution_error_status
from auto_asana.main import (automation_failure_status, classify_precheck_workflow_stages,
                             reset_automation_failed_tasks_for_date, AsanaPrecheckTask)
from daily_summary import DailyComment, classify_task_comments, render_daily_summary


def app_without_window():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._safe_after = lambda _ms, fn, *args: fn(*args)
    app._automation_batch_active = False
    app._automation_precheck_item_id = 'row'
    app._automation_finish_report = Mock()
    app._automation_set_status = Mock()
    app._set_precheck_task_status = Mock()
    app._automation_log = Mock()
    app._automation_current_task_gid = Mock(return_value='task')
    app._automation_asana_client = Mock(return_value=object())
    return app


@pytest.mark.parametrize('code', ['TOOL_EXECUTION_ERROR', 'AUTOMATION_FAILED', ''])
def test_new_and_legacy_generic_errors_use_review_and_preserve_reason(code):
    app = app_without_window()
    message = execution_error_message(KeyError('task row missing'), '提取并校验聚合参数')
    with patch('gui.add_automation_comment_once') as write:
        app._automation_comment_failure(code, message)
    assert app._automation_task_outcome == 'needs_review'
    app._automation_finish_report.assert_called_once_with(
        'needs_review', 'TOOL_EXECUTION_ERROR', message)
    assert write.call_args.args[2:] == ('TOOL_EXECUTION_ERROR', message)
    status = app._automation_set_status.call_args.args[0]
    assert '提取并校验聚合参数' in status and 'KeyError' in status
    assert '自动化失败' not in status and '暂不适配' not in message


@pytest.mark.parametrize(('code', 'expected'), [
    ('AF_KEY_EMPTY', 'af_key为空'), ('BACKEND_SUBMIT_FAILED', '后台提交失败'),
    ('BACKEND_PROTECTION_FAILED', '后台保护检查未通过'),
    ('BACKEND_READBACK_MISMATCH', '后台回读待确认'), ('APP_CRASHED', '包体闪退'),
    ('AD_REPLAY_FAILED', '回放失败'), ('AUTOMATION_PREPARE_FAILED', '参数提取异常'),
])
def test_specific_failure_is_consistent_in_ui_and_refreshed_asana(code, expected):
    app = app_without_window()
    with patch('gui.add_automation_comment_once'):
        app._automation_comment_failure(code, '具体原因已记录')
    assert app._automation_set_status.call_args.args[0] == expected
    app._set_precheck_task_status.assert_called_with('row', expected)
    stages = classify_precheck_workflow_stages([
        {'text': f'【APK Tool 自动化适配：{code}】\n具体原因已记录'}])
    assert stages.workflow_status == expected


@pytest.mark.parametrize('code', ['TOOL_EXECUTION_ERROR', 'AUTOMATION_FAILED'])
def test_tool_error_history_preserves_detail_is_resettable_and_not_in_daily_failures(code):
    message = '自动化执行失败: unexpected keyword argument status'
    text = f'【APK Tool 自动化适配：{code}】\n{message}'
    stages = classify_precheck_workflow_stages([{'text': text}])
    assert stages.workflow_status.startswith('工具执行异常：')
    assert 'unexpected keyword argument' in stages.workflow_status
    assert not stages.terminal
    result = classify_task_comments('com.demo', [DailyComment(text)])
    assert result['aggregation_state'] == 'review'
    summary = render_daily_summary(date(2026, 11, 6), [], [
        dict(package_name='com.demo', state=result['aggregation_state'],
             reason=result['aggregation_reason'])], [])
    assert 'com.demo' not in summary and '自动化失败' not in summary
    task = AsanaPrecheckTask(gid='task', name='com.demo', package_name='com.demo',
                            workflow_status=stages.workflow_status, up2_appid='', gp_link='')
    client = SimpleNamespace(stories=SimpleNamespace(create_comment=Mock()))
    with patch('auto_asana.main.get_asana_tasks_for_date', return_value={'tasks': [task]}):
        reset = reset_automation_failed_tasks_for_date(client, 'project', {'task'})
    assert reset['reset_gids'] == {'task'}
    assert reset['tasks'][0].workflow_status == '待处理'


def test_later_success_and_explicit_business_reason_still_override_tool_error():
    error = {'text': '【APK Tool 自动化适配：TOOL_EXECUTION_ERROR】\n工具执行异常：KeyError'}
    stages = classify_precheck_workflow_stages([error,
        {'text': '【APK Tool 自动化适配：AGGREGATION_REPLAY_SUCCESS】\n聚合适配完成'}])
    assert stages.workflow_status == '聚合适配成功'
    result = classify_task_comments('com.demo', [DailyComment(error['text']),
        DailyComment('全网无包，暂不适配')])
    assert result['aggregation_state'] == 'not_adapted'
    assert result['aggregation_reason'] == '全网无包，暂不适配'


def test_unmapped_code_keeps_actual_reason_instead_of_old_generic_status():
    status = automation_failure_status('NEW_INTERNAL_ERROR', '配置文件不可读')
    assert status == '工具执行异常：配置文件不可读'
    assert len(execution_error_status('x' * 300)) <= 120


def test_execution_error_row_remains_eligible_for_operator_retry():
    app = app_without_window()
    task = SimpleNamespace(package_name='com.demo', completed=False)
    app._precheck_tasks = {'row': task}
    app._precheck_task_is_blacklisted = Mock(return_value=False)
    status = execution_error_message(RuntimeError('task missing'), '读取任务').splitlines()[0]
    app.precheck_task_tree = SimpleNamespace(
        get_children=lambda: ['row'], item=lambda *_: (1, 'com.demo', '', status))
    assert app._automation_eligible_precheck_tasks({}) == [('row', task)]


def test_asana_script_still_imports_from_its_own_directory_without_project_pythonpath():
    import subprocess
    import sys
    from pathlib import Path
    subprocess.run([sys.executable, '-I', '-c',
        "import runpy; runpy.run_path('main.py', run_name='_standalone_probe')"],
        cwd=Path(__file__).resolve().parents[1] / 'auto_asana',
        capture_output=True, check=True, timeout=10)


def test_backend_protection_failure_stays_a_backend_issue_in_restored_stages():
    message = '后台数据保护检查未通过，未写入：后台列表接口超时'
    text = '【APK Tool 自动化适配：BACKEND_PROTECTION_FAILED】\n' + message
    stages = classify_precheck_workflow_stages([{'text': text}])
    assert stages.workflow_status == '后台保护检查未通过'
    assert stages.backend_submission_status == '后台保护检查未通过'
    assert not stages.final_business_status
    assert automation_failure_status('TOOL_EXECUTION_ERROR', 'NameError: test').startswith('工具执行异常')


def test_backend_guard_for_missing_max_key_reuses_existing_app_lovin_status():
    code = 'BACKEND_PROTECTION_FAILED'
    reason = '后台数据保护检查未通过，未写入：本次缺少后台已有参数，停止覆盖：manual_applovin_sdk_key'
    existing = automation_failure_status('APPLOVIN_SDK_KEY_EMPTY')
    app = app_without_window()
    with patch('gui.add_automation_comment_once') as write:
        app._automation_comment_failure(code, reason)
    app._set_precheck_task_status.assert_called_once_with('row', existing)
    write.assert_called_once_with(app._automation_asana_client.return_value, 'task', code, reason)
    comment = f'【APK Tool 自动化适配：{code}】\n{reason}'
    stages = classify_precheck_workflow_stages([{'text': comment}])
    assert stages.workflow_status == existing
    assert stages.backend_submission_status == '后台保护检查未通过'
    assert automation_failure_status(code, reason + ', aggr_jilishipin_id') == '后台保护检查未通过'


def test_manual_replay_pass_survives_a_missing_existing_parameter_guard():
    guard = {'text': '【APK Tool 自动化适配：BACKEND_PROTECTION_FAILED】\n'
                    '后台数据保护检查未通过，未写入：本次缺少后台已有参数，停止覆盖：aggr_jilishipin_id'}
    manual = {'text': '聚合回放通过'}
    for stories in ([guard, manual], [manual, guard]):
        stages = classify_precheck_workflow_stages(stories)
        assert stages.workflow_status == stages.final_business_status == '聚合适配成功'
        assert stages.backend_submission_status == '后台保护检查未通过'
        assert not stages.interstitial_replay_status and not stages.rewarded_replay_status

    reset = {'text': '【APK Tool 自动化适配：RECHECK_REQUESTED】'}
    for intervening in (reset, {'text': '聚合回放未通过'}):
        stages = classify_precheck_workflow_stages([manual, intervening, guard])
        assert stages.workflow_status == '后台保护检查未通过'

    stage = classify_precheck_workflow_stages([guard, {'text': '聚合回放未通过'}])
    assert stage.workflow_status == '回放失败'

    partial = {'text': '【APK Tool 自动化适配：AGGREGATION_REPLAY_PARTIAL_SUCCESS】\n'
                       '插屏广告：回放成功\n激励视频：未确认展示'}
    stage = classify_precheck_workflow_stages([partial, guard])
    assert stage.workflow_status == '聚合适配成功'
    assert stage.interstitial_replay_status == '回放成功'
    assert stage.rewarded_replay_status == '未确认展示'


@pytest.mark.parametrize('comment', [
    '聚合适配通过',
    '聚合回放通过',
    '人工复测：聚合回放结果已通过（插屏已展示）',
    '说明：\n聚合广告回放：确认成功，动作适配待处理',
    'MAX 聚合适配验证已经完成。',
])
def test_task_status_matches_manual_aggregation_success_variants(comment):
    stages = classify_precheck_workflow_stages([
        {'text': '【APK Tool 自动化适配：BACKEND_PROTECTION_FAILED】'},
        {'text': comment},
    ])
    assert stages.workflow_status == stages.final_business_status == '聚合适配成功'
    assert stages.terminal


@pytest.mark.parametrize('comment', [
    '聚合回放未通过',
    '聚合适配通过了吗？',
    '未确认聚合回放通过',
    '请确认：聚合回放通过与否',
    '如果聚合回放通过后再做动作适配',
    '聚合回放通过，聚合回放复测未通过',
    '聚合回放待验证，动作适配通过',
])
def test_task_status_does_not_count_negation_or_hypothesis_as_aggregation_success(comment):
    stages = classify_precheck_workflow_stages([{'text': comment}])
    assert stages.workflow_status != '聚合适配成功'
    assert stages.final_business_status != '聚合适配成功'


@pytest.mark.parametrize(('code','message'), [
    ('BACKEND_PACKAGE_NOT_FOUND','包体已下架\n当前CP后台没有记录'),
    ('BACKEND_PROTECTION_FAILED','后台数据保护检查未通过，未写入：后台未找到精确包名，未执行写入'),
])
def test_cp_missing_label_is_consistent_live_history_and_daily(code, message):
    app = app_without_window()
    with patch('gui.add_automation_comment_once'):
        app._automation_comment_failure(code, message)
    assert app._automation_task_outcome == 'not_adapted'
    app._automation_finish_report.assert_called_once_with('skipped','BACKEND_PACKAGE_NOT_FOUND',message)
    app._automation_set_status.assert_called_once_with('包体已下架','#ef6c00')
    app._set_precheck_task_status.assert_called_once_with('row','包体已下架')
    text = f'【APK Tool 自动化适配：{code}】\n{message}'
    stages = classify_precheck_workflow_stages([{'text':text}])
    assert stages.workflow_status == stages.final_business_status == '包体已下架'
    assert stages.backend_submission_status == '本次未提交'
    assert stages.terminal
    daily = classify_task_comments('com.demo',[DailyComment(text)])
    assert daily['aggregation_state'] == 'not_adapted'
    assert daily['aggregation_reason'] == '包体已下架'
    summary = render_daily_summary(date(2026,11,18),[],
        [dict(package_name='com.demo', state='not_adapted', reason='包体已下架')],[])
    assert '包体已下架' in summary


def test_later_success_supersedes_historical_delisted_label():
    stages = classify_precheck_workflow_stages([
        {'text':'【APK Tool 自动化适配：BACKEND_PACKAGE_NOT_FOUND】\n包体已下架'},
        {'text':'【APK Tool 自动化适配：AGGREGATION_REPLAY_SUCCESS】\n聚合适配完成'}])
    assert stages.workflow_status == '聚合适配成功'


def test_late_download_and_detection_comments_do_not_reopen_delisted_task():
    comments = [
        '【APK Tool 自动化适配：BACKEND_PACKAGE_NOT_FOUND】\n包体已下架',
        '【APK Tool 自动化适配：DETECTION_REPORT_INCOMPLETE】\n检测器本轮未输出最终判断',
        '【APK Tool 自动化适配：THIRD_PARTY_CHECK_FAILED】\n第三方下载待确认',
    ]
    stages = classify_precheck_workflow_stages([{'text': text} for text in comments])
    assert stages.workflow_status == stages.final_business_status == '包体已下架'
    assert stages.terminal
    daily = classify_task_comments('com.demo', [DailyComment(text) for text in comments])
    assert daily['aggregation_reason'] == '包体已下架'

    comments.insert(1, '【APK Tool 自动化适配：RECHECK_REQUESTED】\n指定重试')
    stages = classify_precheck_workflow_stages([{'text': text} for text in comments])
    assert stages.workflow_status == '第三方下载待确认'
    assert not stages.terminal
    daily = classify_task_comments('com.demo', [DailyComment(text) for text in comments])
    assert daily['aggregation_state'] == 'review'


def test_automatic_queue_uses_delisted_task_state_even_if_row_is_stale():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._precheck_tasks = {'row': AsanaPrecheckTask('task', 'demo', 'com.demo', 'appid', '')}
    app._precheck_new_task_gids = set()
    app._precheck_task_is_blacklisted = Mock(return_value=False)
    app.precheck_task_tree = Mock()
    app.precheck_task_tree.get_children.return_value = ['row']
    app.precheck_task_tree.item.return_value = (1, 'com.demo', '', '待处理')

    app._set_precheck_task_status('row', '包体已下架')
    assert app._precheck_tasks['row'].workflow_terminal
    assert app._automation_eligible_precheck_tasks({'is_g99': True}) == []
    app._set_precheck_task_status('row', '安装完成')
    assert app._precheck_tasks['row'].workflow_status == '包体已下架'
    app._set_precheck_task_status('row', '待处理', True)
    assert len(app._automation_eligible_precheck_tasks({'is_g99': True})) == 1
