from types import SimpleNamespace
from unittest.mock import Mock, patch
import json

import pytest

from batch_progress import BatchProgress, adaptation_outcome, batch_status_hint


def task(n, package=None):
    return SimpleNamespace(gid=str(n), package_name=package or f'com.example.app{n}')


@pytest.mark.parametrize('running,stopped,paused,expected', [
    (True, False, False, '适配中：'),
    (True, True, False, '正在停止；本批未完成：'),
    (False, True, False, '队列已停止；本批未完成：'),
    (True, False, True, '已请求暂停；适配中：'),
    (False, False, False, '本批未完成：'),
])
def test_queue_hint_distinguishes_active_stopping_pausing_and_idle(running, stopped, paused, expected):
    op = BatchProgress(); t = task(1)
    op.add([('', t)]); op.record(t, '', '适配中')
    hint = batch_status_hint(op.state(), running=running, stop_requested=stopped, pause_requested=paused)
    assert hint['text'].startswith(expected)


def test_delayed_retry_is_not_displayed_as_active_and_does_not_mutate_progress():
    op = BatchProgress(); a, b = task(1), task(2)
    op.add([('', a), ('', b)])
    op.record(a, '', '适配等待延迟重试'); op.record(b, '', '适配中')
    before = op.state()
    hint = batch_status_hint(before, running=True)
    assert '等待重试：'+a.package_name in hint['text']
    assert '适配中：'+b.package_name in hint['text']
    assert '适配中：'+a.package_name not in hint['text']
    assert op.state() == before and op.counts()['completed'] == 0


def test_late_precheck_callback_cannot_erase_an_adaptation_waiting_for_retry():
    op = BatchProgress(); t = task(1)
    op.add([('', t)]); op.record(t, '', '适配等待延迟重试')
    op.precheck(t, {'code': 'HAS_ADS', 'launch_result': {'code': 'APP_CRASHED'}})
    assert op.counts()['completed'] == 0
    assert op.state()['rows'][t.package_name]['stage'] == '适配等待延迟重试'


def test_twelve_packages_across_child_queues_preserve_precheck_crash():
    tasks = [task(n) for n in range(12)]
    op = BatchProgress()
    op.add(list(enumerate(tasks)))
    op.precheck(tasks[0], {'code': 'HAS_ADS', 'launch_result': {'code': 'APP_CRASHED'}})
    for i, t in enumerate(tasks[1:]):
        op.add([('new-child', t)])
        op.record(t, '', '适配中')
        op.record(t, 'crashed' if i == 10 else 'needs_review', '适配已结束')
    assert op.counts() == dict(succeeded=0, crashed=2, launch_failed=0, failed=0,
                               needs_review=10, other=0, total=12, completed=12, pending=0)
    assert '已完成 12/12（100%）' in op.summary()


def test_installed_and_background_downloads_are_not_completed():
    op = BatchProgress(); a, b = task(1), task(2); op.add([('',a),('',b)])
    op.precheck(a, {'code': 'HAS_ADS', 'install_result': {'code': 'DOWNLOAD_STARTED'}})
    op.precheck(b, {'code': 'HAS_ADS', 'launch_result': {'code': 'LAUNCH_OK'}})
    assert op.counts()['completed'] == 0
    assert op.counts()['pending'] == 2


def test_duplicate_callbacks_and_retries_replace_instead_of_incrementing():
    op = BatchProgress(); t = task(1); op.add([('', t), ('duplicate', task(2,t.package_name))])
    op.precheck(t, {'code':'HAS_ADS','launch_result':{'code':'APP_CRASHED'}})
    op.record(t, '', '适配中')
    assert op.counts()['completed'] == 0
    op.record(t,'succeeded','适配已结束');op.record(t,'succeeded','适配已结束')
    op.precheck(t, {'code':'HAS_ADS','launch_result':{'code':'APP_CRASHED'}})
    assert op.counts()['succeeded']==1 and op.counts()['crashed']==0
    assert op.counts()['total']==1


