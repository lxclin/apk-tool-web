from copy import deepcopy
from subprocess import CompletedProcess,TimeoutExpired
from threading import Event
from unittest.mock import Mock
from types import SimpleNamespace
from pathlib import Path
import pytest
from terminal_detection import recover_before_failure

PKG='com.example.late';UID='10077';SERIAL='device-test';PID='1738'
ARCHIVE={'status':'recording','uid':UID,'device_serial':SERIAL,'had_interruptions':False,'gaps':[]}
OLD={'ok':False,'code':'AGGREGATION_RESULT_INCOMPLETE','message':'incomplete',
     'fields':{'ok':True,'最终判断':'','_google_play_installs':5000,'_aggregation_detection_attempts':2}}


def line(text,pid=PID,stamp='11:02:12.918'):
    return f'10-27 {stamp} {pid:>5} 1797 I [ZG:I]  : ZGSDK.AutoDetector: {text}'


def report(*,attribution='Adjust',pid=PID,package=PKG):
    return [line(text,pid) for text in ['开始聚合平台检测...', '=== 综合检测结果 ===',
        '最终判断: MAX聚合（强关系证据确认）','=== 详细检测结果 ===','包名: '+package,
        '初始页面Activity: com.example.MainActivity','应用类型: Unity','AppLovin:',
        '  SDK Key: example-sdk-key','  激励视频聚合id: [498485255e5d98a5]',
        '  插屏聚合id: [3e16d64c48ae8718]','归因平台: '+attribution,'日志分析:',
        '  AppLovin MAX: 56 次匹配']]


def run_for(*,owners=None,pids=PID,timeout=False):
    calls=[]
    def run(cmd,**kw):
        calls.append(cmd);assert cmd[:3]==['adb','-s',SERIAL];assert kw['timeout']<=1.5
        if timeout:raise TimeoutExpired(cmd,1.5)
        out=(owners if owners is not None else f'package:{PKG} uid:{UID}') if '--uid' in cmd else pids
        return CompletedProcess(cmd,0,out.encode(),'')
    return run,calls


def recover(lines=None,*,detection=None,archive=None,**opts):
    runner,calls=run_for(**opts)
    result=recover_before_failure(detection or deepcopy(OLD),report() if lines is None else lines,
        package=PKG,uid=UID,serial=SERIAL,archive=archive or ARCHIVE,runner=runner)
    return result,calls


@pytest.mark.parametrize('marker', ['开始聚合平台检测', '开始自动化聚合平台检测'])
def test_complete_current_process_report_replaces_stale_failure_not_replay_success(marker):
    old=deepcopy(OLD)
    logs = report()
    logs[0] = line(marker + '...')
    result,calls=recover(logs,detection=old)
    assert result['ok'] and result['code']=='AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE'
    assert result['fields']['插屏聚合id']=='3e16d64c48ae8718'
    assert result['fields']['_google_play_installs']==5000
    assert result['fields']['_aggregation_detection_attempts']==2
    assert result['fields']['_prewrite_detection_recovered']['pid']==PID
    assert old==OLD and len(calls)==2
    assert 'REPLAY_SUCCESS' not in result['code']


def current_native_max_logs():
    native = lambda body: line(body).replace('[ZG:I]  : ZGSDK.AutoDetector: ', 'AppLovinSdk: ')
    return [
        line('开始聚合平台检测...'),
        native('Mediation Provider: max'),
        native('SDK Key: ' + 'Ab1_' * 21 + 'Xy'),
        line('最终判断: 未检测到主要聚合平台'),
        line('包名: ' + PKG), line('初始页面Activity: com.example.MainActivity'),
        line('归因平台: Adjust'), line('日志分析:'),
        native('[MaxInterstitialAd] MaxAdListener.onAdLoaded(ad=MediatedAd{adUnitId=3e16d64c48ae8718, format=INTER, networkName=Network}), listener=unity'),
        native('[MaxRewardedAd] MaxAdListener.onAdLoaded(ad=MediatedAd{adUnitId=498485255e5d98a5, format=REWARDED, networkName=Network}), listener=unity'),
    ]


@pytest.mark.parametrize('change', ['none', 'no_provider', 'echo', 'wrong_format', 'other_pid', 'competing'])
def test_current_native_max_does_not_need_a_historical_max_report(change):
    logs = current_native_max_logs()
    if change == 'no_provider': del logs[1]
    if change == 'echo': logs[1] = logs[1].replace('AppLovinSdk:', 'Unity: AppLovinSdk:')
    if change == 'wrong_format': logs[-1] = logs[-1].replace('format=REWARDED', 'format=INTER')
    if change == 'other_pid': logs[-1] = logs[-1].replace(PID, '9999')
    if change == 'competing': logs += [logs[1].replace('Provider: max', 'Provider: admob')]

    result, _ = recover(logs)

    if change != 'none':
        assert result is None
        return
    assert result['ok']
    assert result['fields']['广告ID识别来源'] == 'max_current_native_loads'
    assert result['fields']['插屏聚合id'] == '3e16d64c48ae8718'
    assert result['fields']['激励视频聚合id'] == '498485255e5d98a5'
    assert result['code'] == 'AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE'


