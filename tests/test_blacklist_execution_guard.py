"""A stale batch must check business blacklist before resetting or replaying."""
from threading import Event
from types import MethodType
from unittest.mock import MagicMock, patch

import pytest
from gui import APKToolApp
from auto_asana.main import AsanaPrecheckTask
from batch_progress import BatchProgress


def story(code):
    category = '页面预检' if code == 'IAP_ONLY' else '自动化适配'
    return {'resource_subtype': 'comment_added', 'text': f'【APK Tool {category}：{code}】'}


def app(local=False):
    a = MagicMock()
    a._automation_stop_event = Event()
    a._automation_access_allowed.return_value = True
    a._automation_wait_if_paused.return_value = True
    a._automation_deferred_failure = None
    a._automation_task_outcome = ''
    a._automation_last_result_code = ''
    a._automation_last_result_message = ''
    a._automation_fields = {}
    task = AsanaPrecheckTask(gid='suncity', name='suncity', package_name='com.suncity.game',
                            up2_appid='', gp_link='')
    a._precheck_tasks = {'row': task}
    a._precheck_task_is_blacklisted.return_value = local
    a._automation_asana_client().stories.get_stories_for_task.return_value = [
        story('IAP_ONLY'), story('PRECHECK_BLACKLIST_SUBMIT_REJECTED')]
    a._automation_task_blacklist_guard_sync = MethodType(APKToolApp._automation_task_blacklist_guard_sync, a)
    a._automation_checkpoint = {'tasks': [{'gid':task.gid}], 'current_index':0}
    a._automation_checkpoint_store.save.side_effect = lambda c:c
    return a, task


def test_local_blacklist_needs_no_network_and_cancels_deferred_retry():
    a,t = app(local=True)
    a._automation_asana_client.reset_mock()
    a._automation_deferred_failure = {'code':'AUTOMATION_FAILED'}
    assert not a._automation_task_blacklist_guard_sync('row',t)
    a._automation_asana_client.assert_not_called()
    assert a._automation_deferred_failure is None
    assert a._automation_task_outcome == 'blacklisted'


def test_fresh_asana_iap_survives_backend_rejection_and_stale_task():
    a,t = app()
    assert not a._automation_task_blacklist_guard_sync('row',t)
    assert a._precheck_tasks['row'].workflow_status == '已加黑'
    assert a._precheck_tasks['row'].final_business_status == '已加黑'
    a._automation_asana_client().stories.create_comment.assert_not_called()


@pytest.mark.parametrize('error', [TimeoutError('timeout'), None])
def test_unreadable_comments_hold_task_without_auto_retry(error):
    a,t = app()
    api = a._automation_asana_client().stories.get_stories_for_task
    if error:
        api.side_effect = error
    else:
        api.return_value = None
    assert not a._automation_task_blacklist_guard_sync('row',t)
    assert a._automation_task_outcome == 'needs_review'
    assert a._automation_last_result_code == 'ASANA_BLACKLIST_CHECK_FAILED'
    assert a._automation_deferred_failure is None


def test_ordinary_task_still_runs_after_comment_read():
    a,t = app()
    a._automation_asana_client().stories.get_stories_for_task.return_value = []
    assert a._automation_task_blacklist_guard_sync('row',t)
    a._automation_finish_report.assert_not_called()


def test_saved_delisted_result_stops_an_old_queue_but_allows_selected_recheck():
    a, task = app()
    stories = a._automation_asana_client().stories
    stories.get_stories_for_task.return_value = [
        story('BACKEND_PACKAGE_NOT_FOUND'), story('THIRD_PARTY_CHECK_FAILED')]
    assert not a._automation_task_blacklist_guard_sync('row', task)
    a._automation_finish_report.assert_called_once()
    assert a._automation_finish_report.call_args.args[:2] == ('skipped', 'BACKEND_PACKAGE_NOT_FOUND')
    stories.create_comment.assert_not_called()

    assert a._automation_task_blacklist_guard_sync('row', task, recheck_delisted=True)
    assert a._automation_finish_report.call_count == 1


def test_stop_never_starts_lookup_or_execution():
    a,t = app()
    a._automation_asana_client.reset_mock()
    a._automation_stop_event.set()
    assert not a._automation_task_blacklist_guard_sync('row',t)
    a._automation_asana_client.assert_not_called()


