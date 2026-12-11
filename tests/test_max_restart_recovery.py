from collections import deque
from copy import deepcopy
from subprocess import CompletedProcess
import threading
from unittest.mock import Mock

import pytest

from adb_pusher import parse_autodetector_fields
from automation_adaptation import detection_field_issue
from automation_log_archive import RawLogArchive
from max_restart_evidence import propose_max_restart
from terminal_detection import recover_before_failure, confirm_restart_process

PKG = 'com.example.restart'
KEY = 'ExampleMaxSdkKey12345'
INTER, REWARD = '1234567890abcdef', 'fedcba0987654321'
UID, SERIAL = '10123', 'test-device'
ARCHIVE = {'status': 'recording', 'uid': UID, 'device_serial': SERIAL,
           'had_interruptions': False, 'gaps': []}
DETECTION = {'ok': False, 'code': 'AGGREGATION_RESULT_INCOMPLETE',
             'fields': {'ok': True, '最终判断': '', '_google_play_installs': 10000000}}


def line(text, *, pid='101', stamp='12:00:00.000'):
    return f'10-28 {stamp} {pid} 202 D {text}'


def prior(**kwargs):
    return [line('ZGSDK.AutoDetector: '+s, **kwargs) for s in [
        '开始聚合平台检测...', '最终判断: MAX聚合（强关系证据确认）',
        '包名: '+PKG, '初始页面Activity: com.old.Activity', '应用类型: Unity',
        'AppLovin:', 'SDK Key: '+KEY, '激励视频聚合id: ['+REWARD+']',
        '插屏聚合id: ['+INTER+']', 'Appsflyer SDK Key: OldAfKeyMustNotBeReused',
        '归因平台: AppsFlyer', '日志分析:']]


def current():
    return [line('AppLovinSdk: '+s, pid='303', stamp='12:01:00.000') for s in [
        'SDK Key: '+KEY, 'Mediation Provider: max',
        '[MaxInterstitialAd] MaxAdListener.onAdLoaded(ad=MediatedAd{'
        'thirdPartyAdPlacementId=ca-app-pub-1111111111111111/2222222222, '
        'adUnitId='+INTER+', format=INTER, networkName=\'Google AdMob\'}), listener=com.game.Callback@a',
        '[MaxRewardedAd] MaxAdListener.onAdLoaded(ad=MediatedAd{'
        'thirdPartyAdPlacementId=network-reward-id, adUnitId='+REWARD+
        ', format=REWARDED, networkName=\'Mintegral\'}), listener=com.game.Callback@b']]


def capture():
    return prior() + [line('ZGSDK.AutoDetector: 开始聚合平台检测...', pid='202', stamp='12:00:30.000')] + current()


def test_report_uses_same_process_late_debugger_inventory():
    lines = [row for row in prior() if '聚合id:' not in row]
    lines.insert(1, line('AppLovinSdk: [AppLovinSdk] setMediationProvider(mediationProvider=max)'))
    inventory = [line('AppLovinSdk: ' + text, stamp='12:00:02.000') for text in (
        '========== AD UNITS ==========', 'Identifier - ' + REWARD,
        'Format - REWARDED', '========== END ==========')]
    result = parse_autodetector_fields(lines + inventory)
    assert result['激励视频聚合id'] == REWARD
    assert result['广告ID识别来源'] == 'max_native_debugger_inventory'
    assert not parse_autodetector_fields(lines + inventory[:-1])['激励视频聚合id']
    foreign = [row.replace(' 101 202 ', ' 303 202 ') for row in inventory]
    assert not parse_autodetector_fields(lines + foreign)['激励视频聚合id']


