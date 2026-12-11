"""Exercise the scheduler without importing the desktop app or touching ADB."""
from dataclasses import dataclass, replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import sys
import subprocess

import pytest
from batch_progress import BatchProgress
from batch_queue import (BatchQueuePlan, BatchQueueServices, BatchSchedule,
                         run_batch_queue, wait_if_paused, wait_for_deferred_retry)


class Requeued(Exception):
    pass


class VPNUnavailable(Exception):
    pass


@dataclass
class Task:
    gid: str
    package_name: str
    workflow_terminal: bool = False
    workflow_status: str = '待处理'


def task(name):
    return Task(name, 'com.example.'+name)


class Host:
    """Minimal desktop boundary: records effects, never opens a UI or network."""
    def __init__(self, tasks, behavior=None):
        self._automation_stop_event = Event()
        self._automation_pause_event = Event()
        self._automation_fields = {}
        self._automation_context_version = 1
        self._automation_checkpoint = {'tasks': [dict(gid=t.gid, result='pending') for t in tasks]}
        self._automation_replay_id_candidates = {}
        self._automation_deferred_failure = None
        self._automation_task_outcome = ''
        self._automation_last_result_code = ''
        self._automation_last_result_message = ''
        self.trace = []
        self.now = 100.0
        self.behavior = behavior or (lambda t, attempt: True)
        self._automation_checkpoint_store = SimpleNamespace(
            save=Mock(side_effect=lambda c: c),
            mark_interrupted=Mock(side_effect=lambda c, _: dict(c, stage='interrupted')))
        self._automation_update_batch_progress = Mock()
        self._automation_render_fields = Mock()
        self._automation_set_status = Mock()
        self._automation_log = Mock()
        self._automation_report_event = Mock()
        self._automation_begin_report = Mock()
        self._automation_set_batch_stage = Mock()
        self._automation_finish_report = Mock()
        self._automation_set_running = Mock()
        self._batch_reconcile_pending = Mock()
        self._set_precheck_task_status = Mock()
        self._automation_prepare_replay_id_candidates = Mock()
        self._automation_mark_failed = Mock()
        self._automation_comment_failure = Mock()
        self.comments = Mock()
        self.operation = BatchProgress()
        self.operation.add([(t.gid,t) for t in tasks])

    def _safe_after(self, ms, callback, *args):
        callback(*args)

    def _automation_wait_if_paused(self):
        return not self._automation_stop_event.is_set()

    def _automation_wait_for_deferred_retry(self, due):
        self.trace.append(('wait', due, self.operation.counts()))
        self.now = due
        return True

    def _automation_switch_task_sync(self, item, t, *, defer_report=False):
        self.trace.append(('switch', t.gid))
        self.current = t
        self._automation_task_outcome = ''
        self._automation_last_result_code = ''
        self._automation_last_result_message = ''
        self._automation_deferred_failure = None
        self._automation_fields = {}

    def _automation_save_checkpoint(self, stage):
        self._automation_checkpoint['stage'] = stage

    def _automation_task_blacklist_guard_sync(self, item, t, *, recheck_delisted=False, defer_report=False):
        return True

    def _precheck_task_is_blacklisted(self, item, t):
        return False

    def _automation_ensure_clash_vpn_sync(self):
        self.trace.append(('vpn', self.current.gid))

    def _automation_prepare_g99_task_sync(self, item, t, profile):
        self.trace.append(('prepare', t.gid))
        return True

    def _automation_process_current_task_sync(self):
        self.trace.append(('detect', self.current.gid, self._automation_batch_attempt))
        return self.behavior(self.current, self._automation_batch_attempt)

    def _automation_execute_post_detection_sync(self):
        self.trace.append(('submit', self.current.gid, dict(self._automation_fields)))
        return self.behavior(self.current, self._automation_batch_attempt)

    def _automation_replay_selected_only_sync(self):
        self.trace.append(('replay', self.current.gid, dict(self._automation_fields)))
        return True

    def _automation_cleanup_current_app_sync(self, reason):
        self.trace.append(('cleanup', self.current.gid))
        return True

    def _automation_finish_checkpoint_task(self, index, **result):
        self.trace.append(('finished', index, result))
        self._automation_checkpoint['tasks'][index]['result'] = 'success' if result['success'] else result['outcome'] or 'failed'
        self._automation_checkpoint['current_fields'] = {}

    def _automation_asana_client(self):
        return SimpleNamespace(stories=SimpleNamespace(create_comment=self.comments))

    def _automation_handle_execution_exception(self, exc):
        return False

    def _automation_requeue_missing_package(self, message):
        self._automation_task_outcome = 'requeued'

    def _automation_comment_review(self, code, message, status, *, write_comment=True):
        self._automation_task_outcome = 'needs_review'
        self._automation_last_result_code = code
        self._automation_last_result_message = message
        self.trace.append(('review', code, write_comment))


