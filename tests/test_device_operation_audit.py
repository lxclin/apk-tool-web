import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import device_operation_audit as audit

PACKAGE='com.example.game'
SERIAL='device-a'


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(audit,'ROOT',tmp_path)
    return tmp_path


def rows(directory):
    return [json.loads(line) for p in directory.glob('operations-*.jsonl') for line in p.read_text().splitlines()]


@pytest.mark.parametrize('args,action',[
    (['am','force-stop',PACKAGE],'force_stop'),
    (['pm','clear',PACKAGE],'clear_data'),
    (['monkey','-p',PACKAGE,'-c','android.intent.category.LAUNCHER','1'],'launch'),
    (['am','start','-W','-n',PACKAGE+'/.Main'],'launch'),
])
def test_supported_commands_log_source_device_and_outcome(journal,args,action):
    runner=Mock(return_value=SimpleNamespace(returncode=0,stdout='Success',stderr=''))
    command=['/safe/adb','-s',SERIAL,'shell',*args]
    with audit.operation_context('gui.manual_action','用户按钮操作','local-report.json'):
        result=audit.run_audited(command,runner=runner,timeout=8)
    assert result.returncode==0
    runner.assert_called_once_with(command,timeout=8)
    a,b=rows(journal)
    assert a['event']=='requested' and b['event']=='finished' and a['id']==b['id']
    assert a['source']=='gui.manual_action' and a['reason']=='用户按钮操作'
    assert a['package']==PACKAGE and a['serial']==SERIAL and a['action']==action
    assert b['returncode']==0 and b['effect_verified'] is False
    assert a['report']=='local-report.json'


@pytest.mark.parametrize('command',[
    ['adb','shell','cat','/private/config.json'],
    ['adb','logcat','-d'],['adb','shell','pm','list','packages'],
    ['adb','shell','echo','am force-stop '+PACKAGE],
    ['adb','shell','am','force-stop',PACKAGE+'.evil;rm'],
    ['sh','-c','echo token=SECRET && adb shell pm clear '+PACKAGE],
    ['sh','-c','adb shell am force-stop '+PACKAGE+' && adb shell pm clear com.other.game'],
    ['sh','-c','adb shell am force-stop '+PACKAGE+'; adb shell pm clear '+PACKAGE],
])
def test_readonly_arbitrary_scripts_and_invalid_packages_do_not_probe_or_log(journal,command):
    resolver=Mock(side_effect=AssertionError('no device query'))
    ticket=audit.CommandAudit(command,resolver=resolver)
    ticket.finish(0)
    assert ticket.command==command and not ticket.rows and not rows(journal)


def test_legacy_clear_pair_is_pinned_and_not_overclaimed(journal):
    command=['sh','-c',f'/safe/adb shell am force-stop {PACKAGE} && /safe/adb shell pm clear {PACKAGE}']
    ticket=audit.CommandAudit(command,resolver=lambda cmd:SERIAL,source='gui.manual_clear_data')
    assert ticket.command[2].count('-s device-a')==2
    ticket.finish(1,host_command_pid=42)
    saved=rows(journal)
    assert [r['action'] for r in saved if r['event']=='requested']==['force_stop','clear_data']
    assert all(r['command_scope']=='compound' for r in saved)
    assert all(r.get('returncode')==1 for r in saved if r['event']=='finished')
    assert not audit.recent_stop_match(PACKAGE,SERIAL,saved[0]['at_unix']+.1,not_before=0)


def test_resolve_once_then_execute_on_same_device_without_logging_raw_args(journal):
    command=['/safe/adb','shell','am','start','-n',PACKAGE+'/.Main','--es','token','SECRET']
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0,stdout=SERIAL if args[-1]=='get-serialno' else '',stderr='')
    audit.run_audited(command,runner=run,source='test.launch',timeout=5)
    assert len(calls)==2 and calls[0]==['/safe/adb','get-serialno']
    assert calls[1][:3]==['/safe/adb','-s',SERIAL]
    assert calls[1][-1]=='SECRET'
    assert 'SECRET' not in json.dumps(rows(journal)) and 'token' not in json.dumps(rows(journal))


