import json

import pytest

from adb_pusher import parse_autodetector_fields
from max_log_events import parse_max_log_event, parse_unity_max_event, extract_max_runtime_ad_unit_ids
from ad_replay import AdReplayEvaluator, ReplayExpectation

INTER = 'ca0d5763190868ad'
REWARD = '7e5d80e5f219fd64'


def line(message, pid=100, second=10, tag='Unity'):
    return f'10-19 13:17:{second:02d}.000 {pid} {pid} I {tag}: {message}'


def loaded(kind='interstitial', unit=INTER, pid=100, second=20):
    event, fmt = ('OnInterstitialLoadedEvent', 'INTER') if kind == 'interstitial' else ('OnRewardedAdLoadedEvent', 'REWARDED')
    return line(f'Debug [AppLovin MAX] Invoking event: {event}. Params: {unit}, '
                f'[AdInfo adUnitIdentifier: {unit}, adFormat: {fmt}, networkName: test]', pid, second)


def fixture():
    return [
        line('Debug [AppLovin MAX] Invoking event: OnSdkInitializedEvent. Param: {}'),
        loaded(), loaded('reward', REWARD),
        line('ZGSDK.mediationEvent: extra = ' + json.dumps({
            'platform': 'LEVEL_PLAY', 'adUnitId': 'level-inter', 'adType': 'interstitial',
            'status': 'load_failed', 'errorCode': 625,
            'errorMessage': 'Load must be called after init success callback'}), second=25, tag='[ZG:D]'),
        line('ZGSDK.AutoDetector: 开始聚合平台检测', second=26, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 最终判断: LevelPlay聚合（LevelPlay运行时证据确认）', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 初始页面Activity: com.demo.Main', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 归因平台: Adjust', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: LevelPlay:', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 插屏聚合id: level-inter', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 激励视频聚合id: level-reward', second=40, tag='[ZG:I]'),
        line('ZGSDK.AutoDetector: 日志分析:', second=40, tag='[ZG:I]'),
    ]


def test_correct_platform_replaces_both_old_units_and_retains_original_verdict():
    fields = parse_autodetector_fields(fixture())
    assert fields['最终判断'].startswith('MAX聚合')
    assert fields['_raw_aggregation_verdict'].startswith('LevelPlay聚合')
    assert fields['插屏聚合id'] == INTER
    assert fields['激励视频聚合id'] == REWARD
    assert fields['广告ID识别来源'] == 'max_runtime_log_explicit'
    assert not fields.get('_aggregation_evidence_conflict')
    assert len(fields['运行时候选广告ID详情']) == 2


@pytest.mark.parametrize('kind,unit,field', [('interstitial', INTER, 'interstitial'), ('reward', REWARD, 'rewarded')])
def test_unity_loaded_is_typed_request_evidence_never_display_success(kind, unit, field):
    raw = loaded(kind, unit)
    event = parse_max_log_event(raw)
    assert event['status'] == 'load_success' and event['adUnitId'] == unit
    ev = AdReplayEvaluator(ReplayExpectation.from_values(
        unit if field == 'interstitial' else '', unit if field == 'rewarded' else '', 'MAX聚合'))
    ev.feed(raw)
    result = ev.result(timed_out=True)
    assert not result['ok'] and not result[field]['displayed']
    assert result[field]['request_observed']


@pytest.mark.parametrize('mutate', [
    lambda x: x.replace('adUnitIdentifier: '+INTER, 'adUnitIdentifier: '+REWARD),
    lambda x: x.replace('adFormat: INTER', 'adFormat: REWARDED'),
    lambda x: x.replace(INTER, 'masked***'),
    lambda x: x.replace('OnInterstitialLoadedEvent', 'OnInterstitialLoadFailedEvent'),
    lambda x: x.replace('OnInterstitialLoadedEvent', 'OnBannerAdLoadedEvent'),
    lambda x: x.replace('Unity:', '[ZG:D]: ZGSDK.mDetector: Unity:'),
    lambda x: x.replace('Unity:', 'OtherApp:'),
])
def test_weak_or_mismatched_unity_callbacks_are_rejected(mutate):
    assert parse_unity_max_event(mutate(loaded())) is None


@pytest.mark.parametrize('mutation', ['no-init', 'one-format', 'different-pid', 'unrelated-625',
    'old-round', 'level-success', 'level-native-init', 'max-format-conflict', 'non-max'])
