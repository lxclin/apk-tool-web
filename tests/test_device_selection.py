"""Device selection regressions, including real worker command entry points."""
from unittest.mock import Mock, patch
from types import SimpleNamespace
import os

import pytest
import device_selection as selection
import adb_pusher


DEVICES = """List of devices attached
pixel device usb:2-4 product:redfin model:Pixel_5 device:redfin
emulator-5580 device product:sdk model:Android_SDK_built_for_arm64 device:emu64a
other unauthorized usb:2-3
"""


@pytest.fixture(autouse=True)
def isolated_selection(monkeypatch):
    monkeypatch.setattr(selection, '_selected_serial', '')
    monkeypatch.delenv('ANDROID_SERIAL', raising=False)


def test_pixel_default_and_explicit_emulator_choice():
    devices = selection.parse_devices(DEVICES)
    assert len(devices) == 3
    assert selection.default_serial(devices) == 'pixel'
    assert 'Pixel 5' in devices[0]['label']
    assert '模拟器' in devices[1]['label']
    assert selection.default_serial(devices, 'emulator-5580') == 'emulator-5580'
    assert selection.default_serial(devices[1:], 'pixel') == 'pixel'
    assert selection.default_serial(devices[1:]) == 'emulator-5580'


def test_no_arbitrary_choice_between_two_other_online_devices():
    devices = selection.parse_devices(DEVICES.replace('Pixel_5', 'Pixel_7'))
    assert selection.default_serial(devices) == ''


@pytest.mark.parametrize('args', [
    ['logcat', '-d'],
    ['logcat', '-d', '-t', '300'],
    ['shell', 'am', 'start', '-d', 'app://page'],
    ['shell', 'input', 'text', '-s'],
    ['-H', 'localhost', '-P', '5037', 'logcat', '-d'],
])
def test_subcommand_flags_do_not_suppress_device_binding(args):
    assert selection.bind_command(['adb', *args], 'g99') == ['adb', '-s', 'g99', *args]


@pytest.mark.parametrize('selector', [['-s', 'other'], ['-t', '61'], ['-d'], ['-e']])
def test_explicit_global_device_selector_is_preserved(selector):
    command = ['adb', *selector, 'logcat', '-d']
    assert selection.bind_command(command, 'g99') == command


def test_adb_helpers_use_chosen_device_and_explicit_scope_takes_priority():
    selection.select_serial('pixel')
    assert os.environ['ANDROID_SERIAL'] == 'pixel'
    response = SimpleNamespace(returncode=0, stdout='')
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.run_audited', return_value=response) as run:
        adb_pusher._run_adb(['shell', 'id'])
        assert run.call_args.args[0] == ['adb', '-s', 'pixel', 'shell', 'id']
        with adb_pusher.bound_adb_serial('emulator-5580'):
            adb_pusher._run_adb(['shell', 'id'])
            assert run.call_args.args[0] == ['adb', '-s', 'emulator-5580', 'shell', 'id']
            adb_pusher._run_adb(['-s', 'pixel', 'shell', 'id'])
            assert run.call_args.args[0].count('-s') == 1


def test_profile_resolves_selection_when_two_devices_online():
    selection.select_serial('pixel')
    with patch('adb_pusher._run_adb', side_effect=[
            SimpleNamespace(returncode=0, stdout=DEVICES),
            SimpleNamespace(returncode=0, stdout='package:gms'),
            SimpleNamespace(returncode=0, stdout='package:store')]) as run:
        profile = adb_pusher.get_connected_device_profile()
    assert profile['connected'] and profile['serial'] == 'pixel'
    assert all('pixel' in call.args[0] for call in run.call_args_list[1:])


def test_selected_disconnected_device_never_falls_back_to_emulator():
    selection.select_serial('pixel')
    with patch('adb_pusher._run_adb', return_value=SimpleNamespace(
            returncode=0, stdout=DEVICES.replace('pixel device', 'pixel offline'))):
        assert not adb_pusher.check_device()
        assert adb_pusher.get_adb_connection_state() == 'offline'
        profile = adb_pusher.get_connected_device_profile()
        assert not profile['connected'] and profile['connection_state'] == 'offline'


def test_push_worker_is_bound_before_background_thread_starts():
    selection.select_serial('pixel')
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.threading.Thread') as thread:
        adb_pusher.run_stream(['adb', 'push', 'config.json', '/data/local/tmp/'], Mock(), Mock())
        target = thread.call_args.kwargs['target']
    selection.select_serial('emulator-5580')
    proc = Mock()
    proc.stdout = []
    proc.wait.return_value = 0
    proc.poll.return_value = 0
    with patch('adb_pusher.subprocess.Popen', return_value=proc) as popen:
        target()
    assert popen.call_args.args[0][:3] == ['adb', '-s', 'pixel']
    assert popen.call_args.kwargs['env']['ANDROID_SERIAL'] == 'pixel'


