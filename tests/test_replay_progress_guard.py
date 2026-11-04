"""Bounded observation must preserve real displays and every safety failure."""
from datetime import datetime
import io
import json
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ad_replay import AdReplayEvaluator, ReplayExpectation, run_ad_replay_check, is_replay_diagnostic_line
from replay_progress_guard import SingleFormatProgressGuard
from replay_reporting import replay_progress_lines

LAUNCH = datetime(2026,10,30,11,0,0).timestamp()
INTER='0123456789ABCDEF012345678912';REWARD='ABCDEF0123456789ABCDEF012312'
EX=ReplayExpectation.from_values(INTER,REWARD,'TradPlus聚合')


def line(body,at=20,pid='1234',tag='[ZG:D]'):
    when=datetime.fromtimestamp(LAUNCH+at)
    return f'{when:%m-%d %H:%M:%S}.{when.microsecond//1000:03d} {pid} {pid} D {tag} : {body}'


def event(status,at=20,*,pid='1234',kind='interstitial',unit=INTER,platform='TRADPLUS',sid='one'):
    return line('ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
        'status':status,'platform':platform,'adType':kind,'adUnitId':unit,'session_id':sid}),at,pid)


def chain(at=10,**kw):
    return [(at+i,event(status,at+i,**kw)) for i,status in enumerate(
        ['load_start','load_success','display_start','display_success'])]


def error(at=60,pid='1234',retry=1):
    return line(f'ZGSDK.adClick: HTTP error, code=500,已失败{retry},30000 毫秒后将再次请求获取关闭坐标 java.io.IOException: HTTP error, code=500',at,pid)


def setup(ex=EX):
    now=[0.0]
    guard=SingleFormatProgressGuard(ex,LAUNCH,clock=lambda:now[0],wall_clock=lambda:LAUNCH+now[0])
    evaluator=AdReplayEvaluator(ex)
    def feed(rows):
        for at,text in rows:
            now[0]=at;guard.observe(text);evaluator.feed(text)
    return now,guard,evaluator,feed


def test_complete_display_and_never_requested_other_format_waits_180_seconds():
    now,g,e,feed=setup();feed(chain())
    now[0]=179.9;assert not g.candidate(e.states,now[0])
    now[0]=180;finding=g.candidate(e.states,now[0])
    assert finding['pid']=='1234' and finding['verified_format']=='interstitial'
    assert finding['unrequested_format']=='rewarded' and finding['reason']=='single_format_no_new_request'
    assert not e.states['rewarded'].displayed and not e.states['rewarded'].request_observed


def test_same_open_display_repeated_service_failures_have_separate_minimum():
    now,g,e,feed=setup();feed(chain()+[(at,error(at,retry=i+1)) for i,at in enumerate([60,95,125])])
    now[0]=149.9;assert not g.candidate(e.states,now[0])
    now[0]=150;assert g.candidate(e.states,now[0])['reason']=='repeated_close_service_errors'
    assert g.diagnostics()[0]['error_count']==3


@pytest.mark.parametrize('mode',['partial_chain','display_only','wrong_pid_error','old_error',
    'closed_before_error','same_error_repeated','errors_too_close','copied_error','untrusted_error_tag'])
def test_warnings_alone_or_unrelated_warnings_cannot_shorten_observation(mode):
    now,g,e,feed=setup()
    rows=chain()
    errors=[(at,error(at,retry=i+1)) for i,at in enumerate([60,95,125])]
    if mode=='partial_chain':rows=rows[1:]
    if mode=='display_only':rows=rows[-1:]
    if mode=='wrong_pid_error':errors=[(at,error(at,pid='2222')) for at,_ in errors]
    if mode=='old_error':errors=[(at,error(-1)) for at,_ in errors]
    if mode=='closed_before_error':rows+=[(30,event('closed',30))]
    if mode=='same_error_repeated':errors=[(60,error(60))]*3
    if mode=='errors_too_close':errors=[(at,error(at)) for at in [60,61,62]]
    if mode=='copied_error':errors=[(at,text.replace('ZGSDK.adClick:','ZGSDK.AutoMediaDetect: ZGSDK.adClick:')) for at,text in errors]
    if mode=='untrusted_error_tag':errors=[(at,text.replace('[ZG:D]','SomeSdk')) for at,text in errors]
    feed(rows+errors);now[0]=150
    assert not g.candidate(e.states,now[0])


