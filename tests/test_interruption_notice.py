"""Queue interruption presentation: no Tk windows, device or external writes."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from automation_checkpoint import interruption_notice, new_batch_checkpoint
from batch_progress import BatchProgress
from gui import APKToolApp


def checkpoint():
    tasks = [SimpleNamespace(gid=str(i), package_name=f'com.example.task{i}') for i in range(3)]
    saved = new_batch_checkpoint([(str(i), task) for i, task in enumerate(tasks)],
                                 replay_timeout_seconds=300)
    saved.update(status='interrupted', current_index=1, stage='preparing',
                 last_error='ADB 连接中断，请重新连接设备')
    saved['tasks'][0]['result'] = 'success'
    return saved


def app(saved=None):
    a = object.__new__(APKToolApp)
    a._automation_checkpoint = saved
    a._automation_running = a._precheck_running = False
    a._automation_status = Mock()
    a._automation_batch_progress_state = dict(total=3, completed=1, position=2,
                                             stage='等待开始', package_name='')
    a.automation_batch_stage_var = Mock()
    a.automation_batch_progress_text_var = Mock()
    a._automation_checkpoint_status = Mock()
    a._automation_resume_btn = Mock()
    a._automation_discard_checkpoint_btn = Mock()
    return a


def test_saved_reason_stage_and_pending_count_are_shown_without_mutating_checkpoint():
    saved = checkpoint()
    before = deepcopy(saved)
    notice = interruption_notice(saved)
    assert notice['remaining'] == 2
    assert notice['package_name'] == 'com.example.task1'
    assert notice['stage'] == 'ADB 前置'
    assert notice['reason'] == saved['last_error']
    assert '前置步骤' in notice['guidance']
    assert saved == before


def test_running_queue_label_is_not_presented_as_a_stopped_previous_queue():
    saved = checkpoint()
    saved['status'] = 'active'
    a = app(saved)
    a._automation_running = True
    before = deepcopy(saved)
    a._automation_refresh_checkpoint_ui()
    text = a._automation_checkpoint_status.config.call_args.kwargs['text']
    assert text.startswith('当前队列正在处理 com.example.task1')
    assert '剩余 2 个（含当前包）' in text
    assert '上次队列停在' not in text
    assert a._automation_resume_btn.configure.call_args.kwargs['state'] == 'disabled'
    assert saved == before


def test_idle_saved_queue_keeps_recovery_label():
    a = app(checkpoint())
    a._automation_refresh_checkpoint_ui()
    text = a._automation_checkpoint_status.config.call_args.kwargs['text']
    assert text.startswith('上次队列停在')
    assert a._automation_resume_btn.configure.call_args.kwargs['state'] == 'normal'


def test_structured_vpn_interruption_takes_precedence_over_old_error():
    saved = checkpoint()
    saved['interruption'] = {'code': 'CLASH_VPN_NOT_CONNECTED', 'message': 'Clash VPN 未连接'}
    assert interruption_notice(saved)['reason'] == 'Clash VPN 未连接'


def test_completed_current_index_uses_the_first_unfinished_package():
    saved = checkpoint()
    saved['current_index'] = 0
    assert interruption_notice(saved)['package_name'] == 'com.example.task1'


@pytest.mark.parametrize('stage,expected', [('fields_detected', '参数回填'),
                                           ('backend_verified', '重新校验后台')])
def test_recovery_guidance_matches_the_saved_safe_stage(stage, expected):
    saved = checkpoint()
    saved['stage'] = stage
    assert expected in interruption_notice(saved)['guidance']


def test_legacy_active_record_without_error_does_not_invent_a_cause():
    saved = checkpoint()
    saved.update(status='active', last_error='')
    assert '未记录具体中断原因' in interruption_notice(saved)['reason']


@pytest.mark.parametrize('saved', [None, {}, {'schema_version': -1}])
def test_invalid_records_do_not_display_an_alert(saved):
    assert interruption_notice(saved) is None


def test_running_or_finished_queue_is_not_an_interruption():
    saved = checkpoint()
    assert interruption_notice(saved, running=True) is None
    for record in saved['tasks']:
        record['result'] = 'success'
    assert interruption_notice(saved) is None


def test_refresh_replaces_waiting_status_and_stage_with_interruption():
    a = app(checkpoint())
    a._automation_refresh_checkpoint_ui()
    assert '适配已中断' in a._automation_status.config.call_args.kwargs['text']
    assert 'ADB 连接中断' in a._automation_status.config.call_args.kwargs['text']
    assert a._automation_batch_progress_state['stage'] == '适配已中断，等待恢复'
    assert 'com.example.task1' in a.automation_batch_stage_var.set.call_args.args[0]
    assert a._automation_resume_btn.configure.call_args.kwargs['state'] == 'normal'


def test_late_summary_or_stage_update_cannot_erase_an_idle_interruption():
    a = app(checkpoint())
    a._automation_refresh_checkpoint_ui()
    a._automation_set_status('批量自动适配 0/1', '#ef6c00')
    a._automation_update_batch_progress(stage='等待开始', package_name='')
    assert '适配已中断' in a._automation_status.config.call_args.kwargs['text']
    assert a._automation_batch_progress_state['stage'] == '适配已中断，等待恢复'


def test_startup_without_live_counters_shows_saved_queue_instead_of_not_started():
    a = app(checkpoint())
    a._automation_batch_progress_state.update(total=0, completed=0, position=0)
    a._automation_refresh_checkpoint_ui()
    assert '待处理 2 个任务' in a.automation_batch_progress_text_var.set.call_args.args[0]
    assert '已中断' in a.automation_batch_stage_var.set.call_args.args[0]


def test_resume_hides_interruption_and_allows_running_progress():
    a = app(checkpoint())
    a._automation_running = True
    a._automation_refresh_checkpoint_ui()
    a._automation_set_status('正在检查设备')
    a._automation_update_batch_progress(stage='聚合检测')
    assert a._automation_status.config.call_args.kwargs['text'] == '正在检查设备'
    assert a._automation_batch_progress_state['stage'] == '聚合检测'
    assert a._automation_resume_btn.configure.call_args.kwargs['state'] == 'disabled'


def test_discard_clears_notice_without_replacing_new_status():
    a = app(checkpoint())
    a._automation_checkpoint_store = Mock()
    a._automation_log = Mock()
    a._automation_discard_checkpoint()
    a._automation_set_status('就绪')
    assert a._automation_current_interruption_notice() is None
    a._automation_checkpoint_store.clear.assert_called_once()
    assert a._automation_status.config.call_args.kwargs['text'] == '就绪'


def test_unrelated_checkpoint_does_not_overwrite_another_operation():
    a = app(checkpoint())
    operation = BatchProgress()
    operation.add([('other', SimpleNamespace(gid='other', package_name='com.other'))])
    a._batch_operation = operation
    a._automation_checkpoint['operation_progress'] = {'id': 'older-operation', 'rows': {}}
    a._automation_set_status('本批处理已结束')
    a._automation_update_batch_progress(stage='全部处理完成')
    assert a._automation_status.config.call_args.kwargs['text'] == '本批处理已结束'
    assert a._automation_batch_progress_state['stage'] == '全部处理完成'


def test_unrelated_selected_single_task_keeps_its_status():
    a = app(checkpoint())
    a.automation_task_gid_var = Mock()
    a.automation_task_gid_var.get.return_value = 'another-single-task'
    a._automation_set_status('单包回放已结束')
    assert a._automation_status.config.call_args.kwargs['text'] == '单包回放已结束'


def test_owning_operation_keeps_cumulative_counts_and_still_marks_interruption():
    a = app(checkpoint())
    operation = BatchProgress()
    operation.add([(r['gid'], SimpleNamespace(**r)) for r in a._automation_checkpoint['tasks']])
    operation.record(SimpleNamespace(package_name='com.example.task0'), 'succeeded', '适配已结束')
    a._batch_operation = operation
    a._automation_checkpoint['operation_progress'] = operation.state()
    a._automation_refresh_checkpoint_ui()
    assert '已完成 1/3' in a.automation_batch_progress_text_var.set.call_args.args[0]
    assert '适配已中断' in a.automation_batch_stage_var.set.call_args.args[0]
    assert operation.counts()['completed'] == 1
