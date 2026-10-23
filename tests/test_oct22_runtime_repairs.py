"""Regressions from the October 21/22 archived runs; no device/network writes."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import threading
import re

import pytest

from automation_report import AutomationReportStore
from foreground_state import probe_foreground_state, apply_foreground_review
from apkpure_recovery import download_and_install_third_party
from workflow_engine import resolve_download_outcome
from automation_deferred_retry import should_defer_automation_failure


def focus(package='com.example.game'):
    return f'mCurrentFocus=Window{{123 u0 {package}/.Main}}'.encode()


@pytest.mark.parametrize('windows', [
    [focus('com.other'), focus(), focus()],
    [focus(), b'', focus(), focus()],
])
def test_transient_foreground_requires_two_fresh_stable_samples(windows):
    calls=[]; it=iter(windows)
    def run(args, **kwargs):
        calls.append(args)
        raw=next(it) if 'window' in args else b'123' if 'pidof' in args else b''
        return SimpleNamespace(returncode=0, stdout=raw)
    r=probe_foreground_state('adb','com.example.game',runner=run,sleep=lambda _:None)
    assert r['confirmed'] and len(r['samples'])==len(windows)
    assert all('pidof' in c or 'dumpsys' in c for c in calls)


def test_repeated_foreign_focus_does_not_gain_extra_samples():
    run=Mock(return_value=SimpleNamespace(returncode=0,stdout=focus('com.other')))
    r=probe_foreground_state('adb','com.example.game',runner=run,sleep=lambda _:None)
    assert not r['confirmed'] and len(r['samples'])==2


def test_finished_report_rejects_foreign_timing_and_second_finish(tmp_path):
    st=AutomationReportStore(str(tmp_path));p=st.begin_task(package_name='com.example.game')
    final=st.finish(p,status='success',result_code='OK');raw=Path(p).read_bytes()
    st.add_event(p,'operation_timing',data={'fields':{'wrong':'package'}})
    assert Path(p).read_bytes()==raw
    st.finish(p,status='failed',result_code='WRONG')
    assert Path(p).read_bytes()==raw
    st.add_event(p,'process_cleanup',data={'attempts':1})
    st.add_event(p,'retry_queued')
    now=st.load(p)
    assert now['updated_at']==final['updated_at'] and now['finished_at']==final['finished_at']
    assert now['result_code']=='OK' and now['events'][-2]['stage']=='process_cleanup'


def app():
    from gui import APKToolApp
    a=object.__new__(APKToolApp)
    a._automation_current_package_name=lambda:'com.example.game'
    a._automation_report_path='run.json';a._automation_launch_started_at=123
    a._automation_stop_event=threading.Event();a._automation_raw_log_archive=None
    a._automation_launch_attempts=[];a._automation_launch_diagnostic_cache=None
    a._automation_report_event=Mock()
    return a


@pytest.mark.parametrize('pid,expected', [('42','APP_CRASHED'),('99','APP_FOREGROUND_NOT_CONFIRMED')])
def test_crash_of_current_pid_beats_foreground_even_if_pidof_still_running(pid,expected):
    a=app();d=apply_foreground_review({'fields':{'插屏聚合id':'keep'}},{'status':'other_foreground'})
    details={'status':'collected','time_verified':True,'process_state':'running','pids':[42],
             'reason':'进程仍存在','crash_evidence':{'crashed':True,'pid':pid,'reason':'线程资源不足','summary':'OutOfMemoryError: pthread_create failed'}}
    with patch('gui.collect_launch_failure_diagnostics',return_value=details),patch('gui.get_adb_path',return_value='adb'):
        r=a._automation_enrich_launch_failure_sync(d)
    assert r['code']==expected and r['fields']['插屏聚合id']=='keep'
    if expected=='APP_CRASHED':
        assert 'pthread_create' in r['message']
        assert '_foreground_review_required' not in r['fields']
        assert r['fields']['_runtime_code']=='APP_CRASHED'


def test_unverified_crash_cannot_replace_foreground():
    a=app();d=apply_foreground_review({'fields':{}},{'status':'focus_unavailable'})
    with patch('gui.collect_launch_failure_diagnostics',return_value={'time_verified':False,'process_state':'not_observed','crash_evidence':{'crashed':True}}),patch('gui.get_adb_path',return_value='adb'):
        assert a._automation_enrich_launch_failure_sync(d)['code']=='APP_FOREGROUND_NOT_CONFIRMED'


@pytest.mark.parametrize('reason',['NO_LAUNCHER','ACTIVITY_NOT_FOUND','PERMISSION_DENIED'])
def test_deterministic_entry_failures_review_without_deferred_retry(reason):
    a=app()
    with patch('gui.collect_launch_failure_diagnostics',return_value={'reason_code':reason,'reason':'入口不可用','status':'collected'}),patch('gui.get_adb_path',return_value='adb'):
        r=a._automation_enrich_launch_failure_sync({'ok':False,'code':'APP_LAUNCH_NOT_CONFIRMED','fields':{}})
    assert r['code']=='APP_LAUNCH_ENTRY_REVIEW'
    assert not should_defer_automation_failure(r['code'],0)
    from automation_timing import DETECTION_REVIEW_CODES
    assert r['code'] in DETECTION_REVIEW_CODES


@pytest.mark.parametrize('pure_code,expected',[('APKPURE_NOT_FOUND','THIRD_PARTY_NOT_FOUND'),('APKPURE_CHECK_FAILED','THIRD_PARTY_CHECK_FAILED')])
def test_disabled_site_does_not_block_enabled_store_absence_but_tls_is_not_absence(pure_code,expected):
    combo=Mock()
    r=download_and_install_third_party('com.example.game',aptoide_installer=lambda *a,**k:{'ok':False,'code':'APTOIDE_NOT_FOUND'},
        apkpure_installer=lambda *a,**k:{'ok':False,'code':pure_code},apkcombo_installer=combo)
    assert r['code']==expected and r['providers_checked']==['aptoide','apkpure']
    assert 'apkcombo' in r['providers_disabled'];combo.assert_not_called()
    original={'install_result':r}
    assert resolve_download_outcome(original)==original
    final=resolve_download_outcome(original,play_unavailable=True)
    if expected=='THIRD_PARTY_NOT_FOUND':
        assert final['code']=='ALL_NETWORK_NO_PACKAGE'
        assert '未检查渠道：APKCombo' in final['detail']
        assert 'APKPure、APKCombo 均确认无包' not in final['detail']
    else:assert final==original


def test_explicit_manual_apkcombo_still_available():
    combo=Mock(return_value={'ok':True})
    r=download_and_install_third_party('com.example.game',mode='apkcombo',apkcombo_installer=combo)
    assert r['ok'] and r['providers_disabled']=={};combo.assert_called_once()


def test_latest_internal_error_and_historical_nofill_are_distinguished():
    from ad_replay import build_replay_failure_comment
    msg=build_replay_failure_comment('com.example.game',{'code':'REPLAY_UNVERIFIED','interstitial':{
        'required':True,'displayed':False,'last_failure_code':'0','last_failure_platform':'admob',
        'last_failure_reason':'Internal error.','errors':['No Fill：本次请求无广告填充']}})
    assert '最近一次失败：admob code=0，Internal error.' in msg
    assert msg.index('最近一次失败')<msg.index('监听期间累计错误')<msg.index('No Fill')


def test_actual_phone_cleanhub_archive_confirms_same_pid_thread_exhaustion():
    from launch_diagnostics import scoped_system_records
    path=Path('automation_logs/2026-10-21/152059_com.phone.cleanhub_4e95ba98fd0b.logcat.log')
    if not path.exists():pytest.skip('local archive unavailable')
    rows=[]
    for line in path.read_text().splitlines():
        m=re.match(r'(10-21 \d\d:\d\d:\d\d\.\d+)\s+(\d+)\s+(\d+)\s+([VDIWEFA])\s+([^:]+):\s?(.*)',line)
        if m:
            ts=datetime.strptime('2026-'+m[1],'%Y-%m-%d %H:%M:%S.%f').timestamp()
            rows.append(f'{ts} {m[2]} {m[3]} {m[4]} {m[5]}: {m[6]}')
    low=datetime(2026,10,21,15,21,24).timestamp()
    _,crash=scoped_system_records('\n'.join(rows),'com.phone.cleanhub',lower=low,upper=low+40,verified=True)
    assert crash['crashed'] and crash['pid']=='17335'
    assert crash['reason_code']=='THREAD_RESOURCE_EXHAUSTED'
