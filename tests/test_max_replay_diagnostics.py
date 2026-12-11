import json

import pytest

from ad_replay import AdReplayEvaluator, ReplayExpectation, build_replay_failure_comment
from automation_diagnostics import replay_snapshot
from max_replay_diagnostics import NATIVE_LOADED_CALLBACK_TIMEOUT

UNIT = '1b925f0d161bbc68'


def native(unit=UNIT, pid='10706', fmt='INTER', tag='MaxInterstitialAd'):
    return (f'11-17 15:20:32.877 {pid} 10706 D AppLovinSdk: [{tag}] '
            f'MaxAdListener.onAdLoaded(ad=MediatedAd{{thirdPartyAdPlacementId=221_222, '
            f'adUnitId={unit}, format={fmt}, networkName=\'Facebook\'}}), '
            'listener=com.meevii.adsdk.mediation.applovinmax.MaxAdapter$5@579cace')


def plugin(status, pid='10706', unit=UNIT, *, at='15:20:02.042', session='current-session', error=''):
    return (f'11-17 {at} {pid} 10954 D [ZG:D] : '
            'ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
                'status': status, 'platform': 'MAX', 'adUnitId': unit,
                'adType': 'interstitial', 'session_id': session, 'errorMessage': error}))


def evaluator(platform='MAX'):
    return AdReplayEvaluator(ReplayExpectation.from_values(UNIT, '', platform))


def test_debugger_scheduler_block_needs_current_activity_evidence():
    ev = evaluator()
    activity = 'com.applovin.mediation.MaxDebuggerActivity@baa546c'
    block = f'11-17 10:40:34.047 12428 12577 E [ZG:E] : ZGSDK.scheduledAds: start task failed: currentActivity is ad activity: {activity}'
    ev.feed(block)
    ev.feed(block)
    assert not ev.max_load_diagnostics.debugger_block_candidate()
    ev.feed(block.replace('34.047', '37.061'))
    assert ev.max_load_diagnostics.debugger_block_candidate() == '12428'
    ev.feed(f'11-17 10:40:38.001 12428 12428 E [ZG:E] : ZGSDK.actMonitor: onActivityPaused:{activity}')
    assert not ev.max_load_diagnostics.debugger_block_candidate()

    ev = evaluator()
    ev.feed(f'11-17 10:40:07.885 12428 12428 E [ZG:E] : ZGSDK.actMonitor: onActivityResumed:{activity}')
    ev.feed(block)
    assert ev.max_load_diagnostics.debugger_block_candidate() == '12428'
    ev.feed(plugin('load_start', pid='12428', at='10:40:35.000'))
    assert not ev.max_load_diagnostics.debugger_block_candidate()


def test_native_load_is_diagnostic_only_and_does_not_end_plugin_request():
    ev = evaluator()
    ev.feed(plugin('load_start'))
    ev.feed(native())
    result = ev.result(timed_out=True)
    assert not result['ok'] and not result['interstitial']['displayed']
    assert result['interstitial']['request_in_flight']
    assert result['interstitial']['last_request_status'] == 'load_start'
    row = result['max_load_diagnostics'][0]
    assert row['sdk_load_success']['listener'].endswith('@579cace')
    assert row['plugin_load_start'] and 'plugin_load_success' not in row
    text = build_replay_failure_comment('com.example.app', result)
    assert 'SDK加载成功' in text and '未观察到插件加载成功回调' in text
    snapshot = replay_snapshot(result, round_number=1)['max_load_diagnostics']
    assert snapshot[0]['pid'] == row['pid'] and 'ad_unit_id' not in snapshot[0]


@pytest.mark.parametrize('line', [
    native(unit='9a0f7ca96cc30261'),
    native(fmt='REWARDED'),
    native(tag='MaxRewardedAd'),
    native().replace('AppLovinSdk:', '[ZG:D] : ZGSDK.AutoMediaDetect:'),
    native().replace('AppLovinSdk:', 'OtherSdk:'),
    native().replace('onAdLoaded', 'onAdLoadFailed'),
    native().replace('adUnitId=', 'adUnitId=bad, adUnitId='),
    native() + ' errorMessage=diagnostic copy',
])
def test_foreign_conflicting_and_copied_callbacks_are_rejected(line):
    ev = evaluator()
    ev.feed(line)
    assert 'max_load_diagnostics' not in ev.result(timed_out=True)


def test_plugin_and_native_events_are_not_joined_across_processes():
    ev = evaluator()
    ev.feed(plugin('load_success', pid='100'))
    ev.feed(native(pid='200'))
    rows = ev.result()['max_load_diagnostics']
    assert rows[0]['pid'] == '100' and 'sdk_load_success' not in rows[0]
    assert rows[1]['pid'] == '200' and 'plugin_load_success' not in rows[1]


