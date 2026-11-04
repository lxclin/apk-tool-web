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
        options=[w for w in walk(root) if 'text' in w.keys() and str(w.cget('text')).startswith('允许本包一次')]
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


def test_direct_compatibility_button_blocks_empty_or_wrong_context_before_replay():
    from unittest.mock import Mock
    import gui
    def app(fields, active='com.example.game'):
        a=object.__new__(gui.APKToolApp)
        a._automation_running=False;a._automation_access_allowed=Mock(return_value=True)
        a.automation_package_var=Mock();a.automation_package_var.get.return_value='com.example.game'
        a._automation_active_package_name=active;a._automation_fields=fields
        a._admob_compatibility_state_changed=Mock();a._automation_log=Mock()
        a._automation_start_replay=Mock();a.admob_compatibility_var=Mock()
        a._admob_compatibility_option_changed=Mock()
        return a
    valid={'最终判断':'AdMob聚合','插屏聚合id':'ca-app-pub-1234567890123456/1234567890'}
    for a in (app({}), app(valid,active='com.other.game'),app({'最终判断':'MAX聚合'})):
        assert a._on_start_admob_compatibility_replay() is False
        a._automation_start_replay.assert_not_called()
        a.admob_compatibility_var.set.assert_not_called()
        a._admob_compatibility_state_changed.assert_called_with('missing_fields')
    a=app(valid)
    assert a._on_start_admob_compatibility_replay() is True
    a.admob_compatibility_var.set.assert_called_once_with(True)
    a._admob_compatibility_option_changed.assert_called_once()
    a._automation_start_replay.assert_called_once()