def plan_for(host, tasks, **changes):
    data = dict(queue=[(t.gid,t) for t in tasks], start_index=0, resume_stage='queued',
        device_profile={'is_g99':False}, checkpoint_indices=None, total_count=len(tasks),
        initial_completed=0, checkpoint_tasks=host._automation_checkpoint['tasks'],operation=host.operation)
    return BatchQueuePlan(**(data|changes))


def services(host):
    return BatchQueueServices(clock=lambda:host.now, retry_delay_seconds=lambda _:60,
        retry_due_at=lambda *,delay_seconds:host.now+delay_seconds,
        is_package_installed=lambda _:True, requeued_error=Requeued, vpn_error=VPNUnavailable,
        g99_crash_code='G99_CRASH',g99_crash_note='包体闪退，暂不适配')


def test_scheduler_keeps_restored_checkpoint_indexes_attempts_and_first_resume_stage():
    tasks=[task('a'),task('b'),task('c')];h=Host(tasks)
    h._automation_checkpoint['tasks'][2]['attempt']=1
    schedule=BatchSchedule.from_plan(plan_for(h,[tasks[2],tasks[0]],
        checkpoint_indices=[2,0],resume_stage='backend_verified'))
    first,_=schedule.next(h.now);second,_=schedule.next(h.now)
    assert (first['checkpoint_index'],first['attempt'],first['resume_stage'])==(2,1,'backend_verified')
    assert (second['checkpoint_index'],second['attempt'],second['resume_stage'])==(0,0,'queued')
    assert not schedule


def test_ready_task_precedes_delayed_retry_and_equal_deadline_rotation_is_preserved():
    a={'due_at':160,'id':'a'};b={'due_at':0,'id':'b'}
    schedule=BatchSchedule([a,b]);assert schedule.next(100)==(None,None)
    assert schedule.next(100)==(b,None)
    assert schedule.next(100)==(None,160)
    assert schedule.next(160)==(a,None)
    schedule=BatchSchedule([a,dict(a,id='second')])
    assert schedule.next(100)==(None,160)
    assert schedule.next(160)[0]['id']=='second'


def test_retries_run_after_other_packages_without_counting_task_complete_twice():
    tasks=[task('a'),task('b'),task('c')];h=Host(tasks)
    def behavior(t,attempt):
        if t.gid=='a' and attempt==0:
            h._automation_deferred_failure={'code':'REPLAY_UNVERIFIED'}
            return False
        return True
    h.behavior=behavior
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert [x for x in h.trace if x[0]=='detect']==[
        ('detect','a',0),('detect','b',0),('detect','c',0),('detect','a',1)]
    assert next(x for x in h.trace if x[0]=='wait')[2]['pending']==1
    assert h.operation.counts()['succeeded']==3
    assert len([x for x in h.trace if x[0]=='finished'])==3
    assert h._automation_checkpoint['tasks'][0]['attempt']==1
    h._batch_reconcile_pending.assert_called_once_with(h.operation)


