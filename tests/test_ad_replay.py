import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from ad_replay import (
    AdReplayEvaluator,
    ReplayExpectation,
    accept_single_format_replay,
    build_replay_failure_comment,
    is_replay_diagnostic_line,
    run_ad_replay_check,
    split_ad_unit_ids,
    validate_replay_timeout,
    REPLAY_LOG_DRAIN_BATCH_SIZE,
    _drain_logcat_queue,
)


def invocation_event(ad_id='inter-1', platform='ADMOB', error=None, ad_type='interstitial'):
    return 'ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
        'status': 'mediation_call_failed', 'platform': platform, 'adUnitId': ad_id,
        'adType': ad_type, 'session_id': 'invocation-session',
        'errorMessage': error or 'VerifyError - Verifier rejected class com.zygote.ads.mediation.admob.AdMobInterstitialAd$1',
    })


def gma_missing_load_error(kind='interstitial'):
    name = 'InterstitialAd' if kind == 'interstitial' else 'RewardedAd'
    return (
        f'AdMob {kind} load invocation failed: NoSuchMethodError - No static method '
        'load(Landroid/content/Context;Ljava/lang/String;Lcom/google/android/gms/ads/AdRequest;'
        f'Lcom/google/android/gms/ads/{kind}/{name}LoadCallback;)V in class '
        f'Lcom/google/android/gms/ads/{kind}/{name}; or its super classes'
    )


def levelplay_init_event(**overrides):
    event = {'status': 'load_failed', 'platform': 'LEVEL_PLAY',
             'adUnitId': 'inter-1', 'adType': 'interstitial', 'errorCode': 625,
             'errorMessage': 'Load must be called after init success callback'}
    event.update(overrides)
    return 'ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps(event)


@pytest.mark.parametrize('token,field', [('interstitial', 'interstitial'), ('reward', 'rewarded')])
@pytest.mark.parametrize('verdict', ['LevelPlay聚合', 'IronSource聚合'])
def test_levelplay_explicit_init_failure_is_review(token, field, verdict):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(
        'inter-1' if field == 'interstitial' else '',
        'inter-1' if field == 'rewarded' else '', verdict))
    ev.feed(levelplay_init_event(adType=token))
    result = ev.result(timed_out=False)
    assert result['code'] == 'SDK_INITIALIZATION_NOT_READY'
    assert result[field]['request_observed']
    assert not result[field]['displayed']
    assert result['runtime']['crashed'] is False
    assert accept_single_format_replay(result) is result
    comment = build_replay_failure_comment('com.demo', result)
    assert 'REPLAY_ENVIRONMENT_REVIEW' in comment
    assert '初始化尚未成功' in comment
    assert 'Load must be called after init success callback' in comment


@pytest.mark.parametrize('line', [
    levelplay_init_event(adUnitId='other'),
    levelplay_init_event(adType='reward'),
    levelplay_init_event(platform='MAX'),
    levelplay_init_event(platform='ADMOB'),
    levelplay_init_event(errorCode=509, errorMessage='No Fill'),
    levelplay_init_event(errorCode=625, errorMessage='Network error'),
    levelplay_init_event(errorCode=508),
    levelplay_init_event(status='load_success'),
    levelplay_init_event(status='display_success'),
    'ZGSDK.mDetector: ' + levelplay_init_event(),
    'ZGSDK.AutoMediaDetect: ' + levelplay_init_event(),
    'LevelPlay error 625: Load must be called after init success callback',
])
def test_levelplay_init_failure_requires_target_authoritative_evidence(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values('inter-1', '', 'LevelPlay聚合'))
    ev.feed(line)
    assert ev.invocation_failure is None
    assert ev.result(timed_out=True)['code'] != 'SDK_INITIALIZATION_NOT_READY'


@patch('ad_replay.stop_logcat_stream')
@patch('ad_replay.subprocess.run')
@patch('ad_replay.force_stop_app', return_value=(True, 'ok'))
@patch('ad_replay.PackageRuntimeMonitor')
@patch('ad_replay.start_logcat_stream')
def test_levelplay_init_error_stops_listener_promptly(start_stream, monitor, _force_stop, launch, stop_stream):
    proc = MagicMock()
    proc.stdout = io.StringIO(levelplay_init_event() + '\n')
    proc.poll.return_value = None
    start_stream.return_value = proc
    monitor.return_value.poll.return_value = {'ok': True}
    monitor.return_value.observe_log_line.return_value = None
    launch.return_value = MagicMock(returncode=0)
    result = run_ad_replay_check('com.demo', '10250',
        ReplayExpectation.from_values('inter-1', '', 'LevelPlay聚合'), timeout_seconds=10)
    assert result['code'] == 'SDK_INITIALIZATION_NOT_READY'
    assert result['elapsed_seconds'] < 10
    stop_stream.assert_called_once()