def test_worker_preserves_asana_replay_success_over_stale_parameter_hold():
    a, task = app()
    stories = a._automation_asana_client().stories
    stories.get_stories_for_task.return_value = [
        story('DETECTION_REPORT_INCOMPLETE'), story('AGGREGATION_REPLAY_SUCCESS'),
        story('DETECTION_SUPPLEMENT_FAILED'),
    ]
    operation = BatchProgress()
    operation.add([('row', task)])
    for _ in range(2):
        operation.record_parameter_result(task.package_name, ('pixel', '103'),
            'DETECTION_REPORT_INCOMPLETE', {'_detector_progress': {'phase': 'static_analysis'}})

    with patch('gui.threading.Thread') as thread, patch('gui.get_installed_version_code') as version:
        version.return_value = '103'
        APKToolApp._automation_start_batch_queue(
            a, [('row', task)], start_index=0, resume_stage='queued',
            device_profile={'serial': 'pixel'}, operation=operation)
        thread.call_args.kwargs['target']()

    assert operation.counts()['succeeded'] == 1
    assert not operation.has_parameter_hold(task.package_name)
    a._automation_process_current_task_sync.assert_not_called()
    a._automation_prepare_g99_task_sync.assert_not_called()
    assert a._automation_finish_report.call_args.args[:2] == ('skipped', 'AGGREGATION_ALREADY_ADAPTED')
    assert a._automation_finish_checkpoint_task.call_args.kwargs['success'] is True
    assert any(call.args[1:] == (a._set_precheck_task_status, 'row', '聚合回放全部通过')
               for call in a._safe_after.call_args_list)
    stories.create_comment.assert_not_called()
    assert a._automation_task_blacklist_guard_sync('row', task, recheck_delisted=True)


@pytest.mark.parametrize('selected', [None, 'detect', 'submit', 'replay'])
@pytest.mark.parametrize('resume', ['queued', 'fields_detected', 'backend_verified'])
def test_worker_blocks_stale_queue_before_reset_install_submit_replay(selected, resume):
    a,t = app()
    a._automation_checkpoint['current_fields'] = {'最终判断':'AdMob聚合'}
    if selected:
        a._automation_checkpoint['tasks'][0]['selected_retry_stage'] = selected
    with patch('gui.threading.Thread') as thread:
        APKToolApp._automation_start_batch_queue(
            a, [('row',t)], start_index=0, resume_stage=resume, device_profile={'is_g99':True})
        thread.call_args.kwargs['target']()
    a._automation_asana_client().stories.create_comment.assert_not_called()
    for method in ['_automation_ensure_clash_vpn_sync', '_automation_prepare_g99_task_sync',
                   '_automation_process_current_task_sync', '_automation_execute_post_detection_sync',
                   '_automation_replay_selected_only_sync', '_automation_cleanup_current_app_sync']:
        getattr(a,method).assert_not_called()
    assert a._automation_task_outcome == 'blacklisted'
    a._automation_finish_checkpoint_task.assert_called_once()
    assert a._automation_finish_checkpoint_task.call_args.kwargs['outcome'] == 'blacklisted'
    assert '已加黑' in a._automation_finish_checkpoint_task.call_args.kwargs['message']


@pytest.mark.parametrize('failed', [False, True])
def test_worker_normal_execution_or_unreadable_asana(failed):
    a,t = app()
    api = a._automation_asana_client().stories.get_stories_for_task
    api.return_value = []
    if failed:
        api.side_effect = TimeoutError('read failed')
    a._automation_prepare_g99_task_sync.return_value = True
    a._automation_process_current_task_sync.return_value = True
    with patch('gui.threading.Thread') as thread:
        APKToolApp._automation_start_batch_queue(
            a, [('row',t)], start_index=0, resume_stage='queued', device_profile={'is_g99':True})
        thread.call_args.kwargs['target']()
    if failed:
        a._automation_process_current_task_sync.assert_not_called()
        a._automation_cleanup_current_app_sync.assert_not_called()
        assert a._automation_task_outcome == 'needs_review'
    else:
        a._automation_process_current_task_sync.assert_called_once()
        a._automation_cleanup_current_app_sync.assert_called_once()
    api.assert_called_once()