def test_same_version_stage_stall_caps_real_attempts_at_two_and_persists_in_operation():
    a, b = task('a'), task('b')
    queued = [a, b, a, a]
    host = Host(queued)

    def behavior(t, attempt):
        if t == b:
            return True
        host._automation_task_outcome = 'needs_review'
        host._automation_last_result_code = 'DETECTION_REPORT_INCOMPLETE'
        host._automation_fields = {'_detector_progress': {'phase': 'runtime_detection'}}
        return False

    host.behavior = behavior
    service = replace(services(host), installed_version_code=lambda package, serial: '103')
    run_batch_queue(host, plan_for(host, queued, device_profile={'serial': 'pixel'}), service)

    assert [x[1] for x in host.trace if x[0] == 'detect'] == ['a', 'b', 'a']
    assert [x[1] for x in host.trace if x[0] == 'cleanup'] == ['a', 'b', 'a']
    assert [x[1] for x in host.trace if x[0] == 'switch'] == ['a', 'b', 'a', 'a', 'a']
    assert sum(c.args[0] == 'parameter_retry_held' for c in host._automation_report_event.call_args_list) == 1
    skipped = [(entry[1], entry[2]['outcome']) for entry in host.trace
               if entry[0] == 'finished' and entry[2].get('finish_report') is False]
    assert sorted(skipped) == [(0, 'needs_review'), (3, 'needs_review')]
    host._automation_begin_report.assert_called_once_with('batch')
    assert [call.args[1] for call in host._automation_finish_report.call_args_list].count('PARAMETER_RETRY_HELD') == 1
    assert host.operation.counts()['needs_review'] == 1
    assert '参数获取异常：1 个包，2 次' in host.operation.summary()
    restored = BatchProgress(host.operation.state())
    assert restored.parameter_hold(a.package_name, ('pixel', '103')) == 'DETECTION_REPORT_INCOMPLETE'
    assert not restored.parameter_hold(a.package_name, ('pixel', '104'))
    assert not restored.parameter_hold(a.package_name, ('other-device', '103'))


def test_resumed_operation_coalesces_only_the_same_task_hold():
    a = task('a')
    replacement = replace(a, gid='replacement')
    host = Host([a, replacement])
    code = 'DETECTION_REPORT_INCOMPLETE'
    identity = ('pixel', '103')
    for _ in range(2):
        host.operation.record_parameter_result(a.package_name, identity, code,
            {'_detector_progress': {'phase': 'static_analysis'}})
    assert host.operation.claim_parameter_hold_report(a, identity, code)
    host.operation = BatchProgress(host.operation.state())
    service = replace(services(host), installed_version_code=lambda package, serial: identity[1])

    run_batch_queue(host, plan_for(host, [a, replacement], device_profile={'serial': identity[0]}), service)

    assert not any(event[0] == 'detect' for event in host.trace)
    host._automation_begin_report.assert_called_once_with('batch')
    assert [call.args[1] for call in host._automation_finish_report.call_args_list] == ['PARAMETER_RETRY_HELD']
    assert all(row['result'] == 'needs_review' for row in host._automation_checkpoint['tasks'])


def test_explicit_detection_retry_can_run_despite_existing_hold():
    a = task('a')
    host = Host([a])
    host._automation_checkpoint['tasks'][0].update(selected_retry_stage='detect', retry_requested=True)
    for _ in range(2):
        host.operation.record_parameter_result(a.package_name, ('pixel', '103'),
            'DETECTION_SUPPLEMENT_FAILED', {'_supplement_failure': {'stage': 'appsflyer_key'}})

    service = replace(services(host), installed_version_code=lambda package, serial: '103')
    run_batch_queue(host, plan_for(host, [a], device_profile={'serial': 'pixel'}), service)

    assert ('detect', 'a', 0) in host.trace
    assert not host.operation.parameter_hold(a.package_name, ('pixel', '103'))
    assert '参数获取异常：1 个包，2 次' in host.operation.summary()


def test_ui_callbacks_observe_current_active_and_deferred_row_stages():
    tasks = [task('a'), task('b')]; h = Host(tasks)
    snapshots = []
    h._automation_update_batch_progress.side_effect = lambda **_: snapshots.append(h.operation.state())
    def behavior(t, attempt):
        if t.gid == 'a' and attempt == 0:
            h._automation_deferred_failure = {'code': 'REPLAY_UNVERIFIED'}
            return False
        return True
    h.behavior = behavior
    run_batch_queue(h, plan_for(h, tasks), services(h))
    assert snapshots[0]['rows']['com.example.a']['stage'] == '适配中'
    assert any(s['rows']['com.example.a']['stage'] == '适配等待延迟重试'
               and s['rows']['com.example.b']['stage'] == '适配中' for s in snapshots)
    assert h.operation.counts()['succeeded'] == 2


