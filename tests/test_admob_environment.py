import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import threading

import pytest

import admob_environment as env
from ad_replay import ReplayExpectation, accept_single_format_replay, build_replay_failure_comment
from adb_pusher import _bound_device_serial

PKG='com.example.game';UID='10001';PID='9447';SERIAL='device1'
UNIT='ca-app-pub-7194939849036341/1832327464'
MODULE='/data/user_de/0/com.google.android.gms/app_chimera/m/0000008e/dl-AdsFdrDynamite.test.apk'


def line(text,pid=PID,tag='ChimeraApkLoader'):
    return f'10-19 14:52:56.782 {pid} 9971 E {tag}: {text}'


def event(**extra):
    data={'platform':'ADMOB','adType':'interstitial','adUnitId':UNIT,'status':'load_failed',
          'errorCode':0,'errorMessage':'Internal error.'}
    data.update(extra)
    return line('ZGSDK.mediationEvent: extra = '+json.dumps(data),tag='[ZG:D]')


def evidence(clock=lambda:10):
    obj=env.AdmobModuleEvidence(clock)
    obj.feed(line('ClassLoader referenced unknown path: '+MODULE,tag='System'))
    obj.feed(line('Failed to create module context.'))
    return obj


class Device:
    def __init__(self,previous=None):
        self.previous=previous;self.current=previous;self.calls=[];self.shared=False
        self.visible=False;self.permission_error=False;self.pid_alive=True;self.fail_restore=False
        self.active_package=PKG;self.active_task='mediation_test_snow'
    def __call__(self,cmd,**kwargs):
        self.calls.append(cmd)
        assert 0<kwargs['timeout']<=5
        if cmd[1:] == ['get-serialno']:
            return SimpleNamespace(returncode=0,stdout=SERIAL,stderr='')
        assert cmd[1:3]==['-s',SERIAL]
        args=cmd[3:];rc=0;err='';out=''
        if args[:5]==['shell','pm','list','packages','--uid']:
            out=f'package:{PKG} uid:{UID}\n'
            if self.shared:out+='package:com.other uid:10001\n'
        elif args[:2]==['shell','pidof']:out=PID if self.pid_alive else ''
        elif args[:2]==['shell','cat']:
            out=json.dumps({'data':[{'packageName':self.active_package,'taskUUID':self.active_task}]})
        elif args[:3]==['shell','dumpsys','platform_compat']:
            suffix=f'; packageOverrides={{{PKG}={self.current}}}; rawOverrides={{{PKG}={self.current}}}' if self.current else ''
            out=f'ChangeId({env.CHANGE}; name=APP_DATA_DIRECTORY_ISOLATION; enableSinceTargetSdk=30{suffix})'
        elif args[:4]==['shell','am','compat','disable']:self.current='false';out='Disabled'
        elif args[:3]==['shell','am','compat']:
            if self.fail_restore:raise OSError('disconnected')
            self.current={'reset':None,'enable':'true','disable':'false'}[args[3]];out='Restored'
        elif 'test' in args:
            if not self.visible:rc=1
        elif 'stat' in args:
            if args[-1].startswith('/proc/') and not self.visible:
                rc=1;err='Permission denied' if self.permission_error else 'No such file or directory'
            else:out='5822923'
        else:raise AssertionError(cmd)
        return SimpleNamespace(returncode=rc,stdout=out,stderr=err)


def baseline():
    return {'ok':False,'code':env.ISOLATION,'message':'environment',
            'admob_environment':{'confirmed':True,'device_serial':SERIAL}}


def trial(device,path,replay=None,**options):
    return env.optional_trial(baseline(),replay or (lambda:{'ok':False,'code':'REPLAY_TIMEOUT'}),
        enabled=True,adb='adb',package=PKG,uid=UID,journal=path,runner=device,**options)


def test_only_target_error_zero_and_same_process_module_evidence_qualify():
    expectation=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    assert evidence().candidate(event(),expectation)=={'pid':PID,'module_path':MODULE}
    fake=Device()
    diagnosed=env.diagnose('adb',PKG,UID,evidence().candidate(event(),expectation),runner=fake)
    assert diagnosed['confirmed'] and diagnosed['status']=='module_hidden_by_process_view'
    assert all('compat' not in call for call in fake.calls)


@pytest.mark.parametrize('change',[{'adUnitId':'other'},{'adType':'reward'},{'platform':'MAX'},
    {'status':'load_success'},{'errorCode':3},{'errorMessage':'Network error'}])
