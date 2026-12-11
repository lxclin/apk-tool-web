from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from replay_setup_guard import MediationSetupEvidence, CODE, MESSAGE
from ad_replay import ReplayExpectation, build_replay_failure_comment, accept_single_format_replay, is_replay_diagnostic_line

LAUNCH=datetime(2026,10,30,18,5,8).timestamp()

def log(body,sec=11,*,pid='42',tag='[ZG:D]',level='D'):
    return f'10-30 18:05:{sec:06.3f} {pid} {pid} {level} {tag}: {body}'

def chain(pkg='com.demo',pid='42'):
    return [log(f"Test2 onApplicationCreated:x,config:AppConfig{{packageName='{pkg}', appId='app-id', taskUUID='mediation_test_snow'}}",tag='ZygoteHoleImpl',pid=pid),
            log('ZGSDK.scheduledAds: startTask',12,pid=pid),log('ZGSDK.scheduledAds: startShowAd',27,pid=pid),
            log('ZGSDK.scheduledAds: start task failed: adMediation = null',27.8,pid=pid,level='E')]

def observe(lines):
    now=[0];g=MediationSetupEvidence('com.demo',LAUNCH,clock=lambda:now[0])
    for text in lines:g.observe(text)
    return now,g

def test_owned_chain_waits_for_brief_recovery_and_keeps_failure_specific():
    now,g=observe(chain());assert not g.candidates({})
    now[0]=5;assert g.candidates({})['42']['pid']=='42'
    comment=build_replay_failure_comment('com.demo',dict(ok=False,code=CODE,message=MESSAGE,runtime={'summary':'adMediation = null','crashed':False}))
    assert 'REPLAY_ENVIRONMENT_REVIEW' in comment and 'adMediation = null' in comment
    assert '关键崩溃日志' not in comment
    assert is_replay_diagnostic_line(chain()[-1],ReplayExpectation.from_values('unit','','TopOn聚合'))

@pytest.mark.parametrize('mutation',['other-package','old','missing-owner','missing-start','missing-show','copied-owner','wrong-task','other-pid','not-error','quoted-error'])
def test_no_early_failure_from_unowned_or_incomplete_evidence(mutation):
    lines=chain()
    if mutation=='other-package':lines=chain('com.other')
    elif mutation=='old':lines=[s.replace('18:05','17:05') for s in lines]
    elif mutation=='missing-owner':lines=lines[1:]
    elif mutation=='missing-start':del lines[1]
    elif mutation=='missing-show':del lines[2]
    elif mutation=='copied-owner':lines[0]=lines[0].replace('ZygoteHoleImpl:','[ZG:D]: ZGSDK.AutoMediaDetect:')
    elif mutation=='wrong-task':lines[0]=lines[0].replace('mediation_test_snow','rec_window_test_snow')
    elif mutation=='other-pid':lines[-1]=lines[-1].replace('42 42','43 43')
    elif mutation=='not-error':lines[-1]=lines[-1].replace(' E ',' I ')
    else:lines[-1]=lines[-1].replace('ZGSDK.scheduledAds:','ZGSDK.AutoMediaDetect: quoted ZGSDK.scheduledAds:')
    now,g=observe(lines);now[0]=9;assert not g.candidates({})

@pytest.mark.parametrize('state',[{'ok':True},{'interstitial':{'displayed':True}},{'rewarded':{'request_observed':True}}])
def test_real_request_or_display_prevents_claim_no_request(state):
    now,g=observe(chain());now[0]=9;assert not g.candidates(state)

def test_same_process_new_scheduler_attempt_waits_for_new_evidence():
    now,g=observe(chain());now[0]=9;g.observe(log('ZGSDK.scheduledAds: startTask',30));assert not g.candidates({})

@pytest.mark.parametrize('main_pid',['42','43'])
def test_listener_verifies_current_main_pid_and_stops_without_rotating(monkeypatch,main_pid):
    import ad_replay
    ticks=[0]
    def mono():ticks[0]+=.2;return ticks[0]
    monkeypatch.setattr(ad_replay.time,'monotonic',mono)
    monkeypatch.setattr(ad_replay.time,'time',lambda:LAUNCH)
    monkeypatch.setattr(ad_replay,'REPLAY_LOG_QUEUE_POLL_SECONDS',0)
    monkeypatch.setattr(ad_replay,'force_stop_app',lambda _:(True,'ok'))
    proc=Mock();proc.poll.return_value=None
    monkeypatch.setattr(ad_replay,'start_logcat_stream',lambda *a:proc)
    stop=Mock();monkeypatch.setattr(ad_replay,'stop_logcat_stream',stop)
    def reader(_,q):
        for text in chain():q.put(text)
    monkeypatch.setattr(ad_replay,'_start_logcat_reader',reader)
    monkeypatch.setattr(ad_replay.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='',stderr=''))
    monitor=SimpleNamespace(reset=lambda *, launch_started_at:None,poll=lambda:{'ok':True},observe_log_line=lambda _:None)
    monkeypatch.setattr(ad_replay,'PackageRuntimeMonitor',lambda *a,**k:monitor)
    monkeypatch.setattr(ad_replay,'current_budget',lambda:None)
    pid=Mock(return_value=main_pid);monkeypatch.setattr(ad_replay,'main_process_pid',pid)
    result=ad_replay.run_ad_replay_check('com.demo','10001',ReplayExpectation.from_values('unit','','TopOn聚合'),timeout_seconds=60)
    if main_pid != '42':
        assert result['code'] != CODE and not result['ok']
        assert pid.call_count <= 3
        stop.assert_called_once()
        return
    assert result['code']==CODE and not result['ok'] and result['elapsed_seconds']<20
    assert result['runtime']['crashed'] is False
    assert accept_single_format_replay(result) is result
    pid.assert_called_once();stop.assert_called_once()
    from gui import REPLAY_ENVIRONMENT_FAILURE_CODES
    assert CODE in REPLAY_ENVIRONMENT_FAILURE_CODES

def test_unexpected_id_request_also_proves_object_exists():
    now,g=observe(chain());now[0]=9
    g.observe(log('ZGSDK.mediationEvent: mediation_call_status extra = {"status":"load_start","platform":"TOPON","adType":"interstitial","adUnitId":"other-id"}',29))
    assert not g.candidates({})


def test_duplicate_errors_do_not_extend_recovery_window():
    now,g=observe(chain());now[0]=4
    g.observe(log('ZGSDK.scheduledAds: start task failed: adMediation = null',29,level='E'))
    now[0]=5;assert '42' in g.candidates({})


def test_new_action_config_invalidates_prior_mediation_ownership():
    now,g=observe(chain());now[0]=8
    g.observe(chain()[0].replace('mediation_test_snow','test_snow').replace('11.000','30.000'))
    assert not g.candidates({})