def test_resume_uses_saved_fields_only_for_first_task_and_normal_detection_for_next():
    tasks=[task('a'),task('b')];h=Host(tasks)
    h._automation_checkpoint.update(current_fields={'最终判断':'MAX聚合','initial':'saved'},
        replay_id_candidates={'插屏聚合id':['saved-id']})
    run_batch_queue(h,plan_for(h,tasks,resume_stage='backend_verified'),services(h))
    assert ('submit','a',{'最终判断':'MAX聚合','initial':'saved'}) in h.trace
    assert [x for x in h.trace if x[0]=='detect']==[('detect','b',0)]
    assert h._automation_replay_id_candidates['插屏聚合id']==('saved-id',)


def test_resumed_deferred_attempt_cannot_replay_old_fields():
    tasks=[task('a')];h=Host(tasks)
    h._automation_checkpoint.update(current_fields={'stale':'fields'})
    h._automation_checkpoint['tasks'][0]['attempt']=1
    run_batch_queue(h,plan_for(h,tasks,resume_stage='fields_detected',checkpoint_indices=[0]),services(h))
    assert ('detect','a',1) in h.trace
    assert not any(x[0]=='submit' for x in h.trace)


@pytest.mark.parametrize('selected',['submit','replay'])
def test_explicit_retry_stage_preserves_no_detection_policy_and_records_recheck_once(selected):
    tasks=[task('a')];h=Host(tasks)
    h._automation_checkpoint['tasks'][0].update(selected_retry_stage=selected,retry_fields={'saved':'fields'})
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert (selected,'a',{'saved':'fields'}) in h.trace
    assert not any(x[0] in {'detect','prepare'} for x in h.trace)
    h.comments.assert_called_once()


def test_stop_during_task_retains_unfinished_checkpoint_and_cleans_current_app():
    tasks=[task('a'),task('b'),task('c')];h=Host(tasks)
    def behavior(t,_):
        if t.gid=='b':h._automation_stop_event.set()
        return True
    h.behavior=behavior
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert [x[1] for x in h.trace if x[0]=='detect']==['a','b']
    assert [x[1] for x in h.trace if x[0]=='cleanup']==['a','b']
    assert h._automation_checkpoint['tasks'][1]['result']=='pending'
    assert h._automation_checkpoint['tasks'][2]['result']=='pending'
    h._automation_checkpoint_store.mark_interrupted.assert_called_once()
    h._batch_reconcile_pending.assert_not_called()
    h._automation_set_running.assert_called_once_with(False)


def test_stop_while_waiting_on_retry_does_not_finalize_or_continue_next_queue():
    tasks=[task('a')];h=Host(tasks)
    def fail(*_):
        h._automation_deferred_failure={'code':'REPLAY_UNVERIFIED'}
        return False
    h.behavior=fail
    h._automation_wait_for_deferred_retry=lambda _:False
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert not any(x[0]=='finished' for x in h.trace)
    assert h._automation_checkpoint['tasks'][0]['attempt']==1
    assert h._automation_checkpoint['tasks'][0]['result']=='pending'
    h._batch_reconcile_pending.assert_not_called()
    h._automation_finish_report.assert_called_once()


def test_vpn_interruption_stops_queue_with_cleanup_but_without_business_failure_comment():
    tasks=[task('a'),task('b')];h=Host(tasks)
    def fail(*_):raise VPNUnavailable()
    h.behavior=fail
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert [x[1] for x in h.trace if x[0]=='detect']==['a']
    assert ('cleanup','a') in h.trace
    h._automation_comment_failure.assert_not_called()
    h._automation_checkpoint_store.mark_interrupted.assert_called_once()


@pytest.mark.parametrize('code,message', [
    ('CLASH_VPN_TIMEOUT', 'VPN 连接超时'),
    ('CLASH_VPN_PERMISSION_REQUIRED', '手机 VPN 授权待确认'),
    ('CLASH_VPN_DEVICE_UNAVAILABLE', 'ADB 设备不可用'),
    ('AUTOMATION_STOPPED', '用户已停止自动化'),
])
def test_specific_vpn_interruption_is_persisted_without_failing_the_package(code, message):
    tasks = [task('a'), task('b')]; h = Host(tasks)
    def fail():
        exc = VPNUnavailable(message)
        exc.code = code
        h._automation_stop_event.set()
        raise exc
    h._automation_ensure_clash_vpn_sync = fail
    run_batch_queue(h, plan_for(h, tasks), services(h))
    h._automation_finish_report.assert_called_once_with('interrupted', code, message)
    assert h._automation_checkpoint['interruption'] == {
        'code': code, 'message': message, 'phase': 'vpn_preparation'}
    assert all(t['result'] == 'pending' for t in h._automation_checkpoint['tasks'])
    h._automation_checkpoint_store.mark_interrupted.assert_called_once()
    assert h._automation_checkpoint_store.mark_interrupted.call_args.args[1] == message
    h._automation_comment_failure.assert_not_called()
    h._automation_mark_failed.assert_not_called()


