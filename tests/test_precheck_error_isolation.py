from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from foreground_state import command_text, read_foreground_sample, probe_foreground_state
from batch_progress import BatchProgress
from gui import APKToolApp, AutomationVPNUnavailable


@pytest.mark.parametrize('value',['中文', '中文'.encode(), bytearray('中文'.encode()), memoryview('中文'.encode()), None])
def test_textual_command_output_accepts_text_bytes_or_empty(value):
    assert command_text(value) == ('' if value is None else '中文')


@pytest.mark.parametrize('convert',[str, lambda s:s.encode(), lambda s:bytearray(s.encode())])
def test_foreground_and_pid_readers_accept_both_command_modes(convert):
    def runner(cmd,**kw):
        out='mCurrentFocus=Window{abc u0 com.demo/.MainActivity}' if 'window' in cmd else '123'
        return SimpleNamespace(returncode=0,stdout=convert(out))
    result=probe_foreground_state('adb','com.demo',runner=runner,sleep=lambda _:None)
    assert result['confirmed'] and result['samples'][0]['pids']==[123]


def test_invalid_command_output_cannot_invent_foreground_or_escape_reader():
    assert read_foreground_sample(lambda _:object(),'com.demo')['status']=='focus_unavailable'


def test_google_login_real_text_stdout_path_no_longer_raises_decode(monkeypatch):
    import adb_pusher
    monkeypatch.setattr(adb_pusher,'collect_device_ui_nodes',lambda:[{'text':'Continue with Google'}])
    monkeypatch.setattr(adb_pusher,'_run_adb',lambda *a,**k:SimpleNamespace(returncode=0,stdout='mCurrentFocus=Window{abc u0 com.demo/.LoginActivity}'))
    monkeypatch.setattr(adb_pusher,'collect_device_ocr_text',lambda:'Continue with Google\nLog in as guest')
    r=adb_pusher.detect_mandatory_google_login_screen('com.demo')
    assert not r['required'] and r['code']=='GOOGLE_LOGIN_HAS_BYPASS'


@pytest.mark.parametrize('ocr_text',['network error\nretry',b'network error\nretry'])
def test_device_ocr_accepts_text_and_bytes_without_changing_screenshot_bytes(monkeypatch,ocr_text):
    import adb_pusher
    monkeypatch.setattr(adb_pusher,'get_adb_path',lambda:'adb')
    monkeypatch.setattr(adb_pusher.shutil,'which',lambda _:'tesseract')
    run=Mock(side_effect=[SimpleNamespace(returncode=0,stdout=b'png-bytes'),
        SimpleNamespace(returncode=0,stdout='eng\n'),SimpleNamespace(returncode=0,stdout=ocr_text)])
    monkeypatch.setattr(adb_pusher.subprocess,'run',run)
    assert adb_pusher.collect_device_ocr_text()=='network error\nretry'
    assert run.call_args_list[-1].kwargs['input']==b'png-bytes'


class ImmediateThread:
    def __init__(self,target,**kw): self.target=target
    def start(self): self.target()


def batch_app(monkeypatch,tmp_path,count=2):
    import gui
    a=object.__new__(APKToolApp)
    tasks=[SimpleNamespace(gid=str(i),package_name=f'com.example.app{i}',gp_link='',workflow_status='待处理',completed=False) for i in range(count)]
    queue=[(str(i),task) for i,task in enumerate(tasks)]
    statuses={item:'待处理' for item,_ in queue}
    a._precheck_running=False;a._automation_running=False;a._closing=False
    a._precheck_tasks=dict(queue)
    for key,value in [('project_gid','project'),('asana_pat','test-pat'),('precheck_auto_install',True),
        ('precheck_launch_check',True),('precheck_download_limit','6'),('precheck_download_cooldown','0'),('precheck_launch_observation','20')]:
        setattr(a,key+'_var',SimpleNamespace(get=lambda v=value:v))
    for name in ['_refresh_completed_background_downloads','_precheck_status','_precheck_load_asana_btn',
        '_precheck_batch_btn','_precheck_auto_adapt_btn','_precheck_start_btn','_precheck_stop_btn',
        '_background_download_pause','_background_download_unpause','_background_download_forget',
        '_batch_progress_publish','_select_precheck_item','_remember_precheck_blacklist',
        '_render_precheck_result','_automation_log','_start_automation_after_precheck']:
        setattr(a,name,Mock())
    a._precheck_batch_queue_from_selection=lambda **kw:(queue,1)
    a._automation_eligible_precheck_tasks=lambda:[]
    a._precheck_task_is_blacklisted=lambda *args:False
    a._background_download_idle=lambda _:nullcontext()
    a._safe_after=lambda _,fn,*args:fn(*args)
    a._precheck_ensure_clash_vpn_sync=Mock()
    a._set_precheck_task_status=lambda item,status:statuses.__setitem__(item,status)
    a.precheck_task_tree=Mock()
    a.precheck_task_tree.exists.return_value=True
    a.precheck_task_tree.item.side_effect=lambda item,*args:(item,a._precheck_tasks[item].package_name,'',statuses[item])
    op=BatchProgress();op.add(queue);a._batch_progress_begin=lambda _:op
    a._run_precheck_with_unknown_retry=Mock(side_effect=lambda value,**kw:{'code':'HAS_ADS','package_name':value,'continue_adaptation':True})
    a._submit_precheck_blacklist=lambda r:r
    a._install_after_precheck=Mock(side_effect=lambda r,*args:{**r,'install_result':{'ok':True,'code':'INSTALLED'}})
    a._launch_check_after_install=Mock(side_effect=lambda r,*args:{**r,'launch_result':{'ok':True,'code':'LAUNCH_OK'}})
    client=Mock();client.stories.get_stories_for_task.return_value=[]
    monkeypatch.setattr(gui,'build_asana_client',lambda _:client)
    monkeypatch.setattr(gui,'get_connected_device_profile',lambda:{})
    monkeypatch.setattr(gui,'add_precheck_comment_once',Mock())
    comment=Mock();monkeypatch.setattr(gui,'add_automation_comment_once',comment)
    cleanup=Mock(return_value=(True,'stopped'));monkeypatch.setattr(gui,'force_stop_app',cleanup)
    monkeypatch.setattr(gui,'app_data_dir',lambda:tmp_path)
    monkeypatch.setattr(gui.threading,'Thread',ImmediateThread)
    return a,op,statuses,comment,cleanup