def test_sdk_load_then_matching_plugin_timeout_gets_its_own_failure_detail():
    ev = evaluator()
    ev.feed(plugin('load_start'))
    ev.feed(native())
    ev.feed(plugin('load_failed', at='15:21:02.042', error='Interstitial ad load timed out'))
    result = ev.result(timed_out=True)
    assert not result['ok'] and result['code'] == 'REPLAY_TIMEOUT'
    assert result['interstitial']['load_callback_diagnosis'] == NATIVE_LOADED_CALLBACK_TIMEOUT
    assert result['interstitial']['last_failure_status'] == 'load_failed'
    assert 'SDK 已加载' in build_replay_failure_comment('com.example.app', result)
    assert 'current-session' not in repr(replay_snapshot(result, round_number=1))
    ev.feed(plugin('load_start', at='15:21:03.000', session='next-session'))
    assert not ev.result()['interstitial']['load_callback_diagnosis']


@pytest.mark.parametrize('bad_correlation', ['session', 'pid', 'stale_load', 'overlap', 'plugin_loaded', 'no_fill'])
def test_unrelated_or_ambiguous_native_load_does_not_explain_plugin_timeout(bad_correlation):
    ev = evaluator()
    if bad_correlation == 'stale_load':
        ev.feed(native())
    ev.feed(plugin('load_start'))
    if bad_correlation == 'overlap':
        ev.feed(plugin('load_start', at='15:20:03.042', session='other-session'))
    if bad_correlation != 'stale_load':
        ev.feed(native(pid='9' if bad_correlation == 'pid' else '10706'))
    if bad_correlation == 'plugin_loaded':
        ev.feed(plugin('load_success', at='15:20:33.042'))
    ev.feed(plugin('load_failed', at='15:21:02.042',
                   session='other-session' if bad_correlation in {'session', 'overlap'} else 'current-session',
                   error='No fill' if bad_correlation == 'no_fill' else 'Interstitial ad load timed out'))
    result = ev.result(timed_out=True)
    assert not result['interstitial']['load_callback_diagnosis']
    assert all(not row.get('load_callback_diagnosis') for row in result['max_load_diagnostics'])


def test_plugin_loaded_is_reported_separately_and_display_still_required():
    ev = evaluator()
    ev.feed(native())
    ev.feed(plugin('load_success'))
    result = ev.result(timed_out=True)
    assert not result['ok']
    assert '已观察到插件加载成功，未确认展示' in build_replay_failure_comment('com.example.app', result)
    ev.feed(plugin('display_success'))
    assert ev.result()['ok']
    assert '未观察到插件加载成功回调' not in build_replay_failure_comment('com.example.app', ev.result())


def test_other_platforms_do_not_collect_max_and_snapshots_are_bounded_copies():
    ev = evaluator('AdMob')
    ev.feed(native())
    assert 'max_load_diagnostics' not in ev.result()
    ev = evaluator()
    for pid in range(30):
        ev.feed(native(pid=str(pid)))
    rows = ev.result()['max_load_diagnostics']
    assert len(rows) == 16
    rows[0]['sdk_load_success']['listener'] = 'changed'
    assert ev.result()['max_load_diagnostics'][0]['sdk_load_success']['listener'] != 'changed'


def test_plugin_null_listener_snapshot_retains_its_time_and_no_causal_claim():
    line = (f"11-17 15:20:02.042 10706 10954 D [ZG:D] : ZGSDK.Max: showInterAd maxIntAd = "
            f"MaxInterstitialAdMulti{{mInterstitialAd=MaxInterstitialAd{{adUnitId='{UNIT}', "
            'adListener=null, revenueListener=null, requestListenernull, adReviewListenernull, isReady=false}}')
    ev = evaluator()
    ev.feed(line)
    ev.feed(native())
    row = ev.result()['max_load_diagnostics'][0]
    assert row['plugin_object']['listener'] == 'null'
    assert not row['plugin_object']['is_ready']
    text = build_replay_failure_comment('com.example.app', ev.result(timed_out=True))
    assert 'adListener=null' in text and '不能证明后续始终为空' in text
    assert not ev.result()['ok']


def test_debugger_scheduler_block_is_bounded_diagnostic_not_display_or_early_failure():
    ev = evaluator()
    for i in range(3):
        ev.feed(f'11-17 15:16:0{i}.876 6675 6856 E [ZG:E] : ZGSDK.scheduledAds: '
                'start task failed: currentActivity is ad activity: '
                'com.applovin.mediation.MaxDebuggerActivity@1f47992')
    result = ev.result(timed_out=True)
    assert not result['ok'] and result['code'] == 'REPLAY_NOT_TRIGGERED'
    assert result['max_scheduler_blocks'][0]['count'] == 3
    assert '共 3 次因 MaxDebuggerActivity 页面停止广告触发' in build_replay_failure_comment('com.example.app', result)
    ev.feed('11-17 15:16:09.876 6675 6856 E [ZG:E] : ZGSDK.AutoDetector: '
            'start task failed: currentActivity is ad activity: com.applovin.mediation.MaxDebuggerActivity@1f47992')
    assert ev.result()['max_scheduler_blocks'][0]['count'] == 3