def test_incomplete_report_keeps_native_max_only_with_matching_request_and_load():
    key = 'a' * 86
    lines = [line(prefix) for prefix in (
        'ZGSDK.AutoDetector: AppLovin SDK Key: ' + key,
        'AppLovinSdk: SDK Key: ' + key, 'AppLovinSdk: Mediation Provider: max')]
    request = line('AppLovinSdk: [HealthEventsReporter] Reporting mediated_ad_requested with extra '
                   'parameters collection [{ad_unit_id=' + REWARD + ', ad_format=REWARDED}]')
    loaded = current()[-1].replace(' 303 202 ', ' 101 202 ').replace('12:01:00.000', '12:00:02.000')
    recovered = parse_autodetector_fields(lines + [request, loaded])
    assert recovered['最终判断'].startswith('MAX聚合') and recovered['激励视频聚合id'] == REWARD
    assert recovered['_autodetector_report_complete'] is False
    assert detection_field_issue(recovered)[0] == 'DETECTION_REPORT_INCOMPLETE'
    assert not parse_autodetector_fields(lines + [loaded])['最终判断']
    foreign = line('LevelPlaySDK: API init(appKey:other-key)')
    assert not parse_autodetector_fields(lines + [foreign, request, loaded])['最终判断']


def test_incomplete_report_share_is_scoped_and_records_candidates(monkeypatch):
    from types import SimpleNamespace
    import gui
    from adb_pusher import _bound_device_serial
    from automation_timing import detection_review

    app = gui.APKToolApp.__new__(gui.APKToolApp)
    app._automation_current_package_name = lambda: PKG
    app._cached_uid = UID
    app._automation_raw_log_archive = SimpleNamespace(package=PKG, uid=UID, device_serial=SERIAL)
    app._automation_stop_event = threading.Event()
    app._automation_report_event = Mock()
    app._automation_log = Mock()
    app._safe_after = Mock()
    def capture_share(**options):
        assert options['expected_package'] == PKG and _bound_device_serial.get() == SERIAL
        return {'ok': True, 'code': 'MAX_DEBUGGER_IDS_CAPTURED', 'rewarded_ids': [REWARD]}
    monkeypatch.setattr(gui, 'capture_max_debugger_ad_units', capture_share)
    review = detection_review({'AppLovin SDK Key': 'a' * 86, '_autodetector_report_complete': False},
                              'DETECTION_REPORT_INCOMPLETE', '检测报告未完成')
    result = app._automation_recover_max_debugger_sync(review)
    assert result['fields']['MAX Share 激励候选ID'] == REWARD
    assert result['code'] == 'DETECTION_REPORT_INCOMPLETE'
    assert app._automation_report_event.call_args.kwargs['details']['rewarded_count'] == 1


@pytest.mark.parametrize('backend_reward, captured_rewards, recovered, capture_count', [
    (REWARD, ['1111111111111111', REWARD], REWARD, 1),
    (REWARD, ['1111111111111111'], '', 1),
    ('', [REWARD], '', 0),
])
def test_partial_max_share_only_recovers_confirmed_backend_slot(
        monkeypatch, backend_reward, captured_rewards, recovered, capture_count):
    from types import SimpleNamespace
    import gui

    app = gui.APKToolApp.__new__(gui.APKToolApp)
    app._automation_current_package_name = lambda: PKG
    app._cached_uid = UID
    app._automation_raw_log_archive = SimpleNamespace(package=PKG, uid=UID, device_serial=SERIAL)
    app._automation_stop_event = threading.Event()
    app._automation_report_event = Mock()
    app._automation_log = Mock()
    app._safe_after = Mock()
    app.cp_adapt_api_url_var = Mock(get=lambda: 'https://cp.test/cp_adapt/list')
    app.cp_adapt_x_token_var = Mock(get=lambda: 'x-token')
    app.cp_adapt_token_var = Mock(get=lambda: 'token')
    lookup = Mock(return_value={'aggr_platform': 'max', 'aggr_jilishipin_id': backend_reward})
    capture_share = Mock(return_value={
        'ok': True, 'rewarded_ids': captured_rewards, 'interstitial_ids': ['2222222222222222'],
    })
    monkeypatch.setattr(gui, 'read_backend_package_for_adaptation', lookup)
    monkeypatch.setattr(gui, 'capture_max_debugger_ad_units', capture_share)
    fields = {
        '最终判断': 'MAX聚合（强关系证据确认）',
        '归因平台': 'Adjust',
        '初始Activity': 'com.example.MainActivity',
        'SDK列表': [{'名称': 'AppLovin', 'key': 'A' * 86}],
        '插屏聚合id': INTER,
        '激励视频聚合id': '',
        '_detector_package': PKG,
    }
    detection = {'ok': True, 'code': 'AGGREGATION_TYPE_DETECTED', 'fields': fields}

    result = app._automation_recover_max_debugger_sync(detection)

    lookup.assert_called_once_with(PKG, api_url='https://cp.test/cp_adapt/list',
                                   x_token='x-token', token='token', timeout_seconds=8)
    assert capture_share.call_count == capture_count
    assert result['fields']['插屏聚合id'] == INTER
    assert result['fields']['激励视频聚合id'] == recovered
    assert fields['激励视频聚合id'] == ''
    if recovered:
        assert result['fields']['_max_debugger_recovered_backend_ad_units'] == {'aggr_jilishipin_id': REWARD}
    else:
        assert result is detection


