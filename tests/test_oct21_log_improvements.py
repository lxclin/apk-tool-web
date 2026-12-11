from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from threading import Event
import json

import pytest

from device_health import internet_permission_state
from crash_rules import classify_crash_log
from tradplus_fields import supplement_tradplus_fields
from automation_adaptation import build_aggregation_assessment, format_aggregation_fields
from launch_diagnostics import scoped_startup_evidence

PKG = 'com.example.game'
UNIT = 'D5CA6E82DFDDADF8359E41AE311C2012'


def permissions(body, pkg=PKG):
    return f'  Package [{pkg}] (abc):\n    userId=123\n    requested permissions:\n{body}    install permissions:\n'


@pytest.mark.parametrize('body,state', [
    ('      android.permission.INTERNET\n', 'granted'),
    ('      android.permission.VIBRATE\n', 'missing'), ('', 'missing')])
def test_preflight_network_conditions(body, state):
    assert internet_permission_state(permissions(body), PKG) == state


@pytest.mark.parametrize('text', ['', 'requested permissions:\n',
    permissions('      android.permission.INTERNET\n', PKG+'.evil'),
    '  Package [com.example.game] (abc):\n    sharedUserId=123\n    requested permissions:\n      android.permission.VIBRATE\n'])
def test_unreadable_wrong_package_or_shared_uid_never_blocks(text):
    assert internet_permission_state(text, PKG) == 'unknown'


def crash(pkg=PKG, injected=True):
    cls = 'com.zygote.ads.utils.HttpClientUtils$3.run' if injected else 'com.example.game.Network.run'
    return '\n'.join('10-20 12:00:00.100 42 42 E AndroidRuntime: '+s for s in [
        'FATAL EXCEPTION: Thread-3', f'Process: {pkg}, PID: 42',
        'java.lang.SecurityException: Permission denied (missing INTERNET permission?)', f'    at {cls}(HttpClientUtils.java:78)'])


def test_crash_fact_remains_true_but_injection_cause_is_separate():
    assert classify_crash_log(crash(), PKG)['injected_network_failure']
    assert classify_crash_log(crash(), PKG)['crashed']
    assert not classify_crash_log(crash(injected=False), PKG).get('injected_network_failure')
    assert not classify_crash_log(crash(pkg=PKG+'.evil'), PKG).get('injected_network_failure')


def test_runtime_monitor_routes_injection_crash_to_review():
    import adb_pusher
    monitor = adb_pusher.PackageRuntimeMonitor(PKG)
    with patch.object(monitor, '_poll_anr', return_value=None), \
         patch('adb_pusher._is_app_process_running', return_value=False), \
         patch('adb_pusher._current_launch_crash_evidence',
               return_value=classify_crash_log(crash(), PKG)):
        result = monitor.poll()
    assert result['code'] == 'INJECTION_NETWORK_REVIEW' and result['crashed']


def test_preflight_stops_before_any_config_or_injection_write():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_stop_active_logcat = Mock()
    app._safe_after = Mock()
    app.uid_var = Mock()
    app._automation_current_package_name = Mock(return_value=PKG)
    app._automation_current_appid = Mock(return_value='appid')
    app.config_path_var = Mock()
    app.work_dir_var = Mock()
    app._automation_set_batch_stage = Mock()
    app._automation_device_health_sync = Mock(return_value=SimpleNamespace(ok=False, checks=[
        SimpleNamespace(name='注入联网条件', level='error', message='INTERNET missing')]))
    app._write_automation_task_config = Mock()
    result = app._automation_prepare_detection_sync()
    assert result['_runtime_code'] == 'INJECTION_NETWORK_REVIEW'
    app._write_automation_task_config.assert_not_called()


def native(body, tag='TradPlusLog', pid=42):
    return f'10-20 12:00:00.100 {pid} {pid} I {tag}: {body}'


def test_tradplus_untyped_candidates_are_visible_but_never_typed_or_submittable():
    fields = supplement_tradplus_fields({'最终判断': 'TradPlus聚合'}, [
        native('AutoLoad close. unitId == '+UNIT), native('IsReady Action. '+UNIT+' false'),
        native('Load Start.'+UNIT+' 6')])
    assert fields['_tradplus_untyped_candidates'] == [UNIT]
    assert not fields.get('插屏聚合id') and not fields.get('激励视频聚合id')
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert UNIT in format_aggregation_fields(fields)


@pytest.mark.parametrize('line', [native('AutoLoad close. unitId == '+UNIT+'z'),
    native('AutoLoad close. unitId == '+UNIT, 'Example'),
    native('TradPlusLog: AutoLoad close. unitId == '+UNIT, 'ZGSDK.AutoMediaDetect')])
def test_tradplus_wrappers_and_invalid_ids_are_not_evidence(line):
    assert not supplement_tradplus_fields({}, [line]).get('_tradplus_untyped_candidates')


def test_archive_tradplus_candidates_are_found_in_current_process_only():
    from adb_pusher import parse_autodetector_fields
    path=Path('automation_logs/2026-10-20/123902_com.neat.swift.go.quantaforge_0cd2ab0aeeda.logcat.log')
    if not path.exists(): pytest.skip('local archive')
    fields=parse_autodetector_fields(path.read_text().splitlines())
    assert len(fields['_tradplus_untyped_candidates']) == 2
    assert not fields.get('插屏聚合id') and not fields.get('激励视频聚合id')