def test_unspecified_wait_interruption_is_not_claimed_as_user_cancellation():
    tasks = [task('a')]; h = Host(tasks)
    h._automation_wait_if_paused = lambda: False
    run_batch_queue(h, plan_for(h, tasks), services(h))
    assert h._automation_finish_report.call_args.args[1] == 'AUTOMATION_WAIT_INTERRUPTED'
    assert '用户' not in h._automation_finish_report.call_args.args[2]


def test_requeued_task_is_not_counted_as_success_or_program_failure():
    tasks=[task('a')];h=Host(tasks)
    def missing(*_):raise Requeued('not installed')
    h.behavior=missing
    run_batch_queue(h,plan_for(h,tasks),services(h))
    assert h._automation_checkpoint['tasks'][0]['result']=='requeued'
    assert h.operation.counts()['other']==1
    h._automation_comment_failure.assert_not_called()


def test_pause_and_resume_record_timeline_once_and_stop_can_exit_pause():
    tasks=[task('a')];h=Host(tasks);h._automation_stage_timeline=Mock()
    h._automation_pause_event.set()
    def resume(_):h._automation_pause_event.clear()
    assert wait_if_paused(h,sleep=resume)
    h._automation_stage_timeline.pause.assert_called_once()
    h._automation_stage_timeline.resume.assert_called_once()
    assert [c.args[0] for c in h._automation_report_event.call_args_list]==['queue_paused','queue_resumed']
    h._automation_pause_event.set();h._automation_report_event.reset_mock()
    def stop(_):h._automation_stop_event.set()
    assert not wait_if_paused(h,sleep=stop)
    assert h._automation_report_event.call_args.args[0]=='queue_resumed'
    assert h._automation_report_event.call_args.kwargs['details']=={'reason':'stopped'}


def test_delayed_wait_is_interruptible_without_sleeping_or_touching_device():
    h=Host([task('a')])
    assert wait_for_deferred_retry(h,99,clock=lambda:h.now)
    h._automation_stop_event.set()
    assert not wait_for_deferred_retry(h,200,clock=lambda:h.now)


def test_queue_module_can_be_imported_without_loading_gui_or_phone_dependencies():
    code="import sys,batch_queue; assert 'gui' not in sys.modules; assert 'tkinter' not in sys.modules; assert 'adb_pusher' not in sys.modules"
    subprocess.run([sys.executable,'-c',code],check=True,capture_output=True,timeout=5)


def test_unexpected_exception_keeps_phase_and_reason_and_next_package_continues():
    from gui import APKToolApp
    from types import MethodType
    tasks = [task('broken'), task('next')]
    h = Host(tasks)
    h._automation_precheck_item_id = ''
    h._automation_stage_timeline = SimpleNamespace(phase='提取并校验聚合参数')
    h._automation_current_task_gid = lambda: h.current.gid
    h._automation_comment_failure = MethodType(APKToolApp._automation_comment_failure, h)
    h._automation_comment_review = MethodType(APKToolApp._automation_comment_review, h)
    def behavior(current, attempt):
        if current.gid == 'broken':
            raise TypeError("unexpected keyword argument 'status'")
        return True
    h.behavior = behavior
    with patch('gui.add_automation_comment_once') as write:
        run_batch_queue(h, plan_for(h, tasks), services(h))
    args = write.call_args.args
    assert args[2] == 'TOOL_EXECUTION_ERROR'
    assert '提取并校验聚合参数' in args[3] and "TypeError: unexpected keyword argument 'status'" in args[3]
    assert h.operation.counts()['needs_review'] == 1
    assert h.operation.counts()['succeeded'] == 1
    assert h.operation.counts()['failed'] == 0
    assert h._automation_checkpoint['tasks'][0]['result'] == 'needs_review'
    assert ('detect', 'next', 0) in h.trace
    assert not any('自动化失败' in str(c) for c in h._automation_log.call_args_list)