@pytest.mark.parametrize('stage',['page','install','launch'])
def test_one_package_program_error_does_not_stop_later_precheck_or_handoff(monkeypatch,tmp_path,stage):
    a,op,statuses,comment,cleanup=batch_app(monkeypatch,tmp_path)
    name={'page':'_run_precheck_with_unknown_retry','install':'_install_after_precheck','launch':'_launch_check_after_install'}[stage]
    method=getattr(a,name);good=method.side_effect
    calls=[0]
    def fail_once(*args,**kw):
        calls[0]+=1
        if calls[0]==1:raise AttributeError("'str' object has no attribute 'decode'")
        return good(*args,**kw)
    method.side_effect=fail_once
    a._on_start_batch_precheck(start_automation_after=True)
    assert statuses['0'].startswith('预检程序异常：AttributeError:') and statuses['1']=='启动正常'
    assert op.counts()['needs_review']==1 and op.counts()['pending']==1
    a._start_automation_after_precheck.assert_called_once_with(op)
    cleanup.assert_called_once_with('com.example.app0')
    assert comment.call_args.args[2]=='PRECHECK_TASK_EXCEPTION'
    saved=json.loads(next((tmp_path/'diagnostics/precheck_task_errors').glob('*.json')).read_text())
    assert saved['exception'].startswith('AttributeError:') and saved['cleanup_verified']
    assert not a._precheck_running


def test_deferred_download_program_error_is_also_isolated(monkeypatch,tmp_path):
    a,op,statuses,comment,cleanup=batch_app(monkeypatch,tmp_path,count=3)
    a.precheck_download_limit_var=SimpleNamespace(get=lambda:'1')
    good=a._launch_check_after_install.side_effect
    def launch(r,*args):
        if r['package_name']=='com.example.app1':raise RuntimeError('deferred launch error')
        return good(r,*args)
    a._launch_check_after_install.side_effect=launch
    monkeypatch.setattr('gui.open_google_play_page',lambda value:(True,'ok',None))
    a._on_start_batch_precheck(start_automation_after=True)
    assert statuses=={'0':'启动正常','1':'预检程序异常：RuntimeError: deferred launch error','2':'启动正常'}
    a._start_automation_after_precheck.assert_called_once_with(op)
    cleanup.assert_called_once_with('com.example.app1')


def test_failed_cleanup_stops_batch_instead_of_starting_another_app(monkeypatch,tmp_path):
    a,op,statuses,comment,cleanup=batch_app(monkeypatch,tmp_path)
    a._launch_check_after_install.side_effect=RuntimeError('program error')
    cleanup.return_value=(False,'device offline')
    a._on_start_batch_precheck(start_automation_after=True)
    assert statuses['0']=='预检程序异常：RuntimeError: program error' and statuses['1']=='待处理'
    a._start_automation_after_precheck.assert_not_called()


def test_global_vpn_failure_is_not_swallowed_as_a_package_problem(monkeypatch,tmp_path):
    a,op,statuses,comment,cleanup=batch_app(monkeypatch,tmp_path)
    a._precheck_ensure_clash_vpn_sync.side_effect=AutomationVPNUnavailable('VPN not connected')
    a._on_start_batch_precheck(start_automation_after=True)
    a._run_precheck_with_unknown_retry.assert_not_called()
    a._start_automation_after_precheck.assert_not_called()
    cleanup.assert_not_called();comment.assert_not_called()


def test_program_exception_is_reviewable_in_asana_and_not_a_daily_business_failure():
    from auto_asana.main import classify_precheck_workflow_status
    from daily_summary import classify_task_comments,DailyComment
    text='【APK Tool 自动化适配：PRECHECK_TASK_EXCEPTION】\n预检程序异常：AttributeError\n人工检查：修复工具后复检'
    status,terminal=classify_precheck_workflow_status([{'text':text}])
    # Stop this workflow attempt until reset/retry; this is not a business
    # rejection and is excluded from the daily failure/blacklist totals.
    assert status=='预检程序异常：AttributeError' and terminal
    assert classify_task_comments('com.demo',[DailyComment(text)])['aggregation_state']=='review'
