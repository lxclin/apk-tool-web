from unittest.mock import patch
from types import SimpleNamespace
import tkinter as tk


def test_compatibility_checkbox_defaults_off_binds_package_and_resets_on_switch():
    import gui
    root=tk.Tk()
    try:
        with patch('gui.load_gui_settings',return_value={}),patch('gui.save_gui_settings'), \
             patch('gui.get_connected_device_profile',return_value={}), \
             patch.object(gui.APKToolApp,'_recover_admob_compatibility_on_startup'):
            app=gui.APKToolApp(root)
        assert app.admob_compatibility_var.get() is False
        app.automation_package_var.set('com.example.game')
        def walk(w):
            for child in w.winfo_children():
                yield child
                yield from walk(child)
        options=[w for w in walk(root) if 'text' in w.keys() and str(w.cget('text')).startswith('AdMob 本包一次')]
        assert len(options)==1
        options[0].invoke()
        assert app.admob_compatibility_var.get() is True
        assert app._admob_compatibility_package=='com.example.game'
        app.automation_package_var.set('com.example.game')
        assert app.admob_compatibility_var.get() is True
        assert app._admob_compatibility_package=='com.example.game'
        app.automation_package_var.set(' com.example.game ')
        assert app.admob_compatibility_var.get() is True
        with patch.object(app, '_automation_clear_detected_fields'), \
             patch.object(app, '_select_precheck_item'):
            app._automation_apply_task_context('task', SimpleNamespace(
                gid='task', package_name='com.example.game', up2_appid='app', notes=''))
        assert app.admob_compatibility_var.get() is True
        assert app._admob_compatibility_package=='com.example.game'
        app.automation_package_var.set('com.other.game')
        assert app.admob_compatibility_var.get() is False
        assert app._admob_compatibility_package==''
    finally:
        root.destroy()