def test_saved_operation_resumes_totals_and_new_operation_is_independent():
    op = BatchProgress();op.add([('',task(1)),('',task(2))]);op.record(task(1),'crashed','适配已结束')
    restored=BatchProgress(json.loads(json.dumps(op.state())))
    restored.record(task(2),'succeeded','适配已结束')
    assert restored.id == op.id
    assert restored.counts()['completed']==2
    fresh=BatchProgress();fresh.add([('',task(3))])
    assert fresh.id != op.id and fresh.counts()['completed']==0
    assert op.counts()['completed']==1


@pytest.mark.parametrize('result,outcome', [
    ({'code':'IAP_ONLY'},'other'),
    ({'code':'ALL_NETWORK_NO_PACKAGE'},'other'),
    ({'code':'HAS_ADS','launch_result':{'code':'LAUNCH_FAILED'}},'launch_failed'),
    ({'code':'HAS_ADS','install_result':{'code':'INSTALL_FAILED','ok':False}},'failed'),
    ({'code':'GOOGLE_LOGIN_REVIEW'},'needs_review'),
])
def test_precheck_terminal_outcomes_are_included(result,outcome):
    op=BatchProgress();op.add([('',task(1))]);op.precheck(task(1),result)
    assert op.counts()[outcome]==1


@pytest.mark.parametrize('success,outcome,code,expected', [
    (True,'','AGGREGATION_REPLAY_SUCCESS','succeeded'),
    (False,'needs_review','APP_CRASHED','crashed'),
    (False,'needs_review','REPLAY_UNVERIFIED','needs_review'),
    (False,'blacklisted','','other'),
    (False,'','APP_LAUNCH_NOT_CONFIRMED','launch_failed'),
    (False,'','AUTOMATION_FAILED','failed'),
])
def test_adaptation_outcome_mapping(success,outcome,code,expected):
    assert adaptation_outcome(success,outcome,code)==expected


def app_stub():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_batch_progress_state={}
    app._automation_batch_progress=Mock()
    app.automation_batch_progress_var=Mock()
    app.automation_batch_progress_text_var=Mock()
    app.automation_batch_stage_var=Mock()
    app._automation_set_status=Mock()
    return app


def test_gui_child_queue_reset_keeps_cumulative_and_stale_publish_cannot_overwrite():
    app=app_stub()
    op=app._batch_progress_begin([('',task(1)),('',task(2))])
    op.record(task(1),'crashed','预检闪退')
    app._automation_reset_batch_progress(1)
    app._automation_update_batch_progress(completed=1,position=1,package_name=task(2).package_name)
    assert '1/2' in app.automation_batch_progress_text_var.set.call_args.args[0]
    assert '当前子队列：1/1' in app.automation_batch_stage_var.set.call_args.args[0]
    fresh=app._batch_progress_begin([('',task(3))])
    app._automation_set_status.reset_mock()
    app._batch_progress_publish(op)
    app._automation_set_status.assert_not_called()
    assert app._batch_operation is fresh


def test_scoped_background_followup_keeps_origin_operation():
    app=app_stub();app._closing=False;app._precheck_running=False;app._automation_running=False
    app._automation_run_eligible_batch=Mock()
    op=BatchProgress()
    app._maybe_start_scoped_background_auto_adapt({'1'},op)
    app._automation_run_eligible_batch.assert_called_once_with(task_gids={'1'},operation=op)


def test_operation_checkpoint_roundtrip():
    from automation_checkpoint import new_batch_checkpoint,validate_checkpoint
    op=BatchProgress();op.add([('',task(1)),('',task(2))]);op.record(task(1),'crashed','适配已结束')
    cp=new_batch_checkpoint([('',task(2))],replay_timeout_seconds=60)
    cp['operation_progress']=op.state()
    restored=BatchProgress(validate_checkpoint(cp)['operation_progress'])
    assert restored.counts()['total']==2 and restored.counts()['crashed']==1


def test_comment_delivery_failure_preserves_crash_and_marks_only_unfinished_row():
    op=BatchProgress();a,b=task(1),task(2);op.add([('',a),('',b)])
    op.precheck(a,{'code':'HAS_ADS','launch_result':{'code':'APP_CRASHED'}})
    op.comment_failed(a);op.comment_failed(b)
    assert op.counts()['crashed']==1
    assert op.counts()['needs_review']==1
