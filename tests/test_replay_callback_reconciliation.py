from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from ad_replay import AdReplayEvaluator, ReplayExpectation
from automation_adaptation import add_automation_comment_once
from automation_report import AutomationReportStore
from gui import APKToolApp
from replay_callbacks import parse_unified_callback
from replay_reconciliation import verified_current_display, check_current_device_replay
from replay_reporting import DisplayObservations
from sdk_runtime_guard import LevelPlayInitRecovery

FIXTURES = Path(__file__).parent/'fixtures'/'replay_callbacks'
NOW = datetime(2026, 10, 26, 12, 20).timestamp()


def callback(method='onAdDisplayed', wrapper='LevelPlayUnifiedAd', payload='adUnitId: unit-one, adFormat: interstitial, auctionId: auction-one'):
    return f'ZGSDK.scheduledAds: {method} unifiedAd = {wrapper}{{{payload}}}'


def stamped(body, seconds=0, pid=123):
    t = datetime.fromtimestamp(NOW-60+seconds)
    return f'{t:%m-%d %H:%M:%S}.000 {pid} {pid} D [ZG:D] : {body}'


def event(status, *, unit='unit-one', kind='interstitial', platform='MAX', sid='one', seconds=0, pid=123):
    return stamped('ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'status':status, 'platform':platform, 'adUnitId':unit, 'adType':kind, 'session_id':sid}), seconds, pid)


def chain(**kw):
    return [event(s, seconds=i, **kw) for i,s in enumerate(('load_start','load_success','display_start','display_success'))]


def test_real_levelplay_callbacks_no_longer_miss_colon_format():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('12x7ojivrjcu8tiz', '', 'LevelPlay'))
    lines = (FIXTURES/'levelplay.txt').read_text().splitlines()
    ev.feed(lines[0]); assert not ev.complete
    ev.feed(lines[1]); assert ev.result()['code'] == 'AGGREGATION_REPLAY_SUCCESS'
    assert ev.states['interstitial'].displayed


def test_real_max_chain_is_recognized_and_fresh_snapshot_confirms_only_interstitial():
    ex = ReplayExpectation.from_values('7427678d762cd10a', '375128e992131568', 'MAX')
    result = verified_current_display((FIXTURES/'max.txt').read_text().splitlines(), ex,
        pid='6028', now=NOW, not_before=NOW-600)
    assert result['ok'] and result['partial_success']
    assert result['interstitial']['displayed'] and not result['rewarded']['displayed']


@pytest.mark.parametrize('wrapper,platform,unit,kind', [
    ('MaxUnifiedAd','MAX','abcdef0123456789','INTERSTITIAL'),
    ('AdMobUnifiedAd','AdMob','ca-app-pub-1234567890123456/1234567890','REWARDED_VIDEO'),
    ('TopOnUnifiedAd','TopOn','b_unit','REWARD_VIDEO'),
    ('TradPlusUnifiedAd','TradPlus','ABC123','INTER'),
    ('IronSourceUnifiedAd','IronSource','unit-one','interstitial'),
    ('LevelPlayUnifiedAd','LevelPlay','unit-one','rewarded'),
])
def test_callback_rules_generalize_across_wrapper_and_format_variants(wrapper,platform,unit,kind):
    rewarded = 'reward' in kind.casefold()
    ev = AdReplayEvaluator(ReplayExpectation.from_values('' if rewarded else unit, unit if rewarded else '', platform))
    assert ev.feed(callback(wrapper=wrapper,payload=f"adUnitId='{unit}', adFormat: {kind}"))


@pytest.mark.parametrize('payload', [
    'adUnitId: unit-one, adFormat: banner',
    'adUnitId: unit-one, adFormat: interstitial, adType: rewarded',
    'adUnitId: unit-one, mediationAdUnitId: other, adFormat: interstitial',
    'adUnitId: unit-one, adFormat: interstitial, errorMessage: onAdDisplayed',
    'adUnitId: unit-one, adFormat: interstitial, mediationPlatform: MAX',
    'adUnitId: unit-one, adFormat: interstitial, nested={adUnitId: other}',
    'adUnitId: null, adFormat: interstitial',
])
def test_conflicting_or_untyped_objects_cannot_fall_back_to_loose_success(payload):
    line = callback(payload=payload)
    assert parse_unified_callback(line) is None
    ev = AdReplayEvaluator(ReplayExpectation.from_values('unit-one','','LevelPlay'))
    assert not ev.feed(line)


