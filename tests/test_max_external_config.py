import pytest

from adb_pusher import _complete_runtime_mediation, parse_autodetector_fields


INTER = '0wvdt371l1j7baq9'
REWARD = 'xnadyiq6c43zqw2u'
UNKNOWN = '未检测到主要聚合平台'


def line(second, tag, body, pid=29062):
    return f'11-10 16:53:{second:02d}.000 {pid} 30223 I {tag:<8}: {body}'


def detector(second, body):
    return line(second, '[ZG:I]', f'ZGSDK.AutoDetector: {body}')


def no_fill(second, fmt, unit, **kwargs):
    return line(second, 'AppLovinSdk',
                f'[TaskProcessMediationWaterfall] No ads were returned from the server for {fmt} ad unit {unit}',
                **kwargs)


def scene_drama_round():
    return [
        detector(0, '开始聚合平台检测...'),
        no_fill(3, 'INTER', INTER),
        line(7, '[ZG:I]', 'ZGSDK.IsConfigParser: IronSource 配置解析完成: '
             "IronSourceConfigResult{mediationPlatform=Max, appLovinSdkKey='', ironSourceSdkKey='example', "
             f'rewardedVideoAdUnitIds=[{REWARD}], interstitialAdUnitIds=[{INTER}]}}'),
        detector(15, f'最终判断: {UNKNOWN}'),
        detector(15, '包名: com.Scene.Drama'),
        detector(15, 'LevelPlay:'),
        detector(15, f'激励视频聚合id: [{REWARD}]'),
        detector(15, f'插屏聚合id: [{INTER}]'),
        detector(15, '日志分析:'),
    ]


def test_same_round_native_requests_recover_platform_and_only_confirm_observed_units():
    logs = scene_drama_round()
    first = parse_autodetector_fields(logs)
    assert first['最终判断'].startswith('MAX聚合')
    assert first['_autodetector_final_verdict'] == UNKNOWN
    assert first['插屏聚合id'] == INTER
    assert not first['激励视频聚合id']
    assert not _complete_runtime_mediation(first)

    fields = parse_autodetector_fields([*logs, no_fill(42, 'REWARDED', REWARD)])
    assert fields['插屏聚合id'] == INTER
    assert fields['激励视频聚合id'] == REWARD
    assert 'TaskProcessMediationWaterfall' in fields['完整日志']
    assert _complete_runtime_mediation(fields)


@pytest.mark.parametrize('case', [
    'wrong_process', 'wrong_type', 'wrong_unit', 'other_provider', 'prior_round',
    'non_max', 'competing_levelplay', 'incomplete_report', 'explicit_verdict',
])
def test_weak_or_conflicting_evidence_preserves_detector_result(case):
    logs = scene_drama_round()
    expected = UNKNOWN
    if case == 'wrong_process':
        logs[1] = no_fill(3, 'INTER', INTER, pid=999)
    elif case == 'wrong_type':
        logs[1] = no_fill(3, 'REWARDED', INTER)
    elif case == 'wrong_unit':
        logs[1] = no_fill(3, 'INTER', 'aaaaaaaaaaaaaaaa')
    elif case == 'other_provider':
        logs[2] = logs[2].replace('mediationPlatform=Max', 'mediationPlatform=LevelPlay')
    elif case == 'prior_round':
        logs.insert(2, detector(6, '开始聚合平台检测...'))
    elif case == 'non_max':
        logs.append(line(16, 'AppLovinSdk', 'Mediation Provider: admob'))
    elif case == 'competing_levelplay':
        logs.append(line(16, 'LevelPlaySDK', 'API: LevelPlayInterstitialAd.loadAd()'))
    elif case == 'incomplete_report':
        logs.pop()
    elif case == 'explicit_verdict':
        expected = 'LevelPlay聚合'
        logs[3] = detector(15, f'最终判断: {expected}')
    assert parse_autodetector_fields(logs)['最终判断'] == expected
