import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from automation_checkpoint import new_batch_checkpoint
from batch_progress import BatchProgress
from pending_batch import load_latest_operation, restore_recent_parameter_holds, unfinished_tasks
from gui import APKToolApp


def task(package, gid, **changes):
    return SimpleNamespace(package_name=package, gid=gid, completed=False,
                           workflow_terminal=False, **changes)


def operation():
    tasks = [('a', task('com.example.done', '1')),
             ('b', task('com.example.download', '2')),
             ('c', task('com.example.pending', '3'))]
    op = BatchProgress(); op.add(tasks)
    op.record(tasks[0][1], 'succeeded', '适配已结束')
    return op, tasks


def app():
    op, tasks = operation()
    a = object.__new__(APKToolApp)
    a._batch_operation = op
    a._precheck_tasks = dict(tasks)
    a._precheck_task_is_blacklisted = Mock(return_value=False)
    a._automation_access_allowed = Mock(return_value=True)
    a._automation_running = a._precheck_running = False
    a._automation_checkpoint = None
    a._automation_restore_pending_batch = Mock()
    a._automation_log = Mock(); a._automation_set_status = Mock()
    a._automation_refresh_checkpoint_ui = Mock()
    a._automation_resume_checkpoint = Mock()
    a._on_start_batch_precheck = Mock()
    return a, op, tasks


def save(directory, op, name, mtime):
    path = directory / (name + '.json')
    path.write_text(json.dumps({'operation_progress': op.state(), 'pending': op.pending_rows()}))
    os.utime(path, (mtime, mtime))
    return path


def test_only_unfinished_exact_package_gid_pairs_can_continue():
    op, tasks = operation()
    assert [t.gid for _, t in unfinished_tasks(op, tasks)] == ['2', '3']
    changed = [('wrong', task('com.example.download', 'new-gid')),
               ('wrong-package', task('com.other.package', '3'))]
    assert unfinished_tasks(op, changed) == []


@pytest.mark.parametrize('flag', ['completed', 'workflow_terminal'])
def test_new_manual_terminal_or_completion_wins_over_saved_pending(flag):
    op, tasks = operation()
    setattr(tasks[1][1], flag, True)
    assert [t.gid for _, t in unfinished_tasks(op, tasks)] == ['3']


def test_current_blacklist_is_excluded_from_resume_scope():
    a, op, tasks = app()
    a._precheck_task_is_blacklisted.side_effect = lambda _, t: t.gid == '2'
    assert [t.gid for _, t in a._automation_pending_batch_tasks()] == ['3']


def test_latest_matching_history_restores_counters_without_rerunning_finished(tmp_path):
    op, tasks = operation(); save(tmp_path, op, 'batch', 100)
    restored = load_latest_operation(tmp_path, tasks)
    assert restored.id == op.id
    assert restored.counts()['completed'] == 1
    assert restored.counts()['pending'] == 2
    assert [t.gid for _, t in unfinished_tasks(restored, tasks)] == ['2', '3']


def test_newer_completed_batch_prevents_reviving_older_pending(tmp_path):
    old, tasks = operation(); save(tmp_path, old, 'old', 100)
    current = BatchProgress(old.state())
    for _, t in tasks:current.record(t, 'succeeded', '适配已结束')
    save(tmp_path, current, 'new', 200)
    assert load_latest_operation(tmp_path, tasks) is None


def test_unrelated_new_batch_does_not_mask_matching_history(tmp_path):
    op, tasks = operation(); save(tmp_path, op, 'old', 100)
    other = BatchProgress(); other.add([('x', task('com.other.app', 'other'))])
    save(tmp_path, other, 'new', 200)
    assert load_latest_operation(tmp_path, tasks).id == op.id


def test_fresh_batch_inherits_recent_hold_for_same_task_device_and_version(tmp_path):
    previous, tasks = operation()
    target = tasks[1][1]
    code = 'DETECTION_REPORT_INCOMPLETE'
    for _ in range(2):
        previous.record_parameter_result(target.package_name, ('serial', '5'), code,
                                         {'_detector_progress': {'phase': 'smart_log_analysis'}})
    previous.record(target, 'needs_review', '待人工检查')
    save(tmp_path, previous, 'older', 100)
    now = datetime.now(timezone.utc)
    fresh = BatchProgress()
    fresh.add(tasks)
    restore_recent_parameter_holds(fresh, tmp_path, tasks, now=now)
    assert fresh.parameter_hold(target.package_name, ('serial', '5')) == code
    assert not fresh.parameter_hold(target.package_name, ('serial', '6'))
    assert not fresh.parameter_hold(target.package_name, ('other', '5'))
    assert '参数获取异常' not in fresh.summary()

    fresh = BatchProgress()
    restore_recent_parameter_holds(fresh, tmp_path, tasks, now=now + timedelta(days=1))
    assert not fresh.parameter_hold(target.package_name, ('serial', '5'))

    previous.record_parameter_result(target.package_name, (), '', {})
    previous.record(target, 'succeeded', '适配已结束')
    save(tmp_path, previous, 'newer', 200)
    restore_recent_parameter_holds(fresh, tmp_path, tasks, now=now)
    assert not fresh.parameter_hold(target.package_name, ('serial', '5'))