@pytest.mark.parametrize('kind,token,field', [
    ('interstitial', 'interstitial', 'interstitial'), ('rewarded', 'reward', 'rewarded'),
])
def test_host_gma_missing_load_is_environment_failure(kind, token, field):
    ev = AdReplayEvaluator(ReplayExpectation.from_values(
        'inter-1' if field == 'interstitial' else '',
        'inter-1' if field == 'rewarded' else '', 'AdMob聚合'))
    ev.feed(invocation_event(error=gma_missing_load_error(kind), ad_type=token))
    result = ev.result(timed_out=False)
    assert result['code'] == 'APP_RUNTIME_INJECTION_FAILED'
    assert 'load()' in result['message']
    assert result[field]['displayed'] is False
    assert accept_single_format_replay(result) is result
    comment = build_replay_failure_comment('com.demo', result)
    assert 'REPLAY_ENVIRONMENT_REVIEW' in comment
    assert 'No static method load(' in comment


@pytest.mark.parametrize('line', [
    invocation_event(ad_id='other', error=gma_missing_load_error()),
    invocation_event(platform='MAX', error=gma_missing_load_error()),
    invocation_event(ad_type='reward', error=gma_missing_load_error()),
    invocation_event(error=gma_missing_load_error().replace('load(', 'other(')),
    invocation_event(error=gma_missing_load_error().replace('InterstitialAd;', 'OtherAd;')),
    invocation_event(error=gma_missing_load_error().replace('AdMob interstitial load invocation failed:', 'adapter failed:')),
    invocation_event(error='AdMob interstitial load invocation failed: No Fill'),
    invocation_event(error='AdMob interstitial load invocation failed: Network timeout'),
    'ZGSDK.AdMob.Inter: ' + gma_missing_load_error(),
    'ZGSDK.mDetector: ' + invocation_event(error=gma_missing_load_error()),
])
def test_host_gma_linkage_guard_rejects_unrelated_or_ordinary_failures(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'))
    ev.feed(line)
    assert ev.invocation_failure is None


@pytest.mark.parametrize('ad_type,field', [('interstitial','interstitial'), ('reward','rewarded')])
def test_target_injection_linkage_failure_is_environment_issue(ad_type, field):
    ev = AdReplayEvaluator(ReplayExpectation.from_values('inter-1' if field == 'interstitial' else '', 'inter-1' if field == 'rewarded' else '', 'AdMob聚合'))
    ev.feed(invocation_event(ad_type=ad_type))
    result = ev.result(timed_out=True)
    assert result['code'] == 'APP_RUNTIME_INJECTION_FAILED'
    assert result['ok'] is False
    assert result[field]['request_observed'] is True
    assert result[field]['displayed'] is False
    assert ev.terminal_failure_settled
    assert not ev.has_in_flight_attempt
    assert accept_single_format_replay(result) is result
    assert 'REPLAY_ENVIRONMENT_REVIEW' in build_replay_failure_comment('com.demo', result)


@pytest.mark.parametrize('line', [
    invocation_event(ad_id='other'),
    invocation_event(platform='MAX'),
    invocation_event(error='VerifyError in com.example.adapter.AdClass'),
    'ZGSDK.AdMob.Inter: VerifyError com.zygote.ads.mediation.admob.AdMobInterstitialAd',
    'ZGSDK.mDetector: ' + invocation_event(),
])
def test_unrelated_or_weak_linkage_evidence_does_not_stop_replay(line):
    ev = AdReplayEvaluator(ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'))
    ev.feed(line)
    assert ev.invocation_failure is None
    assert ev.result(timed_out=True)['code'] != 'APP_RUNTIME_INJECTION_FAILED'


def test_call_failure_closes_request_without_reading_success_names_in_error():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'))
    ev.feed('ZGSDK.mediationEvent: extra = ' + json.dumps({'status':'load_start','adType':'interstitial','adUnitId':'inter-1','session_id':'invocation-session'}))
    assert ev.has_in_flight_attempt
    ev.feed(invocation_event(error='onAdDisplayed could not be invoked'))
    assert ev.terminal_failure_settled
    assert not ev.has_in_flight_attempt
    assert not ev.states['interstitial'].displayed
    assert ev.invocation_failure is None


@patch('ad_replay.stop_logcat_stream')
@patch('ad_replay.subprocess.run')
@patch('ad_replay.force_stop_app', return_value=(True, 'ok'))
@patch('ad_replay.PackageRuntimeMonitor')
@patch('ad_replay.start_logcat_stream')
@pytest.mark.parametrize('error', [None, gma_missing_load_error()])
def test_replay_returns_immediately_on_target_injection_linkage_error(start_stream, monitor, _force_stop, launch, stop_stream, error):
    proc = MagicMock()
    proc.stdout = io.StringIO(invocation_event(error=error) + '\n')
    proc.poll.return_value = None
    start_stream.return_value = proc
    monitor.return_value.poll.return_value = {'ok':True}
    monitor.return_value.observe_log_line.return_value = None
    launch.return_value = MagicMock(returncode=0)
    result = run_ad_replay_check('com.demo', '10250', ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'), timeout_seconds=10)
    assert result['code'] == 'APP_RUNTIME_INJECTION_FAILED'
    assert result['elapsed_seconds'] < 10
    stop_stream.assert_called_once()


def test_one_verified_format_accepts_aggregation_without_falsifying_other_type():
    replay = {
        "ok": False,
        "code": "REPLAY_NOT_TRIGGERED",
        "interstitial": {"required": True, "displayed": True, "request_observed": True},
        "rewarded": {"required": True, "displayed": False, "request_observed": False},
    }

    accepted = accept_single_format_replay(replay)

    assert accepted["ok"] is True
    assert accepted["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
    assert accepted["rewarded"]["displayed"] is False
    assert "激励视频未观察到请求" in accepted["message"]
    assert replay["ok"] is False


def test_partial_replay_rule_requires_real_display_and_normal_observation_end():
    replay = {
        "ok": False,
        "code": "REPLAY_NOT_TRIGGERED",
        "interstitial": {"required": True, "displayed": False},
        "rewarded": {"required": True, "displayed": False},
    }
    assert accept_single_format_replay(replay) is replay
    replay["interstitial"]["displayed"] = True
    replay["code"] = "APP_EXITED_DURING_AUTOMATION"
    assert accept_single_format_replay(replay) is replay


def test_rewarded_display_alone_also_accepts_aggregation():
    result = accept_single_format_replay({
        "ok": False,
        "code": "REPLAY_TIMEOUT",
        "interstitial": {
            "required": True, "displayed": False, "request_observed": True,
        },
        "rewarded": {
            "required": True, "displayed": True, "request_observed": True,
        },
    })

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
    assert "激励视频回放成功" in result["message"]
    assert "插屏广告未确认展示" in result["message"]


@patch("ad_replay.REWARDED_ENTRY_FIRST_CHECK_SECONDS", 0)
@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_replay_can_try_explicit_rewarded_entry_after_launch(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    proc = MagicMock()
    proc.stdout = io.StringIO("")
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")
    stop = threading.Event()
    trigger = MagicMock(side_effect=lambda: (stop.set() or {
        "triggered": False,
        "message": "未找到激励入口",
    }))
    progress = []

    result = run_ad_replay_check(
        "com.demo", "10250", ReplayExpectation.from_values("", "reward-1"),
        timeout_seconds=10, stop_event=stop, on_progress=progress.append,
        trigger_rewarded_entry=trigger,
    )

    assert result["code"] == "REPLAY_CANCELLED"
    trigger.assert_called_once_with()
    assert "未找到激励入口" in progress


def test_split_ad_unit_ids_accepts_chinese_commas_and_deduplicates():
    assert split_ad_unit_ids("first, second，first\nthird") == (
        "first",
        "second",
        "third",
    )


def test_split_ad_unit_ids_omits_detector_placeholders():
    assert split_ad_unit_ids("未找到, reward-1, N/A") == ("reward-1",)


def test_replay_timeout_defaults_allow_300_seconds():
    assert validate_replay_timeout("300") == 300
    with pytest.raises(ValueError):
        validate_replay_timeout("5")


def test_logcat_drain_is_bounded_for_a_continuously_noisy_queue():
    class EndlessQueue:
        def __init__(self):
            self.calls = 0

        def get_nowait(self):
            self.calls += 1
            return "noisy sdk line\n"

    output = EndlessQueue()

    pending = _drain_logcat_queue(output)

    assert len(pending) == REPLAY_LOG_DRAIN_BATCH_SIZE
    assert output.calls == REPLAY_LOG_DRAIN_BATCH_SIZE


def test_load_and_show_requests_do_not_count_as_display():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))

    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"load_success","adUnitId":"inter-1",'
        '"adType":"interstitial","session_id":"s-1"}'
    )
    evaluator.feed("ZGSDK.Max: showInterAd showAd adUnitId=inter-1 adType=INTERSTITIAL")

    assert evaluator.complete is False
    assert evaluator.states["interstitial"].displayed is False


def test_native_max_display_updates_the_same_counter_as_the_success_verdict():
    unit = '104f5c748cf73569'
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values('', unit, 'MAX聚合'))
    line = (
        '11-18 11:39:41.440 16103 16103 D AppLovinSdk: [MaxRewardedAd] '
        f'MaxAdListener.onAdDisplayed(ad=MediatedAd{{adUnitId={unit}, format=REWARDED}})'
    )
    assert not evaluator.feed(line.replace('onAdDisplayed', 'showAd'))
    assert evaluator.live_log_diagnostics['display_events'] == 0
    assert evaluator.feed(line)
    assert evaluator.result()['rewarded']['displayed']
    assert evaluator.live_log_diagnostics['display_events'] == 1


def test_matching_interstitial_display_success_completes_single_type():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))

    assert evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"display_success","platform":"MAX",'
        '"adUnitId":"inter-1","adType":"interstitial","session_id":"s-1"}'
    )

    result = evaluator.result()
    assert result["code"] == "AGGREGATION_REPLAY_SUCCESS"
    assert result["interstitial"]["displayed"] is True
    assert result["rewarded"]["required"] is False


