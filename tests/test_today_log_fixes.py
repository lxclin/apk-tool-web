"""Regressions derived from 10/16 logs, with synthetic IDs and no device IO."""
import io
import json
from unittest.mock import MagicMock, patch

import pytest
from ad_replay import AdReplayEvaluator, ReplayExpectation, run_ad_replay_check, accept_single_format_replay
from adb_pusher import prioritized_ad_unit_ids, normalize_detected_ad_unit_ids, extract_runtime_ad_unit_ids
from automation_adaptation import (detection_field_issue, build_aggregation_assessment, non_game_empty_backend_note,
                                   is_suspected_white_package, empty_aggregation_download_note)
from mediation_events import parse_mediation_event
from max_log_events import extract_max_runtime_ad_unit_ids

INTER = 'ca-app-pub-1234567890123456/1234567890'
REWARD = 'ca-app-pub-1234567890123456/2345678901'
MAX_INTER = '0123456789abcdef'
MAX_REWARD = 'abcdef0123456789'
GMA_ERROR = ('No compatible AdMob SDK backend is available: NoClassDefFoundError - '
             'No compatible interstitial GMA API and AdActivity in host')


def event(status, unit=INTER, kind='interstitial', *, platform='ADMOB', escaped=True, **extra):
    body = json.dumps(dict(status=status, adUnitId=unit, adType=kind, platform=platform, session_id='s', **extra))
    if escaped:
        body = body.replace('/', r'\/')
    return 'ZGSDK.mediationEvent: mediation_call_status extra = ' + body


def test_escaped_admob_display_is_target_success_without_needing_original_callback():
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    assert ev.feed(event('display_success'))
    assert ev.result()['interstitial']['displayed']