def test_uncertain_ownership_does_not_override_levelplay(mutation):
    logs = fixture()
    if mutation == 'no-init': logs.pop(0)
    elif mutation == 'one-format': logs.pop(2)
    elif mutation == 'different-pid': logs[:3] = [x.replace('100 100', '200 200') for x in logs[:3]]
    elif mutation == 'unrelated-625': logs[3] = logs[3].replace('level-inter', 'other-inter')
    elif mutation == 'old-round': logs[:4] = [x.replace('13:17:', '13:10:') for x in logs[:4]]
    elif mutation == 'level-success': logs.append(line('ZGSDK.mediationEvent: extra = '+json.dumps({
        'platform': 'LEVEL_PLAY', 'status': 'display_success', 'adType': 'reward', 'adUnitId': 'level-reward'}), second=45, tag='[ZG:D]'))
    elif mutation == 'level-native-init': logs.append(line('API init(appKey: hidden)', second=30, tag='LevelPlaySDK'))
    elif mutation == 'max-format-conflict': logs.insert(3, loaded('reward', INTER))
    elif mutation == 'non-max': logs.append(line('Mediation Provider: admob', second=45, tag='AppLovinSdk'))
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('LevelPlay聚合')
    assert not fields.get('_aggregation_platform_corrected')
    assert fields['插屏聚合id'] == 'level-inter'


def test_mixed_native_types_cannot_fill_same_max_id():
    result = extract_max_runtime_ad_unit_ids([loaded(), loaded('reward', INTER)])
    assert result['conflicting_ids'] == [INTER]
    assert not result['interstitial_ids'] and not result['rewarded_ids']


def test_verified_max_display_can_replace_without_levelplay_625():
    logs = fixture()
    logs.pop(3)
    logs.append(line('ZGSDK.mediationEvent: extra = '+json.dumps({
        'platform': 'MAX', 'status': 'display_success', 'adType': 'reward', 'adUnitId': REWARD}), second=45, tag='[ZG:D]'))
    assert parse_autodetector_fields(logs)['最终判断'].startswith('MAX聚合')
    logs[-1] = logs[-1].replace(REWARD, 'aaaaaaaaaaaaaaaa')
    assert parse_autodetector_fields(logs)['最终判断'].startswith('LevelPlay聚合')


def test_corrected_fields_drive_max_submission_and_new_replay_candidates():
    from automation_adaptation import build_backend_submission_payload, is_authoritative_aggregation_upgrade
    from gui import APKToolApp
    from unittest.mock import MagicMock
    fields = parse_autodetector_fields(fixture())
    fields['SDK列表'].append({'名称': 'AppLovin', 'key': 'test-max-key'})
    payload = build_backend_submission_payload(fields, 'com.demo')
    assert payload['aggr_platform'] == 'max'
    assert payload['aggr_chaping_id'] == INTER and payload['aggr_jilishipin_id'] == REWARD
    assert is_authoritative_aggregation_upgrade({'最终判断': 'LevelPlay聚合'}, fields)
    app = object.__new__(APKToolApp)
    app._automation_fields = fields
    app._automation_context_version = 1
    app._automation_render_fields = MagicMock()
    app._safe_after = lambda _delay, fn, *args: fn(*args)
    app._automation_prepare_replay_id_candidates()
    assert app._automation_replay_id_candidates == {'interstitial': (INTER,), 'rewarded': (REWARD,)}


def test_non_max_provider_before_detector_start_prevents_correction():
    logs = fixture()
    logs.insert(3, line('Mediation Provider: admob', second=24, tag='AppLovinSdk'))
    assert parse_autodetector_fields(logs)['最终判断'].startswith('LevelPlay聚合')


def test_live_replay_watcher_keeps_unity_callbacks_for_platform_correction():
    import io
    from unittest.mock import MagicMock, patch
    from ad_replay import run_ad_replay_check
    logs = fixture()
    logs.pop(3)  # Real MAX display proves ownership without a LevelPlay failure.
    logs.append(line('ZGSDK.mediationEvent: extra = '+json.dumps({
        'platform': 'MAX', 'status': 'display_success', 'adType': 'reward', 'adUnitId': REWARD}), second=45, tag='[ZG:D]'))
    proc = MagicMock()
    proc.stdout = io.StringIO('\n'.join(logs)+'\n')
    proc.poll.return_value = None
    with patch('ad_replay.start_logcat_stream', return_value=proc), \
         patch('ad_replay.stop_logcat_stream'), \
         patch('ad_replay.force_stop_app', return_value=(True, 'ok')), \
         patch('ad_replay.subprocess.run', return_value=MagicMock(returncode=0)), \
         patch('ad_replay.PackageRuntimeMonitor') as monitor:
        monitor.return_value.poll.return_value = {'ok': True}
        monitor.return_value.observe_log_line.return_value = None
        result = run_ad_replay_check('com.demo', '10001',
            ReplayExpectation.from_values('level-inter', 'level-reward', 'LevelPlay聚合'),
            timeout_seconds=10, aggregation_change_detector=lambda f: bool(f.get('_aggregation_platform_corrected')))
    assert result['code'] == 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY'
    assert result['detected_fields']['插屏聚合id'] == INTER
    assert result['detected_fields']['激励视频聚合id'] == REWARD