def test_both_configured_types_must_display_before_aggregation_succeeds():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1")
    )

    assert not evaluator.feed(
        "ZGSDK.scheduledAds: onAdDisplayed unifiedAd = MaxUnifiedAd{"
        "adUnitId='inter-1', adType=INTERSTITIAL}"
    )
    assert evaluator.feed(
        "ZGSDK.scheduledAds: onAdDisplayed unifiedAd = MaxUnifiedAd{"
        "adUnitId='reward-1', adType=REWARD_VIDEO}"
    )

    assert evaluator.states["interstitial"].displayed is True
    assert evaluator.states["rewarded"].displayed is True


def test_wrong_ad_unit_id_is_not_accepted():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("expected", ""))

    evaluator.feed(
        "ZGSDK.scheduledAds: onAdDisplayed unifiedAd = MaxUnifiedAd{"
        "adUnitId='some-old-id', adType=INTERSTITIAL}"
    )

    assert evaluator.complete is False


def test_automedia_detect_replayed_callback_is_ignored():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))

    evaluator.feed(
        "ZGSDK.AutoMediaDetect: MaxInterstitialAd: "
        "MaxAdListener.onAdDisplayed(adUnitId=inter-1, format=INTER)"
    )

    assert evaluator.complete is False


def test_revenue_callback_is_strong_display_and_revenue_evidence():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("", "reward-1"))

    evaluator.feed(
        "ZGSDK.scheduledAds: onAdRevenuePaid unifiedAd = MaxUnifiedAd{"
        "adUnitId='reward-1', revenue=0.001, adType=REWARD_VIDEO}"
    )

    state = evaluator.states["rewarded"]
    assert state.displayed is True
    assert state.revenue_reported is True


