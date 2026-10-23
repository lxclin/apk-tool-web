import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from adb_pusher import parse_autodetector_fields, extract_runtime_ad_unit_ids
from ad_replay import AdReplayEvaluator, ReplayExpectation
from automation_adaptation import reconcile_detection_result, is_suspected_white_package, empty_aggregation_download_note
from max_log_events import parse_max_log_event
from collections import deque
import threading

UNIT = 'c6121dffd306e863'


def communicator(kind='DID_DISPLAY', unit=UNIT, fmt='REWARDED'):
    return '10-15 10:45:48.853 22619 22619 D AppLovinSdk: [CommunicatorService] Sending "max_ad_events" message: Bundle[{network_placement=4189082934699415_4189084688032573, type='+kind+', ad_format='+fmt+', max_ad_unit_id='+unit+'}]'


def health(kind='mediated_ad_displayed'):
    return '10-15 10:45:48.858 22619 22619 D AppLovinSdk: [HealthEventsReporter] Reporting '+kind+' with extra parameters collection [{ad_unit_id='+UNIT+', ad_format=REWARDED, network_name=FACEBOOK_NETWORK}]'


@pytest.mark.parametrize('code', ['APP_LAUNCH_NOT_CONFIRMED','APP_LICENSE_CHECK_FAILED','APP_EXITED_DURING_AUTOMATION','LOGCAT_ENDED','AGGREGATION_RESTART_FAILED'])
def test_runtime_failure_never_becomes_white_or_empty_terminal(code):
    result = reconcile_detection_result({'ok':False,'code':code,'fields':{'_google_play_installs':100000}})
    assert result['code'] == code
    assert result['fields']['_runtime_code'] == code
    assert not is_suspected_white_package(result['fields'])
    result['fields']['_google_play_installs'] = 1000000
    assert empty_aggregation_download_note(result['fields']) == ''


def test_gui_skips_download_query_for_failed_start():
    from gui import APKToolApp
    app = SimpleNamespace()
    with patch('gui.fetch_google_play_install_count') as fetch:
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(app, {'ok':False,'code':'APP_LAUNCH_NOT_CONFIRMED','fields':{}})
    fetch.assert_not_called()
    assert result['fields']['_runtime_code'] == 'APP_LAUNCH_NOT_CONFIRMED'


def test_new_detector_round_does_not_inherit_old_platform_or_ids():
    lines = ['10-15 10:00:00.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...',
             '10-15 10:00:01.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: MAX聚合',
             '10-15 10:01:00.000 20000 20000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...']
    fields = parse_autodetector_fields(lines)
    assert fields['最终判断'] == ''
    assert not fields.get('_autodetector_result_seen')


def test_failed_licensing_is_review_only_if_detection_not_completed():
    lines = ['10-15 10:00:00.000 10000 10000 I LicenseClient: Local install check failed due to wrong installer.',
             '10-15 10:00:01.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...',
             '10-15 10:00:02.000 10000 10000 E LicenseClient: Error while checking license: Could not bind with the licensing service']
    assert parse_autodetector_fields(lines)['_runtime_code'] == 'APP_LICENSE_CHECK_FAILED'
    lines.append('10-15 10:00:03.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: MAX聚合')
    assert not parse_autodetector_fields(lines).get('_runtime_code')


@pytest.mark.parametrize('line', [communicator(), health()])
def test_new_max_events_confirm_only_expected_unit_display(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values('', UNIT, 'MAX聚合'))
    assert ev.feed(line)
    assert ev.result()['rewarded']['displayed']
    found = extract_runtime_ad_unit_ids([line], 'max')
    assert found['rewarded_ids'] == [UNIT]
    assert found['interstitial_ids'] == []


def test_max_prepare_to_display_is_not_real_display():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('', UNIT, 'MAX聚合'))
    assert not ev.feed(communicator('WILL_DISPLAY'))
    assert not ev.result()['rewarded']['displayed']


@pytest.mark.parametrize('line', [
    communicator(unit='4189082934699415_4189084688032573'),
    communicator(fmt='NATIVE'),
    'ZGSDK.AutoMediaDetect: ' + communicator(),
    health().replace('ad_unit_id='+UNIT, 'credentials={ad_unit_id='+UNIT+'}'),
    communicator().replace('max_ad_unit_id='+UNIT, 'max_ad_unit_id='+UNIT+', max_ad_unit_id=0000000000000000'),
])
def test_unowned_nested_inference_or_conflicting_max_events_rejected(line):
    assert parse_max_log_event(line) is None