def test_ordinary_or_unrelated_failure_does_not_trigger_diagnosis(change):
    assert evidence().candidate(event(**change),ReplayExpectation.from_values(UNIT,'','AdMob聚合')) is None


def test_old_other_pid_and_copied_evidence_are_rejected():
    now=[0];e=evidence(lambda:now[0]);now[0]=env.MODULE_EVIDENCE_WINDOW+1
    ex=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    assert e.candidate(event(),ex) is None
    assert evidence().candidate(event().replace(PID,'7777'),ex) is None
    assert evidence().candidate(event().replace('ZGSDK.mediationEvent','ZGSDK.mDetector: ZGSDK.mediationEvent'),ex) is None
    empty=env.AdmobModuleEvidence();empty.feed(line('Internal error.'))
    assert empty.candidate(event(),ex) is None


def test_late_error_zero_in_same_process_still_confirms_isolation():
    now=[0];e=evidence(lambda:now[0]);now[0]=65
    ex=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    assert e.candidate(event(),ex)=={'pid':PID,'module_path':MODULE}


def test_module_failure_attribution_accepts_no_fill_without_arming_a_trial():
    now=[0];e=evidence(lambda:now[0]);now[0]=34
    ex=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    no_fill=event(errorCode=3,errorMessage='No fill.')
    assert e.candidate(no_fill,ex) is None
    e.feed(no_fill)
    finding=e.module_attribution(ex)
    assert finding['suspected_isolation'] and finding['trial_executed'] is False
    assert finding['pid']==PID and finding['module_path']==MODULE
    assert finding['target_failures'][0]['error_code']=='3'
    assert '未自动解除隔离' in finding['summary']


def test_attribution_requires_same_process_module_failure_and_target_unit():
    ex=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    no_fill=event(errorCode=3,errorMessage='No fill.')
    other_unit=event(errorCode=3,errorMessage='No fill.',adUnitId='ca-app-pub-1/2')
    no_module=env.AdmobModuleEvidence();no_module.feed(no_fill)
    assert no_module.module_attribution(ex) is None
    e=evidence();e.feed(other_unit)
    assert e.module_attribution(ex) is None
    e=evidence();e.feed(no_fill.replace(PID,'7777'))
    assert e.module_attribution(ex) is None
    level=evidence();level.feed(no_fill)
    assert level.module_attribution(ReplayExpectation.from_values(UNIT,'','LevelPlay聚合')) is None


def test_module_recovery_clears_attribution_evidence():
    e=evidence();ex=ReplayExpectation.from_values(UNIT,'','AdMob聚合')
    e.feed(event(errorCode=3,errorMessage='No fill.'))
    e.feed(event(status='display_success'))
    assert e.module_attribution(ex) is None
    assert e.candidate(event(),ex) is None


@pytest.mark.parametrize('mode',['visible','permission','dead','shared'])
def test_isolation_is_not_confirmed_from_ambiguous_or_unrelated_paths(mode):
    fake=Device()
    if mode=='visible':fake.visible=True
    if mode=='permission':fake.permission_error=True
    if mode=='dead':fake.pid_alive=False
    if mode=='shared':fake.shared=True
    result=env.diagnose('adb',PKG,UID,{'pid':PID,'module_path':MODULE},runner=fake)
    assert not result['confirmed']


@pytest.mark.parametrize('previous',[None,'true'])
def test_opt_in_retries_once_and_restores_exact_prior_override(previous,tmp_path):
    fake=Device(previous);path=tmp_path/'pending.json'
    def replay():
        assert fake.current=='false' and path.exists()
        assert _bound_device_serial.get()==SERIAL
        return {'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS','interstitial':{'displayed':True}}
    callback=Mock(side_effect=replay)
    result=trial(fake,path,callback)
    assert callback.call_count==1 and fake.current==previous and not path.exists()
    assert result['admob_compatibility']['restored']
    assert result['code']==env.VERIFIED and not result['ok']
    assert result['interstitial']['displayed']
    assert accept_single_format_replay(result) is result
    assert _bound_device_serial.get() is None
    assert 'REPLAY_ENVIRONMENT_REVIEW' in build_replay_failure_comment(PKG,result)