@pytest.mark.parametrize('live_pids', [PID, '9999'])
def test_extract_logcat_adopts_current_native_max_only_for_the_live_owner(monkeypatch, live_pids):
    from adb_pusher import extract_logcat_fields

    monkeypatch.setattr('adb_pusher.get_adb_path', lambda: 'adb')
    def read(cmd, **kwargs):
        if cmd[1] == 'logcat':
            value = '\n'.join(current_native_max_logs())
        elif 'pidof' in cmd:
            assert cmd[-1] == PKG
            value = live_pids
        else:
            assert cmd[-1] == UID
            value = f'package:{PKG} uid:{UID}'
        return CompletedProcess(cmd, 0, value, '')
    monkeypatch.setattr('adb_pusher.subprocess.run', read)
    fields = extract_logcat_fields(uid=UID, include_device_supplements=False)
    assert bool(fields.get('广告ID识别来源') == 'max_current_native_loads') == (live_pids == PID)


@pytest.mark.parametrize('changes',[{'status':'stopped'},{'status':'stream_ended'},
    {'had_interruptions':True},{'uid':'99999'},{'device_serial':'other-device'},
    {'gaps':[{'start':123}]}])
def test_unhealthy_or_wrong_archive_never_queries_device(changes):
    result,calls=recover(archive={**ARCHIVE,**changes})
    assert result is None and not calls


@pytest.mark.parametrize('code',['APP_CRASHED','APP_FOREGROUND_NOT_CONFIRMED',
    'NETWORK_BLOCKING_DIALOG','REPLAY_ENVIRONMENT_REVIEW','AUTOMATION_STOPPED','DETECTION_SDK_ENVIRONMENT_REVIEW'])
def test_new_report_cannot_override_runtime_or_user_decisions(code):
    result,calls=recover(detection={**OLD,'code':code})
    assert result is None and not calls


@pytest.mark.parametrize('flag',['_runtime_code','_detection_environment_review',
    '_foreground_review_required','_network_blocking_dialog'])
def test_protected_field_evidence_is_not_erased(flag):
    result,calls=recover(detection={**OLD,'fields':{**OLD['fields'],flag:True}})
    assert result is None and not calls


@pytest.mark.parametrize('opts',[{'owners':'package:com.other.app uid:'+UID},
    {'owners':f'package:{PKG} uid:{UID}\npackage:com.shared.app uid:{UID}'},
    {'pids':'9999'},{'pids':PID+' 9999'},{'timeout':True}])
def test_device_identity_must_still_match(opts):
    assert recover(**opts)[0] is None


def test_partial_foreign_and_previous_process_results_are_rejected():
    assert recover(report()[:3])[0] is None
    assert recover(report(package='com.other.app'))[0] is None
    assert recover(report()+[line('开始聚合平台检测...',pid='9999')])[0] is None
    assert recover(report(pid='9999'),pids=PID)[0] is None


def test_source_candidate_and_attribution_rules_are_reapplied():
    result,_=recover(report(attribution='AppsFlyer')+[line('Appsflyer SDK Key: currentLangCode')])
    assert not result['ok'] and result['code']=='AF_KEY_EMPTY'
    assert not result['fields'].get('af_key')
    result,_=recover(report(attribution='Singular'))
    assert not result['ok'] and result['code']=='UNSUPPORTED_ATTRIBUTION'