def test_other_platform_or_wrong_unit_never_accepts_max_success():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('', UNIT, 'AdMob聚合'))
    assert not ev.feed(communicator())
    ev = AdReplayEvaluator(ReplayExpectation.from_values('', '0000000000000000', 'MAX聚合'))
    assert not ev.feed(health())


def test_sdk_request_event_does_not_leave_phantom_inflight_session():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('', UNIT, 'MAX聚合'))
    ev.feed(health('mediated_ad_requested'))
    assert ev.states['rewarded'].request_observed
    assert not ev.has_in_flight_attempt
    ev.feed(health())
    assert ev.complete
    assert not ev.has_in_flight_attempt


def test_per_format_load_duration_and_failure_status():
    ev = AdReplayEvaluator(ReplayExpectation.from_values(UNIT, '', 'MAX聚合'))
    def event(status):
        return 'ZGSDK.mediationEvent: extra = ' + json.dumps({'status':status,'adType':'interstitial','adUnitId':UNIT,'session_id':'s'})
    with patch('ad_replay.time.monotonic', return_value=10):
        ev.feed(event('load_start'))
    with patch('ad_replay.time.monotonic', return_value=70):
        ev.feed(event('load_failed'))
    state = ev.result(timed_out=True)['interstitial']
    assert state['last_load_seconds'] == 60
    assert state['last_failure_status'] == 'load_failed'
    assert state['display_after_request_seconds'] is None


def test_late_max_unit_is_archived_without_changing_current_fields():
    from gui import APKToolApp
    recorder = Mock()
    recorder.stop.return_value = {'status':'stopped'}
    recorder.detection_lines.return_value = [communicator('WILL_DISPLAY')]
    fields = {'最终判断':'MAX聚合','激励视频聚合id':'0000000000000000'}
    app = SimpleNamespace(_automation_raw_log_archive=recorder, _automation_fields=fields, _automation_report_event=Mock())
    APKToolApp._automation_stop_log_archive(app)
    event = app._automation_report_event.call_args
    assert event.args[0] == 'late_ad_unit_candidates'
    assert event.kwargs['details']['candidates']['激励视频聚合id'] == [UNIT]
    assert fields['激励视频聚合id'] == '0000000000000000'


def test_stream_cache_preserves_detector_when_device_dump_is_empty():
    from adb_pusher import extract_logcat_fields
    captured = ['10-15 10:58:01.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...',
                '10-15 10:58:46.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台']
    with patch('adb_pusher.get_adb_path', return_value='adb'), patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')):
        result = extract_logcat_fields(captured_lines=captured)
    assert result['最终判断'] == '未检测到主要聚合平台'
    assert result['_autodetector_result_seen']


def test_new_live_round_takes_precedence_over_cached_completed_round():
    from adb_pusher import extract_logcat_fields
    captured = ['10-15 10:58:01.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...',
                '10-15 10:58:46.000 10000 10000 I [ZG:I] : ZGSDK.AutoDetector: 最终判断: MAX聚合']
    live = '10-15 10:59:01.000 20000 20000 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...'
    with patch('adb_pusher.get_adb_path', return_value='adb'), patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=live, stderr='')):
        result = extract_logcat_fields(captured_lines=captured)
    assert result['最终判断'] == ''
    assert not result.get('_autodetector_result_seen')


def test_log_cache_reset_keeps_archive_separate_and_waits_for_new_round():
    from automation_log_archive import RawLogArchive
    obj = RawLogArchive.__new__(RawLogArchive)
    obj._lock = threading.Lock()
    obj._lines = deque(['ZGSDK.AutoDetector: 开始聚合平台检测...', 'ZGSDK.AutoDetector: 最终判断: MAX聚合'])
    obj._tail_bytes = 100
    obj._pending = b'x'
    assert len(obj.detection_lines()) == 2
    obj.reset_detection_window()
    obj._lines.append('old process callback')
    assert obj.detection_lines() == []
    assert obj._pending == b''


def test_license_review_restored_from_structured_asana_comment():
    from auto_asana.main import classify_precheck_workflow_stages
    result = classify_precheck_workflow_stages([{'text':'【APK Tool 自动化适配：APP_LICENSE_CHECK_FAILED】\n启动授权待复检','resource_subtype':'comment_added','created_at':'2026-10-15T10:00:00Z'}])
    assert result.workflow_status == '启动待复检'