@pytest.mark.parametrize('change',['wrong_unit','wrong_platform','split_session','wrong_tag','old_launch','future_stamp','subprocess'])
def test_invalid_display_chain_cannot_enable_early_success(change):
    now,g,e,feed=setup();rows=chain()
    if change=='wrong_unit':rows=chain(unit='other')
    if change=='wrong_platform':rows=chain(platform='MAX')
    if change=='split_session':rows[-1]=(13,event('display_success',13,sid='other'))
    if change=='wrong_tag':rows=[(at,text.replace('[ZG:D]','SomeSdk')) for at,text in rows]
    if change=='old_launch':rows=[(at,text.replace('11:00:','10:59:')) for at,text in rows]
    if change=='future_stamp':rows=[(at,text.replace('11:00:','11:01:')) for at,text in rows]
    if change=='subprocess':
        # Splitting one session between processes cannot build a chain.
        rows[-1]=(13,event('display_success',13,pid='2222'))
    feed(rows);now[0]=200
    assert not g.candidate(e.states,now[0])


@pytest.mark.parametrize('status',['load_start','load_success','load_failed','display_start','display_failed'])
def test_any_other_target_request_preserves_original_observation(status):
    now,g,e,feed=setup();feed(chain()+[(40,event(status,40,kind='reward',unit=REWARD,sid='reward-one'))])
    now[0]=200
    assert not g.candidate(e.states,now[0],has_in_flight=e.has_in_flight_attempt)


def test_visible_reward_entry_trigger_gets_a_fresh_observation_window():
    now,g,e,feed=setup();feed(chain());now[0]=165;g.entry_triggered()
    now[0]=180;assert not g.candidate(e.states,now[0])
    now[0]=285;assert g.candidate(e.states,now[0])


def test_no_shortening_for_single_required_format_or_untyped_platform():
    for ex in [ReplayExpectation.from_values(INTER,'','TradPlus'),ReplayExpectation.from_values(INTER,REWARD,'')]:
        now,g,e,feed=setup(ex);feed(chain());now[0]=300
        assert not g.candidate(e.states,now[0])


def test_warning_is_visible_without_turning_it_into_a_replay_verdict():
    now,g,e,feed=setup();feed(chain()+[(60,error())]);e.close_service_diagnostics=g.diagnostics()
    result=e.result()
    assert result['code']=='REPLAY_PENDING'
    assert is_replay_diagnostic_line(error(),EX)
    text='\n'.join(replay_progress_lines(result))
    assert 'HTTP 500' in text and INTER not in text
    from automation_diagnostics import replay_snapshot
    snap=replay_snapshot(result,round_number=1)
    assert snap['close_service_diagnostics'][0]['error_count']==1
    assert INTER not in json.dumps(snap) and 'session_id' not in json.dumps(snap)


class ScheduledQueue:
    def __init__(self,now,rows):self.now=now;self.rows=sorted(rows,key=lambda item:item[0])
    def get_nowait(self):
        if self.rows and self.rows[0][0]<=self.now[0]:return self.rows.pop(0)[1]
        raise queue.Empty()
    def get(self,timeout):
        end=self.now[0]+timeout
        if self.rows and self.rows[0][0]<=end:
            self.now[0]=max(self.now[0],self.rows[0][0]);return self.rows.pop(0)[1]
        self.now[0]=end;raise queue.Empty()
    def empty(self):return not self.rows or self.rows[0][0]>self.now[0]