def test_escaped_request_and_failure_are_observed_not_untriggered():
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, REWARD, 'AdMob聚合'))
    ev.feed(event('load_start'))
    assert ev.has_in_flight_attempt
    ev.feed(event('load_failed', errorCode=3, errorMessage='No ads meet eCPM floor.'))
    ev.feed(event('display_success', REWARD, 'reward'))
    result = accept_single_format_replay(ev.result(timed_out=True))
    assert result['interstitial']['request_observed']
    assert not result['interstitial']['displayed']
    assert result['interstitial']['last_failure_status'] == 'load_failed'
    assert result['interstitial']['last_failure_reason'] == '未满足 eCPM 底价'
    assert result['rewarded']['displayed']
    assert result['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert '未观察到请求' not in result['message']
    assert '未满足 eCPM 底价' in result['message']
    assert not ev.has_in_flight_attempt


@pytest.mark.parametrize('unit,kind,platform', [(REWARD,'interstitial','ADMOB'), (INTER,'reward','ADMOB'), (INTER,'interstitial','MAX')])
def test_decoding_never_accepts_other_unit_format_or_platform(unit, kind, platform):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    assert not ev.feed(event('display_success', unit, kind, platform=platform))
    assert not ev.states['interstitial'].displayed


@pytest.mark.parametrize('line', [
    'ZGSDK.AutoMediaDetect: ' + event('display_success'),
    event('load_failed', errorMessage='onAdDisplayed and display_success failed'),
    event('display_success')[:-2],
    'ZGSDK.mediationEvent: {"status":"load_failed","status":"display_success","adUnitId":"'+INTER+'","adType":"interstitial"}',
    'ZGSDK.mediationEvent: {"payload":{"status":"display_success","adUnitId":"'+INTER+'","adType":"interstitial"}}',
    event('display_success', '***7890'),
])
def test_copied_malformed_nested_error_or_masked_data_never_becomes_success(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    assert not ev.feed(line)


def test_json_unicode_slash_and_legacy_bare_event_work():
    raw = event('display_success', escaped=False).replace('/', r'\u002f')
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    assert ev.feed(raw)
    assert parse_mediation_event('ZGSDK.mediationEvent: '+json.dumps({'adUnitId':INTER}))['adUnitId'] == INTER


@pytest.mark.parametrize('value', ['***7890', 'ca-app-pub-123/456', INTER+'...', '[REDACTED]', INTER.replace('1234567890', '**********')])
def test_masked_or_incomplete_admob_ids_are_not_replay_or_submission_candidates(value):
    assert not prioritized_ad_unit_ids(value, 'AdMob聚合', '插屏聚合id')
    assert not ReplayExpectation.from_values(value, '', 'AdMob聚合').required_types
    fields = {'最终判断':'AdMob聚合', '初始Activity':'com.demo.MainActivity', '归因平台':'Adjust', '插屏聚合id':value}
    normalize_detected_ad_unit_ids(fields)
    assert fields['_invalid_ad_ids_rejected']
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert non_game_empty_backend_note(fields) == ''


def test_valid_id_survives_invalid_neighbor_and_slash_deduplication():
    value = '***7890, '+INTER.replace('/', r'\/')+', '+INTER
    assert prioritized_ad_unit_ids(value, 'AdMob聚合', '插屏聚合id') == (INTER,)
    fields = {'最终判断':'AdMob聚合', '初始Activity':'com.demo.MainActivity', '归因平台':'Adjust', '插屏聚合id':value}
    normalize_detected_ad_unit_ids(fields)
    assert fields['插屏聚合id'] == INTER
    assert not detection_field_issue(fields)


@pytest.mark.parametrize('installs', [1000, 1000000])
def test_invalid_id_without_platform_is_review_not_white_or_destructive_empty_terminal(installs):
    fields = {'最终判断':'', '插屏聚合id':'***7890', '应用类型':'Native', '_google_play_installs':installs}
    normalize_detected_ad_unit_ids(fields)
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert not is_suspected_white_package(fields)
    assert empty_aggregation_download_note(fields) == ''
    assert non_game_empty_backend_note(fields) == ''


def max_health(unit=MAX_REWARD, fmt='REWARDED'):
    return ('AppLovinSdk: [HealthEventsReporter] Reporting mediated_ad_displayed with extra parameters collection '
            '[{ad_unit_id='+unit+', ad_format='+fmt+'}]')


def test_max_http_multiple_records_never_turn_reward_into_interstitial():
    lines = [max_health(), 'ZGSDK.http: {"platform":"MAX","ad_type":"interstitial","adUnitId":"'+MAX_INTER+'",'
             '"next":{"adUnitId":"'+MAX_REWARD+'","ad_type":"reward"}}',
             event('display_success', MAX_INTER, platform='MAX')]
    result = extract_runtime_ad_unit_ids(lines, 'max')
    assert result['interstitial_ids'] == [MAX_INTER]
    assert result['rewarded_ids'] == [MAX_REWARD]
    assert not result['conflicting_ids']


@pytest.mark.parametrize('line', [
    'AppLovinSdk: [MaxInterstitialAd] placementId=1234567',
    'AppLovinSdk: [MaxInterstitialAd] adUnitId=1234567',
    'AppLovinSdk: credentials={ad_unit_id='+MAX_INTER+'} ad_format=INTER',
    'ZGSDK.AutoMediaDetect: AppLovinSdk: [MaxInterstitialAd] adUnitId='+MAX_INTER,
    'AppLovinSdk: [MaxInterstitialAd] adUnitId='+MAX_INTER+' adUnitId='+MAX_REWARD,
])
def test_max_source_placement_invalid_shape_nested_or_copied_ids_are_rejected(line):
    result = extract_max_runtime_ad_unit_ids([line])
    assert not result['interstitial_ids']
    assert not result['rewarded_ids']


def test_max_real_cross_format_conflict_is_visible_and_removed_from_both_lists():
    result = extract_max_runtime_ad_unit_ids([max_health(), max_health(fmt='INTER')])
    assert result['conflicting_ids'] == [MAX_REWARD]
    assert not result['interstitial_ids'] and not result['rewarded_ids']
    assert all(not match['type'] for match in result['matches'])


@pytest.mark.parametrize('wire_format', ['extra', 'compact_extra', 'bare'])
def test_gma_compact_factory_failure_is_nonretryable_environment_issue(wire_format):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    line = event('mediation_call_failed', errorMessage=GMA_ERROR)
    if wire_format == 'compact_extra':
        line = line.replace('extra = ', 'extra=')
    elif wire_format == 'bare':
        line = line.replace('mediation_call_status extra = ', '')
    ev.feed(line)
    result = ev.result(timed_out=True)
    assert result['code'] == 'APP_RUNTIME_INJECTION_FAILED'
    assert result['interstitial']['request_observed']
    assert not result['interstitial']['displayed']
    assert accept_single_format_replay(result) is result


@pytest.mark.parametrize('line', [
    event('mediation_call_failed', REWARD, errorMessage=GMA_ERROR),
    event('load_failed', errorMessage=GMA_ERROR),
    event('mediation_call_failed', platform='MAX', errorMessage=GMA_ERROR),
    event('mediation_call_failed', errorMessage='NoClassDefFoundError in com.vendor.Adapter'),
])
def test_unrelated_or_weak_gma_failures_do_not_stop_replay(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(INTER, '', 'AdMob聚合'))
    ev.feed(line)
    assert ev.invocation_failure is None


@patch('ad_replay.stop_logcat_stream')
@patch('ad_replay.subprocess.run')
@patch('ad_replay.force_stop_app', return_value=(True, 'ok'))
@patch('ad_replay.PackageRuntimeMonitor')
@patch('ad_replay.start_logcat_stream')
def test_gma_factory_error_exits_monitor_without_waiting_total_timeout(start, monitor, _stop, launch, cleanup):
    proc = MagicMock()
    proc.stdout = io.StringIO(event('mediation_call_failed', errorMessage=GMA_ERROR)+'\n')
    proc.poll.return_value = None
    start.return_value = proc
    monitor.return_value.poll.return_value = {'ok':True}
    monitor.return_value.observe_log_line.return_value = None
    launch.return_value = MagicMock(returncode=0)
    result = run_ad_replay_check('com.demo', '10250', ReplayExpectation.from_values(INTER, '', 'AdMob聚合'), timeout_seconds=10)
    assert result['code'] == 'APP_RUNTIME_INJECTION_FAILED'
    assert result['elapsed_seconds'] < 10
    cleanup.assert_called_once()
