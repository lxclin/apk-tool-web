"""Parent/child ownership must not promote SDK presence or replay success."""
import pytest

from adb_pusher import parse_autodetector_fields
from automation_adaptation import build_aggregation_assessment, detection_field_issue, format_aggregation_fields
from firebase_ad_config import parameter_evidence_rows

I = 'ca-app-pub-1234567890123456/1234567890'
R = 'ca-app-pub-1234567890123456/9876543210'
APP = 'ca-app-pub-1234567890123456~1111111111'


def line(second, body, tag='Unity', pid=100):
    return f'10-27 12:{second//60:02d}:{second%60:02d}.000 {pid} {pid+1} I {tag}: {body}'


def detector(second, body, pid=100):
    return line(second, 'ZGSDK.AutoDetector: '+body, '[ZG:I]', pid)


def chain():
    return [line(2, 'INTERNAL: com.ironsource.mediationsdk.p:setMediationType(mediationType:AdMob9500SDK2540iAds511)', 'LevelPlaySDK'),
            line(3, 'API: p a - init(appKey:abcdef123)', 'LevelPlaySDK'),
            line(5, 'ADMOB  Adapter com.google.ads.mediation.ironsource.IronSourceMediationAdapter is Ready'),
            line(6, 'GoogleMobileAds.Android.MobileAdsClient:onInitializationComplete(AndroidJavaObject)')]


def report(verdict='LevelPlay聚合（LevelPlay运行时证据确认）', attribution='Adjust', ids=(I, R)):
    return [detector(0, '开始聚合平台检测...'), *chain(),
            detector(10, '最终判断: '+verdict),
            detector(11, '包名: com.example.game'),
            detector(12, '初始页面Activity: com.example.game.Main'),
            detector(13, '应用类型: Unity'),
            detector(14, 'LevelPlay:'), detector(15, 'SDK Key: 未找到'),
            detector(16, 'AdMob:'), detector(17, '插屏聚合id: ['+ids[0]+']'),
            detector(18, '激励视频聚合id: ['+ids[1]+']'),
            detector(19, '归因平台: '+attribution),
            detector(20, '额外信息: {AdMob应用ID='+APP+'}'), detector(21, '日志分析:')]


@pytest.mark.parametrize('verdict', ['LevelPlay聚合（LevelPlay运行时证据确认）', 'IronSource聚合'])
def test_parent_chain_recovers_only_parent_units_and_audits_correction(verdict):
    fields = parse_autodetector_fields(report(verdict))
    assert fields['最终判断'] == 'AdMob聚合（应用初始化及广告源归属确认）'
    assert fields['_raw_aggregation_verdict'] == verdict
    assert fields['插屏聚合id'] == I and fields['激励视频聚合id'] == R
    parent = fields['_mediation_parent_evidence']
    assert parent['confirmed'] and parent['package'] == 'com.example.game' and parent['pid'] == '100'
    assert len(parent['evidence']) == 3 and not fields.get('_aggregation_evidence_conflict')
    assert detection_field_issue(fields) is None
    assessment = build_aggregation_assessment(fields)
    assert assessment['auto_submit'] and assessment['method'] == '应用初始化与广告源归属核对'
    assert not any('AutoDetector 输出最终判断：AdMob' in x for x in assessment['evidence'])
    notes = format_aggregation_fields(fields)
    assert '不代表回放成功' in notes and '主聚合归属证据' in notes
    assert not any(k in fields for k in ('replay_success', 'display_success', 'AGGREGATION_REPLAY_SUCCESS'))


@pytest.mark.parametrize('missing', [1, 3, 4, -1])
def test_missing_provider_adapter_callback_or_footer_never_promotes(missing):
    logs = report(); del logs[missing]
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('LevelPlay')
    assert not fields['插屏聚合id'] and not fields['激励视频聚合id']
    assert not build_aggregation_assessment(fields)['auto_submit']


@pytest.mark.parametrize('index', [1, 3, 4])
def test_another_pid_cannot_complete_chain(index):
    logs = report(); logs[index] = logs[index].replace('100 101', '200 201')
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('LevelPlay')
    assert not build_aggregation_assessment(fields)['auto_submit']


@pytest.mark.parametrize('index', [1, 3, 4])
@pytest.mark.parametrize('mode', ['quoted', 'injected'])
def test_quoted_or_plugin_echo_cannot_create_host_evidence(index, mode):
    logs = report()
    if mode == 'quoted':
        prefix, body = logs[index].split(': ', 1); logs[index] = prefix+': "'+body+'"'
    else:
        logs[index] = logs[index].replace('I Unity:', 'I ZGSDK:').replace('I LevelPlaySDK:', 'I ZGSDK:')
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('LevelPlay')
    assert not build_aggregation_assessment(fields)['auto_submit']


