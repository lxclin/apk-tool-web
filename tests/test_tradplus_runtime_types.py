from pathlib import Path
import json

import pytest
from adb_pusher import parse_autodetector_fields
from tradplus_fields import supplement_tradplus_fields
from tradplus_runtime import parse_tradplus_native_types

INTER = 'A' * 32
OPEN = 'B' * 32
OTHER = 'C' * 32
ROOT = Path(__file__).resolve().parents[1]


def row(message, sec=1, ms=100, pid=123, tid=123, tag='TradPlusLog'):
    return f'10-23 09:00:{sec:02d}.{ms:03d} {pid} {tid} I {tag}: {message}'


def callback(kind='Interstitial', **kw):
    return row('onAdShowedFullScreenContent: ', tag='Admob'+kind, **kw)


def show(unit=INTER, **kw):
    return row('Show Ad Success.admob ' + unit + ' 12345', **kw)


def event(status, unit=INTER, kind='interstitial', sid='one', **kw):
    return row('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
        'status':status, 'platform':'TRADPLUS', 'adUnitId':unit, 'adType':kind,
        'session_id':sid, 'errorMessage':kw.pop('error', '')}), tag='[ZG:D]', **kw)


def fields(**kw):
    return {'最终判断':'TradPlus聚合（日志与配置综合分析确认）', '归因平台':'Adjust',
            '初始Activity':'com.demo.MainActivity', '插屏聚合id':'', '激励视频聚合id':'', **kw}


@pytest.mark.parametrize('kind, field', [('Interstitial','插屏聚合id'), ('Rewarded','激励视频聚合id')])
def test_native_callback_and_unique_show_confirm_format(kind, field):
    f = supplement_tradplus_fields(fields(), [callback(kind), show(ms=200)])
    assert f[field] == INTER
    assert not f.get('_tradplus_explicit_pending_validation')
    assert f['广告ID识别来源'] == 'tradplus_native_show'


def test_splash_is_removed_from_both_backend_formats():
    logs = [row('adType:tradplus---OpenAd_onAdDisplayed', tag='BaseAd'), show()]
    f = supplement_tradplus_fields(fields(**{'插屏聚合id':INTER}), logs)
    assert f['_tradplus_splash_ids'] == [INTER]
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


@pytest.mark.parametrize('lines', [
    [row('Load Start.'+INTER+' 2')],
    [show()], [callback()],
    [event('load_start'),event('load_success'),event('display_start')],
    [event('load_start'),event('load_success'),event('display_start'),event('display_success')],
])
def test_requests_numeric_codes_and_plugin_events_alone_never_confirm(lines):
    f = supplement_tradplus_fields(fields(), lines)
    assert not f['插屏聚合id']


@pytest.mark.parametrize('verdict', ['', '未检测到主要聚合平台', 'AdMob聚合', 'TradPlus聚合（待确认）'])
def test_native_callback_does_not_override_platform(verdict):
    f = supplement_tradplus_fields(fields(**{'最终判断':verdict}), [callback(), show()])
    assert not f['插屏聚合id']
    assert f['最终判断'] == verdict


@pytest.mark.parametrize('lines', [
    [callback(pid=222),show(pid=333)],
    [callback(tid=222),show(tid=333)],
    [callback(sec=1),show(sec=4)],
    [callback(),show(INTER),show(OTHER, ms=300)],
    [callback(),callback('Rewarded'),show()],
    ['AdmobInterstitial: onAdShowedFullScreenContent:', 'TradPlusLog: Show Ad Success.admob '+INTER],
    [row('quoted AdmobInterstitial: onAdShowedFullScreenContent:',tag='Example'),show()],
])
def test_ambiguous_unowned_or_distant_events_are_not_joined(lines):
    assert not parse_tradplus_native_types(lines)['types']