def test_ambiguous_device_keeps_identity_unknown_and_cannot_match(journal):
    ticket=audit.CommandAudit(['adb','shell','am','force-stop',PACKAGE],resolver=lambda _: 'unknown')
    ticket.finish(0)
    assert all(r['serial']=='' for r in rows(journal))
    assert not audit.recent_stop_match(PACKAGE,'',rows(journal)[0]['at_unix'],not_before=0)


def test_exception_records_attempt_not_success_and_reraises(journal):
    command=['adb','-s',SERIAL,'shell','pm','clear',PACKAGE]
    with pytest.raises(subprocess.TimeoutExpired):
        audit.run_audited(command,runner=Mock(side_effect=subprocess.TimeoutExpired(command,1)))
    assert rows(journal)[1]['returncode'] is None
    assert rows(journal)[1]['error_type']=='TimeoutExpired'


def test_context_is_restored_and_captured_before_worker_completion(journal):
    with audit.operation_context('manual','clear data'):
        first=audit.CommandAudit(['adb','-s',SERIAL,'shell','am','force-stop',PACKAGE])
    with audit.operation_context('automatic','replay'):
        second=audit.CommandAudit(['adb','-s',SERIAL,'shell','monkey','-p',PACKAGE,'1'])
    first.finish(0);second.finish(0);first.finish(0)
    saved=rows(journal)
    assert len(saved)==4
    assert [r['source'] for r in saved if r['event']=='finished']==['manual','automatic']


def test_journal_failure_does_not_abort_command(tmp_path):
    invalid=tmp_path/'file';invalid.write_text('not a directory')
    ticket=audit.CommandAudit(['adb','-s',SERIAL,'shell','am','force-stop',PACKAGE],directory=invalid)
    with pytest.warns(RuntimeWarning,match='审计未保存完整'):
        ticket.finish(0)
    assert ticket.audit_ok is False


def test_journal_rotation_and_old_file_retention(journal,monkeypatch):
    monkeypatch.setattr(audit,'MAX_BYTES',800)
    for i in range(8):
        ticket=audit.CommandAudit(['adb','-s',SERIAL,'shell','am','force-stop',PACKAGE]);ticket.finish(0)
    assert len(list(journal.glob('operations-*.jsonl')))==2
    assert all(p.stat().st_size<=800 for p in journal.glob('operations-*.jsonl'))


def finish_row(directory,*,id='one',action='force_stop',package=PACKAGE,serial=SERIAL,start=100,end=102,code=0):
    audit._append(directory,dict(id=id,event='finished',action=action,package=package,serial=serial,
        command_scope='single',at_unix=start,ended_at_unix=end,returncode=code,
        source='gui.manual_force_stop',reason='手动停止'))


def test_matching_is_time_association_only(journal):
    finish_row(journal)
    match=audit.recent_stop_match(PACKAGE,SERIAL,101,not_before=95)
    assert match['association']=='time_window_only' and match['source']=='gui.manual_force_stop'


@pytest.mark.parametrize('change',[
    {'serial':'device-b'},{'package':'com.other.game'},{'start':10,'end':11},
    {'code':1},{'start':90,'end':101},{'action':'launch'},
])
def test_stop_matching_rejects_other_device_package_old_failed_and_prelaunch(change,journal):
    finish_row(journal,**change)
    assert not audit.recent_stop_match(PACKAGE,SERIAL,101,not_before=95)


def test_concurrent_stops_or_later_launch_do_not_claim_unique_source(journal):
    finish_row(journal)
    finish_row(journal,id='two',start=100.5)
    assert not audit.recent_stop_match(PACKAGE,SERIAL,101,not_before=95)
    for f in journal.glob('*'):f.unlink()
    finish_row(journal)
    finish_row(journal,id='new-launch',action='launch',start=100.5)
    assert not audit.recent_stop_match(PACKAGE,SERIAL,101,not_before=95)


def test_stream_captures_manual_source_before_background_thread(journal,monkeypatch):
    import adb_pusher
    proc=SimpleNamespace(stdout=iter(['output\n']),pid=123,returncode=0,
                         poll=lambda:0,wait=lambda **kwargs:0)
    monkeypatch.setattr(adb_pusher.subprocess,'Popen',lambda *a,**k:proc)
    done=Mock()
    with audit.operation_context('gui.manual_force_stop','ADB按钮：强制停止'):
        thread=adb_pusher.run_stream(['adb','-s',SERIAL,'shell','am','force-stop',PACKAGE],Mock(),done)
    thread.join(timeout=2)
    done.assert_called_once_with(0)
    saved=rows(journal)
    assert len(saved)==2 and saved[-1]['source']=='gui.manual_force_stop'
    assert saved[-1]['host_command_pid']==123


