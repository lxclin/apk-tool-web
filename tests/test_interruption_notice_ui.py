"""Isolated Tk layout checks; does not construct the live app or call ADB."""
import tkinter as tk
from tkinter import ttk
from unittest.mock import Mock
from threading import Event

import pytest

from gui import APKToolApp
from tests.test_interruption_notice import checkpoint


def build_preview(root):
    a = object.__new__(APKToolApp)
    a.root = root
    a._automation_running = a._precheck_running = False
    a._automation_stop_event = Event()
    a._automation_pause_event = Event()
    a._automation_checkpoint = checkpoint()
    a._automation_checkpoint['tasks'][1]['package_name'] = 'diy.makeup.artist.jogo.maquiagem.maquillaje.makyaj.oyunu'
    a._automation_checkpoint['last_error'] = 'Clash VPN 尚未连接，请确认手机 VPN 已连接后恢复队列。'
    a._automation_checkpoint_store = Mock()
    a._automation_resume_checkpoint = Mock()
    a._automation_batch_progress_state = dict(total=3, completed=1, position=2, stage='等待开始')
    for name in ('automation_task_gid_var', 'automation_package_var', 'automation_appid_var',
                 'admob_compatibility_status_var', 'automation_batch_progress_text_var',
                 'automation_batch_stage_var', 'process_watch_status_var'):
        setattr(a, name, tk.StringVar(root, ''))
    a.automation_replay_timeout_var = tk.StringVar(root, '300')
    a.third_party_download_mode_var = tk.StringVar(root, 'fallback')
    a.admob_compatibility_var = tk.BooleanVar(root, False)
    a.automation_batch_progress_var = tk.DoubleVar(root, 1)
    notebook = a._main_notebook = ttk.Notebook(root)
    notebook.pack(fill=tk.BOTH, expand=True)
    notebook.add(ttk.Frame(notebook), text='页面预检')
    a._automation_tab = ttk.Frame(notebook)
    notebook.add(a._automation_tab, text='自动化适配')
    a._build_automation_tab(a._automation_tab)
    notebook.select(a._automation_tab)
    a._automation_refresh_checkpoint_ui()
    return a


@pytest.fixture
def preview():
    root = tk.Tk()
    root.title('APK Tool — 中断提示预览（模拟数据）')
    root.geometry('1280x932')
    a = build_preview(root)
    root.update()
    yield a
    a._automation_close_queue_alert()
    root.destroy()


def test_alert_is_visible_with_cause_wrapped_package_and_recovery_action(preview):
    a = preview
    banner = a._automation_interruption_banner
    assert banner.winfo_ismapped()
    assert '剩余 2' in a._automation_interruption_title.cget('text')
    assert 'VPN 尚未连接' in a._automation_interruption_detail.cget('text')
    assert a._automation_resume_btn.winfo_ismapped()
    a._automation_resume_btn.invoke()
    a._automation_resume_checkpoint.assert_called_once()
    assert '已中断' in a._main_notebook.tab(a._automation_tab, 'text')
    assert banner.winfo_y() < a._automation_batch_btn.master.winfo_y()
    assert a._automation_pause_btn.winfo_rooty() + a._automation_pause_btn.winfo_height() < a.root.winfo_rooty() + a.root.winfo_height()
    assert a.automation_log_text.winfo_ismapped()
    assert a.automation_log_text.winfo_height() >= 45


def test_running_and_discard_restore_tab_title_and_hide_alert(preview):
    a = preview
    a._automation_running = True
    a._automation_refresh_checkpoint_ui()
    a.root.update()
    assert not a._automation_interruption_banner.winfo_ismapped()
    assert a._main_notebook.tab(a._automation_tab, 'text') == '自动化适配'
    assert '已中断' not in a._automation_status.cget('text')
    a._automation_running = False
    a._automation_refresh_checkpoint_ui()
    a._automation_discard_checkpoint()
    a.root.update()
    assert not a._automation_interruption_banner.winfo_ismapped()
    a._automation_checkpoint_store.clear.assert_called_once()
    assert a._main_notebook.tab(a._automation_tab, 'text') == '自动化适配'
    assert '已中断' not in a._automation_status.cget('text')


def test_interruption_popup_is_nonmodal_and_requires_resume_click(preview):
    a = preview
    alert = a._automation_queue_alert
    assert alert['kind'] == 'interrupted'
    assert alert['dialog'].winfo_exists()
    assert alert['dialog'].grab_current() is None
    assert '中断' in alert['dialog'].title()
    a._automation_resume_checkpoint.assert_not_called()
    alert['action'].invoke()
    a._automation_resume_checkpoint.assert_called_once()
    assert a._automation_queue_alert is None


def test_pause_popup_close_keeps_pause_and_continue_button_resumes(preview):
    a = preview
    a._automation_running = a._automation_batch_active = True
    a._automation_refresh_checkpoint_ui()
    a._automation_pause_event.set()
    a._automation_notify_queue_paused()
    alert = a._automation_queue_alert
    assert alert['kind'] == 'paused'
    assert alert['action'].cget('text') == '继续队列'
    a._automation_close_queue_alert()
    assert a._automation_pause_event.is_set()
    a._automation_notify_queue_paused()
    assert a._automation_queue_alert is None  # Dismissed notification stays dismissed.
    a._automation_pause_notice_generation = 1
    a._automation_notify_queue_paused()
    a._automation_set_batch_stage = Mock()
    a._automation_queue_alert['action'].invoke()
    assert not a._automation_pause_event.is_set()
