"""Scoped queue selection must retain device eligibility and task identity."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from gui import APKToolApp


def app():
    a=object.__new__(APKToolApp)
    a._automation_access_allowed=Mock(return_value=True)
    a._automation_running=False
    a._automation_checkpoint_store=Mock()
    a._automation_checkpoint_store.load.return_value=None
    a._automation_checkpoint_store.save.side_effect=lambda cp:cp
    a.automation_replay_timeout_var=Mock()
    a.automation_replay_timeout_var.get.return_value='300'
    a._automation_start_batch_queue=Mock()
    a._automation_set_status=Mock();a._automation_log=Mock()
    a._precheck_status=Mock();a._automation_refresh_checkpoint_ui=Mock()
    statuses=['包体闪退','安装失败','启动失败','待人工检查','待处理','第三方下载待确认',
              '启动正常','包体闪退','包体闪退','已加黑']
    a._precheck_tasks={str(i):SimpleNamespace(gid=f'gid-{i}',package_name=f'com.example.game{i}',completed=i==7)
                       for i in range(len(statuses))}
    a._precheck_task_is_blacklisted=lambda item,task:item in {'8','9'}
    a.precheck_task_tree=Mock()
    a.precheck_task_tree.get_children.return_value=tuple(a._precheck_tasks)
    a.precheck_task_tree.item.side_effect=lambda item,key:(item,'pkg','url',statuses[int(item)])
    return a


@pytest.mark.parametrize('index',range(7))
def test_g99_scoped_handoff_keeps_crashed_failed_pending_and_download_review(index):
    a=app()
    with patch('gui.get_connected_device_profile',return_value={'is_g99':True}):
        assert a._automation_run_eligible_batch(task_gids={f'gid-{index}'})
    q=a._automation_start_batch_queue.call_args.args[0]
    assert [t.gid for _,t in q]==[f'gid-{index}']
    assert [t['gid'] for t in a._automation_checkpoint['tasks']]==[f'gid-{index}']
    assert a._automation_start_batch_queue.call_args.kwargs['device_profile']['is_g99']


@pytest.mark.parametrize('index',[0,1,2])
def test_ordinary_device_still_excludes_historical_crash_and_install_failures(index):
    a=app()
    with patch('gui.get_connected_device_profile',return_value={'is_g99':False}):
        assert not a._automation_run_eligible_batch(task_gids={f'gid-{index}'})
    a._automation_start_batch_queue.assert_not_called()
    a._automation_checkpoint_store.save.assert_not_called()


@pytest.mark.parametrize('scope',[set(),{'missing'},{'gid-7','gid-8','gid-9'}])
def test_empty_missing_completed_or_blacklisted_scope_cannot_expand_to_all_tasks(scope):
    a=app()
    with patch('gui.get_connected_device_profile',return_value={'is_g99':True}):
        assert not a._automation_run_eligible_batch(task_gids=scope)
    a._automation_start_batch_queue.assert_not_called()


def test_whole_queue_and_same_scope_have_identical_eligibility_and_order():
    a=app();b=app()
    with patch('gui.get_connected_device_profile',return_value={'is_g99':True}):
        assert a._automation_run_eligible_batch()
        assert b._automation_run_eligible_batch(task_gids={t.gid for t in b._precheck_tasks.values()})
    assert [t.gid for _,t in a._automation_start_batch_queue.call_args.args[0]]==[
        t.gid for _,t in b._automation_start_batch_queue.call_args.args[0]]==[f'gid-{i}' for i in range(7)]


def test_relevant_unfinished_checkpoint_still_blocks_new_scoped_queue():
    a=app()
    a._automation_checkpoint_store.load.return_value={'existing':'checkpoint'}
    a._automation_checkpoint_matches_current_list=Mock(return_value=True)
    with patch('gui.resumable_summary',return_value='未完成队列'):
        assert not a._automation_run_eligible_batch(task_gids={'gid-0'})
    a._automation_start_batch_queue.assert_not_called()
    a._automation_checkpoint_store.save.assert_not_called()