@pytest.mark.parametrize('prefix', ['ZGSDK.AutoMediaDetect: ', '{"errorMessage":"', 'random stack trace: '])
def test_quoted_callback_cannot_be_replayed_as_success(prefix):
    assert parse_unified_callback(prefix+callback()) is None


def test_matching_id_from_another_platform_does_not_pass():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('unit-one','','AdMob'))
    assert not ev.feed(callback())


def test_studio_and_threadtime_headers_are_both_supported():
    assert parse_unified_callback(stamped(callback()))
    assert parse_unified_callback('2026-10-26 12:19:00.000 123-124 [ZG:D] com.demo D '+callback())


def test_legacy_colon_callbacks_require_same_auction_and_loaded_object_for_snapshot():
    ex = ReplayExpectation.from_values('unit-one','','LevelPlay')
    logs = [stamped(callback('onAdLoaded')), stamped(callback(),seconds=1)]
    assert verified_current_display(logs,ex,pid=123,now=NOW)
    assert not verified_current_display(logs[1:],ex,pid=123,now=NOW)
    assert not verified_current_display([logs[0],logs[1].replace('auction-one','auction-two')],ex,pid=123,now=NOW)
    assert not verified_current_display([logs[0],logs[1].replace('123 123','124 124')],ex,pid=123,now=NOW)
    assert not verified_current_display([logs[0],logs[1].replace('unit-one','unit-two')],ex,pid=123,now=NOW)


@pytest.mark.parametrize('change', ['wrong_pid','wrong_unit','wrong_platform','wrong_kind','old','future','after_failure','load_only','closed_only','split_session'])
def test_current_snapshot_cannot_promote_unrelated_or_incomplete_evidence(change):
    logs = chain(); lower=0
    if change == 'wrong_pid': logs=chain(pid=124)
    if change == 'wrong_unit': logs=chain(unit='other')
    if change == 'wrong_platform': logs=chain(platform='ADMOB')
    if change == 'wrong_kind': logs=chain(kind='reward')
    if change == 'old': logs=[s.replace('12:19:','11:19:') for s in logs]
    if change == 'future': logs=[s.replace('12:19:','12:29:') for s in logs]
    if change == 'after_failure': lower=NOW-58
    if change == 'load_only': logs=logs[:2]
    if change == 'closed_only': logs=[event('closed')]
    if change == 'split_session': logs[-1]=event('display_success',sid='other',seconds=3)
    assert not verified_current_display(logs,ReplayExpectation.from_values('unit-one','','MAX'),pid=123,now=NOW,not_before=lower)


def device_runner(*, config_change=False, pid_change=False, bad_config=False, shared_uid=False, timeout=False):
    configs=0; processes=0
    commands=[]
    def run(cmd,**kw):
        nonlocal configs,processes
        commands.append(cmd)
        if timeout: raise TimeoutError()
        args=cmd[3:] if '-s' in cmd else cmd[1:]
        if args==['get-serialno']: out='serial-one'
        elif args[:2]==['shell','cat']:
            configs+=1
            out=json.dumps({'data':[{'packageName':'com.other' if bad_config or config_change and configs>1 else 'com.demo',
                                     'appId':'app-one','taskUUID':'mediation_test_snow'}]})
        elif args[:4]==['shell','pm','list','packages']:out='package:com.demo'+ ('\npackage:com.other' if shared_uid else '')
        elif args[:2]==['shell','ps']:
            processes+=1;out='PID NAME\n'+ ('124' if pid_change and processes>1 else '123')+' com.demo\n'
        elif args[:2]==['shell','date']:out=str(int(NOW))
        elif args[0]=='logcat':out='\n'.join(chain())
        else:raise AssertionError(cmd)
        return SimpleNamespace(returncode=0,stdout=out)
    return run, commands


def test_readonly_device_reconciliation_pins_device_and_verifies_configuration_twice(monkeypatch):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    run,commands=device_runner()
    r=check_current_device_replay('adb','com.demo','app-one','10001',ReplayExpectation.from_values('unit-one','','MAX'),runner=run)
    assert r['ok'] and r['current_display_verification']['serial']=='serial-one'
    assert all(c[:3]==['adb','-s','serial-one'] for c in commands[1:])
    assert not any(any(t in c for t in ('force-stop','start','push','settings','clear')) for c in commands)


