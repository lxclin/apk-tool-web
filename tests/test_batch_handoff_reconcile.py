from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest
from batch_progress import BatchProgress
from foreground_state import EarlyForegroundGuard
from gui import APKToolApp


def task(package, gid):
    return SimpleNamespace(package_name=package, gid=gid, completed=False)


def app(statuses):
    a = object.__new__(APKToolApp)
    a._precheck_tasks = {str(i): task(pkg, str(i)) for i, (pkg, status) in enumerate(statuses)}
    a.precheck_task_tree = Mock(); a.precheck_task_tree.get_children.return_value = list(a._precheck_tasks)
    a.precheck_task_tree.item.side_effect = lambda item, *_a, **_kw: (item, statuses[int(item)][0], '', statuses[int(item)][1])
    a._precheck_task_is_blacklisted = Mock(return_value=False)
    a._precheck_running = a._automation_running = False
    a._precheck_status = Mock(); a._automation_log = Mock()
    a._automation_update_batch_progress = Mock(); a._automation_run_eligible_batch = Mock(return_value=True)
    a._refresh_completed_background_downloads = Mock()
    op = BatchProgress(); op.add(list(a._precheck_tasks.items())); a._batch_operation = op
    return a, op


def test_four_task_batch_cannot_say_all_done_while_one_remains():
    a, op = app([('com.mico', '有广告'), ('com.crash', '包体闪退'),
                 ('com.radar', '待人工检查'), ('com.other', '其他归因')])
    op.record(a._precheck_tasks['1'], 'crashed', '预检闪退')
    op.record(a._precheck_tasks['2'], 'needs_review', '适配待检查')
    op.record(a._precheck_tasks['3'], 'other', '适配其他归因')
    assert op.counts()['completed'] == 3 and len(op.pending_rows()) == 1
    assert op.end_stage() == '当前子队列已结束，仍有1项未完成'


def test_installed_has_ads_is_eligible_but_uninstalled_has_ads_is_not(monkeypatch):
    a, _ = app([('com.installed', '有广告'), ('com.uninstalled', '有广告')])
    monkeypatch.setattr('gui.is_package_installed', lambda pkg: pkg == 'com.installed')
    queue = a._automation_eligible_precheck_tasks({'is_g99': False})
    assert [t.package_name for _, t in queue] == ['com.installed']


def test_has_ads_does_not_bypass_blacklist(monkeypatch):
    a, _ = app([('com.installed', '有广告')])
    a._precheck_task_is_blacklisted.return_value = True
    installed = Mock(return_value=True); monkeypatch.setattr('gui.is_package_installed', installed)
    assert not a._automation_eligible_precheck_tasks({'is_g99': False})
    installed.assert_not_called()


def test_handoff_only_resumes_unfinished_in_scope_once(monkeypatch):
    a, op = app([('com.mico', '有广告'), ('com.done', '待人工检查')])
    op.record(a._precheck_tasks['1'], 'needs_review', '适配已结束')
    monkeypatch.setattr('gui.is_package_installed', lambda _: True)
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op)
    a._automation_run_eligible_batch.assert_called_once_with(task_gids={'0'}, operation=op)
    a._batch_reconcile_pending(op)
    a._automation_run_eligible_batch.assert_called_once()
    assert 'com.mico' in a._precheck_status.config.call_args.kwargs['text']
    assert op.counts()['pending'] == 1  # Scheduling is not completion.


@pytest.mark.parametrize('status', ['Google登录待人工确认', '登录入口待复检', '已加黑', '检查中', '新增待预检', '有广告'])
def test_pending_but_not_eligible_is_visible_and_never_force_enqueued(monkeypatch, status):
    a, op = app([('com.pending', status)])
    monkeypatch.setattr('gui.is_package_installed', lambda _: False)
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op)
    a._automation_run_eligible_batch.assert_not_called()
    assert status in a._precheck_status.config.call_args.kwargs['text']
    assert 'com.pending' in a._automation_log.call_args.args[0]


@pytest.mark.parametrize('flag', ['_precheck_running', '_automation_running', '_closing', '_batch_reconciling'])
def test_running_or_closing_workflow_is_not_reentered(flag):
    a, op = app([('com.pending', '待处理')]); setattr(a, flag, True)
    a._batch_reconcile_pending(op)
    a._refresh_completed_background_downloads.assert_not_called()
    a._automation_run_eligible_batch.assert_not_called()


