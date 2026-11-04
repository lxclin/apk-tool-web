"""Missing Play controls must not consume a real download's whole budget."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import adb_pusher as adb


@pytest.mark.parametrize('restriction', [
    'This app is available only for your other devices',
    'This app is only available for your other devices',
    '此应用仅适用于您的其他设备',
    '此应用仅适用于你的其他设备',
    '此应用仅可在您的其他设备上使用',
])
def test_other_device_only_listing_is_not_installable(restriction):
    result = adb.classify_google_play_page_texts(
        ['Contains ads', 'In-app purchases', restriction], 'com.example.game')
    assert result['code'] == 'DEVICE_UNSUPPORTED'
    assert result['continue_adaptation'] is False


def test_more_devices_section_does_not_reject_local_install():
    result = adb.classify_google_play_page_texts(
        ['Contains ads', 'Available on more devices', 'Install'], 'com.example.game')
    assert result['code'] == 'HAS_ADS'


@pytest.fixture
def phone(monkeypatch):
    clock = SimpleNamespace(now=0.)
    def advance(seconds):
        clock.now += seconds
    monkeypatch.setattr(adb.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(adb.time, 'time', lambda: clock.now)
    monkeypatch.setattr(adb.time, 'sleep', advance)
    installed = Mock(return_value=False)
    nodes = Mock(return_value=[{'text': 'Contains ads'}])
    tap = Mock(return_value=True)
    monkeypatch.setattr(adb, 'is_package_installed', installed)
    monkeypatch.setattr(adb, 'collect_device_ui_nodes', nodes)
    monkeypatch.setattr(adb, '_tap_ui_node', tap)
    return SimpleNamespace(clock=clock, advance=advance, installed=installed, nodes=nodes, tap=tap)


def test_saved_restriction_exits_first_poll_without_tapping_other_device(phone):
    phone.nodes.return_value = [{'text': text} for text in [
        'Contains ads', 'This app is available only for your other devices',
        'Available on more devices', 'Get email']]
    result = adb.install_google_play_app('com.example.game')
    assert result['code'] == 'DEVICE_UNSUPPORTED'
    assert phone.nodes.call_count == 1
    phone.tap.assert_not_called()


@pytest.mark.parametrize('timeout,elapsed', [(600, 30), (5, 5)])
def test_missing_control_has_separate_short_budget(phone, timeout, elapsed):
    result = adb.install_google_play_app('com.example.game', timeout_seconds=timeout)
    assert result['code'] == 'INSTALL_BUTTON_NOT_FOUND'
    assert phone.clock.now == pytest.approx(elapsed)
    assert result['visible_texts'] == ['Contains ads']
    phone.tap.assert_not_called()


def test_reading_ui_counts_against_button_budget(phone):
    def read():
        phone.advance(10)
        return [{'text': 'Contains ads'}]
    phone.nodes.side_effect = read
    result = adb.install_google_play_app('com.example.game')
    assert result['code'] == 'INSTALL_BUTTON_NOT_FOUND'
    assert phone.nodes.call_count == 3
    phone.tap.assert_not_called()


def test_download_after_install_can_last_longer_than_button_budget(phone):
    phone.nodes.side_effect = [[{'text': 'Install', 'bounds': '[0,0][100,100]'}]] + [
        [{'text': 'Downloading'}]] * 30
    phone.installed.side_effect = lambda _package: phone.clock.now >= 60
    result = adb.install_google_play_app('com.example.game')
    assert result['code'] == 'INSTALLED'
    assert phone.clock.now >= 60
    phone.tap.assert_called_once()


def test_started_download_keeps_original_total_timeout(phone):
    phone.nodes.side_effect = [[{'text': 'Install', 'bounds': '[0,0][100,100]'}]] + [
        [{'text': 'Downloading'}]] * 30
    result = adb.install_google_play_app('com.example.game', timeout_seconds=45)
    assert result['code'] == 'INSTALL_TIMEOUT'
    assert phone.clock.now == pytest.approx(45)


def test_cancel_before_start_never_reads_or_taps_phone(phone):
    result = adb.install_google_play_app('com.example.game', cancelled=lambda: True)
    assert result['code'] == 'DOWNLOAD_CANCELLED'
    phone.installed.assert_not_called()
    phone.nodes.assert_not_called()
    phone.tap.assert_not_called()


def test_cancel_during_ui_read_never_taps_stale_install(phone):
    stop = threading.Event()
    def read():
        stop.set()
        return [{'text': 'Install', 'bounds': '[0,0][100,100]'}]
    phone.nodes.side_effect = read
    result = adb.install_google_play_app('com.example.game', cancelled=stop.is_set)
    assert result['code'] == 'DOWNLOAD_CANCELLED'
    phone.tap.assert_not_called()


def test_cancel_during_poll_sleep_does_not_wait_for_next_poll(phone, monkeypatch):
    stop = threading.Event()
    def sleep(seconds):
        phone.advance(seconds)
        stop.set()
    monkeypatch.setattr(adb.time, 'sleep', sleep)
    result = adb.install_google_play_app('com.example.game', cancelled=stop.is_set)
    assert result['code'] == 'DOWNLOAD_CANCELLED'
    assert phone.clock.now <= .2


def test_empty_button_timeout_is_not_proof_of_global_unavailability(phone):
    from workflow_engine import resolve_download_outcome
    play = adb.install_google_play_app('com.example.game')
    combined = resolve_download_outcome({
        'code': 'HAS_ADS', 'install_result': {'code': 'THIRD_PARTY_NOT_FOUND', 'ok': False}},
        play_unavailable=play['code'] in {'GOOGLE_NO_PACKAGE', 'DEVICE_UNSUPPORTED', 'COUNTRY_UNSUPPORTED'})
    assert combined['code'] != 'ALL_NETWORK_NO_PACKAGE'


def test_precheck_stop_callback_reaches_installer_and_prevents_fallback(monkeypatch):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._precheck_cancel_requested = False
    app._download_third_party_package = Mock()
    def install(_package, **options):
        assert not options['cancelled']()
        app._precheck_cancel_requested = True
        assert options['cancelled']()
        return {'ok': False, 'code': 'DOWNLOAD_CANCELLED'}
    monkeypatch.setattr('gui.install_google_play_app', install)
    result = app._install_after_precheck({'code': 'HAS_ADS', 'package_name': 'com.example.game'})
    assert result['install_result']['code'] == 'DOWNLOAD_CANCELLED'
    app._download_third_party_package.assert_not_called()