@pytest.mark.parametrize('scope', ['same', 'other_pid', 'other_package', 'unsupported_attribution', 'missing_source'])
@pytest.mark.parametrize('platform', ['AdMob', 'MAX'])
def test_log_only_empty_report_cannot_erase_same_process_cache_candidates(monkeypatch, scope, platform):
    latest = {'ok': True, '_autodetector_report_complete': True,
              '最终判断': platform+'聚合', '归因平台': 'Adjust',
              '初始Activity': 'com.example.MainActivity', '插屏聚合id': '', '激励视频聚合id': ''}
    if platform == 'MAX':
        latest['AppLovin SDK Key'] = 'example-sdk-key'
    if scope == 'unsupported_attribution':
        latest['归因平台'] = 'Singular'
    monkeypatch.setattr('adb_pusher.parse_autodetector_fields', lambda _: deepcopy(latest))
    old = deepcopy(OLD)
    old['fields'].update(最终判断=platform+'聚合', 插屏聚合id=('3e16d64c48ae8718' if platform == 'MAX' else 'ca-app-pub-2222333344445501/2000000001'),
        _admob_prefs_pending_validation=True, _admob_prefs_candidate=True,
        _max_prefs_pending_validation=platform == 'MAX',
        _detector_pid=PID if scope != 'other_pid' else '9999',
        广告ID来源详情={'插屏聚合id': {'package': PKG if scope != 'other_package' else 'com.other', 'platform': platform.lower()}})
    before = deepcopy(old)
    if scope == 'missing_source':
        old['fields'].pop('广告ID来源详情')
        before = deepcopy(old)
    result, _ = recover([line('开始聚合平台检测...'), line('包名: '+PKG)], detection=old)
    if scope == 'same':
        assert result is None  # Caller retains the original pending candidate.
    else:
        assert result['code'] == ('UNSUPPORTED_ATTRIBUTION' if scope == 'unsupported_attribution' else 'AD_IDS_EMPTY')
        assert not result['fields'].get('插屏聚合id')
    assert old == before


def test_max_pending_candidates_do_not_override_new_valid_runtime_ids():
    old = deepcopy(OLD)
    old['fields'].update({'最终判断':'MAX聚合', '_detector_pid':PID,
        '_max_prefs_pending_validation':True, '插屏聚合id':'a123456789abcdef',
        '广告ID来源详情':{'插屏聚合id':{'package':PKG, 'platform':'max'}}})
    result, _ = recover(report(), detection=old)
    assert result['ok']
    assert result['fields']['插屏聚合id'] == '3e16d64c48ae8718'
    assert not result['fields'].get('_max_prefs_pending_validation')


def test_cancellation_wins_even_after_reads():
    stopped=Event();run,calls=run_for()
    def stop_after_read(*a,**k):
        r=run(*a,**k)
        if len(calls)==2:stopped.set()
        return r
    assert recover_before_failure(OLD,report(),package=PKG,uid=UID,serial=SERIAL,
        archive=ARCHIVE,runner=stop_after_read,stopped=stopped.is_set) is None


def incomplete_round(lines):
    from adb_pusher import parse_autodetector_fields
    from automation_timing import detection_review
    fields = parse_autodetector_fields(lines)
    fields['_runtime_code'] = 'DETECTION_REPORT_INCOMPLETE'
    return detection_review(fields, 'DETECTION_REPORT_INCOMPLETE', '报告尚未完成')


def test_timeout_recovery_accepts_a_complete_report_only_from_the_same_round():
    first = [line('开始自动化聚合平台检测...', stamp='11:02:01.000'),
             line('执行动态运行时检测...', stamp='11:02:11.100')]
    incomplete = incomplete_round(first)
    assert recover(first, detection=incomplete)[0] is None
    recovered, _ = recover(first + report()[1:], detection=incomplete)
    assert recovered['ok']
    proof = recovered['fields']['_prewrite_detection_recovered']
    assert proof['round_started_at'] == '10-27 11:02:01.000'
    assert '_runtime_code' not in recovered['fields']
    assert recover(first + report(), detection=incomplete) == (None, [])
    assert recover(first + report(pid='9999'), detection=incomplete) == (None, [])
    assert recover(first + report(package='com.other.app')[1:], detection=incomplete) == (None, [])
    incomplete['fields']['_runtime_code'] = 'APP_CRASHED'
    assert recover(first + report()[1:], detection=incomplete) == (None, [])


@pytest.mark.parametrize('same_round', [True, False])
def test_gui_final_review_revalidates_late_report_through_device_supplements(monkeypatch, same_round):
    from adb_pusher import parse_autodetector_fields
    from gui import APKToolApp
    import terminal_detection as terminal

    first = [line('开始自动化聚合平台检测...', stamp='11:02:01.000'),
             line('执行动态运行时检测...', stamp='11:02:11.100')]
    logs = first + report()[1:]
    app = object.__new__(APKToolApp)
    app._cached_uid = UID
    app._automation_context_version = 1
    app._automation_stop_event = Event()
    app._automation_current_package_name = lambda: PKG
    app._automation_raw_log_archive = SimpleNamespace(package=PKG, uid=UID, device_serial=SERIAL,
        snapshot=lambda: ARCHIVE, detection_lines=lambda: logs)
    checked = parse_autodetector_fields(logs if same_round else report())
    app._automation_extract_logcat_fields = Mock(return_value=checked)
    app._automation_apply_manifest_attribution_fallback_sync = Mock(side_effect=lambda result: result)
    app._automation_report_event = Mock()
    app._safe_after = Mock()
    app._automation_log = Mock()
    runner, _ = run_for()
    recover_from_archive = terminal.recover_before_failure
    confirm_process = terminal.confirm_detection_process
    monkeypatch.setattr(terminal, 'recover_before_failure',
        lambda *args, **kwargs: recover_from_archive(*args, **kwargs, runner=runner))
    monkeypatch.setattr(terminal, 'confirm_detection_process',
        lambda *args, **kwargs: confirm_process(*args, **kwargs, runner=runner))
    monkeypatch.setattr('gui.get_adb_path', lambda: 'adb')

    result = app._automation_apply_suspected_white_package_rule_sync(incomplete_round(first))

    app._automation_extract_logcat_fields.assert_called_once_with(uid=UID, force_supplements=True)
    if same_round:
        assert result['ok'] and result['code'] == 'AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE'
        app._automation_report_event.assert_called_once()
    else:
        assert result['code'] == 'DETECTION_REPORT_INCOMPLETE'
        app._automation_report_event.assert_not_called()