def test_manual_data_clear_callback_captures_button_source_without_running_adb(journal,monkeypatch):
    import gui
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app.pkg_entry=SimpleNamespace(get=lambda:PACKAGE)
    monkeypatch.setattr(gui,'check_device',lambda:True)
    monkeypatch.setattr(gui,'build_clear_cache_cmd',lambda p:['sh','-c',f'adb -s {SERIAL} shell am force-stop {p} && adb -s {SERIAL} shell pm clear {p}'])
    def run(command,**kwargs):
        ticket=audit.CommandAudit(command);ticket.finish(0)
    app._run_command=run
    app._on_clear_cache()
    assert all(row['source']=='gui.manual_clear_data' for row in rows(journal))
    assert all('清除应用数据' in row['reason'] for row in rows(journal))


def test_missing_process_without_crash_is_no_longer_called_suspected_crash(monkeypatch):
    import adb_pusher
    monkeypatch.setattr(adb_pusher,'get_focused_anr_package',lambda:'')
    monkeypatch.setattr(adb_pusher,'_is_app_process_running',lambda p:False)
    monkeypatch.setattr(adb_pusher,'_read_crash_logcat',lambda:'')
    monitor=adb_pusher.PackageRuntimeMonitor(PACKAGE,missing_threshold=1)
    monitor.seen_running=True
    result=monitor.poll()
    assert result['code']=='APP_EXITED_DURING_AUTOMATION'
    assert '未取得明确崩溃证据' in result['message']
    assert '疑似闪退' not in result['message']


def test_display_history_remains_separate_from_later_no_fill():
    from automation_diagnostics import package_attempt_histories
    first={'package_name':PACKAGE,'device_serial':SERIAL,'report_id':'a','started_at':'2026-10-30T16:45:00+08:00',
        'result_code':'AGGREGATION_REPLAY_PARTIAL_SUCCESS','status':'success',
        'events':[{'stage':'replay_attempt','data':{'details':{'ok':True,'interstitial':{'displayed':True},'rewarded':{'displayed':False}}}}]}
    second={'package_name':PACKAGE,'device_serial':SERIAL,'report_id':'b','started_at':'2026-10-30T16:56:00+08:00',
        'result_code':'REPLAY_FAILED','status':'failed','events':[{'stage':'replay_attempt','data':{'details':{'ok':False,'interstitial':{'displayed':False,'last_failure_reason':'NO_FILL'}}}}]}
    histories=package_attempt_histories([first,second])
    history=histories[0]
    assert history['display_recorded_in_history']
    assert history['attempts'][0]['observed_display_formats']==['interstitial']
    assert history['attempts'][1]['observed_display_formats']==[]
    assert history['attempts'][1]['status']=='failed'
    assert second['status']=='failed' and first['status']=='success'


def test_successful_clear_pair_is_one_intent_not_two_competing_callers(journal):
    command=['sh','-c',f'adb -s {SERIAL} shell am force-stop {PACKAGE} && adb -s {SERIAL} shell pm clear {PACKAGE}']
    with audit.operation_context('gui.manual_clear_data','ADB按钮：清除应用数据并停止'):
        ticket=audit.CommandAudit(command)
    ticket.finish(0)
    at=ticket.rows[0]['at_unix']+.01
    match=audit.recent_stop_match(PACKAGE,SERIAL,at,not_before=at-1)
    assert match['source']=='gui.manual_clear_data' and match['action']=='force_stop'
    assert match['association']=='time_window_only'


def test_warning_as_error_cannot_replace_device_operation_result(tmp_path):
    import warnings
    invalid=tmp_path/'not-a-directory';invalid.write_text('x')
    ticket=audit.CommandAudit(['adb','-s',SERIAL,'shell','am','force-stop',PACKAGE],directory=invalid)
    with warnings.catch_warnings():
        warnings.simplefilter('error',RuntimeWarning)
        ticket.finish(0)
    assert ticket.finished and not ticket.audit_ok