def test_cross_round_and_unbounded_chain_do_not_reconcile():
    logs = report()
    assert parse_autodetector_fields(chain()+[logs[0]]+logs[5:])['最终判断'].startswith('LevelPlay')
    logs[3] = line(50, 'ADMOB  Adapter com.google.ads.mediation.ironsource.IronSourceMediationAdapter is Ready')
    assert parse_autodetector_fields(logs)['最终判断'].startswith('LevelPlay')


@pytest.mark.parametrize('extra', [
    line(7, 'API: LevelPlayInterstitialAd.loadAd(adUnitId: abc123)', 'LevelPlaySDK'),
    line(7, 'API: LevelPlayRewardedAd <init> adUnitId: abc123', 'LevelPlaySDK'),
    line(7, 'INTERNAL: com.example.Native:setMediationType(mediationType:MAX)', 'LevelPlaySDK'),
    detector(8, '最终判断: MAX聚合（强关系证据确认）'),
])
def test_independent_units_or_conflicting_parent_keep_conflict(extra):
    logs = report(); logs.insert(5, extra)
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('LevelPlay')
    assert fields['_aggregation_evidence_conflict']
    assert not build_aggregation_assessment(fields)['auto_submit']


@pytest.mark.parametrize('ids', [(I, I), (I, R.replace('1234567890123456', '9999999999999999')),
                               (I, 'video'), (I, 'ca-app-pub-3940256099942544/5224354917')])
def test_mixed_type_publisher_test_or_invalid_id_is_not_transferred(ids):
    fields = parse_autodetector_fields(report(ids=ids))
    assert fields['最终判断'].startswith('LevelPlay')
    assert fields['_aggregation_evidence_conflict']
    assert not fields['插屏聚合id'] and not fields['激励视频聚合id']


def test_parent_correction_does_not_validate_af_key_or_bypass_its_gate():
    logs = report(attribution='AppsFlyer')
    logs.insert(-1, detector(20, 'Appsflyer SDK Key: AabeAQQT3QQBGiCFo37xu9'))
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('AdMob') and fields['_af_key_status'] == 'candidate'
    assert detection_field_issue(fields)[0] == 'AF_KEY_EMPTY'
    assert not build_aggregation_assessment(fields)['auto_submit']


@pytest.mark.parametrize('verdict', ['MAX聚合', 'TopOn聚合', 'TradPlus聚合', '未检测到主要聚合平台'])
def test_other_primary_platforms_and_unknown_are_not_reclassified(verdict):
    fields = parse_autodetector_fields(report(verdict))
    assert fields['最终判断'] == verdict and not fields.get('_mediation_parent_evidence')


def test_child_units_never_carry_over_to_corrected_parent():
    logs = report(ids=('', ''))
    logs.insert(11, detector(15, '插屏聚合id: some-levelplay-unit'))
    fields = parse_autodetector_fields(logs)
    assert fields['最终判断'].startswith('AdMob')
    assert not fields['插屏聚合id'] and not fields['激励视频聚合id']


def test_multiple_detector_owners_and_absent_app_id_fail_closed():
    logs = report(); logs.insert(-1, detector(20, '包名: com.other.app'))
    assert parse_autodetector_fields(logs)['最终判断'].startswith('LevelPlay')
    logs = [x for x in report() if 'AdMob应用ID=' not in x]
    assert parse_autodetector_fields(logs)['_aggregation_evidence_conflict']


def test_foreign_pid_ids_are_not_mixed_into_parent_report():
    logs = report()
    logs.insert(-1, detector(20, '插屏聚合id: ca-app-pub-9999999999999999/1234567890', pid=200))
    fields = parse_autodetector_fields(logs)
    assert fields['插屏聚合id'] == I and fields['激励视频聚合id'] == R


def test_unrelated_evidence_conflict_is_never_erased():
    from mediation_ownership import reconcile_admob_parent
    fields = parse_autodetector_fields(report())
    fields['最终判断'] = 'LevelPlay聚合'
    fields['_aggregation_evidence_conflict'] = 'other unresolved conflict'
    result = reconcile_admob_parent(fields, report(), '100')
    assert not result['_mediation_parent_evidence']['confirmed']
    assert result['_aggregation_evidence_conflict']


def test_no_parent_evidence_adds_no_extra_result_row():
    assert parameter_evidence_rows({}) == []


def test_native_threadtime_column_padding_does_not_hide_host_callbacks():
    logs = [x.replace('I Unity:', 'I Unity   :') for x in report()]
    assert parse_autodetector_fields(logs)['_mediation_parent_evidence']['confirmed']