def test_gui_consumes_current_archive_once_without_adb_log_poll_or_replay(monkeypatch):
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._cached_uid=UID;a._automation_context_version=1
    a._automation_stop_event=Event();a._automation_current_package_name=lambda:PKG
    recorder=SimpleNamespace(package=PKG,uid=UID,device_serial=SERIAL,
        snapshot=Mock(return_value=ARCHIVE),detection_lines=Mock(return_value=report()))
    a._automation_raw_log_archive=recorder;a._automation_report_event=Mock()
    a._safe_after=lambda ms,fn,*args:fn(*args);a._automation_log=Mock()
    a._automation_apply_manifest_attribution_fallback_sync=lambda result:result
    run,calls=run_for();monkeypatch.setattr('terminal_detection.subprocess.run',run)
    # Default runner binding is explicit in the GUI adapter below, while this
    # patch replaces the shared subprocess function in helpers that opt in.
    import terminal_detection as t
    original=t.recover_before_failure
    monkeypatch.setattr(t,'recover_before_failure',lambda *args,**kw:original(*args,**kw,runner=run))
    monkeypatch.setattr('gui.get_adb_path',lambda:'adb')
    result=a._automation_recheck_before_failure_sync(deepcopy(OLD))
    assert result['ok']
    recorder.detection_lines.assert_called_once()
    assert all('logcat' not in cmd for cmd in calls)
    a._automation_report_event.assert_called_once()


@pytest.mark.parametrize('installs_ok',[True,False])
def test_late_result_arriving_during_postchecks_wins_before_failure_write(monkeypatch,installs_ok):
    from gui import APKToolApp
    import terminal_detection as t
    a=object.__new__(APKToolApp)
    a._cached_uid=UID;a._automation_context_version=7;a._automation_report_path='current-report'
    a._automation_stop_event=Event();a._automation_archive_start_error=None
    a._automation_current_package_name=lambda:PKG
    a._safe_after=lambda ms,fn,*args:fn(*args);a._automation_log=Mock()
    a._automation_report_event=Mock();a.proxy_url_var=Mock();a.proxy_url_var.get.return_value=''
    collected=[]
    a._automation_raw_log_archive=SimpleNamespace(package=PKG,uid=UID,device_serial=SERIAL,
        snapshot=lambda:ARCHIVE,detection_lines=lambda:list(collected))
    a._automation_apply_manifest_attribution_fallback_sync=lambda result:result
    monkeypatch.setattr('gui.get_adb_path',lambda:'adb')
    monkeypatch.setattr('gui.probe_foreground_state',lambda *a,**k:{'confirmed':True,'status':'target_foreground'})
    monkeypatch.setattr('gui.probe_network_dialog',lambda *a,**k:{'confirmed':False,'status':'not_found'})
    def finish_postcheck(*a,**k):
        # The report arrives after the old failure was decided, while final
        # UI/download checks run, exactly as today's archived case did.
        collected.extend(report())
        return {'ok':installs_ok,'installs':5000,'display':'5K+','code':'GOOGLE_PLAY_INSTALLS_QUERY_FAILED'}
    monkeypatch.setattr('gui.fetch_google_play_install_count',finish_postcheck)
    run,calls=run_for();original=t.recover_before_failure
    monkeypatch.setattr(t,'recover_before_failure',lambda *args,**kw:original(*args,**kw,runner=run))
    result=a._automation_apply_suspected_white_package_rule_sync(deepcopy(OLD))
    assert result['ok'] and result['code']=='AGGREGATION_DETECTED_BEFORE_FAILURE_WRITE'
    assert result['fields']['最终判断'].startswith('MAX')
    assert len(calls)==2
    assert not result['fields'].get('_foreground_review_required')