def test_error_508_is_recorded_but_waits_for_possible_later_success():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("", "reward-1"))

    assert not evaluator.feed(
        'IronSource Error 508 init() must be called before show '
        'adUnitId=reward-1 adType=reward'
    )

    assert "Error 508" in evaluator.states["rewarded"].errors[0]


def test_action_success_pattern_can_finish_replay_independently():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1"),
        action_success_patterns=[r"ACTION_AD_PLAYED"],
    )

    assert evaluator.feed("Custom.Action: ACTION_AD_PLAYED")
    assert evaluator.result()["code"] == "ACTION_REPLAY_SUCCESS"


def test_timeout_comment_marks_missing_type_and_not_configured_type():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))
    result = evaluator.result(timed_out=True, elapsed_seconds=200)

    comment = build_replay_failure_comment("com.demo", result)

    assert result["code"] == "REPLAY_NOT_TRIGGERED"
    assert "REPLAY_NOT_TRIGGERED" in comment
    assert "包名：com.demo" in comment
    assert "插屏广告：未观察到目标广告请求，待触发验证" in comment
    assert "激励视频：未配置，不要求验证" in comment


def test_matching_request_without_display_remains_unverified():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))
    evaluator.feed("ZGSDK.Max: showInterAd showAd adUnitId=inter-1 adType=INTERSTITIAL")

    result = evaluator.result(timed_out=True, elapsed_seconds=200)

    assert result["code"] == "REPLAY_TIMEOUT"
    assert result["interstitial"]["request_observed"] is True
    assert "REPLAY_UNVERIFIED" in build_replay_failure_comment("com.demo", result)


def test_timeout_then_later_real_displays_becomes_success():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1", "MAX聚合")
    )
    for ad_type, ad_id in (
        ("interstitial", "inter-1"),
        ("reward", "reward-1"),
    ):
        evaluator.feed(
            'ZGSDK.mediationEvent: {"status":"load_start",'
            f'"adUnitId":"{ad_id}","adType":"{ad_type}"}}'
        )
        evaluator.feed(
            'ZGSDK.mediationEvent: {"status":"load_failed",'
            f'"adUnitId":"{ad_id}","adType":"{ad_type}",'
            '"errorMessage":"ad load timed out"}'
        )
    assert evaluator.result(timed_out=True)["code"] == "REPLAY_TIMEOUT"
    for ad_type, ad_id in (
        ("interstitial", "inter-1"),
        ("reward", "reward-1"),
    ):
        evaluator.feed(
            'ZGSDK.mediationEvent: {"status":"display_success",'
            f'"adUnitId":"{ad_id}","adType":"{ad_type}"}}'
        )
    assert evaluator.result()["code"] == "AGGREGATION_REPLAY_SUCCESS"


def test_unverified_comment_does_not_claim_adaptation_failure():
    result = {
        "code": "REPLAY_UNVERIFIED",
        "elapsed_seconds": 331.7,
        "interstitial": {"required": True, "displayed": False, "errors": ["No Fill"]},
        "rewarded": {"required": True, "displayed": True, "errors": []},
    }

    comment = build_replay_failure_comment("com.demo", result)

    assert "【APK Tool 自动化适配：REPLAY_UNVERIFIED】" in comment
    assert "适配失败" not in comment
    assert "插屏广告：未检测到真实展示" in comment
    assert "激励视频：回放成功" in comment


def test_one_displayed_type_does_not_hide_untriggered_second_type():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1")
    )
    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"display_success",'
        '"adUnitId":"inter-1","adType":"interstitial"}'
    )

    result = evaluator.result(timed_out=True, elapsed_seconds=300)
    comment = build_replay_failure_comment("com.demo", result)

    assert result["code"] == "REPLAY_NOT_TRIGGERED"
    assert "插屏广告：回放成功" in comment
    assert "激励视频：未观察到目标广告请求，待触发验证" in comment


def test_matching_error_is_evidence_of_attempted_request():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))
    evaluator.feed("MAX Error 508 adUnitId=inter-1 adType=INTERSTITIAL")

    result = evaluator.result(timed_out=True, elapsed_seconds=300)

    assert result["code"] == "REPLAY_TIMEOUT"
    assert result["interstitial"]["request_observed"] is True