def run_for(*, pids=None, owners=None, component=None, stop=None):
    calls = []
    pid_values = iter(pids or ['303', '303'])
    owner_values = iter(owners or [f'package:{PKG} uid:{UID}'] * 2)
    def run(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[:3] == ['adb', '-s', SERIAL]
        assert kwargs['timeout'] <= 1.5
        if '--uid' in cmd:
            output = next(owner_values)
        elif 'pidof' in cmd:
            output = next(pid_values)
        else:
            assert 'resolve-activity' in cmd
            output = component or PKG+'/.CurrentLauncher'
        if stop and len(calls) == 4:
            stop.set()
        return CompletedProcess(cmd, 0, output.encode(), b'')
    return run, calls


def recover(lines=None, **options):
    runner, calls = run_for(**options)
    result = recover_before_failure(deepcopy(DETECTION), lines or capture(),
        package=PKG, uid=UID, serial=SERIAL, archive=ARCHIVE, runner=runner)
    return result, calls


def test_native_revalidation_uses_current_values_without_old_af_activity_or_attribution():
    fields = propose_max_restart(capture(), PKG)
    assert fields['最终判断'].startswith('MAX聚合')
    assert fields['插屏聚合id'] == INTER and fields['激励视频聚合id'] == REWARD
    assert fields['SDK列表'] == [{'名称': 'AppLovin', 'key': KEY}]
    assert fields['af_key'] == fields['初始Activity'] == fields['归因平台'] == ''
    assert not fields.get('_autodetector_report_complete')
    assert 'displayed' not in fields
    assert fields['_max_restart_revalidated']['loaded_is_not_displayed']


def test_current_main_process_uid_and_launcher_checked_before_recovery():
    result, calls = recover()
    assert len(calls) == 5
    assert result['fields']['初始Activity'] == PKG+'.CurrentLauncher'
    assert result['fields']['_google_play_installs'] == 10000000
    assert result['fields']['_prewrite_detection_recovered']['pid'] == '303'
    assert not result['ok']  # Attribution and AF are independently checked.
    assert 'REPLAY' not in result['code']


def test_restart_without_any_new_detector_start_still_uses_native_current_evidence():
    result, calls = recover(prior() + current())
    assert result and result['fields']['_prewrite_detection_recovered']['pid'] == '303'
    assert len(calls) == 5


@pytest.mark.parametrize('change', [
    lambda rows: rows[:-1],  # no rewarded load
    lambda rows: [s.replace('Mediation Provider: max', 'Mediation Provider: admob') for s in rows],
    lambda rows: [s.replace('SDK Key: '+KEY, 'SDK Key: DifferentKey') if '303 202' in s else s for s in rows],
    lambda rows: [s.replace(INTER, 'aaaaaaaaaaaaaaaa') if '303 202' in s else s for s in rows],
    lambda rows: [s.replace('format=REWARDED', 'format=INTER') for s in rows],
    lambda rows: [s.replace('包名: '+PKG, '包名: com.other') for s in rows],
    lambda rows: [s.replace('最终判断: MAX聚合', '最终判断: AdMob聚合') for s in rows],
    lambda rows: [s for s in rows if '日志分析:' not in s],
    lambda rows: [s.replace('12:01:00.000', '12:06:00.001') for s in rows],
    lambda rows: [s.replace('303 202', '101 202') for s in rows],
    lambda rows: [s.replace('AppLovinSdk:', 'ZGSDK.AutoMediaDetect: AppLovinSdk:') if '303 202' in s else s for s in rows],
])
def test_missing_conflicting_foreign_stale_or_echoed_evidence_never_recovers(change):
    rows = change(capture())
    assert propose_max_restart(rows, PKG) is None
    assert recover(rows)[0] is None


def test_new_conflicting_detector_or_parent_relationship_beats_earlier_native_load():
    rows = capture() + [line('ZGSDK.AutoDetector: 最终判断: LevelPlay聚合', pid='303', stamp='12:01:01.000')]
    assert propose_max_restart(rows, PKG) is None
    rows = capture() + [line('LevelPlaySDK: API LevelPlay.init (appKey: abc)', pid='303', stamp='12:01:01.000')]
    assert propose_max_restart(rows, PKG) is None


@pytest.mark.parametrize('options', [
    {'pids': ['999', '303']}, {'pids': ['303', '999']},
    {'owners': ['package:com.other uid:'+UID]},
    {'owners': [f'package:{PKG} uid:{UID}', 'package:com.other uid:'+UID]},
    {'component': 'com.other/.Launcher'}, {'component': PKG+'/.First\n'+PKG+'/.Second'},
])
def test_live_identity_changes_and_ambiguous_launcher_block_recovery(options):
    assert recover(**options)[0] is None


def test_stop_during_revalidation_wins():
    stop = threading.Event()
    runner, calls = run_for(stop=stop)
    assert recover_before_failure(DETECTION, capture(), package=PKG, uid=UID, serial=SERIAL,
        archive=ARCHIVE, runner=runner, stopped=stop.is_set) is None


def test_archive_keeps_comparison_baseline_separate_from_normal_detection_window():
    archive = object.__new__(RawLogArchive)
    archive._lock = threading.Lock()
    archive._lines = deque(prior())
    archive._prior_detector_lines = deque(maxlen=512)
    archive._tail_bytes, archive._pending = 100, b''
    archive.reset_detection_window()
    archive._lines.extend(current())
    assert not parse_autodetector_fields(archive.detection_lines())['最终判断']
    assert propose_max_restart(archive.reconciliation_lines(), PKG)
    for _ in range(60):
        archive._lines = deque(prior())
        archive.reset_detection_window()
    assert len(archive._prior_detector_lines) == 512


@pytest.mark.parametrize('mode', ['good', 'pid_changed', 'archive_gap', 'stopped_in_af', 'context_switched'])
def test_gui_reconciles_real_archive_then_checks_manifest_on_same_device(monkeypatch, mode):
    import terminal_detection
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._cached_uid = UID
    app._automation_context_version = 1
    app._automation_stop_event = threading.Event()
    app._automation_current_package_name = lambda: PKG
    app._safe_after = lambda _, fn, *args: fn(*args)
    app._automation_log = Mock()
    app._automation_report_event = Mock()
    archive = object.__new__(RawLogArchive)
    archive.package, archive.uid, archive.device_serial = PKG, UID, SERIAL
    archive.snapshot = Mock(side_effect=[ARCHIVE, {**ARCHIVE, 'gaps': [{}]}] if mode == 'archive_gap' else None,
                            return_value=ARCHIVE)
    archive.reconciliation_lines = Mock(return_value=capture())
    app._automation_raw_log_archive = archive
    runner, calls = run_for()
    original = terminal_detection.recover_before_failure
    monkeypatch.setattr(terminal_detection, 'recover_before_failure', lambda *a, **k: original(*a, **k, runner=runner))
    final_identity = Mock(return_value=mode != 'pid_changed')
    monkeypatch.setattr(terminal_detection, 'confirm_restart_process', final_identity)
    monkeypatch.setattr('gui.get_adb_path', lambda: 'adb')
    manifest = Mock(return_value={'ok': True, 'platforms': ['AppsFlyer'], 'evidence': []})
    monkeypatch.setattr('gui.inspect_installed_package_attribution', manifest)
    def af(result, *a, **k):
        if mode == 'stopped_in_af':
            app._automation_stop_event.set()
        elif mode == 'context_switched':
            app._automation_context_version += 1
        return result
    af_lookup = Mock(side_effect=af)
    monkeypatch.setattr('appsflyer_supplement.complete_af_key_lookup', af_lookup)
    result = app._automation_recheck_before_failure_sync(deepcopy(DETECTION))
    if mode == 'good':
        assert not result['ok'] and result['code'] == 'AF_KEY_EMPTY'
        assert detection_field_issue(result['fields'])[0] == 'AF_KEY_EMPTY'
        app._automation_report_event.assert_called_once()
    else:
        assert result == DETECTION
        app._automation_report_event.assert_not_called()
    manifest.assert_called_once_with(PKG, adb_path='adb', serial=SERIAL)
    af_lookup.assert_called_once()
    if mode in {'stopped_in_af', 'context_switched'}:
        final_identity.assert_not_called()
    else:
        final_identity.assert_called_once()
    assert all('logcat' not in cmd and 'force-stop' not in cmd for cmd in calls)


@pytest.mark.parametrize('pids', ['303', '999', '', '303 999'])
def test_final_pid_check_does_not_accept_a_process_restarted_during_supplements(pids):
    result = Mock(returncode=0, stdout=pids.encode())
    runner = Mock(return_value=result)
    ok = confirm_restart_process({'_max_restart_revalidated': {'pid': '303'}}, PKG, SERIAL, runner=runner)
    assert ok == (pids == '303')
    assert runner.call_args.args[0] == ['adb', '-s', SERIAL, 'shell', 'pidof', PKG]


def test_attribution_fallback_pins_both_path_query_and_pull_to_the_verified_device(monkeypatch):
    from pathlib import Path
    from adb_pusher import inspect_installed_package_attribution
    from automation_timing import operation_budget
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        assert cmd[:3] == ['adb', '-s', SERIAL]
        assert kwargs['timeout'] <= 10
        if 'pull' in cmd:
            Path(cmd[-1]).write_bytes(b'fake-apk')
            return CompletedProcess(cmd, 0, '', '')
        return CompletedProcess(cmd, 0, 'package:/data/app/example/base.apk\n', '')
    monkeypatch.setattr('adb_pusher.subprocess.run', run)
    monkeypatch.setattr('adb_pusher.dump_apk_android_manifest', lambda path, **kwargs: {
        'ok': True, 'text': '<manifest><application><meta-data android:name="com.appsflyer.AppsFlyerLib"/></application></manifest>'})
    with operation_budget(10):
        result = inspect_installed_package_attribution(PKG, adb_path='adb', serial=SERIAL)
    assert result['ok'] and len(calls) == 2


def test_af_source_lookup_runs_once_for_independently_revalidated_current_native_fields(monkeypatch):
    from appsflyer_supplement import complete_af_key_lookup
    fields = propose_max_restart(capture(), PKG)
    fields.update(初始Activity=PKG+'.Main', 归因平台='AppsFlyer',
                  _prewrite_detection_recovered={'source': 'current_max_native_revalidated', 'pid': '303'})
    lookup = Mock(side_effect=lambda fields, *a, **k: {**fields, '_af_key_lookup': {'status': 'missing'}})
    monkeypatch.setattr('appsflyer_supplement.supplement_af_key', lookup)
    detection = {'ok': False, 'code': 'AF_KEY_EMPTY', 'fields': fields}
    result = complete_af_key_lookup(detection, 'adb', UID, manifest_reader=Mock(), expected_package=PKG)
    assert result['code'] == 'AF_KEY_EMPTY'
    lookup.assert_called_once()
    complete_af_key_lookup(result, 'adb', UID, manifest_reader=Mock(), expected_package=PKG)
    lookup.assert_called_once()
    fields['_prewrite_detection_recovered']['pid'] = '999'
    complete_af_key_lookup(detection, 'adb', UID, manifest_reader=Mock(), expected_package=PKG)
    lookup.assert_called_once()