def epoch(body, tag='Zygote', pid=42, when=1792480001):
    return f'{when}.100 {pid} {pid} I {tag}: {body}'


def startup(lines, verified=True):
    return scoped_startup_evidence('\n'.join(lines), PKG, lower=1792480000,
                                  upper=1792480010, verified=verified)


def test_pairip_requires_owned_pid_and_own_exit_in_current_window():
    lines=[epoch('nice_name_ptr('+PKG+')'),
           epoch('instantiateReceiver: key not present, returning placeholder receiver.', 'KeyImport.Factory'),
           epoch('System.exit called, status: 0', 'game')]
    assert startup(lines)['reason_code'] == 'PAIRIP_KEY_IMPORT_PENDING'
    assert not startup(lines, verified=False)
    assert not startup([lines[0], lines[1], epoch('System.exit called, status: 0', 'other', pid=43)])
    assert not startup([epoch('nice_name_ptr('+PKG+'.evil)'), *lines[1:]])
    assert not startup([epoch('nice_name_ptr('+PKG+')', when=1792470000), *lines[1:]])


def test_wrong_installer_and_unknown_self_exit_are_distinct():
    begin=epoch('nice_name_ptr('+PKG+')')
    exit=epoch('System.exit called, status: 0', 'game')
    assert startup([begin, exit])['reason_code'] == 'APP_SELF_EXIT'
    assert startup([begin, epoch('Local install check failed due to wrong installer.', 'LicenseClient'), exit])['reason_code'] == 'PLAY_INSTALL_SOURCE_REVIEW'


def test_batch_download_failure_dedup_does_not_affect_manual_or_new_batch():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._batch_download_failures={}
    app._automation_batch_active=True
    app._automation_batch_device_profile={'serial':'one'}
    with patch('gui.download_and_install_third_party', return_value={'ok':False,'code':'THIRD_PARTY_CHECK_FAILED','download_attempts':[]}) as download:
        first=app._download_third_party_package(PKG, automatic=True)
        first['code']='mutated'
        assert app._download_third_party_package(PKG, automatic=True)['code']=='THIRD_PARTY_CHECK_FAILED'
        assert download.call_count==1
        app._download_third_party_package(PKG)
        assert download.call_count==2
        app._batch_download_failures={}
        app._download_third_party_package(PKG, automatic=True)
        assert download.call_count==3


def test_nofill_single_round_defers_without_rotating_ids_or_immediate_retry():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_stop_event=Event()
    app._automation_replay_id_candidates={'interstitial':['a']}
    app._automation_fields={}
    app._automation_report_event=Mock()
    app._automation_replay_sync=Mock(return_value={'ok':False,'code':'REPLAY_TIMEOUT',
        'interstitial':{'required':True,'displayed':False,'request_observed':True,'errors':['No Fill']}})
    result=app._automation_replay_with_id_rotation_sync()
    assert result['code']=='REPLAY_UNVERIFIED'
    app._automation_replay_sync.assert_called_once()


def test_rule_version_is_recorded_even_when_download_fails_before_detection(tmp_path):
    from automation_report import AutomationReportStore
    from recognition_rules import RULESET_VERSION
    store=AutomationReportStore(str(tmp_path))
    path=store.begin_task(package_name=PKG)
    assert json.loads(Path(path).read_text())['loaded_rules_version']==RULESET_VERSION


def test_nofill_new_result_enters_delayed_retry_then_review():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_batch_active=True
    app._automation_batch_attempt=0
    app._automation_current_package_name=Mock(return_value=PKG)
    app._automation_comment_failure=Mock()
    app._automation_comment_review=Mock()
    result={'code':'REPLAY_UNVERIFIED','ok':False,'interstitial':{
        'required':True,'displayed':False,'request_observed':True,'errors':['No Fill']}}
    assert app._automation_handle_unverified_replay(result)
    assert app._automation_comment_failure.call_args.args[0]=='REPLAY_UNVERIFIED'
    app._automation_batch_attempt=1
    assert app._automation_handle_unverified_replay(result)
    assert app._automation_comment_review.call_args.args[0]=='REPLAY_UNVERIFIED'


def test_injected_failure_retained_fields_cannot_pass_backend_validation():
    from automation_adaptation import detection_field_issue, validate_backend_fields
    fields={'最终判断':'MAX聚合','初始Activity':'com.example.Main','归因平台':'Adjust',
            'SDK列表':[{'名称':'AppLovin','key':'example-key'}],
            '插屏聚合id':'094ea31ef0511830','_runtime_code':'INJECTION_NETWORK_REVIEW'}
    assert detection_field_issue(fields)[0]=='INJECTION_NETWORK_REVIEW'
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert validate_backend_fields(fields, PKG)


def test_unknown_then_recovered_focus_is_not_used_as_licensing_evidence():
    assert not startup([epoch('com.android.vending licensing paywall'), epoch('System.exit called, status: 0', 'other')])