def test_disabled_or_unconfirmed_option_never_changes_device(tmp_path):
    fake=Mock(side_effect=AssertionError('device mutation'));replay=Mock()
    for enabled,base in [(False,baseline()),(True,{'code':env.LOAD_FAILED}),(True,{'code':'REPLAY_TIMEOUT'})]:
        result=env.optional_trial(base,replay,enabled=enabled,adb='adb',package=PKG,uid=UID,
                                  journal=tmp_path/'pending',runner=fake)
        assert result is base
    fake.assert_not_called();replay.assert_not_called()


def test_exception_and_cancellation_restore_state(tmp_path):
    fake=Device();path=tmp_path/'pending'
    def fail():raise ValueError('test failure')
    result=trial(fake,path,fail)
    assert fake.current is None and not path.exists() and result['admob_compatibility']['restored']
    stop=threading.Event();stop.set();device=Mock()
    result=env.optional_trial(baseline(),Mock(),enabled=True,adb='adb',package=PKG,uid=UID,
        journal=path,runner=device,stop_event=stop)
    device.assert_not_called()


def test_restoration_failure_keeps_journal_and_overrides_success(tmp_path):
    fake=Device();path=tmp_path/'pending'
    def replay():
        fake.fail_restore=True
        return {'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS','interstitial':{'displayed':True}}
    result=trial(fake,path,replay)
    assert result['code']==env.RESTORE_FAILED and result['ok'] is False
    assert path.exists() and not result['admob_compatibility']['restored']
    fake.fail_restore=False
    assert env.recover_pending('adb',path,runner=fake)
    assert fake.current is None and not path.exists()


def test_startup_recovery_preserves_prior_state_and_rejects_active_other_owner(tmp_path,monkeypatch):
    fake=Device('true');fake.current='false';path=tmp_path/'pending'
    record={'change':env.CHANGE,'serial':SERIAL,'package':PKG,'uid':UID,'previous':'true','owner_pid':999999}
    path.write_text(json.dumps(record))
    monkeypatch.setattr(env.os,'kill',lambda pid,sig:None)
    assert not env.recover_pending('adb',path,runner=fake)
    assert fake.current=='false' and path.exists()
    def missing(pid,sig):raise ProcessLookupError()
    monkeypatch.setattr(env.os,'kill',missing)
    assert env.recover_pending('adb',path,runner=fake)
    assert fake.current=='true' and not path.exists()


def test_corrupt_or_pending_journal_is_not_overwritten(tmp_path):
    fake=Device();path=tmp_path/'pending';path.write_text('corrupt')
    result=trial(fake,path)
    assert path.read_text()=='corrupt' and fake.current is None
    assert not env.recover_pending('adb',path,runner=fake)


def test_recovery_failure_never_redirects_to_another_device(tmp_path):
    path=tmp_path/'pending';path.write_text(json.dumps({'change':env.CHANGE,'serial':SERIAL,
        'package':PKG,'uid':UID,'previous':None,'owner_pid':os.getpid()}))
    commands=[]
    def offline(cmd,**kwargs):
        commands.append(cmd);raise OSError('device disconnected')
    assert not env.recover_pending('adb',path,runner=offline)
    assert commands and all(c[1:3]==['-s',SERIAL] for c in commands) and path.exists()


def test_bound_serial_applies_to_shared_adb_commands(monkeypatch):
    import adb_pusher
    monkeypatch.setattr(adb_pusher,'get_adb_path',lambda:'adb')
    run=Mock(return_value=SimpleNamespace(returncode=0,stdout='',stderr=''))
    monkeypatch.setattr(adb_pusher.subprocess,'run',run)
    with adb_pusher.bound_adb_serial(SERIAL):
        adb_pusher._run_adb(['shell','pidof',PKG])
        assert adb_pusher.build_open_app_cmd(PKG)[:3]==['adb','-s',SERIAL]
    assert run.call_args.args[0][:3]==['adb','-s',SERIAL]
    assert adb_pusher.build_open_app_cmd(PKG)[:2]==['adb','shell']


