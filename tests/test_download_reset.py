import threading
from unittest.mock import Mock, patch

from workflow_engine import BACKGROUND_DOWNLOAD_STATUSES
from auto_asana.main import RESETTABLE_PRECHECK_STATUSES


def app_with_watches():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._background_install_watch_lock=threading.Lock()
    app._background_install_resetting_gids=set()
    app._background_install_watch_entries={
        key:{'key':key,'processing_lock':threading.RLock()} for key in ['reset','other']}
    return app


def test_all_download_states_are_explicitly_resettable():
    assert BACKGROUND_DOWNLOAD_STATUSES <= RESETTABLE_PRECHECK_STATUSES
    assert not {'已加黑','已完成','暂不适配','聚合适配成功'} & BACKGROUND_DOWNLOAD_STATUSES


def test_successful_reset_invalidates_old_callbacks_but_keeps_other_downloads():
    app=app_with_watches();old=app._background_install_watch_entries['reset']
    app._background_download_pause({'reset'})
    assert not app._background_download_current(old)
    assert app._background_download_current(app._background_install_watch_entries['other'])
    app._background_download_forget({'reset'})
    app._background_download_unpause({'reset'})
    app._apply_background_install_completion(old,{})
    assert set(app._background_install_watch_entries)=={'other'}


def test_failed_reset_unpauses_existing_watch_and_releases_pending_callback():
    app=app_with_watches();entry=app._background_install_watch_entries['reset']
    entry['completion_pending']=True
    app._background_download_pause({'reset'})
    app._apply_background_install_completion(entry,{})
    assert not entry['completion_pending']
    app._background_download_unpause({'reset'})
    assert app._background_download_current(entry)


def test_replaced_watch_rejects_old_generation_callback():
    app=app_with_watches();old=app._background_install_watch_entries['reset']
    new={'key':'reset'};app._background_install_watch_entries['reset']=new
    app._apply_background_install_completion(old,{})
    assert app._background_install_watch_entries['reset'] is new


def test_paused_watch_does_not_query_device_or_write_comment():
    app=app_with_watches();app._background_install_watch_entries.pop('other')
    app._background_download_pause({'reset'})
    with patch('gui.is_package_installed') as installed, patch('gui.add_precheck_comment_once') as comment:
        app._poll_background_install_watch_once()
    installed.assert_not_called();comment.assert_not_called()


def test_reset_waits_for_old_comment_before_new_reset_marker():
    app=app_with_watches();entry=app._background_install_watch_entries['reset']
    active=threading.Event();release=threading.Event();reset_waiting=threading.Event();reset_done=threading.Event();events=[]
    def old_worker():
        with entry['processing_lock']:
            active.set()
            assert release.wait(2)
            events.append('old-comment')
    def reset_worker():
        app._background_download_pause({'reset'});reset_waiting.set()
        with app._background_download_idle({'reset'}):
            events.append('new-reset-marker')
            app._background_download_forget({'reset'})
        app._background_download_unpause({'reset'});reset_done.set()
    first=threading.Thread(target=old_worker);first.start();assert active.wait(1)
    second=threading.Thread(target=reset_worker);second.start();assert reset_waiting.wait(1)
    assert not reset_done.is_set()
    release.set();first.join(2);second.join(2)
    assert reset_done.is_set() and events==['old-comment','new-reset-marker']
    assert 'reset' not in app._background_install_watch_entries


def test_rerun_precheck_includes_known_download_rows_without_touching_completed_or_blacklist():
    from types import SimpleNamespace
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    statuses=list(BACKGROUND_DOWNLOAD_STATUSES)
    keys=[str(i)for i in range(len(statuses)+2)]
    app.precheck_task_tree=Mock()
    app.precheck_task_tree.get_children.return_value=keys
    app.precheck_task_tree.item.side_effect=lambda row,*args:(row,'com.example.p'+row,'',statuses[int(row)]if int(row)<len(statuses)else'后台下载中')
    app._precheck_new_task_gids=set()
    app._precheck_manual_selection=False
    app._precheck_tasks={key:SimpleNamespace(gid=key,completed=(key==keys[-1]),workflow_terminal=False)for key in keys}
    app._precheck_task_is_blacklisted=lambda item,task:item==keys[-2]
    queue,_=app._precheck_batch_queue_from_selection(ignore_selection=True)
    assert [item for item,_ in queue]==keys[:-2]


def test_precheck_identical_outcome_can_be_written_after_reset_and_deduped_in_new_round():
    from unittest.mock import MagicMock
    from auto_asana.main import add_precheck_comment_once, build_precheck_asana_comment
    result={'code':'APP_CRASHED','package_name':'com.example.game','detail':'same crash','evidence_fingerprint':'1234567890abcdef'}
    old={'created_at':'2026-10-23T01:00:00Z','text':build_precheck_asana_comment(result)}
    reset={'created_at':'2026-10-23T02:00:00Z','text':'【APK Tool 自动化适配：RECHECK_REQUESTED】'}
    client=MagicMock();client.stories.get_stories_for_task.return_value=[reset,old]
    assert add_precheck_comment_once(client,'task',result)
    new={'created_at':'2026-10-23T03:00:00Z','text':client.stories.create_comment.call_args.args[1]}
    client.stories.get_stories_for_task.return_value=[new,old,reset]
    assert not add_precheck_comment_once(client,'task',result)
    client.stories.create_comment.assert_called_once()


def test_precheck_duplicate_is_still_blocked_without_reset():
    from unittest.mock import MagicMock
    from auto_asana.main import add_precheck_comment_once, build_precheck_asana_comment
    result={'code':'INSTALL_FAILED','package_name':'com.example.game'}
    client=MagicMock();client.stories.get_stories_for_task.return_value=[{'text':build_precheck_asana_comment(result)}]
    assert not add_precheck_comment_once(client,'task',result)
    client.stories.create_comment.assert_not_called()