def test_stale_operation_cannot_resume_tasks_in_a_new_batch():
    a, old = app([('com.pending', '待处理')]); a._batch_operation = BatchProgress()
    a._batch_reconcile_pending(old)
    a._refresh_completed_background_downloads.assert_not_called()


def test_precheck_failure_reports_pending_without_automatic_continuation(monkeypatch):
    a, op = app([('com.pending', '待处理')])
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op, allow_continue=False)
    a._automation_run_eligible_batch.assert_not_called()
    assert 'com.pending' in a._precheck_status.config.call_args.kwargs['text']


def test_no_pending_is_the_only_all_done_state():
    a, op = app([('com.done', '已完成')]); op.record(a._precheck_tasks['0'], 'succeeded', '适配完成')
    assert op.end_stage() == '全部处理完成'
    a._batch_reconcile_pending(op)
    a._automation_update_batch_progress.assert_called_once_with(stage='全部处理完成')
    a._automation_run_eligible_batch.assert_not_called()


def focus(package, status='other_foreground'):
    return {'confirmed': status == 'target_foreground', 'status': status,
            'samples': [{'package': package, 'status': status}] * 2}


def test_radar_can_recover_a_second_distinct_foreground_loss_after_recovery():
    guard = EarlyForegroundGuard()
    assert guard.observe(focus('com.mico'), 15) == 'reopen'
    assert guard.observe(focus('com.radar', 'target_foreground'), 23) == 'continue'
    assert guard.observe(focus('com.radar', 'target_foreground'), 38) == 'continue'
    assert guard.observe(focus('com.android.vending'), 53) == 'reopen'
    assert guard.reopen_attempts == 2
    assert guard.observe(focus('com.android.vending'), 61) == 'review'


def test_consecutive_same_blocker_is_not_reopened_twice():
    guard = EarlyForegroundGuard()
    assert guard.observe(focus('com.other'), 15) == 'reopen'
    assert guard.observe(focus('com.other'), 23) == 'review'
    assert guard.reopen_attempts == 1


def test_two_reopen_cap_still_applies_after_successful_recoveries():
    guard = EarlyForegroundGuard()
    guard.observe(focus('com.other'), 15)
    guard.observe(focus('com.target', 'target_foreground'), 23)
    guard.observe(focus('com.android.vending'), 38)
    guard.observe(focus('com.target', 'target_foreground'), 46)
    assert guard.observe(focus('com.other'), 61) == 'review'
    assert guard.reopen_attempts == 2


def test_permission_dialog_is_never_reopened_as_a_foreign_app():
    guard = EarlyForegroundGuard()
    assert guard.observe(focus('com.android.permissioncontroller'), 15) == 'review'
    assert guard.reopen_attempts == 0


def test_pending_explanation_is_saved_then_cleared_on_completion(monkeypatch, tmp_path):
    import json
    a, op = app([('com.pending', '登录入口待复检')])
    a.automation_log_text = Mock()
    monkeypatch.setattr('gui.app_data_dir', lambda: tmp_path)
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op)
    path = tmp_path / 'batch_operation_history' / (op.id + '.json')
    saved = json.loads(path.read_text())
    assert saved['pending'][0]['list_status'] == '登录入口待复检'
    assert saved['pending'][0]['eligible'] is False
    op.record(a._precheck_tasks['0'], 'needs_review', '登录入口检查')
    a._batch_reconcile_pending(op)
    assert json.loads(path.read_text())['pending'] == []


def live_status_label(a, text=''):
    """A stateful label mock: config/cget behave like Tk, without a window."""
    value = {'text': text}
    a._precheck_status.cget.side_effect = lambda key: value.get(key, '')
    a._precheck_status.config.side_effect = lambda **kwargs: value.update(kwargs)
    return value


def test_pending_hint_becomes_active_then_removes_completed_package(monkeypatch):
    a, op = app([('com.translator', '启动正常'), ('com.goguru', '安装完成')])
    label = live_status_label(a)
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op, allow_continue=False)
    assert '本批未完成' in label['text']
    a._automation_running = True
    op.record(a._precheck_tasks['0'], '', '适配中')
    a._batch_render_precheck_status(op)
    assert '适配中：com.translator' in label['text']
    assert '等待适配：com.goguru' in label['text']
    assert '尚未执行' not in label['text']
    op.record(a._precheck_tasks['0'], 'succeeded', '适配已结束')
    op.record(a._precheck_tasks['1'], '', '适配中')
    a._batch_render_precheck_status(op)
    assert 'com.translator' not in label['text']
    assert '适配中：com.goguru' in label['text']


