"""Desktop notifications never resume a queue without an explicit action."""
from threading import Event
from unittest.mock import Mock

from batch_queue import wait_if_paused
from tests.test_interruption_notice import app, checkpoint


def alert_app():
    a = app(checkpoint())
    a.root = Mock()
    a._automation_present_queue_alert = Mock()
    a._automation_resume_checkpoint = Mock()
    a._automation_pause_event = Event()
    a._automation_stop_event = Event()
    return a


def pause(a):
    a._automation_running = a._automation_batch_active = True
    a._automation_pause_event.set()


def test_interruption_repeated_refresh_notifies_only_once():
    a = alert_app()
    a._automation_refresh_checkpoint_ui()
    a._automation_refresh_checkpoint_ui()
    a._automation_present_queue_alert.assert_called_once()
    assert a._automation_present_queue_alert.call_args.args[0] == 'interrupted'
    a._automation_resume_checkpoint.assert_not_called()


def test_new_interruption_gets_a_new_notification():
    a = alert_app()
    a._automation_refresh_checkpoint_ui()
    a._automation_checkpoint['updated_at'] = '2026-11-02T12:30:00+08:00'
    a._automation_refresh_checkpoint_ui()
    assert a._automation_present_queue_alert.call_count == 2


def test_pause_notifies_only_after_safe_boundary_and_once_per_wait():
    a = alert_app()
    pause(a)
    a._safe_after = lambda _delay, callback, *args: callback(*args)
    a._automation_log = Mock()
    a._automation_update_batch_progress = Mock()
    sleeps = []
    def sleep(_):
        sleeps.append(1)
        if len(sleeps) == 3:
            a._automation_pause_event.clear()
    a._automation_present_queue_alert.assert_not_called()
    assert wait_if_paused(a, sleep=sleep)
    a._automation_present_queue_alert.assert_called_once()
    assert a._automation_present_queue_alert.call_args.args[0] == 'paused'


def test_dismissed_pause_does_not_reappear_on_polling_or_checkpoint_writes():
    a = alert_app()
    pause(a)
    a._automation_notify_queue_paused()
    a._automation_checkpoint['updated_at'] = 'another checkpoint save'
    a._automation_notify_queue_paused()
    a._automation_present_queue_alert.assert_called_once()
    assert a._automation_pause_event.is_set()


def test_next_manual_pause_can_notify_again():
    a = alert_app()
    pause(a)
    a._automation_notify_queue_paused()
    a._automation_pause_notice_generation = 1
    a._automation_notify_queue_paused()
    assert a._automation_present_queue_alert.call_count == 2


def test_old_pause_callback_cannot_notify_for_a_new_request():
    a = alert_app()
    pause(a)
    a._automation_pause_notice_generation = 2
    a._automation_notify_queue_paused(1)
    a._automation_present_queue_alert.assert_not_called()
    a._automation_notify_queue_paused(2)
    a._automation_present_queue_alert.assert_called_once()


def test_delayed_pause_notification_is_ignored_after_resume_or_stop():
    for stopped in (False, True):
        a = alert_app()
        pause(a)
        if stopped:
            a._automation_stop_event.set()
        else:
            a._automation_pause_event.clear()
        a._automation_notify_queue_paused()
        a._automation_present_queue_alert.assert_not_called()


def test_interruption_action_requires_same_queue_and_explicit_click():
    a = alert_app()
    a._automation_refresh_checkpoint_ui()
    kind, notice, key = a._automation_present_queue_alert.call_args.args
    a._automation_queue_alert_action(kind, key)
    a._automation_resume_checkpoint.assert_called_once()


def test_stale_interruption_popup_cannot_resume_an_updated_queue():
    a = alert_app()
    a._automation_refresh_checkpoint_ui()
    kind, notice, key = a._automation_present_queue_alert.call_args.args
    a._automation_checkpoint['updated_at'] = 'new queue state'
    a._automation_queue_alert_action(kind, key)
    a._automation_resume_checkpoint.assert_not_called()


def test_pause_action_continues_only_while_still_paused():
    a = alert_app()
    pause(a)
    a._automation_toggle_pause = Mock()
    a._automation_notify_queue_paused()
    kind, notice, key = a._automation_present_queue_alert.call_args.args
    a._automation_queue_alert_action(kind, key)
    a._automation_toggle_pause.assert_called_once()
    a._automation_pause_event.clear()
    a._automation_toggle_pause.reset_mock()
    a._automation_queue_alert_action(kind, key)
    a._automation_toggle_pause.assert_not_called()


def test_close_only_destroys_notification_without_changing_queue():
    a = alert_app()
    pause(a)
    dialog = Mock()
    a._automation_queue_alert = {'kind': 'paused', 'dialog': dialog, 'raise_timer': 'timer'}
    a._automation_close_queue_alert()
    dialog.after_cancel.assert_called_once_with('timer')
    dialog.destroy.assert_called_once()
    assert a._automation_pause_event.is_set()
    a._automation_resume_checkpoint.assert_not_called()


def test_requesting_pause_does_not_show_popup_before_actual_pause():
    a = alert_app()
    a._automation_running = a._automation_batch_active = True
    a._automation_pause_btn = Mock()
    a._automation_set_batch_stage = Mock()
    a._automation_log = Mock()
    a._automation_toggle_pause()
    assert a._automation_pause_event.is_set()
    a._automation_present_queue_alert.assert_not_called()


def test_closing_app_cannot_create_a_new_dialog():
    a = alert_app()
    a._closing = True
    a._automation_refresh_checkpoint_ui()
    a._automation_present_queue_alert.assert_not_called()