def test_replay_stops_promptly_with_precise_environment_code(monkeypatch):
    import io
    import ad_replay
    process=Mock();process.stdout=io.StringIO('\n'.join([
        line('ClassLoader referenced unknown path: '+MODULE,tag='System'),
        line('Failed to create module context.'),event()])+'\n')
    process.poll.return_value=None
    monkeypatch.setattr(ad_replay,'start_logcat_stream',lambda *a:process)
    monkeypatch.setattr(ad_replay,'stop_logcat_stream',Mock())
    monkeypatch.setattr(ad_replay,'force_stop_app',lambda *a:(True,'ok'))
    monkeypatch.setattr(ad_replay.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0, stdout='', stderr=''))
    monitor=Mock();monitor.poll.return_value={'ok':True};monitor.observe_log_line.return_value=None
    monkeypatch.setattr(ad_replay,'PackageRuntimeMonitor',lambda *a,**k:monitor)
    probe=Mock(return_value={'confirmed':True,'status':'module_hidden_by_process_view','device_serial':SERIAL})
    monkeypatch.setattr(ad_replay,'diagnose_admob_environment',probe)
    result=ad_replay.run_ad_replay_check(PKG,UID,ReplayExpectation.from_values(UNIT,'','AdMob聚合'),timeout_seconds=10)
    assert result['code']==env.ISOLATION and not result['ok']
    assert result['elapsed_seconds']<10
    probe.assert_called_once()
    assert 'REPLAY_ENVIRONMENT_REVIEW' in build_replay_failure_comment(PKG,result)


def test_no_fill_after_module_failure_is_attributed_not_diagnosed(monkeypatch):
    import io,ad_replay
    monkeypatch.setattr(ad_replay,'REPLAY_TERMINAL_FAILURE_GRACE_SECONDS',0)
    process=Mock();process.stdout=io.StringIO('\n'.join([
        line('ClassLoader referenced unknown path: '+MODULE,tag='System'),
        line('Failed to load code for module FileApk('+MODULE+')'),
        line('Failed to create module context.'),
        event(errorCode=3,errorMessage='No fill.')])+'\n')
    process.poll.return_value=None
    monkeypatch.setattr(ad_replay,'start_logcat_stream',lambda *a:process)
    monkeypatch.setattr(ad_replay,'stop_logcat_stream',Mock())
    monkeypatch.setattr(ad_replay,'force_stop_app',lambda *a:(True,'ok'))
    monkeypatch.setattr(ad_replay.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0,stdout='',stderr=''))
    monitor=Mock();monitor.poll.return_value={'ok':True};monitor.observe_log_line.return_value=None
    monkeypatch.setattr(ad_replay,'PackageRuntimeMonitor',lambda *a,**k:monitor)
    probe=Mock();monkeypatch.setattr(ad_replay,'diagnose_admob_environment',probe)
    result=ad_replay.run_ad_replay_check(PKG,UID,ReplayExpectation.from_values(UNIT,'','AdMob聚合'),timeout_seconds=300)
    assert result['code']=='REPLAY_TIMEOUT' and not result['ok']
    assert result['interstitial']['last_failure_code']=='3'
    attribution=result['admob_module_attribution']
    assert attribution['suspected_isolation'] and attribution['trial_executed'] is False
    assert attribution['pid']==PID and attribution['module_path']==MODULE
    assert probe.call_count==0
    comment=build_replay_failure_comment(PKG,result)
    assert 'AdMob 模块隔离疑似证据' in comment and '未自动解除隔离' in comment
    assert result['elapsed_seconds']<10


def test_restoration_failure_stops_batch_and_preserves_parameters():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_batch_active=True;app._automation_stop_event=threading.Event()
    app._automation_fields={'最终判断':'AdMob聚合','插屏聚合id':UNIT}
    app._automation_current_package_name=lambda:PKG
    app._automation_comment_review=Mock();app._automation_log=Mock()
    app._safe_after=lambda _,fn,*args:fn(*args)
    assert app._automation_handle_replay_environment({'code':env.RESTORE_FAILED,'message':'restore failed'})
    assert app._automation_stop_event.is_set()
    assert app._automation_fields['插屏聚合id']==UNIT
    assert app._automation_comment_review.call_args.args[0]=='REPLAY_ENVIRONMENT_REVIEW'


def test_successful_sdk_callback_clears_incidental_old_module_warnings():
    obj=evidence()
    obj.feed(event(status='load_success'))
    assert obj.candidate(event(),ReplayExpectation.from_values(UNIT,'','AdMob聚合')) is None


def test_asana_compat_review_does_not_become_business_success():
    from auto_asana.main import classify_precheck_workflow_stages
    state=classify_precheck_workflow_stages([{'resource_subtype':'comment_added',
        'text':'【APK Tool 自动化适配：ADMOB_COMPAT_VERIFIED_REVIEW】\n兼容回放确认展示，环境待复检'}])
    assert state.workflow_status=='回放环境待复检'
    assert state.final_business_status==''


