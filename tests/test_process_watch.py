from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json
import subprocess

import pytest
from process_watch import ProcessWatch

PACKAGE='com.example.game'


def watcher(tmp_path):
    now=[0.0];alerts=[];status=[]
    runner=Mock(return_value=SimpleNamespace(returncode=0, stdout='PID NAME\n1 init\n'))
    w=ProcessWatch('adb',tmp_path,runner=runner,clock=lambda:now[0],on_alert=alerts.append,on_status=status.append)
    ctx=w.begin(PACKAGE,source='test',report='original.json',serial='device-a',start_thread=False)
    return w,ctx,now,runner,alerts,status


def ps(runner,*names):
    runner.return_value=SimpleNamespace(returncode=0,stdout='PID NAME\n1 init\n'+''.join(f'{100+i} {n}\n' for i,n in enumerate(names)))


def state(w):return w.snapshot()['entries'][0]


def events(tmp_path):
    return [json.loads(l) for p in tmp_path.glob('process-watch-*.jsonl') for l in p.read_text().splitlines()]


def test_active_launch_and_normal_cleanup_do_not_warn(tmp_path):
    w,c,t,r,alerts,status=watcher(tmp_path)
    w.note(c,'launch_requested');ps(r,PACKAGE,PACKAGE+':remote',PACKAGE+'.other')
    w.poll_once();assert state(w)['pids']==[100,101] and not alerts
    w.note(c,'cleanup_result',verified=True);t[0]=15;ps(r);w.poll_once();t[0]=30;w.poll_once()
    assert not alerts and not state(w)['anomaly']
    assert '已结束无进程 1' in status[-1]
    assert r.call_args.args[0]==['adb','-s','device-a','shell','ps','-A','-o','PID,NAME']
    assert state(w)['launch_requests']==1 and state(w)['cleanup_attempts']==1


@pytest.mark.parametrize('cleanup,issue',[(None,'running_after_stage_end'),(False,'still_running_after_cleanup'),(True,'reappeared_after_cleanup')])
def test_two_persistent_observations_distinguish_missing_cleanup_and_restart(tmp_path,cleanup,issue):
    w,c,t,r,alerts,status=watcher(tmp_path)
    w.note(c,'workflow_finished') if cleanup is None else w.note(c,'cleanup_result',verified=cleanup)
    ps(r,PACKAGE);t[0]=5;w.poll_once();assert not alerts
    t[0]=15;w.poll_once();assert not alerts
    t[0]=30;w.poll_once();assert len(alerts)==1 and state(w)['anomaly']==issue
    t[0]=45;w.poll_once();assert len(alerts)==1
    assert any(e['event']==issue and e['report']=='original.json' for e in events(tmp_path))


def test_one_transient_process_and_recents_like_package_never_warn(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path);w.note(c,'cleanup_result',verified=True)
    t[0]=15;ps(r,PACKAGE);w.poll_once();t[0]=30;ps(r,PACKAGE+'.other');w.poll_once()
    assert not alerts and state(w)['pids']==[]


def test_disconnect_is_not_process_exit_or_success(tmp_path):
    w,c,t,r,alerts,status=watcher(tmp_path);w.note(c,'workflow_finished')
    t[0]=15;ps(r,PACKAGE);w.poll_once()
    r.return_value=SimpleNamespace(returncode=1,stdout='')
    t[0]=30;w.poll_once();w.poll_once()
    assert not alerts and state(w)['pids']==[100]
    assert w.snapshot()['unavailable_devices']==['device-a']
    assert len([e for e in events(tmp_path) if e['event']=='device_unavailable'])==1
    ps(r);w.poll_once();assert not w.snapshot()['unavailable_devices']


@pytest.mark.parametrize('out',['','garbage','PID NAME\n','PID NAMEBROKEN\n100 com.example.game'])
def test_unreadable_process_table_cannot_confirm_exit(tmp_path,out):
    w,c,t,r,alerts,_=watcher(tmp_path)
    r.return_value=SimpleNamespace(returncode=0,stdout=out);w.poll_once()
    assert not state(w)['observed'] and w.snapshot()['unavailable_devices']


def test_two_devices_same_package_are_independent(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path)
    second=w.begin(PACKAGE,source='other',serial='device-b',start_thread=False)
    w.note(c,'cleanup_result',verified=True);t[0]=15
    def run(cmd,**kw):return SimpleNamespace(returncode=0,stdout='PID NAME\n1 init\n'+('11 '+PACKAGE if cmd[2]=='device-b' else ''))
    r.side_effect=run;w.poll_once();t[0]=30;w.poll_once()
    assert not alerts
    assert [e['pids'] for e in w.snapshot()['entries']]==[[],[11]]