def test_corrupt_or_missing_history_and_missing_list_do_not_start_work(tmp_path):
    (tmp_path/'invalid.json').write_text('{invalid')
    assert load_latest_operation(tmp_path, []) is None
    assert load_latest_operation(tmp_path, operation()[1]) is None
    assert load_latest_operation(tmp_path/'absent', operation()[1]) is None


def test_user_continue_reuses_original_operation_and_scopes_precheck_to_pending():
    a, op, _ = app()
    assert a._automation_continue_pending_batch() is True
    a._on_start_batch_precheck.assert_called_once_with(
        start_automation_after=True, selected_gids={'2', '3'}, operation=op)
    assert op.counts()['completed'] == 1  # No reset or re-run of successful work.


@pytest.mark.parametrize('flag', ['_automation_running', '_precheck_running', '_closing'])
def test_busy_or_closing_workflow_cannot_be_started_again(flag):
    a, _, _ = app(); setattr(a, flag, True)
    assert a._automation_continue_pending_batch() is False
    a._on_start_batch_precheck.assert_not_called()


def test_actual_interrupted_checkpoint_keeps_its_resume_path():
    a, _, tasks = app()
    a._automation_checkpoint = new_batch_checkpoint(tasks, replay_timeout_seconds=300)
    a._automation_continue_pending_batch()
    a._automation_resume_checkpoint.assert_called_once()
    a._on_start_batch_precheck.assert_not_called()


def test_no_actionable_pending_tasks_has_a_clear_message_and_no_execution():
    a, op, tasks = app()
    for _, t in tasks:op.record(t, 'succeeded', '适配已结束')
    assert a._automation_continue_pending_batch() is False
    a._on_start_batch_precheck.assert_not_called()
    assert '没有可续接' in a._automation_set_status.call_args.args[0]


def test_pending_notice_is_visible_without_a_child_checkpoint():
    a, _, _ = app()
    a._automation_refresh_checkpoint_ui = APKToolApp._automation_refresh_checkpoint_ui.__get__(a)
    a._automation_checkpoint_status = Mock()
    a._automation_resume_btn = Mock(); a._automation_discard_checkpoint_btn = Mock()
    a._automation_continue_pending_btn = Mock()
    a._automation_refresh_checkpoint_ui()
    assert '仍有2项未完成' in a._automation_checkpoint_status.config.call_args.kwargs['text']
    assert a._automation_continue_pending_btn.configure.call_args.kwargs == {
        'state': 'normal', 'text': '继续未完成项（2）'}
    a._automation_resume_btn.configure.assert_called_with(state='disabled')


def test_saved_two_downloads_restore_seven_of_nine_without_a_checkpoint():
    path = Path('diagnostics/pending_batch_recovery_v72_20261102/saved_operation.json')
    if not path.exists():pytest.skip('Local saved operator evidence is not distributed')
    state = json.loads(path.read_text())['operation_progress']
    op = BatchProgress(state)
    tasks = [(pkg, task(pkg, row['gid'])) for pkg, row in state['rows'].items()]
    remaining = {t.package_name for _, t in unfinished_tasks(op, tasks)}
    assert op.counts()['completed'] == 7 and op.counts()['total'] == 9
    assert remaining == {'com.suga.tileadventure', 'com.mydogtown.mydogtown'}


def test_restore_is_read_only_and_never_starts_a_queue(tmp_path, monkeypatch):
    a, op, tasks = app()
    directory = tmp_path/'batch_operation_history'; directory.mkdir()
    save(directory, op, 'batch', 100)
    a._batch_operation = None
    a._automation_restore_pending_batch = APKToolApp._automation_restore_pending_batch.__get__(a)
    a._automation_update_batch_progress = Mock()
    monkeypatch.setattr('gui.app_data_dir', lambda: tmp_path)
    a._automation_restore_pending_batch()
    assert a._batch_operation.id == op.id
    a._on_start_batch_precheck.assert_not_called()