@pytest.mark.parametrize('clock_format', ['precise', 'legacy', 'future_callback'])
def test_snapshot_uses_device_time_after_log_read_with_subsecond_cutoff(monkeypatch, clock_format):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW + 0.4)
    run, commands = device_runner()
    last = event('display_success', seconds=60)
    last = last.replace('.000 ', '.800 ' if clock_format == 'future_callback' else '.376 ', 1)
    logs = chain()[:-1] + [last]

    def read(cmd, **kwargs):
        response = run(cmd, **kwargs)
        if 'logcat' in cmd:
            response.stdout = '\n'.join(logs)
        elif cmd[-1] == '+%s.%N':
            response.stdout = f'{NOW:.0f}.%N' if clock_format == 'legacy' else f'{NOW:.0f}.400000000'
        return response

    result = check_current_device_replay('adb', 'com.demo', 'app-one', '10001',
        ReplayExpectation.from_values('unit-one', '', 'MAX'), runner=read)
    assert bool(result and result['interstitial']['displayed']) is (clock_format != 'future_callback')
    assert next(i for i, cmd in enumerate(commands) if 'logcat' in cmd) < next(
        i for i, cmd in enumerate(commands) if cmd[-1] == '+%s.%N')
    assert any(cmd[-1] == '+%s' for cmd in commands) is (clock_format == 'legacy')


@pytest.mark.parametrize('options',[{'bad_config':True},{'config_change':True},{'pid_change':True},{'shared_uid':True},{'timeout':True}])
def test_uncertain_device_or_configuration_never_updates_old_outcome(monkeypatch,options):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    run,_=device_runner(**options)
    assert not check_current_device_replay('adb','com.demo','app-one','10001',ReplayExpectation.from_values('unit-one','','MAX'),runner=run)


def test_cancel_does_not_query_device():
    stop=Event();stop.set();run=Mock()
    assert not check_current_device_replay('adb','com.demo','app-one','10001',ReplayExpectation.from_values('unit-one','','MAX'),runner=run,stop_event=stop)
    run.assert_not_called()


def test_current_snapshot_does_not_hide_later_invocation_failure_of_other_required_format():
    ex=ReplayExpectation.from_values('unit-one','reward-one','MAX')
    failure=event('mediation_call_failed',kind='reward',unit='reward-one',seconds=10)
    assert not verified_current_display(chain()+[failure],ex,pid=123,now=NOW)
    assert verified_current_display([failure.replace('12:19:10','12:18:10')]+chain(),ex,pid=123,now=NOW)


def test_old_success_comment_does_not_suppress_verified_success_after_failure():
    marker='【APK Tool 自动化适配：'
    client=SimpleNamespace(stories=Mock())
    client.stories.get_stories_for_task.return_value=[
        {'text':marker+'AGGREGATION_REPLAY_SUCCESS】','created_at':'1'},
        {'text':marker+'REPLAY_UNVERIFIED】','created_at':'2'}]
    assert add_automation_comment_once(client,'task','AGGREGATION_REPLAY_SUCCESS','new verified display')
    client.stories.create_comment.assert_called_once()
    client.stories.get_stories_for_task.return_value.append({'text':marker+'AGGREGATION_REPLAY_SUCCESS】','created_at':'3'})
    assert not add_automation_comment_once(client,'task','AGGREGATION_REPLAY_SUCCESS','new verified display')


