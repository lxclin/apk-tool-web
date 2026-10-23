from unittest.mock import Mock, patch
import tkinter as tk

from gui import APKToolApp


def test_monitor_status_is_visible_and_closes_with_window():
    root=tk.Tk()
    monitor=Mock()
    try:
        with patch('gui.ProcessWatch',return_value=monitor) as constructor:
            app=APKToolApp(root)
        assert app.process_watch_status_var.get()=='进程监控：等待流程启动'
        def walk(widget):
            yield widget
            for child in widget.winfo_children():yield from walk(child)
        assert any('textvariable' in w.keys() and str(w.cget('textvariable'))==str(app.process_watch_status_var)
                   for w in walk(root))
        constructor.call_args.kwargs['on_status']('进程监控：结束后仍运行 1')
        root.update()
        assert '结束后仍运行 1' in app.process_watch_status_var.get()
        app._automation_checkpoint=None
        app._on_close()
        monitor.stop.assert_called_once()
    finally:
        try:root.destroy()
        except tk.TclError:pass