def test_gui_switch_clears_previous_device_parameters_and_refuses_while_busy():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._settings = {}
    app._device_choice = 'pixel'
    app._device_choices = {'Pixel': 'pixel', 'Emulator': 'emulator-5580'}
    app._device_var = Mock()
    app._device_var.get.return_value = 'Emulator'
    app._device_hint = Mock()
    app.uid_var = Mock()
    app._cached_uid = '10123'
    app._automation_clear_detected_fields = Mock()
    app._automation_running = True
    app._on_device_selected()
    assert app._device_choice == 'pixel'
    app._device_hint.configure.assert_called_with(text='正在执行自动适配，结束后可切换设备')
    app._automation_running = False
    with patch('gui.save_gui_settings'):
        app._on_device_selected()
    assert app._device_choice == 'emulator-5580'
    assert app._cached_uid is None
    app._automation_clear_detected_fields.assert_called_once()


def test_refresh_keeps_manual_choice_and_never_switches_a_busy_task():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._device_refresh_btn = Mock()
    app._device_combo = Mock()
    app._device_var = Mock()
    app._device_hint = Mock()
    app._device_choice = 'emulator-5580'
    app._set_device_choice = Mock()
    app._apply_device_choices(selection.parse_devices(DEVICES))
    app._set_device_choice.assert_not_called()
    app._device_var.set.assert_called_with(selection.parse_devices(DEVICES)[1]['label'])
    app._device_choice = ''
    app._precheck_running = True
    app._apply_device_choices(selection.parse_devices(DEVICES))
    app._set_device_choice.assert_not_called()
    app._device_hint.configure.assert_called_with(text='正在执行页面预检或任务读取，结束后可切换设备')


@pytest.mark.parametrize('status', ['pending', 'failed', 'synced'])
def test_saved_replay_sync_does_not_block_device_switch(status):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._device_choice = 'pixel'
    app._device_choices = {'Pixel': 'pixel', 'Emulator': 'emulator-5580'}
    app._device_var = Mock()
    app._device_var.get.return_value = 'Emulator'
    app._device_hint = Mock()
    app._set_device_choice = Mock()
    app._replay_sync_job = {'status': status}

    app._on_device_selected()

    app._set_device_choice.assert_called_once_with('emulator-5580')
    assert app._replay_sync_job == {'status': status}


def test_logcat_blocks_device_switch_only_until_its_process_exits():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._device_choice = ''
    app._device_choices = {'Pixel': 'pixel'}
    app._device_var = Mock()
    app._device_var.get.return_value = 'Pixel'
    app._device_hint = Mock()
    app._set_device_choice = Mock()
    app.monitor_label = Mock()
    app.status_label = Mock()
    app._console_line = Mock()
    proc = Mock()
    proc.poll.return_value = None
    app._logcat_proc = proc
    app._logcat_thread = Mock()
    app._active_pattern = 'ZGSDK.AutoDetector'

    app._on_device_selected()
    app._set_device_choice.assert_not_called()
    app._device_hint.configure.assert_called_with(text='正在执行Logcat 日志监听，结束后可切换设备')

    proc.poll.return_value = 1
    app._on_device_selected()
    app._set_device_choice.assert_called_once_with('pixel')
    assert app._logcat_proc is None
    assert app._logcat_thread is None
    assert app._active_pattern is None
    app.monitor_label.config.assert_called_once_with(text='当前未监听', foreground='gray')

    new_proc = Mock()
    app._logcat_proc = new_proc
    app._finish_logcat_stream(proc)
    assert app._logcat_proc is new_proc


def test_logcat_reader_clears_monitor_on_eof():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._cached_uid = None
    app.monitor_label = Mock()
    app.status_label = Mock()
    app._console_cmd = Mock()
    app._console_line = Mock()
    app._safe_after = lambda _, callback, *args: callback(*args)
    proc = Mock()
    proc.stdout = iter(['AndroidRuntime test\n'])

    with patch('gui.check_device', return_value=True), \
         patch('gui.start_logcat_stream', return_value=proc), \
         patch('gui.threading.Thread') as thread:
        app._start_logcat_stream('AndroidRuntime', require_uid=False)
        thread.call_args.kwargs['target']()

    assert app._logcat_proc is None
    app.monitor_label.config.assert_called_with(text='当前未监听', foreground='gray')