@pytest.mark.parametrize('outcome',['fresh','new_replay','cancelled','vpn'])
def test_manual_replay_creates_new_report_and_does_not_overwrite_failed_attempt(monkeypatch,tmp_path,outcome):
    a=object.__new__(APKToolApp)
    a._automation_report_store=AutomationReportStore(str(tmp_path))
    store=a._automation_report_store
    old=store.begin_task(package_name='com.demo',task_gid='task',appid='app-one')
    store.finish(old,status='needs_review',result_code='REPLAY_UNVERIFIED')
    a._automation_report_path=old
    a.automation_task_gid_var=SimpleNamespace(get=lambda:'task')
    a.automation_appid_var=SimpleNamespace(get=lambda:'app-one')
    a._automation_access_allowed=lambda:True
    a._automation_running=False
    a._automation_stop_event=Event()
    a._automation_fields={}
    a._automation_current_package_name=lambda:'com.demo'
    a._automation_log=Mock();a._automation_report_event=Mock();a._automation_set_running=Mock()
    a._automation_set_status=Mock();a._automation_cleanup_current_app_sync=Mock()
    a._automation_confirm_cleanup_after_replay_sync=lambda:True
    a._safe_after=lambda _,fn,*args:fn(*args)
    a._automation_handle_replay_result=lambda result:store.finish(a._automation_report_path,status='needs_review',result_code=result['code']) if not result['ok'] else None
    def begin(mode): a._automation_report_path=store.begin_task(package_name='com.demo',task_gid='task',appid='app-one',mode=mode)
    a._automation_begin_report=begin
    a._automation_reconcile_current_replay_sync=Mock(return_value={'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS'})
    a._automation_replay_with_id_rotation_sync=Mock(return_value={'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS'})
    a._automation_comment_success=lambda result:store.finish(a._automation_report_path,status='success',result_code=result['code'])
    a._automation_finish_report=lambda status,code,message:store.finish(a._automation_report_path,status=status,result_code=code,message=message)
    if outcome=='new_replay':a._automation_reconcile_current_replay_sync.return_value=None
    if outcome=='cancelled':
        def cancel(*_):
            a._automation_stop_event.set();return {'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS'}
        a._automation_reconcile_current_replay_sync.side_effect=cancel
    if outcome=='vpn':
        from gui import AutomationVPNUnavailable
        a._automation_reconcile_current_replay_sync.side_effect=AutomationVPNUnavailable(
            'VPN not ready', code='CLASH_VPN_TIMEOUT')
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    a._automation_start_replay()
    assert a._automation_report_path != old
    assert store.load(old)['status']=='needs_review'
    expected_status = 'success' if outcome in {'fresh','new_replay'} else ('interrupted' if outcome == 'vpn' else 'needs_review')
    assert store.load(a._automation_report_path)['status'] == expected_status
    if outcome == 'vpn':
        assert store.load(a._automation_report_path)['result_code'] == 'CLASH_VPN_TIMEOUT'
    assert store.load(a._automation_report_path)['mode']=='manual_replay'
    if outcome=='new_replay':a._automation_replay_with_id_rotation_sync.assert_called_once()
    else:a._automation_replay_with_id_rotation_sync.assert_not_called()


def test_levelplay_recovery_accepts_new_typed_loaded_callback_after_625():
    launch=NOW-120
    ev=AdReplayEvaluator(ReplayExpectation.from_values('unit-one','','LevelPlay'))
    failure=stamped('ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'status':'load_failed','platform':'LEVEL_PLAY','adType':'interstitial','adUnitId':'unit-one',
        'session_id':'old','errorCode':625,'errorMessage':'Load must be called after init success callback'}))
    guard=LevelPlayInitRecovery(launch,clock=lambda:0)
    ev.feed(failure);guard.observe(failure,ev)
    assert ev.invocation_failure
    guard.observe(stamped(callback('onAdLoaded'),seconds=2),ev)
    assert ev.invocation_failure is None
    assert not ev.complete
    ev.feed(stamped(callback('onAdLoaded'),seconds=2))
    assert not ev.terminal_failure_settled
    ev.feed(stamped(callback(),seconds=3));assert ev.complete


def test_actual_auction_fields_are_kept_and_wrong_id_does_not_pass():
    line=callback(payload='adInfo=adId: ad-one, adUnitId: unit-one, adFormat: interstitial, auctionId: auction-one')
    parsed=parse_unified_callback(line)
    assert parsed['ad_id']=='ad-one' and parsed['auction_id']=='auction-one'
    ev=AdReplayEvaluator(ReplayExpectation.from_values('another-unit','','LevelPlay'))
    assert not ev.feed(line)


def test_current_read_rejects_action_mode_or_different_appid_and_clock_skew(monkeypatch):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    expectation=ReplayExpectation.from_values('unit-one','','MAX')
    for replacement in ('mode','appid'):
        base,_=device_runner()
        def run(cmd,**kw):
            result=base(cmd,**kw)
            if 'cat' in cmd:
                if replacement=='mode':result.stdout=result.stdout.replace('mediation_test_snow','test_snow')
                else:result.stdout=result.stdout.replace('app-one','app-other')
            return result
        assert not check_current_device_replay('adb','com.demo','app-one','10001',expectation,runner=run)
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW+1000)
    run,_=device_runner()
    assert not check_current_device_replay('adb','com.demo','app-one','10001',expectation,runner=run)


def test_recent_loaded_callback_reorders_only_existing_matching_candidates():
    from replay_rotation_policy import prioritize_loaded_candidates
    anchor=stamped('ZGSDK.AutoDetector: 最终判断: LevelPlay聚合')
    loaded=stamped(callback('onAdLoaded'))
    assert prioritize_loaded_candidates(('unloaded','unit-one'),'interstitial','level',[anchor,loaded])==('unit-one','unloaded')
    assert prioritize_loaded_candidates(('unloaded','unit-one'),'interstitial','max',[anchor,loaded])==('unloaded','unit-one')
    assert prioritize_loaded_candidates(('unloaded','other'),'interstitial','level',[anchor,loaded])==('unloaded','other')