def test_unrelated_waterfall_errors_do_not_trigger_target_retries():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1", "MAX聚合")
    )
    evaluator.feed(
        "AppLovinSdk: No Fill adUnitId=banner-1 format=BANNER"
    )
    evaluator.feed(
        "AppLovinSdk: No Fill adUnitId=other-inter format=INTER"
    )
    assert evaluator.states["interstitial"].errors == []
    assert evaluator.states["rewarded"].errors == []

    evaluator.feed(
        "AppLovinSdk: No Fill adUnitId=inter-1 format=INTER"
    )
    assert evaluator.states["interstitial"].errors == [
        "No Fill：本次请求无广告填充"
    ]
    assert evaluator.states["rewarded"].errors == []


def test_timeout_comment_keeps_nonterminal_injection_warning():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))
    result = evaluator.result(timed_out=True, elapsed_seconds=300)
    result["runtime"] = {
        "injection_warning": True,
        "summary": "ClassNotFoundException: LicenseClient",
    }

    comment = build_replay_failure_comment("com.demo", result)

    assert "注入兼容警告（已继续监听）" in comment
    assert "LicenseClient" in comment


def test_replay_comment_reports_runtime_crash_evidence():
    result = {
        "ok": False,
        "code": "APP_CRASHED",
        "message": "包体在自动化检测过程中闪退，暂不适配",
        "elapsed_seconds": 37,
        "runtime": {"summary": "FATAL EXCEPTION: main"},
        "interstitial": {"required": True, "displayed": False, "errors": []},
        "rewarded": {"required": False, "displayed": False, "errors": []},
    }

    comment = build_replay_failure_comment("com.demo", result)

    assert "自动化检测过程中闪退" in comment
    assert "FATAL EXCEPTION: main" in comment


def test_replay_comment_does_not_call_unconfirmed_launch_a_crash():
    result = {
        "ok": False,
        "code": "APP_LAUNCH_NOT_CONFIRMED",
        "message": "启动应用后 10 秒内未检测到目标进程，无法进行自动化检测",
        "elapsed_seconds": 10,
        "runtime": {},
        "interstitial": {"required": True, "displayed": False, "errors": []},
        "rewarded": {"required": False, "displayed": False, "errors": []},
    }

    comment = build_replay_failure_comment("com.demo", result)

    assert "未检测到目标进程" in comment
    assert "闪退" not in comment


def test_gui_log_filter_keeps_replay_events_and_drops_verbose_sdk_noise():
    expectation = ReplayExpectation.from_values("inter-1", "reward-1")

    assert not is_replay_diagnostic_line(
        "AppLovinSdk: Signal collection successful for random adapter", expectation
    )
    assert is_replay_diagnostic_line(
        'ZGSDK.mediationEvent: {"status":"display_success",'
        '"adUnitId":"inter-1","adType":"interstitial"}',
        expectation,
    )
    assert not is_replay_diagnostic_line(
        'ZGSDK.mediationEvent: {"status":"display_success",'
        '"adUnitId":"old-id","adType":"interstitial"}',
        expectation,
    )
    assert not is_replay_diagnostic_line(
        "AppLovinSdk: rewarded ad failed with No Fill for reward-1",
        expectation,
    )
    assert is_replay_diagnostic_line(
        'ZGSDK.mediationEvent: {"status":"load_failed",'
        '"adUnitId":"reward-1","adType":"reward"}',
        expectation,
    )


def test_platform_log_filter_matches_android_studio_and_query():
    max_expectation = ReplayExpectation.from_values(
        "inter-1", "reward-1", "MAX聚合（自动化检测确认）"
    )
    assert max_expectation.platform_log_token == "max"
    assert is_replay_diagnostic_line(
        "ZGSDK.Max: showRewardAd loadAd", max_expectation
    )
    assert not is_replay_diagnostic_line(
        "ZGSDK.LevelPlay: showRewardAd loadAd", max_expectation
    )
    assert not is_replay_diagnostic_line(
        "AppLovinSdk: MAX waterfall No Fill", max_expectation
    )


def test_platform_log_filter_mapping_for_supported_mediation_types():
    assert ReplayExpectation.from_values("a", "", "MAX聚合").platform_log_token == "max"
    assert ReplayExpectation.from_values("a", "", "LevelPlay聚合").platform_log_token == "level"
    assert ReplayExpectation.from_values("a", "", "IronSource聚合").platform_log_token == "iron"
    assert ReplayExpectation.from_values("a", "", "AdMob聚合").platform_log_token == "admob"
    assert ReplayExpectation.from_values("a", "", "TopOn聚合").platform_log_token == "topon"
    assert ReplayExpectation.from_values("a", "", "Fyber聚合").platform_log_token == "fyber"
    assert ReplayExpectation.from_values("a", "", "TradPlus聚合").platform_log_token == "tradplus"