def test_conflicting_native_formats_hold_and_remove_id():
    f = supplement_tradplus_fields(fields(**{'插屏聚合id':INTER}),
                                  [callback(sec=1),show(sec=1),callback('Rewarded',sec=5),show(sec=5)])
    assert f['_aggregation_evidence_conflict']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_failed_wrong_format_cannot_self_confirm_from_submission():
    f = supplement_tradplus_fields(fields(**{'插屏聚合id':OPEN}), [
        event('load_start',OPEN),event('load_success',OPEN),event('display_start',OPEN),
        event('display_failed',OPEN,error='cache is not interstitial')])
    assert not f['插屏聚合id']
    assert f['_tradplus_rejected_types'][OPEN] == ['interstitial']


def test_wrong_request_id_does_not_steal_native_success_of_other_id():
    f = supplement_tradplus_fields(fields(**{'插屏聚合id':OPEN}), [
        event('load_start',OPEN),callback(),show(INTER),
        event('display_failed',OPEN,sec=5,error='cache is not interstitial')])
    assert f['插屏聚合id'] == INTER


def test_generic_banner_analytics_never_overrides_native_callback():
    logs = [callback(),show(), row(json.dumps({'ad_unit':INTER,'ad_type':'bannerAd','placement':'splashPage'}),tag='AppsFlyer')]
    assert supplement_tradplus_fields(fields(),logs)['插屏聚合id'] == INTER


def test_incomplete_explicit_slot_still_requires_validation():
    logs = [callback(),show(),row('tpBountySlotId='+OTHER,tag='Example')]
    f = supplement_tradplus_fields(fields(),logs)
    assert f['插屏聚合id'] == INTER
    assert f['_tradplus_explicit_pending_validation']


@pytest.mark.parametrize('flag', ['_runtime_code','_aggregation_evidence_conflict'])
def test_runtime_or_conflict_guard_preserved(flag):
    f = fields(**{flag:'review'})
    assert supplement_tradplus_fields(f,[callback(),show()]) == f
    assert not f['插屏聚合id']


def test_session_chain_keeps_attempts_separate():
    logs = [event('load_start',sid='old'),event('load_success',sid='new'),
            event('display_start',sid='new'),event('display_success',sid='new'),callback(),show()]
    assert not parse_tradplus_native_types(logs)['verified_sessions']
    logs = [event(status) for status in ['load_start','load_success','display_start','display_success']]+[callback(),show()]
    assert parse_tradplus_native_types(logs)['verified_sessions'] == [(INTER,'interstitial','one')]


def test_real_saved_failed_wrong_id_and_actual_interstitial():
    p=ROOT/'diagnostics/tradplus_type_rules_20261022/type_evidence.log'
    if not p.exists():pytest.skip('local archived sample unavailable')
    f=supplement_tradplus_fields(fields(**{'插屏聚合id':'8CFC913B12DB2B3BD0E1ACB7C0B02A12'}),p.read_text().splitlines())
    assert f['插屏聚合id']=='984331EBAEEFB4C1BB6AFD83D305D712'
    assert not f['激励视频聚合id']


def test_real_saved_reconfigured_success():
    p=ROOT/'diagnostics/tradplus_type_rules_20261022/verified_replay.log'
    if not p.exists():pytest.skip('local archived sample unavailable')
    f=supplement_tradplus_fields(fields(),p.read_text().splitlines())
    assert f['插屏聚合id']=='984331EBAEEFB4C1BB6AFD83D305D712'
    assert f['_tradplus_runtime_verified_sessions']