def test_inflight_cleanup_invalidates_old_process_sample(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path)
    def run(*a,**k):
        w.note(c,'cleanup_result',verified=True)
        return SimpleNamespace(returncode=0,stdout='PID NAME\n100 '+PACKAGE)
    r.side_effect=run;w.poll_once()
    assert state(w)['pids']==[] and not state(w)['observed']


def test_old_workflow_token_cannot_close_new_round(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path)
    latest=w.begin(PACKAGE,source='retry',serial='device-a',start_thread=False)
    w.note(c,'cleanup_result',verified=True)
    assert state(w)['phase']=='active' and state(w)['token']==latest['token']


def test_new_tool_launch_clears_previous_anomaly(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path);w.note(c,'workflow_finished');ps(r,PACKAGE)
    t[0]=15;w.poll_once();t[0]=30;w.poll_once();assert alerts
    w.note(c,'launch_requested');w.poll_once()
    assert state(w)['phase']=='active' and not state(w)['anomaly'] and len(alerts)==1


def test_alert_clears_when_process_exits(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path);w.note(c,'workflow_finished');ps(r,PACKAGE)
    t[0]=15;w.poll_once();t[0]=30;w.poll_once();ps(r);w.poll_once()
    assert not state(w)['anomaly']
    assert events(tmp_path)[-1]['event']=='anomaly_cleared'


def test_invalid_or_ambiguous_device_does_not_attribute_workflow(tmp_path):
    run=Mock(return_value=SimpleNamespace(returncode=1,stdout='unknown'))
    w=ProcessWatch('adb',tmp_path,runner=run)
    assert w.begin(PACKAGE,source='test',start_thread=False) is None
    assert w.begin('bad;command',source='test',serial='device-a',start_thread=False) is None
    assert not w.snapshot()['entries']


def test_disk_failure_does_not_stop_observation(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path)
    with patch.object(Path,'open',side_effect=OSError('disk unavailable')):
        w.note(c,'launch_requested');w.note(c,'workflow_finished')
    assert len(alerts)==1 and state(w)['phase']=='completed'


def test_rotation_and_retention_are_bounded(tmp_path):
    w,c,t,r,alerts,_=watcher(tmp_path)
    path=next(tmp_path.glob('process-watch-*.jsonl'))
    with path.open('wb') as f:f.truncate(5*1024*1024)
    w.note(c,'launch_requested')
    assert path.stat().st_size<1024 and path.with_suffix('.previous.jsonl').exists()
    latest=json.loads((tmp_path/f'latest-{w.session}.json').read_text()) if (tmp_path/f'latest-{w.session}.json').exists() else None
    w.poll_once();assert (tmp_path/f'latest-{w.session}.json').exists()


def test_gui_hooks_keep_monitor_failure_separate_from_adaptation():
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._process_watch=Mock();a._process_watch_context={'package':PACKAGE}
    a._process_watch.note.side_effect=RuntimeError('monitor failure')
    a._process_watch_note('launch_requested',package=PACKAGE)
    a._process_watch.note.assert_called_once()
    a._process_watch.note.reset_mock();a._process_watch_note('launch_requested',package='com.other.game')
    a._process_watch.note.assert_not_called()


def test_precheck_completion_is_recorded_even_when_stage_raises():
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._process_watch=Mock()
    a._process_watch_begin=Mock(return_value={'package':PACKAGE})
    a._launch_check_after_install_impl=Mock(side_effect=RuntimeError('launch error'))
    with pytest.raises(RuntimeError,match='launch error'):
        a._launch_check_after_install({'package_name':PACKAGE,'install_result':{'ok':True}},20)
    assert a._process_watch.note.call_args.args[1]=='workflow_finished'


def test_cleanup_on_different_device_is_not_claimed_as_confirmed():
    from gui import APKToolApp
    a=object.__new__(APKToolApp);a._process_watch=Mock()
    a._process_watch_context={'package':PACKAGE,'serial':'original-device'}
    a._process_watch.resolve_serial.return_value='other-device'
    a._process_watch_note('cleanup_result',package=PACKAGE,verified=True)
    details=a._process_watch.note.call_args.kwargs
    assert details['verified'] is False and not details['device_identity_verified']
    assert details['observed_serial']=='other-device'