@pytest.mark.parametrize(
    ("verdict", "matching_line", "other_line"),
    [
        ("TopOn聚合", "ZGSDK.TopOn: loadAd", "ZGSDK.Fyber: loadAd"),
        ("Fyber聚合", "ZGSDK.Fyber: loadAd", "ZGSDK.TopOn: loadAd"),
    ],
)
def test_new_platform_replay_filter_keeps_only_matching_zgsdk_lines(
    verdict, matching_line, other_line
):
    expectation = ReplayExpectation.from_values("inter-1", "", verdict)
    assert is_replay_diagnostic_line(matching_line, expectation)
    assert not is_replay_diagnostic_line(other_line, expectation)


def test_in_flight_attempt_tracks_matching_session_until_terminal_status():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1")
    )

    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"load_start",'
        '"adUnitId":"reward-1","adType":"reward","session_id":"s-1"}'
    )
    assert evaluator.has_in_flight_attempt is True

    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"load_failed",'
        '"adUnitId":"reward-1","adType":"reward","session_id":"s-1"}'
    )
    assert evaluator.has_in_flight_attempt is False


def test_final_ad_unit_failure_settles_after_other_type_displayed():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("inter-1", "reward-1", "MAX聚合")
    )
    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"display_success",'
        '"adUnitId":"reward-1","adType":"reward"}'
    )
    evaluator.feed(
        "AppLovinSdk: mediated network No Fill "
        "adUnitId=inter-1 format=INTER"
    )
    assert evaluator.terminal_failure_settled is False

    evaluator.feed(
        'ZGSDK.MediationEvent: {"status":"load_failed",'
        '"adUnitId":"inter-1","adType":"interstitial",'
        '"session_id":"s-1"}'
    )
    assert evaluator.terminal_failure_settled is True

    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"load_start",'
        '"adUnitId":"inter-1","adType":"interstitial",'
        '"session_id":"s-2"}'
    )
    assert evaluator.terminal_failure_settled is False


