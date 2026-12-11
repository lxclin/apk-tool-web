import threading
from types import SimpleNamespace
from unittest.mock import Mock,patch
import pytest
from device_execution import DeviceExecution


def test_foreground_workflows_wait_until_other_startup_cleanup_finishes():
    gate=DeviceExecution();entered=threading.Event();release=threading.Event();waiting=threading.Event();done=threading.Event();events=[]
    def startup():
        def work():
            entered.set();assert release.wait(2);events.extend(['startup-cleanup','startup-end'])
        gate.run(work)
    def aggregation():
        waiting.set()
        gate.run(lambda:events.append('aggregation-launch'))
        done.set()
    first=threading.Thread(target=startup);first.start();assert entered.wait(1)
    second=threading.Thread(target=aggregation);second.start();assert waiting.wait(1)
    assert not done.is_set()
    with gate.try_hold() as acquired:assert not acquired
    release.set();first.join(2);second.join(2)
    assert events==['startup-cleanup','startup-end','aggregation-launch'] and done.is_set()


def test_nested_startup_and_exceptions_always_release_the_lease():
    gate=DeviceExecution()
    with pytest.raises(ValueError):
        gate.run(lambda:gate.run(lambda:(_ for _ in ()).throw(ValueError('probe failed'))))
    def verify():
        with gate.try_hold() as acquired:assert acquired
    thread=threading.Thread(target=verify);thread.start();thread.join(1)
    assert not thread.is_alive()


def app():
    from gui import APKToolApp
    a=object.__new__(APKToolApp)
    a._background_install_watch_lock=threading.Lock()
    entry={'key':'task','task':SimpleNamespace(gid='task'),'asana_pat':'fake',
           'result':{'package_name':'com.example.pending'},'launch_check':True,
           'launch_observation':20}
    a._background_install_watch_entries={'task':entry}
    a._precheck_status=Mock();a._safe_after=lambda ms,fn,*args:fn(*args)
    a._launch_check_after_install=Mock(side_effect=lambda result,*_:result)
    a._comment_result_for_precheck=lambda result:result
    a._apply_background_install_completion=Mock()
    return a,entry


def test_installed_download_defers_startup_while_foreground_work_is_queued():
    flag='_automation_running'
    a,entry=app();setattr(a,flag,True)
    with patch('gui.is_package_installed',return_value=True) as installed,patch('gui.build_asana_client') as client:
        a._poll_background_install_watch_once()
        a._poll_background_install_watch_once()
        installed.assert_called()
        a._launch_check_after_install.assert_not_called();client.assert_not_called()
        assert entry['launch_deferred'] and not entry.get('completion_pending')
        assert a._precheck_status.config.call_count==1
    setattr(a,flag,False)
    with patch('gui.is_package_installed',return_value=True),patch('gui.build_asana_client'),patch('gui.add_precheck_comment_once') as comment:
        a._poll_background_install_watch_once();a._poll_background_install_watch_once()
        a._launch_check_after_install.assert_called_once();comment.assert_called_once()
        a._apply_background_install_completion.assert_called_once()
        assert not entry.get('launch_deferred') and entry['completion_pending']


def test_device_lease_closes_background_check_vs_start_race_even_before_busy_flag():
    a,entry=app();entered=threading.Event();release=threading.Event()
    def active():
        a._run_device_workflow(lambda:(entered.set(),release.wait(2)))
    worker=threading.Thread(target=active);worker.start();assert entered.wait(1)
    try:
        with patch('gui.is_package_installed',return_value=True),patch('gui.build_asana_client') as client:
            a._poll_background_install_watch_once()
            a._launch_check_after_install.assert_not_called();client.assert_not_called()
            assert entry['launch_deferred']
    finally:
        release.set();worker.join(2)


def test_readonly_installed_check_and_completion_need_no_foreground_lease_without_probe():
    a,entry=app();entry['launch_check']=False;a._automation_running=True
    with patch('gui.is_package_installed',return_value=True),patch('gui.build_asana_client'),patch('gui.add_precheck_comment_once'):
        a._poll_background_install_watch_once()
    a._apply_background_install_completion.assert_called_once()
    a._launch_check_after_install.assert_not_called()


def test_stop_preserves_shared_pause_after_worker_exit_until_explicit_continue():
    a, entry = app()
    a._automation_pause_event = threading.Event()
    a._automation_stop_event = threading.Event()
    a._automation_running = a._automation_batch_active = True
    for name in ('_automation_run_btn', '_automation_batch_btn', '_automation_health_btn',
                 '_automation_replay_btn', '_automation_pause_btn', '_precheck_pause_btn',
                 '_automation_stop_btn', '_precheck_auto_adapt_btn',
                 '_automation_refresh_checkpoint_ui', '_automation_close_queue_alert',
                 '_automation_set_status', '_automation_set_batch_stage', '_automation_log'):
        setattr(a, name, Mock())

    a._automation_stop()
    a._automation_set_running(False)
    assert a._automation_pause_event.is_set()
    for button in (a._automation_pause_btn, a._precheck_pause_btn):
        assert button.configure.call_args.kwargs['text'] == '继续队列'

    with patch('gui.is_package_installed', return_value=True), patch('gui.build_asana_client'), \
            patch('gui.add_precheck_comment_once'):
        a._poll_background_install_watch_once()
        a._launch_check_after_install.assert_not_called()
        assert not entry.get('completion_pending')
        a._automation_toggle_pause()
        a._poll_background_install_watch_once()
    assert not a._automation_pause_event.is_set()
    a._launch_check_after_install.assert_called_once()
    a._apply_background_install_completion.assert_called_once()


@pytest.mark.parametrize('cancelled', [False, True])
def test_foreground_precheck_waits_at_boundary_and_respects_cancellation(cancelled):
    a, _ = app()
    a._automation_pause_event = threading.Event()
    a._automation_pause_event.set()
    a._precheck_cancel_requested = False

    def finish_wait(_):
        if cancelled:
            a._precheck_cancel_requested = True
        else:
            a._automation_pause_event.clear()

    with patch('gui.time.sleep', side_effect=finish_wait) as sleep:
        assert a._wait_for_precheck_resume() is not cancelled
    sleep.assert_called_once()