def test_all_done_clears_hint_even_when_children_finished_with_different_outcomes(monkeypatch):
    a, op = app([('com.first', '启动正常'), ('com.second', '安装完成')])
    label = live_status_label(a)
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op, allow_continue=False)
    op.record(a._precheck_tasks['0'], 'succeeded', '适配已结束')
    op.record(a._precheck_tasks['1'], 'needs_review', '适配已结束')
    a._batch_reconcile_pending(op)
    assert label['text'] == '本批处理已结束：2/2'
    assert 'com.first' not in label['text'] and 'com.second' not in label['text']
    assert '成功' not in label['text']


def test_batch_progress_update_refreshes_shared_precheck_hint():
    a, op = app([('com.current', '安装完成')])
    label = live_status_label(a)
    a._batch_render_precheck_status(op, force=True)
    a._automation_batch_progress_state = {'total': 1}
    a._automation_running = True
    op.record(a._precheck_tasks['0'], '', '适配中')
    APKToolApp._automation_update_batch_progress(a, stage='回放监听中')
    assert label['text'] == '适配中：com.current'


def test_new_batch_replaces_old_hint_and_late_old_callback_is_ignored():
    a, old = app([('com.old', '安装完成')])
    label = live_status_label(a)
    a._batch_render_precheck_status(old, force=True)
    a._precheck_tasks = {'new': task('com.new', 'new')}
    a.precheck_task_tree.item.side_effect = lambda *a, **kw: ('', 'com.new', '', '待处理')
    new = a._batch_progress_begin(list(a._precheck_tasks.items()))
    assert 'com.old' not in label['text'] and 'com.new' in label['text']
    latest = label['text']
    a._batch_render_precheck_status(old, force=True)
    assert label['text'] == latest
    assert a._batch_operation is new


def test_resume_reconstructs_current_hint_without_old_widget_owner():
    a, op = app([('com.resumed', '启动正常')])
    label = live_status_label(a, '尚未执行：com.obsolete（安装完成）')
    restored = BatchProgress(op.state())
    a._batch_operation = restored
    a._automation_running = True
    restored.record(a._precheck_tasks['0'], '', '适配中')
    a._batch_render_precheck_status(restored, force=True)
    assert label['text'] == '适配中：com.resumed'
    assert 'com.obsolete' not in label['text']


@pytest.mark.parametrize('message', ['后台提交失败，请检查网络', '请选择重试任务', '后台下载持续监控中'])
def test_owned_hint_does_not_overwrite_new_independent_message(message):
    a, op = app([('com.pending', '待处理')])
    label = live_status_label(a)
    a._batch_render_precheck_status(op, force=True)
    a._precheck_status.config(text=message)
    op.record(a._precheck_tasks['0'], 'succeeded', '适配已结束')
    a._batch_render_precheck_status(op)
    assert label['text'] == message


def test_repeated_reconciliation_does_not_accumulate_old_pending_or_error_prefix(monkeypatch):
    a, op = app([('com.pending', '待处理')])
    label = live_status_label(a, '预检异常，请检查')
    monkeypatch.setattr('gui.get_connected_device_profile', lambda: {'is_g99': False})
    a._batch_reconcile_pending(op, allow_continue=False)
    a._batch_reconcile_pending(op, allow_continue=False)
    assert label['text'].count('预检异常，请检查') == 1
    assert label['text'].count('com.pending') == 1
    a._automation_running = True
    op.record(a._precheck_tasks['0'], '', '适配中')
    a._batch_render_precheck_status(op)
    assert label['text'] == '适配中：com.pending'


def test_final_status_refresh_on_running_flag_change():
    a, op = app([('com.current', '启动正常')])
    label = live_status_label(a)
    a._automation_stop_event = threading.Event()
    a._automation_pause_event = threading.Event()
    a._automation_batch_active = True
    for name in ('_automation_run_btn', '_automation_stop_btn'):
        setattr(a, name, Mock())
    for name in ('_automation_batch_btn', '_automation_health_btn', '_automation_replay_btn',
                 '_precheck_auto_adapt_btn', '_automation_pause_btn'):
        setattr(a, name, None)
    a._automation_refresh_checkpoint_ui = Mock()
    APKToolApp._automation_set_running(a, True)
    op.record(a._precheck_tasks['0'], '', '适配中')
    a._batch_render_precheck_status(op)
    a._automation_stop_event.set()
    APKToolApp._automation_set_running(a, False)
    assert label['text'].startswith('队列已停止；本批未完成：com.current')
    assert '适配中' not in label['text']