def test_option_binds_only_to_selected_package():
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app.automation_package_var=Mock();app.automation_package_var.get.return_value=PKG
    app.admob_compatibility_var=Mock();app.admob_compatibility_var.get.return_value=True
    app._admob_compatibility_option_changed()
    assert app._admob_compatibility_package==PKG
    app.automation_package_var.get.return_value=''
    app._automation_set_status=Mock()
    app._admob_compatibility_option_changed()
    app.admob_compatibility_var.set.assert_called_with(False)
    assert app._admob_compatibility_package==''


def test_failed_compat_replay_is_review_not_another_id_rotation(tmp_path):
    result=trial(Device(),tmp_path/'pending',lambda:{'ok':False,'code':'REPLAY_TIMEOUT',
        'message':'No Fill','interstitial':{'displayed':False}})
    assert result['code']==env.UNVERIFIED
    assert result['admob_compatibility']['trial_code']=='REPLAY_TIMEOUT'
    assert result['admob_compatibility']['restored']
    assert accept_single_format_replay(result) is result


def test_external_change_is_preserved_and_reported_as_unconfirmed_restore(tmp_path):
    fake=Device();path=tmp_path/'pending'
    def changed():
        fake.current='true'
        return {'ok':False,'code':'REPLAY_TIMEOUT'}
    result=trial(fake,path,changed)
    assert result['code']==env.RESTORE_FAILED
    assert fake.current=='true' and path.exists()


def test_rejected_compat_switch_does_not_launch_replay(tmp_path):
    fake=Device();replay=Mock()
    def denied(cmd,**kwargs):
        if cmd[3:7]==['shell','am','compat','disable']:
            return SimpleNamespace(returncode=1,stdout='',stderr='not allowed')
        return fake(cmd,**kwargs)
    result=env.optional_trial(baseline(),replay,enabled=True,adb='adb',package=PKG,uid=UID,
        journal=tmp_path/'pending',runner=denied)
    replay.assert_not_called()
    assert result['admob_compatibility']['restored'] and fake.current is None


@pytest.mark.parametrize('change',['package','recording'])
def test_changed_phone_target_or_recording_blocks_mutation(tmp_path,change):
    fake=Device();replay=Mock()
    if change=='package':fake.active_package='com.other.game'
    else:fake.active_task='rec_window_test_snow'
    result=trial(fake,tmp_path/'pending',replay)
    replay.assert_not_called()
    assert fake.current is None and not (tmp_path/'pending').exists()
    assert not any('compat' in c for c in fake.calls)


@pytest.mark.parametrize('method',['_automation_handle_inferred_replay_failure_sync','_automation_handle_inferred_max_replay_failure_sync'])
def test_environment_failure_never_clears_provisional_backend_fields(method):
    from gui import APKToolApp
    app=object.__new__(APKToolApp)
    app._automation_fields={'最终判断':'AdMob聚合','插屏聚合id':UNIT,'_aggregation_type_inferred':True}
    original=dict(app._automation_fields)
    app._automation_clear_inferred_backend_sync=Mock()
    app._automation_handle_replay_environment=Mock(return_value=True)
    result=getattr(app,method)({'code':env.ISOLATION})
    assert result is False and app._automation_fields==original
    app._automation_clear_inferred_backend_sync.assert_not_called()
    app._automation_handle_replay_environment.assert_called_once()


def test_unresolved_journal_blocks_new_automation_without_device_commands(tmp_path,monkeypatch):
    from gui import APKToolApp
    monkeypatch.setattr('gui.app_data_dir',lambda:tmp_path)
    monkeypatch.setattr('gui.private_feature_enabled',lambda feature:True)
    (tmp_path/'admob_compatibility_pending.json').write_text('pending')
    app=object.__new__(APKToolApp)
    app._precheck_status=Mock();app._automation_status=Mock();app.automation_log_text=Mock()
    app._automation_log=Mock()
    assert app._automation_access_allowed() is False
    assert '恢复' in app._automation_status.config.call_args.kwargs['text']


def test_compatibility_lifecycle_only_announces_applied_after_verified_write(tmp_path):
    fake=Device(); states=[]
    def observe(stage, details):
        states.append(stage)
        if stage=='applied': assert fake.current=='false'
        if stage=='restored': assert fake.current is None
    result=trial(fake,tmp_path/'pending',on_state=observe)
    assert states==['checking','applied','restoring','restored']
    assert result['admob_compatibility']['restored']


