from unittest.mock import patch
import tkinter as tk


def test_log_first_popup_offers_deep_probe_for_the_same_package():
    import gui
    root = tk.Tk()
    try:
        with patch('gui.load_gui_settings', return_value={}), patch('gui.save_gui_settings'), \
             patch('gui.get_connected_device_profile', return_value={}):
            app = gui.APKToolApp(root)
            app.pkg_entry.delete(0, tk.END)
            app.pkg_entry.insert(0, 'com.example.game')
            app._show_fields_popup({'ok': True, '最终判断': '未检测到主要聚合平台',
                                   '_device_supplements_deferred': True,
                                   '_manual_extraction': {'package': 'com.example.game'}})
        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)
        buttons = [widget for widget in walk(root) if 'text' in widget.keys()
                   and widget.cget('text') == '深度补查']
        assert len(buttons) == 1
        with patch.object(app, '_on_extract_fields') as extract:
            buttons[0].invoke()
        extract.assert_called_once_with(deep=True, package_name='com.example.game')
    finally:
        root.destroy()