@patch("ad_replay.REPLAY_TERMINAL_FAILURE_GRACE_SECONDS", 0)
@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_final_ad_unit_failure_ends_replay_before_full_timeout(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    proc = MagicMock()
    proc.stdout = io.StringIO(
        'ZGSDK.mediationEvent: {"status":"load_failed",'
        '"adUnitId":"inter-1","adType":"interstitial",'
        '"session_id":"s-1"}\n'
    )
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")

    result = run_ad_replay_check(
        "com.demo", "10250", ReplayExpectation.from_values("inter-1", ""),
        timeout_seconds=300,
    )

    assert result["code"] == "REPLAY_TIMEOUT"
    assert result["early_terminal_failure"] is True
    assert result["elapsed_seconds"] < 5
    assert result["interstitial"]["request_observed"] is True


def test_ad_load_timeout_is_recorded_as_transient_error():
    evaluator = AdReplayEvaluator(
        ReplayExpectation.from_values("", "reward-1")
    )
    evaluator.feed(
        'ZGSDK.mediationEvent: {"status":"load_failed",'
        '"adUnitId":"reward-1","adType":"reward",'
        '"errorMessage":"Rewarded ad load timed out"}'
    )

    assert "广告加载超时：本次请求未在时限内完成" in (
        evaluator.states["rewarded"].errors
    )


@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_high_volume_logcat_is_drained_before_success_is_evaluated(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    noise = "".join(
        f"AppLovinSdk: verbose adapter initialization line {index}\n"
        for index in range(5000)
    )
    success = (
        'ZGSDK.mediationEvent: mediation_call_status extra = '
        '{"status":"display_success","platform":"MAX",'
        '"adUnitId":"inter-1","adType":"interstitial",'
        '"session_id":"s-1"}\n'
    )
    proc = MagicMock()
    proc.stdout = io.StringIO(noise + success)
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")
    displayed = []
    dismiss_dialog = MagicMock(
        return_value={
            "dismissed": True,
            "message": "已自动点击通知权限“不允许”，继续聚合适配",
        }
    )
    progress = []

    result = run_ad_replay_check(
        "com.demo",
        "10250",
        ReplayExpectation.from_values("inter-1", ""),
        timeout_seconds=10,
        on_line=displayed.append,
        on_progress=progress.append,
        dismiss_interrupting_dialog=dismiss_dialog,
    )

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_REPLAY_SUCCESS"
    assert result["interstitial"]["displayed"] is True
    runtime_monitor.return_value.reset.assert_called_once()
    assert isinstance(runtime_monitor.return_value.reset.call_args.kwargs['launch_started_at'], float)
    assert len(displayed) == 1
    assert "display_success" in displayed[0]
    dismiss_dialog.assert_called_once_with()
    assert any("通知权限" in message for message in progress)


@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_replay_stops_when_injection_runtime_fails_while_app_is_alive(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    proc = MagicMock()
    proc.stdout = io.StringIO(
        "W [ZG:W]: ClassNotFoundException on "
        "/data/user/0/com.demo/files/zygotehole\n"
    )
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    runtime_monitor.return_value.observe_log_line.return_value = {
        "ok": False,
        "code": "APP_RUNTIME_INJECTION_FAILED",
        "message": "应用自动化注入运行时失败，缺少兼容类，已终止自动化适配",
        "summary": "ClassNotFoundException",
    }
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")

    result = run_ad_replay_check(
        "com.demo",
        "10250",
        ReplayExpectation.from_values("inter-1", ""),
        timeout_seconds=10,
    )

    assert result["ok"] is False
    assert result["code"] == "APP_RUNTIME_INJECTION_FAILED"
    assert result["runtime"]["summary"] == "ClassNotFoundException"


@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_replay_succeeds_after_nonterminal_injection_class_warning(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    proc = MagicMock()
    proc.stdout = io.StringIO(
        "E Hook: ClassNotFoundException LicenseClient zygotehole com.demo\n"
        'ZGSDK.MediationEvent: {"adType":"INTERSTITIAL",'
        '"adUnitId":"inter-1","status":"display_success"}\n'
    )
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    runtime_monitor.return_value.observe_log_line.return_value = None
    runtime_monitor.return_value.injection_warnings = ["LicenseClient missing"]
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")

    result = run_ad_replay_check(
        "com.demo",
        "10250",
        ReplayExpectation.from_values("inter-1", ""),
        timeout_seconds=10,
    )

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_REPLAY_SUCCESS"


@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_replay_returns_explicit_max_autodetector_upgrade_from_same_uid(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    logs = "\n".join(
        [
            "ZGSDK.Max: showRewardAd loadAd",
            "ZGSDK.AutoDetector: === 综合检测结果 ===",
            "ZGSDK.AutoDetector: 最终判断: MAX聚合（强关系证据确认）",
            "ZGSDK.AutoDetector: === 详细检测结果 ===",
            "ZGSDK.AutoDetector: 包名: com.demo",
            "ZGSDK.AutoDetector: 初始页面Activity: com.demo.MainActivity",
            "ZGSDK.AutoDetector: 应用类型: Unity",
            "ZGSDK.AutoDetector: AppLovin:",
            "ZGSDK.AutoDetector:   SDK Key: max-sdk-key",
            "ZGSDK.AutoDetector:   激励视频聚合id: reward-max",
            "ZGSDK.AutoDetector:   插屏聚合id: inter-max",
            "ZGSDK.AutoDetector: 归因平台: Adjust",
        ]
    ) + "\n"
    proc = MagicMock()
    proc.stdout = io.StringIO(logs)
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")

    def is_authoritative_max(fields):
        return bool(
            "max" in fields.get("最终判断", "").casefold()
            and fields.get("激励视频聚合id") == "reward-max"
            and fields.get("插屏聚合id") == "inter-max"
        )

    result = run_ad_replay_check(
        "com.demo",
        "10250",
        ReplayExpectation.from_values("actual-i", "actual-r", "IronSource聚合"),
        timeout_seconds=10,
        aggregation_change_detector=is_authoritative_max,
    )

    assert result["ok"] is False
    assert result["code"] == "AGGREGATION_TYPE_CHANGED_DURING_REPLAY"
    assert result["detected_fields"]["最终判断"].startswith("MAX聚合")
    assert result["detected_fields"]["激励视频聚合id"] == "reward-max"
    assert result["detected_fields"]["插屏聚合id"] == "inter-max"


@patch("ad_replay.stop_logcat_stream")
@patch("ad_replay.subprocess.run")
@patch("ad_replay.force_stop_app", return_value=(True, "ok"))
@patch("ad_replay.PackageRuntimeMonitor")
@patch("ad_replay.start_logcat_stream")
def test_replay_does_not_upgrade_on_generic_max_sdk_logs(
    start_stream, runtime_monitor, _force_stop, launch, _stop_stream
):
    proc = MagicMock()
    proc.stdout = io.StringIO(
        "ZGSDK.Max: showRewardAd loadAd\n"
        'ZGSDK.mediationEvent: {"status":"display_success",'
        '"platform":"IRONSOURCE","adUnitId":"actual-i",'
        '"adType":"interstitial"}\n'
    )
    proc.poll.return_value = None
    start_stream.return_value = proc
    runtime_monitor.return_value.poll.return_value = {"ok": True}
    launch.return_value = MagicMock(returncode=0, stdout="", stderr="")

    result = run_ad_replay_check(
        "com.demo",
        "10250",
        ReplayExpectation.from_values("actual-i", "", "IronSource聚合"),
        timeout_seconds=10,
        aggregation_change_detector=lambda fields: bool(fields.get("最终判断")),
        aggregation_change_grace_seconds=0,
    )

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_REPLAY_SUCCESS"


def test_tradplus_requires_actual_display_for_all_configured_ad_types():
    evaluator = AdReplayEvaluator(ReplayExpectation.from_values("tp-inter", "tp-reward", "TradPlus聚合"))
    evaluator.feed('ZGSDK.mediationEvent: {"status":"load_success","platform":"TradPlus","adUnitId":"tp-inter","adType":"interstitial"}')
    assert not evaluator.complete
    evaluator.feed('ZGSDK.mediationEvent: {"status":"display_success","platform":"TradPlus","adUnitId":"tp-inter","adType":"interstitial"}')
    assert not evaluator.complete
    evaluator.feed('ZGSDK.mediationEvent: {"status":"display_success","platform":"TradPlus","adUnitId":"tp-reward","adType":"reward"}')
    assert evaluator.complete
    assert evaluator.result()["code"] == "AGGREGATION_REPLAY_SUCCESS"


def test_replay_reclaims_foreground_for_a_live_target(monkeypatch):
    import io, ad_replay
    monkeypatch.setattr(ad_replay, 'FOREGROUND_WATCH_FIRST_CHECK_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'FOREGROUND_WATCH_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'REPLAY_TERMINAL_FAILURE_GRACE_SECONDS', 0)
    process = MagicMock()
    process.stdout = io.StringIO(
        'ZGSDK.mediationEvent: {"status":"load_failed","adUnitId":"inter-1",'
        '"adType":"interstitial","errorMessage":"No fill.","errorCode":3}\n')
    process.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *a: process)
    monkeypatch.setattr(ad_replay, 'stop_logcat_stream', Mock())
    monkeypatch.setattr(ad_replay, 'force_stop_app', lambda *a: (True, 'ok'))
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', Mock(
        return_value=Mock(poll=Mock(return_value={'ok': True}))))
    monkeypatch.setattr(ad_replay.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=0, stdout='', stderr=''))
    focus = Mock(return_value={'recovered': True,
                               'message': '前台被其他应用占用，已拉回目标应用继续监听'})
    progress = []
    result = run_ad_replay_check(
        'com.demo', '10250', ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'),
        timeout_seconds=300, restore_foreground_focus=focus, on_progress=progress.append)
    assert focus.call_count == 1
    assert '已拉回目标应用继续监听' in ' '.join(progress)
    assert result['code'] == 'REPLAY_TIMEOUT'


@pytest.mark.parametrize('scenario', ['persistent', 'transient', 'log_only'])
def test_max_debugger_requires_consecutive_foreground_checks(monkeypatch, scenario):
    import ad_replay

    monkeypatch.setattr(ad_replay, 'FOREGROUND_WATCH_FIRST_CHECK_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'FOREGROUND_WATCH_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'REPLAY_LOG_QUEUE_POLL_SECONDS', 0.001)
    monkeypatch.setattr(ad_replay, 'REPLAY_TERMINAL_FAILURE_GRACE_SECONDS', 0)
    process = Mock(stdout=io.StringIO(), poll=Mock(return_value=None))
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', Mock(return_value=process))
    monkeypatch.setattr(ad_replay, 'stop_logcat_stream', Mock())
    monkeypatch.setattr(ad_replay, 'force_stop_app', Mock(return_value=(True, 'ok')))
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', Mock(
        return_value=Mock(poll=Mock(return_value={'ok': True}))))
    monkeypatch.setattr(ad_replay.subprocess, 'run', Mock(return_value=SimpleNamespace(
        returncode=0, stdout='', stderr='')))
    reader = Mock()
    monkeypatch.setattr(ad_replay, '_start_logcat_reader', reader)

    def sample_focus():
        if scenario == 'persistent' or (scenario == 'transient' and focus.call_count == 1):
            return {'activity': ad_replay.MAX_DEBUGGER_ACTIVITY}
        if focus.call_count == 2:
            log_queue = reader.call_args.args[1]
            if scenario == 'log_only':
                log_queue.put('11-30 11:10:31.333 11251 11251 D [ZG:D]: ZGSDK.scheduledAds: '
                              'start task failed: currentActivity is ad activity: '
                              'com.applovin.mediation.MaxDebuggerActivity@ab12')
            log_queue.put('ZGSDK.mediationEvent: {"status":"load_failed","platform":"MAX",'
                          '"adUnitId":"abcdef0123456789","adType":"interstitial","errorCode":204}')
        return {'activity': 'com.demo.MainActivity'}

    focus = Mock(side_effect=sample_focus)
    progress = []
    result = run_ad_replay_check(
        'com.demo', '10250', ReplayExpectation.from_values('abcdef0123456789', '', 'MAX聚合'),
        restore_foreground_focus=focus,
        on_progress=progress.append,
    )
    assert focus.call_count == 2
    assert any('MAX 调试页' in message for message in progress)
    assert result['code'] == (ad_replay.MAX_DEBUGGER_BLOCKED if scenario == 'persistent' else 'REPLAY_TIMEOUT')


def test_replay_without_focus_watchdog_never_probes(monkeypatch):
    import io, ad_replay
    calls = []
    process = MagicMock()
    process.stdout = io.StringIO(
        'ZGSDK.mediationEvent: {"status":"load_failed","adUnitId":"inter-1",'
        '"adType":"interstitial","errorMessage":"No fill.","errorCode":3}\n')
    process.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *a: process)
    monkeypatch.setattr(ad_replay, 'stop_logcat_stream', Mock())
    monkeypatch.setattr(ad_replay, 'force_stop_app', lambda *a: (True, 'ok'))
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', Mock(
        return_value=Mock(poll=Mock(return_value={'ok': True}))))
    monkeypatch.setattr(ad_replay.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=0, stdout='', stderr=''))
    monkeypatch.setattr(ad_replay, 'REPLAY_TERMINAL_FAILURE_GRACE_SECONDS', 0)
    result = run_ad_replay_check(
        'com.demo', '10250', ReplayExpectation.from_values('inter-1', '', 'AdMob聚合'),
        timeout_seconds=300)
    assert calls == [] and result['code'] == 'REPLAY_TIMEOUT'
