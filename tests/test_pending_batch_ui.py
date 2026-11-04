"""Isolated recovery-row widgets; no desktop application, services or device."""
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock

from batch_progress import BatchProgress
from gui import APKToolApp


def test_pending_recovery_button_is_visible_and_disabled_when_busy():
    root = tk.Tk()
    root.withdraw()
    try:
        root.geometry('1280x180')
        row = ttk.Frame(root)
        row.pack(fill=tk.X, padx=16, pady=10)
        app = object.__new__(APKToolApp)
        app._automation_running = app._precheck_running = False
        app._automation_checkpoint = None
        app._automation_resume_btn = Mock(); app._automation_discard_checkpoint_btn = Mock()
        app._automation_checkpoint_status = ttk.Label(row, wraplength=900)
        app._automation_checkpoint_status.pack(side=tk.LEFT, fill=tk.X, expand=True)
        app._automation_continue_pending_btn = ttk.Button(row, text='继续未完成项')
        app._automation_continue_pending_btn.pack(side=tk.RIGHT)
        tasks = [('x', SimpleNamespace(package_name='com.example.pending', gid='pending'))]
        app._precheck_tasks = dict(tasks)
        app._precheck_task_is_blacklisted = Mock(return_value=False)
        app._batch_operation = BatchProgress(); app._batch_operation.add(tasks)
        app._automation_refresh_checkpoint_ui()
        root.update_idletasks()
        button = app._automation_continue_pending_btn
        assert button.winfo_manager() == 'pack'
        assert str(button['state']) == 'normal'
        assert '继续未完成项（1）' == str(button['text'])
        assert button.winfo_x() + button.winfo_width() <= row.winfo_width()
        assert '仍有1项未完成' in str(app._automation_checkpoint_status['text'])
        app._automation_running = True
        app._automation_refresh_checkpoint_ui()
        assert str(button['state']) == 'disabled'
    finally:
        root.destroy()