def live(monkeypatch,rows,*,pid='1234',recovery=None,ended=False,cancel_at=None,watcher=None,timeout=300):
    import ad_replay as replay
    now=[0.0];q=ScheduledQueue(now,rows)
    proc=Mock(stdout=io.StringIO(''));proc.poll.return_value=0 if ended else None
    monitor=Mock();monitor.poll.return_value={'ok':True};monitor.observe_log_line.return_value=None
    monkeypatch.setattr(replay,'start_logcat_stream',lambda *a:proc)
    monkeypatch.setattr(replay,'stop_logcat_stream',stop:=Mock())
    monkeypatch.setattr(replay,'_start_logcat_reader',lambda *a:None)
    monkeypatch.setattr(replay.queue,'Queue',lambda:q)
    monkeypatch.setattr(replay,'PackageRuntimeMonitor',lambda *a,**kw:monitor)
    monkeypatch.setattr(replay,'force_stop_app',lambda *a:(True,'ok'))
    monkeypatch.setattr(replay.subprocess,'run',lambda *a,**kw:SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(replay,'get_adb_path',lambda:'adb')
    monkeypatch.setattr(replay,'main_process_pid',owner:=Mock(return_value=pid))
    monkeypatch.setattr(replay.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(replay.time,'time',lambda:LAUNCH+now[0])
    stopped=threading.Event()
    if cancel_at is not None:
        stopped.is_set=lambda:now[0]>=cancel_at
    result=run_ad_replay_check('com.example.target','10001',EX,timeout_seconds=timeout,
        trigger_rewarded_entry=recovery,stop_event=stopped,aggregation_change_detector=watcher)
    stop.assert_called_once_with(proc)
    return result,owner


def test_live_service_case_preserves_three_recovery_checks_and_ends_as_partial(monkeypatch):
    recovery=Mock(return_value={'triggered':False})
    result,owner=live(monkeypatch,chain()+[(at,error(at)) for at in [60,95,125]],recovery=recovery)
    assert result['code']=='AGGREGATION_REPLAY_PARTIAL_SUCCESS' and result['ok']
    assert 165<=result['elapsed_seconds']<170
    assert result['interstitial']['displayed'] and not result['rewarded']['request_observed']
    assert not result['rewarded']['displayed']
    assert result['early_single_format_no_progress']['current_main_pid_verified']
    recovery.assert_called();assert recovery.call_count==3
    owner.assert_called_once()


def test_live_no_error_case_ends_only_after_normal_minimum(monkeypatch):
    result,_=live(monkeypatch,chain())
    assert result['code']=='AGGREGATION_REPLAY_PARTIAL_SUCCESS' and result['elapsed_seconds']==180


def test_late_other_request_disables_early_exit_and_can_still_succeed(monkeypatch):
    result,owner=live(monkeypatch,chain()+chain(175,kind='reward',unit=REWARD,sid='reward-one'))
    assert result['code']=='AGGREGATION_REPLAY_SUCCESS'
    assert result['rewarded']['displayed'] and 'early_single_format_no_progress' not in result
    owner.assert_not_called()


def test_old_process_or_platform_watcher_never_shortens_replay(monkeypatch):
    result,owner=live(monkeypatch,chain(),pid='other')
    assert result['code']=='REPLAY_NOT_TRIGGERED' and result['elapsed_seconds']==300
    assert 'early_single_format_no_progress' not in result and owner.call_count==3


def test_platform_watcher_is_not_bypassed(monkeypatch):
    result,owner=live(monkeypatch,chain(),watcher=lambda f:False)
    assert result['code']=='REPLAY_NOT_TRIGGERED' and result['elapsed_seconds']==300
    owner.assert_not_called()


def test_configured_short_deadline_is_not_extended_for_progress_probe(monkeypatch):
    result,owner=live(monkeypatch,chain(),timeout=180)
    assert result['elapsed_seconds']==180 and result['code']=='REPLAY_NOT_TRIGGERED'
    assert 'early_single_format_no_progress' not in result
    owner.assert_not_called()


def test_service_warning_does_not_add_pid_query_when_deadline_is_imminent(monkeypatch):
    result,owner=live(monkeypatch,chain()+[(at,error(at)) for at in [60,95,125]],timeout=151)
    assert result['elapsed_seconds']==151 and result['code']=='REPLAY_NOT_TRIGGERED'
    assert 'early_single_format_no_progress' not in result
    owner.assert_not_called()


def test_log_read_failure_after_display_is_not_promoted_to_partial_success(monkeypatch):
    from ad_replay import LogcatReadFailure
    result,_=live(monkeypatch,chain()+[(30,LogcatReadFailure('OSError'))])
    assert not result['ok'] and result['code']=='LOGCAT_READ_FAILED'
    assert 'early_single_format_no_progress' not in result


def test_progress_and_service_metadata_survive_gui_rotation_without_resubmit(monkeypatch):
    from tests.test_replay_environment_priority import app_for
    result,_=live(monkeypatch,chain()+[(at,error(at)) for at in [60,95,125]])
    app=app_for(result)
    final=app._automation_replay_with_id_rotation_sync()
    assert final['code']=='AGGREGATION_REPLAY_PARTIAL_SUCCESS' and final['ok']
    assert final['early_single_format_no_progress']==result['early_single_format_no_progress']
    assert final['close_service_diagnostics']==result['close_service_diagnostics']
    app._automation_replay_sync.assert_called_once()
    app._automation_submit_backend_sync.assert_not_called()


@pytest.mark.parametrize('kind',['cancel','reader_ended'])
def test_transport_end_or_cancellation_remains_failure_after_display(monkeypatch,kind):
    result,_=live(monkeypatch,chain()+([(30,None)] if kind=='reader_ended' else []),
        ended=kind=='reader_ended',cancel_at=160 if kind=='cancel' else None)
    assert not result['ok'] and result['code']==('REPLAY_CANCELLED' if kind=='cancel' else 'LOGCAT_ENDED')
    assert 'early_single_format_no_progress' not in result