def test_real_original_open_ad_never_fills_interstitial():
    p=ROOT/'automation_logs/2026-10-22/180129_com.atmapk2017.securitysweep_bb1bd2db7fc9.logcat.log'
    if not p.exists():pytest.skip('local raw archive unavailable')
    logs=p.read_text().splitlines()
    logs=[l for l in logs if ' 20227 ' in l]
    f=supplement_tradplus_fields(fields(),logs)
    assert f['_tradplus_splash_ids']==['8CFC913B12DB2B3BD0E1ACB7C0B02A12']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_parser_integration_scope_uses_current_detector_pid():
    detector=lambda pid:row('ZGSDK.AutoDetector: 最终判断: TradPlus聚合',sec=3,pid=pid,tag='[ZG:I]')
    start=row('ZGSDK.AutoDetector: 开始聚合平台检测...',sec=0,tag='[ZG:I]')
    assert parse_autodetector_fields([start,callback(),show(),detector(123)])['插屏聚合id']==INTER
    assert not parse_autodetector_fields([start,callback(pid=234),show(pid=234),detector(123)])['插屏聚合id']
    assert not parse_autodetector_fields([callback(),show(),start,detector(123)])['插屏聚合id']


def test_request_only_existing_id_is_downgraded_not_self_confirmed():
    f=supplement_tradplus_fields(fields(**{'插屏聚合id':INTER}),[event('load_start'),event('load_success')])
    assert not f['插屏聚合id']
    assert f['_tradplus_explicit_pending_validation']
    assert f['_tradplus_untyped_candidates']==[INTER]


def test_unknown_platform_native_evidence_prevents_white_package():
    from automation_adaptation import is_suspected_white_package
    f=supplement_tradplus_fields(fields(**{'最终判断':'未检测到主要聚合平台', '_google_play_installs':1000}),[callback(),show()])
    assert f['_tradplus_explicit_pending_validation']
    assert not is_suspected_white_package(f)
    assert not f['插屏聚合id']


def test_explicit_slot_opposes_native_format_is_conflict():
    f=supplement_tradplus_fields(fields(),[row('tpBountySlotId='+INTER,tag='Example'),callback(),show()])
    assert f['_aggregation_evidence_conflict']
    assert not f['插屏聚合id'] and not f['激励视频聚合id']


def test_splash_output_and_terminal_are_consistent():
    from automation_adaptation import format_aggregation_fields, detection_field_issue
    f=supplement_tradplus_fields(fields(),[row('Load Start.'+OPEN+' 6'),row('adType:tradplus---OpenAd_onAdDisplayed',tag='BaseAd'),show(OPEN)])
    assert '_tradplus_untyped_candidates' not in f
    assert not f.get('_tradplus_explicit_pending_validation')
    assert detection_field_issue(f)[0]=='TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED'
    assert 'TradPlus开屏广告ID（不回填插屏/激励）:'+OPEN in format_aggregation_fields(f)


def test_parser_foreign_process_request_cannot_supply_target_id():
    logs=[row('ZGSDK.AutoDetector: 开始聚合平台检测...',sec=0,tag='[ZG:I]'),
          event('load_start',pid=987),row('ZGSDK.AutoDetector: 最终判断: TradPlus聚合',sec=3,tag='[ZG:I]')]
    assert not parse_autodetector_fields(logs)['插屏聚合id']


def test_excessive_native_events_are_bounded():
    assert parse_tradplus_native_types([show(sec=1)]*65)['overflow']


def test_copy_all_fields_separates_open_ad_without_filling_interstitial():
    from gui import APKToolApp
    from types import SimpleNamespace
    from unittest.mock import Mock
    f=supplement_tradplus_fields(fields(),[row('adType:tradplus---OpenAd_onAdDisplayed',tag='BaseAd'),show(OPEN)])
    app=SimpleNamespace(_copy_to_clipboard=Mock())
    APKToolApp._copy_all_fields(app,f)
    copied=app._copy_to_clipboard.call_args.args[0]
    assert 'TradPlus开屏广告ID（不回填插屏/激励）:'+OPEN in copied
    assert '插屏聚合id:\n' in copied



def test_overflow_holds_existing_configuration_for_review():
    f=supplement_tradplus_fields(fields(**{'插屏聚合id':INTER}),[show()]*65)
    assert f['_tradplus_explicit_pending_validation']