def test_ui_state_callback_failure_cannot_prevent_restoration(tmp_path):
    fake=Device()
    def broken(stage, details): raise RuntimeError('UI unavailable')
    result=trial(fake,tmp_path/'pending',on_state=broken)
    assert fake.current is None and result['admob_compatibility']['restored']


def test_no_isolation_confirmation_reports_skipped_without_device_write(tmp_path):
    fake=Mock();states=[];replay=Mock()
    base={'ok':False,'code':'REPLAY_TIMEOUT'}
    result=env.optional_trial(base,replay,enabled=True,adb='adb',package=PKG,uid=UID,
        journal=tmp_path/'pending',runner=fake,on_state=lambda stage, details:states.append((stage,details)))
    assert result is base and states[0][0]=='skipped'
    assert states[0][1]['baseline_code']=='REPLAY_TIMEOUT'
    fake.assert_not_called();replay.assert_not_called()


def test_restore_failure_is_visible_and_keeps_recovery_record(tmp_path):
    fake=Device();path=tmp_path/'pending';states=[]
    def replay(): fake.fail_restore=True;return {'ok':False,'code':'REPLAY_TIMEOUT'}
    result=trial(fake,path,replay,on_state=lambda stage, details:states.append(stage))
    assert states[-1]=='restore_failed' and path.exists() and result['code']==env.RESTORE_FAILED
    fake.fail_restore=False
    assert env.recover_pending('adb',path,runner=fake)


def test_checkbox_authorization_text_is_distinct_from_applied_state():
    armed=env.format_compatibility_state('armed')
    applied=env.format_compatibility_state('applied')
    assert '尚未执行' in armed and 'ADB' in armed
    assert '已回读确认' in applied and '临时解除隔离' in applied
    assert '已恢复' in env.format_compatibility_state('restored',{'verified_formats':['interstitial']})
    assert '未确认展示' in env.format_compatibility_state('restored')


def test_compatibility_success_has_distinct_scope_and_verified_restoration(tmp_path):
    states=[]
    result=trial(Device(),tmp_path/'pending',lambda:{'ok':True,'code':'AGGREGATION_REPLAY_SUCCESS',
        'interstitial':{'required':True,'displayed':True},
        'rewarded':{'required':True,'displayed':True}},on_state=lambda stage,details:states.append((stage,details)))
    assert result['code']==env.VERIFIED and not result['ok']
    assert result['compatibility_success'] and not result['normal_environment_verified']
    assert result['replay_environment']=='single_package_compatibility'
    stage,details=states[-1]
    text=env.format_compatibility_state(stage,details)
    assert '已恢复' in text and '兼容环境回放成功' in text
    assert '插屏' in text and '激励视频' in text and '尚未验证通过' in text
    comment=build_replay_failure_comment(PKG,result)
    assert '兼容环境展示成功' in comment and '：回放成功' not in comment


def test_partial_compatibility_display_is_not_complete_success(tmp_path):
    result=trial(Device(),tmp_path/'pending',lambda:{'ok':False,'code':'REPLAY_TIMEOUT',
        'interstitial':{'required':True,'displayed':True},
        'rewarded':{'required':True,'displayed':False}})
    assert result['code']==env.VERIFIED and result['compatibility_success'] is False
    assert '部分广告已展示' in result['message']
    assert '仅确认' in env.format_compatibility_state('restored',result['admob_compatibility'])


def test_configuration_drift_during_compat_trial_is_preserved_and_restored(tmp_path):
    outcome={'ok':False,'code':'REPLAY_CONFIGURATION_CHANGED','message':'changed',
             'configuration_mismatch':[{'requested_id':'new'}]}
    result=trial(Device(),tmp_path/'pending',lambda:outcome)
    assert result['configuration_mismatch']==outcome['configuration_mismatch']
    assert result['admob_compatibility']['restored']
    assert not result.get('compatibility_success')


def test_config_drift_keeps_observed_display_without_claiming_trial_pass(tmp_path):
    states=[]
    result=trial(Device(),tmp_path/'pending',lambda:{'ok':False,'code':'REPLAY_CONFIGURATION_CHANGED',
        'rewarded':{'required':True,'displayed':True},
        'interstitial':{'required':True,'displayed':False}},on_state=lambda s,d:states.append((s,d)))
    assert result['code']=='REPLAY_CONFIGURATION_CHANGED' and not result['ok']
    assert result['admob_compatibility']['observed_formats']==['rewarded']
    text=env.format_compatibility_state(*states[-1])
    assert '已恢复' in text and '激励视频展示' in text and '本轮未通过' in text
