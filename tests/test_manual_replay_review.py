from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import json
import time

import pytest

from ad_replay import ReplayExpectation
from automation_report import AutomationReportStore
from gui import APKToolApp
from manual_replay_review import (current_task_context, display_check_message,
                                 read_manual_max_replay_fields, replay_check_failure_message)
from replay_reconciliation import check_current_device_replay, verified_current_display

UNIT = 'abcdef0123456789'
FIELDS = {'最终判断': 'MAX聚合（自动化检测确认）', '插屏聚合id': UNIT,
          '激励视频聚合id': '', '归因平台': 'AppsFlyer', '初始Activity': 'com.demo.Main'}
NOW = datetime(2026, 10, 29, 15, 58).timestamp()


def report(store, *, package='com.demo', appid='app-one', code='REPLAY_UNVERIFIED', fields=None):
    p = store.begin_task(package_name=package, appid=appid, task_gid='task-one')
    store.add_event(p, 'fields', data={'fields': FIELDS if fields is None else fields})
    store.finish(p, status='needs_review', result_code=code)
    return p


def chain(*, sid='one', pid='123', unit=UNIT, platform='MAX', kind='interstitial'):
    return [f'10-29 15:57:{10+i:02}.000 {pid} {pid} D [ZG:D] : '
            'ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
                'status': status, 'platform': platform, 'adUnitId': unit,
                'adType': kind, 'session_id': sid})
            for i, status in enumerate(('load_success', 'display_start', 'display_success'))]


def test_recent_complete_record_resolves_without_mutating_fields(tmp_path):
    store = AutomationReportStore(str(tmp_path)); p = report(store)
    c = current_task_context(store, 'com.demo', 'app-one')
    assert c['path'] == p and c['task_gid'] == 'task-one'
    c['fields']['插屏聚合id'] = 'wrong'
    assert store.load(p)['fields']['插屏聚合id'] == UNIT
    assert c['not_before'] == datetime.fromisoformat(store.load(p)['finished_at']).timestamp()


@pytest.mark.parametrize('change', ['appid', 'package', 'running', 'blacklist', 'white', 'unknown',
                                    'inferred', 'conflict', 'runtime', 'no_ids', 'old', 'future'])
def test_invalid_or_unrelated_task_is_not_used(tmp_path, change):
    store = AutomationReportStore(str(tmp_path)); p = report(store)
    d = store.load(p)
    if change == 'appid': d['appid'] = 'other'
    if change == 'package': d['package_name'] = 'com.other'
    if change == 'running': d['status'] = 'running'
    if change == 'blacklist': d['result_code'] = 'BLACKLISTED'
    if change == 'white': d['result_code'] = 'SUSPECTED_WHITE_NOT_ADAPTED'
    if change == 'unknown': d['fields']['最终判断'] = '未检测到主要聚合平台'
    if change == 'inferred':
        from automation_adaptation import INFERRED_MAX_VERDICT
        d['fields'].update(最终判断=INFERRED_MAX_VERDICT, _max_aggregation_type_inferred=True)
    if change == 'conflict': d['fields']['_aggregation_evidence_conflict'] = True
    if change == 'runtime': d['fields']['_runtime_code'] = 'APP_CRASHED'
    if change == 'no_ids': d['fields']['插屏聚合id'] = ''
    if change in {'old', 'future'}:
        d['updated_at'] = datetime.fromtimestamp(time.time()+(-49*3600 if change=='old' else 60)).astimezone().isoformat()
    store._write(p,d)
    assert current_task_context(store,'com.demo','app-one') is None


def test_newer_blacklist_or_changed_appid_blocks_older_replay_context(tmp_path):
    store = AutomationReportStore(str(tmp_path)); report(store)
    p = report(store, code='BLACKLISTED', appid='other')
    d = store.load(p);d['updated_at'] = datetime.fromtimestamp(time.time()+1).astimezone().isoformat()
    store._write(p,d)
    assert current_task_context(store,'com.demo','app-one') is None


@pytest.mark.parametrize('change,code', [
    ('appid', 'APPID_CHANGED'), ('running', 'TASK_RUNNING'),
    ('white', 'NOT_REPLAY_TASK'), ('conflict', 'UNCONFIRMED_PARAMETERS'),
    ('no_ids', 'NO_AD_IDS'), ('old', 'TASK_EXPIRED'),
])
def test_context_rejection_explains_the_actual_blocker_without_changing_record(tmp_path, change, code):
    store = AutomationReportStore(str(tmp_path)); p = report(store)
    row = store.load(p)
    if change == 'appid': row['appid'] = 'other'
    if change == 'running': row.update(status='running', finished_at=None)
    if change == 'white': row['result_code'] = 'SUSPECTED_WHITE_PACKAGE'
    if change == 'conflict': row['fields']['_aggregation_evidence_conflict'] = True
    if change == 'no_ids': row['fields']['插屏聚合id'] = ''
    if change == 'old': row['updated_at'] = datetime.fromtimestamp(time.time()-49*3600).astimezone().isoformat()
    store._write(p, row); before = Path(p).read_bytes(); diagnostic = {}
    assert current_task_context(store, 'com.demo', 'app-one', diagnostics=diagnostic) is None
    assert diagnostic['code'] == code
    assert '原任务结果未更改' in replay_check_failure_message(diagnostic)
    assert Path(p).read_bytes() == before


def test_no_matching_task_reports_a_missing_task_instead_of_failed_display(tmp_path):
    diagnostic = {}
    assert current_task_context(AutomationReportStore(str(tmp_path)), 'com.demo', 'app-one',
                                diagnostics=diagnostic) is None
    assert diagnostic['code'] == 'NO_RECENT_TASK'
    assert '可关联任务' in replay_check_failure_message(diagnostic)


def test_explicit_backend_recovery_only_admits_known_inconclusive_tasks(tmp_path):
    store = AutomationReportStore(str(tmp_path))
    p = store.begin_task(package_name='com.demo', appid='app-one', task_gid='12345')
    store.finish(p, status='skipped', result_code='AGGREGATION_TYPE_EMPTY_NOT_ADAPTED')
    assert current_task_context(store, 'com.demo', 'app-one') is None
    context = current_task_context(store, 'com.demo', 'app-one', allow_backend_recovery=True)
    assert context['backend_recovery'] and context['task_gid'] == '12345'
    row = store.load(p)
    row['result_code'] = 'SUSPECTED_WHITE_PACKAGE'
    store._write(p, row)
    assert current_task_context(store, 'com.demo', 'app-one', allow_backend_recovery=True,
                                bound_task_gid='12345') is None


@pytest.mark.parametrize('override', [{}, {'block_ps': 'blocked'}, {'up2_appid': 'other'},
    {'aggr_jilishipin_id': UNIT}, {'is_adapted': False}, {'aggr_platform': 'admob'}])
def test_explicit_backend_max_requires_matching_identity_and_distinct_valid_units(monkeypatch, override):
    appid = 'a' * 32
    row = dict(package_name='com.demo', up2_appid=appid, is_adapted=True,
        aggr_platform='max', aggr_chaping_id=UNIT, aggr_jilishipin_id='edcba9876543210f') | override
    monkeypatch.setattr('manual_replay_review._find_backend_package_record', lambda *args, **kwargs: row)
    fields = read_manual_max_replay_fields('com.demo', appid,
        api_url='http://backend.test/admin/gd_web/overseas/cp_adapt/list', x_token='x', token='t')
    assert bool(fields) == (not override)
    if fields:
        assert fields['插屏聚合id'] == UNIT


def test_current_read_can_use_fresh_three_step_same_session_anchor_only_when_enabled():
    ex = ReplayExpectation.from_values(UNIT,'','MAX')
    assert not verified_current_display(chain(),ex,pid='123',now=NOW)
    r = verified_current_display(chain(),ex,pid='123',now=NOW,allow_loaded_anchor=True)
    assert r['ok'] and r['interstitial']['displayed']


@pytest.mark.parametrize('change', ['display_only', 'load_only', 'no_display_start', 'split_session',
                                    'split_pid', 'wrong_unit', 'wrong_platform', 'wrong_kind', 'old',
                                    'future', 'before_task', 'failed'])
def test_loaded_anchor_keeps_negative_guards(change):
    logs=chain();lower=0
    if change=='display_only':logs=logs[-1:]
    if change=='load_only':logs=logs[:1]
    if change=='no_display_start':logs=[logs[0],logs[2]]
    if change=='split_session':logs[-1]=chain(sid='other')[-1]
    if change=='split_pid':logs[-1]=chain(pid='124')[-1]
    if change=='wrong_unit':logs=chain(unit='fedcba9876543210')
    if change=='wrong_platform':logs=chain(platform='TOPON')
    if change=='wrong_kind':logs=chain(kind='rewarded')
    if change=='old':logs=[l.replace('15:57:', '14:57:') for l in logs]
    if change=='future':logs=[l.replace('15:57:', '16:57:') for l in logs]
    if change=='before_task':lower=NOW-10
    if change=='failed':logs.insert(2,logs[1].replace('display_start','load_failed'))
    assert not verified_current_display(logs,ReplayExpectation.from_values(UNIT,'','MAX'),
        pid='123',now=NOW,not_before=lower,allow_loaded_anchor=True)


def test_empty_shell_log_uses_only_same_serial_uid_readonly_root_fallback(monkeypatch):
    monkeypatch.setattr('replay_reconciliation.time.time',lambda:NOW)
    commands=[]
    def run(cmd,**kw):
        commands.append(cmd);args=cmd[3:] if '-s' in cmd else cmd[1:]
        if args==['get-serialno']:s='serial-one'
        elif args[:2]==['shell','cat']:
            s=json.dumps({'data':[{'packageName':'com.demo','appId':'app-one','taskUUID':'mediation_test_snow'}]})
        elif args[:4]==['shell','pm','list','packages']:s='package:com.demo'
        elif args[:2]==['shell','ps']:s='PID NAME\n123 com.demo'
        elif args[:2]==['shell','date']:s=str(int(NOW))
        elif args[0]=='logcat':s=''
        elif args[:4]==['exec-out','su','0','logcat']:s='\n'.join(chain())
        else:raise AssertionError(cmd)
        return SimpleNamespace(returncode=0,stdout=s)
    r=check_current_device_replay('adb','com.demo','app-one','10001',
        ReplayExpectation.from_values(UNIT,'','MAX'),runner=run,allow_loaded_anchor=True)
    assert r['ok']
    root=[c for c in commands if 'exec-out' in c]
    assert len(root)==1 and root[0][:3]==['adb','-s','serial-one']
    assert root[0][root[0].index('--uid')+1]=='10001'
    assert not any(x in c for c in commands for x in ['start','force-stop','push','clear','-c'])


@pytest.mark.parametrize('with_missing_interstitial', [False, True])
def test_captured_load_and_live_display_are_merged_in_order(monkeypatch, with_missing_interstitial):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    reward_id = '1234567890abcdef'
    logs = chain(unit=reward_id, kind='rewarded') if with_missing_interstitial else chain()
    live = logs[1:]
    if with_missing_interstitial:
        prefix, payload = chain(sid='interstitial')[0].split('extra = ')
        failure = json.loads(payload)
        failure.update(status='load_failed', errorCode=204, errorMessage='No Fill')
        live.append(prefix + 'extra = ' + json.dumps(failure))
    def run(cmd, **kwargs):
        args = cmd[3:]
        assert cmd[:3] == ['adb', '-s', 'serial-one']
        if args == ['get-serialno']: value = 'serial-one'
        elif args[:2] == ['shell', 'cat']:
            value = json.dumps({'data': [{'packageName': 'com.demo', 'appId': 'app-one',
                                         'taskUUID': 'mediation_test_snow'}]})
        elif args[:4] == ['shell', 'pm', 'list', 'packages']: value = 'package:com.demo'
        elif args[:2] == ['shell', 'ps']: value = 'PID NAME\n123 com.demo'
        elif args[:2] == ['shell', 'date']: value = str(int(NOW))
        else: value = '\n'.join(live)
        return SimpleNamespace(returncode=0, stdout=value)
    result = check_current_device_replay('adb', 'com.demo', 'app-one', '10001',
        ReplayExpectation.from_values(UNIT, reward_id if with_missing_interstitial else '', 'MAX'),
        expected_serial='serial-one',
        captured_lines=logs[:1], merge_captured=True, runner=run, allow_loaded_anchor=True)
    if with_missing_interstitial:
        assert result['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
        assert result['interstitial']['last_failure_reason'] == 'No Fill'
        assert result['rewarded']['displayed']
    else:
        assert result['code'] == 'AGGREGATION_REPLAY_SUCCESS'
    assert result['current_display_verification']['source'] == 'current target UID log capture'


@pytest.mark.parametrize('case,expected', [
    ('not_running', 'PROCESS_NOT_RUNNING'), ('wrong_mode', 'CONFIG_MISMATCH'),
    ('no_logs', 'NO_LOGS'), ('no_target', 'NO_TARGET_EVENTS'),
    ('load_only', 'DISPLAY_NOT_CONFIRMED'), ('load_failed', 'TARGET_LOAD_FAILED'),
    ('timeout', 'READ_TIMEOUT'), ('clock', 'CLOCK_MISMATCH'),
    ('pid_changed', 'IDENTITY_CHANGED'), ('success', 'VERIFIED'),
])
def test_readonly_verification_distinguishes_failure_from_missing_evidence(monkeypatch, case, expected):
    import subprocess
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    diagnostic = {}; commands = []; process_reads = 0
    logs = chain()
    if case == 'load_only': logs = logs[:1]
    if case == 'no_target': logs = chain(unit='other-unit')
    if case == 'no_logs': logs = []
    if case == 'load_failed':
        prefix, payload = logs[0].split('extra = ')
        data = json.loads(payload)
        data.update(status='load_failed', platform='ADMOB', errorCode=3, errorMessage='No fill.')
        logs = [prefix + 'extra = ' + json.dumps(data)]
    def run(cmd, **kwargs):
        nonlocal process_reads
        commands.append(cmd); args = cmd[3:] if '-s' in cmd else cmd[1:]
        if case == 'timeout': raise subprocess.TimeoutExpired(cmd, 1)
        if args == ['get-serialno']: value = 'serial-one'
        elif args[:2] == ['shell', 'cat']:
            value = json.dumps({'data': [{'packageName': 'com.demo', 'appId': 'app-one',
                'taskUUID': 'test_snow' if case == 'wrong_mode' else 'mediation_test_snow'}]})
        elif args[:4] == ['shell', 'pm', 'list', 'packages']: value = 'package:com.demo'
        elif args[:2] == ['shell', 'ps']:
            process_reads += 1
            value = 'PID NAME' if case == 'not_running' else (
                'PID NAME\n124 com.demo' if case == 'pid_changed' and process_reads > 1 else
                'PID NAME\n123 com.demo')
        elif args[:2] == ['shell', 'date']: value = str(int(NOW + (300 if case == 'clock' else 0)))
        elif args[0] == 'logcat' or args[:4] == ['exec-out', 'su', '0', 'logcat']:
            value = '\n'.join(logs)
        else: raise AssertionError(cmd)
        return SimpleNamespace(returncode=0, stdout=value)
    result = check_current_device_replay('adb', 'com.demo', 'app-one', '10001',
        ReplayExpectation.from_values(UNIT, '', 'AdMob' if case == 'load_failed' else 'MAX'),
        runner=run, diagnostics=diagnostic,
        allow_loaded_anchor=True)
    assert diagnostic['code'] == expected
    assert bool(result and result['ok']) == (case == 'success')
    if case == 'load_failed':
        assert 'No fill.' in replay_check_failure_message(diagnostic)
    assert not any(x in cmd for cmd in commands for x in ['start', 'force-stop', 'push', 'clear', '-c'])


def app_for_check(tmp_path):
    a=object.__new__(APKToolApp)
    a._automation_report_store=AutomationReportStore(str(tmp_path));report(a._automation_report_store)
    a.pkg_entry=SimpleNamespace(get=lambda:'com.demo')
    a.appid_entry=SimpleNamespace(get=lambda:'app-one')
    a.task_uuid_var=SimpleNamespace(get=lambda:'mediation_test_snow')
    a._automation_running=False;a._automation_context_version=1
    a._safe_after=lambda _,fn,*args:fn(*args)
    a.manual_replay_status_var=Mock();a._console_line=Mock()
    a._automation_access_allowed=lambda:True
    a._apply_verified_adb_replay_context=Mock()
    return a


@pytest.mark.parametrize('sync',[False,True])
def test_optional_check_never_writes_task_unless_explicit_sync(monkeypatch,tmp_path,sync):
    a=app_for_check(tmp_path);before=list(tmp_path.rglob('*.json'))
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    monkeypatch.setattr('gui.get_app_uid',lambda _: (True,'10001'))
    monkeypatch.setattr('gui.get_adb_path',lambda:'adb')
    monkeypatch.setattr('gui.check_current_device_replay',lambda *args,**kw:{'ok':True,'interstitial':{'displayed':True}})
    a._on_verify_adb_replay(sync=sync)
    assert list(tmp_path.rglob('*.json'))==before
    assert a._apply_verified_adb_replay_context.call_count == int(sync)
    assert '已确认插屏展示成功' in a.manual_replay_status_var.set.call_args.args[0]


def test_explicit_sync_reconciles_a_backend_config_with_the_bound_task_and_capture(monkeypatch, tmp_path):
    from collections import deque
    from auto_asana.main import AsanaPrecheckTask

    app = app_for_check(tmp_path)
    app._automation_report_store = AutomationReportStore(str(tmp_path/'new_store'))
    app._precheck_tasks = {'row': AsanaPrecheckTask(gid='12345', name='Task', package_name='com.demo',
                                                   up2_appid='app-one', gp_link='')}
    for name in ('cp_adapt_api_url_var', 'cp_adapt_x_token_var', 'cp_adapt_token_var', 'asana_pat_var'):
        setattr(app, name, SimpleNamespace(get=lambda: 'configured'))
    app._manual_replay_capture = dict(package='com.demo', uid='10001', serial='serial-one',
                                      lines=deque(chain()))
    client = Mock()
    client.tasks.get_task.return_value = dict(gid='12345', notes='包名:com.demo\nUP2 appid:app-one',
                                              completed=False)
    client.stories.get_stories_for_task.return_value = []
    monkeypatch.setattr('gui.build_asana_client', lambda _: client)
    monkeypatch.setattr('gui.read_manual_max_replay_fields', lambda *a, **k: dict(FIELDS))
    monkeypatch.setattr('gui.threading.Thread', lambda target, **kw: SimpleNamespace(start=target))
    monkeypatch.setattr('gui.get_app_uid', lambda _: (True, '10001'))
    probe = Mock(return_value={'ok': True, 'interstitial': {'displayed': True}})
    monkeypatch.setattr('gui.check_current_device_replay', probe)

    app._on_verify_adb_replay(sync=True)

    context = app._apply_verified_adb_replay_context.call_args.args[0]
    assert context['backend_recovery'] and context['task_gid'] == '12345'
    assert probe.call_args.kwargs['captured_lines'] == tuple(chain())
    assert probe.call_args.kwargs['expected_serial'] == 'serial-one'
    assert probe.call_args.kwargs['merge_captured'] is True

    app._apply_verified_adb_replay_context.reset_mock()
    probe.reset_mock()
    client.stories.get_stories_for_task.return_value = [
        {'resource_subtype': 'comment_added', 'text': '【APK Tool 页面预检：IAP_ONLY】'}]
    app._on_verify_adb_replay(sync=True)
    probe.assert_not_called()
    app._apply_verified_adb_replay_context.assert_not_called()


@pytest.mark.parametrize('running', ['automation', 'check'])
def test_explicit_check_explains_busy_state_without_starting_another_worker(tmp_path, monkeypatch, running):
    a = app_for_check(tmp_path)
    a._automation_running = running == 'automation'
    a._manual_replay_check_running = running == 'check'
    thread = Mock(); monkeypatch.setattr('gui.threading.Thread', thread)
    a._on_verify_adb_replay(sync=True)
    thread.assert_not_called(); a._apply_verified_adb_replay_context.assert_not_called()
    message = a.manual_replay_status_var.set.call_args.args[0]
    assert ('自动适配正在运行' if running == 'automation' else '正在核验') in message


@pytest.mark.parametrize('error,phrase', [('uid', 'UID'), ('timeout', '读取设备日志超时'),
                                       ('config', '手机当前配置')])
def test_optional_check_displays_device_failure_reason_without_publishing(monkeypatch, tmp_path, error, phrase):
    a = app_for_check(tmp_path)
    monkeypatch.setattr('gui.threading.Thread', lambda target, **kw: SimpleNamespace(start=target))
    monkeypatch.setattr('gui.get_app_uid', lambda _: (error != 'uid', '10001'))
    monkeypatch.setattr('gui.get_adb_path', lambda: 'adb')
    def check(*args, diagnostics=None, **kw):
        diagnostics.update(code='READ_TIMEOUT' if error == 'timeout' else 'CONFIG_MISMATCH')
    monkeypatch.setattr('gui.check_current_device_replay', check)
    a._on_verify_adb_replay(sync=True)
    assert phrase in a.manual_replay_status_var.set.call_args.args[0]
    a._apply_verified_adb_replay_context.assert_not_called()
    assert not a._manual_replay_check_running


@pytest.mark.parametrize('change',['package','appid','mode','context','automation','no_display'])
def test_late_or_incomplete_check_never_syncs(monkeypatch,tmp_path,change):
    a=app_for_check(tmp_path)
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    monkeypatch.setattr('gui.get_app_uid',lambda _: (True,'10001'))
    monkeypatch.setattr('gui.get_adb_path',lambda:'adb')
    def check(*args,**kw):
        if change=='package':a.pkg_entry.get=lambda:'com.other'
        if change=='appid':a.appid_entry.get=lambda:'other'
        if change=='mode':a.task_uuid_var.get=lambda:'test_snow'
        if change=='context':a._automation_context_version+=1
        if change=='automation':a._automation_running=True
        return None if change=='no_display' else {'ok':True,'interstitial':{'displayed':True}}
    monkeypatch.setattr('gui.check_current_device_replay',check)
    a._on_verify_adb_replay(sync=True)
    a._apply_verified_adb_replay_context.assert_not_called()
    assert not a._manual_replay_check_running


def test_sync_binding_never_updates_another_precheck_row():
    a=object.__new__(APKToolApp)
    for n in ['automation_package_var','automation_appid_var','automation_task_gid_var']:setattr(a,n,Mock())
    a._automation_context_version=1;a._automation_log=Mock();a._automation_start_replay=Mock()
    a._precheck_tasks={'wrong':SimpleNamespace(gid='different',package_name='com.other',up2_appid='other'),
        'correct':SimpleNamespace(gid='task-one',package_name='com.demo',up2_appid='app-one')}
    a._apply_verified_adb_replay_context({'package':'com.demo','appid':'app-one','task_gid':'task-one','path':'old.json','fields':FIELDS})
    assert a._automation_precheck_item_id=='correct'
    assert a._automation_active_package_name=='com.demo'
    a._automation_start_replay.assert_called_once_with(snapshot_only=True)


def test_snapshot_sync_without_evidence_does_not_restart_stop_or_publish(monkeypatch,tmp_path):
    a=app_for_check(tmp_path)
    store=a._automation_report_store;old=next(tmp_path.rglob('*.json'));original=old.read_bytes()
    a._automation_report_path=str(old);a._automation_stop_event=Event()
    a.automation_task_gid_var=SimpleNamespace(get=lambda:'task-one')
    a.automation_appid_var=SimpleNamespace(get=lambda:'app-one')
    a._automation_current_package_name=lambda:'com.demo'
    a._automation_log=Mock();a._automation_report_event=Mock();a._automation_set_running=Mock();a._automation_set_status=Mock()
    def begin(mode):a._automation_report_path=store.begin_task(package_name='com.demo',appid='app-one',task_gid='task-one',mode=mode)
    a._automation_begin_report=begin
    a._automation_reconcile_current_replay_sync=Mock(return_value=None)
    a._automation_replay_with_id_rotation_sync=Mock();a._automation_cleanup_current_app_sync=Mock();a._automation_comment_success=Mock()
    a._automation_finish_report=lambda status,code,message:store.finish(a._automation_report_path,status=status,result_code=code,message=message)
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    a._automation_start_replay(snapshot_only=True)
    a._automation_replay_with_id_rotation_sync.assert_not_called()
    a._automation_cleanup_current_app_sync.assert_not_called();a._automation_comment_success.assert_not_called()
    assert old.read_bytes()==original
    assert store.load(a._automation_report_path)['result_code']=='CURRENT_REPLAY_NOT_VERIFIED'


def test_no_success_message_for_unverified_read():
    assert '原任务结果未更改' in display_check_message(None)


@pytest.mark.parametrize(('snapshot_only', 'cleanup_ok'), [(True, False), (False, True), (False, False)])
def test_only_tool_managed_replay_requires_cleanup_to_publish(monkeypatch, tmp_path, snapshot_only, cleanup_ok):
    app = app_for_check(tmp_path)
    store = app._automation_report_store
    old = next(tmp_path.rglob('*.json'))
    original = old.read_bytes()
    app._automation_report_path = str(old)
    app._automation_stop_event = Event()
    app.automation_package_var = app.pkg_entry
    app.automation_task_gid_var = SimpleNamespace(get=lambda: 'task-one')
    app.automation_appid_var = app.appid_entry
    app._automation_current_package_name = lambda: 'com.demo'
    app._automation_fields = FIELDS.copy()
    for name in ('_automation_log', '_automation_report_event', '_automation_set_running',
                 '_automation_stop_log_archive', '_automation_handle_replay_result',
                 '_automation_cleanup_current_app_sync', '_process_watch_begin'):
        setattr(app, name, Mock())
    app._process_watch_context = object()
    listener = app._logcat_proc = Mock()
    replay = {'ok': True, 'code': 'AGGREGATION_REPLAY_SUCCESS', 'interstitial': {'displayed': True}}
    app._automation_reconcile_current_replay_sync = Mock(return_value=replay)
    app._automation_confirm_cleanup_after_replay_sync = Mock(return_value=cleanup_ok)
    app._automation_replay_with_id_rotation_sync = Mock()
    app._automation_comment_success = Mock(side_effect=lambda result: store.finish(
        app._automation_report_path, status='success', result_code=result['code']))
    monkeypatch.setattr('gui.threading.Thread', lambda target, **kw: SimpleNamespace(start=target))

    app._automation_start_replay(snapshot_only=snapshot_only)

    app._automation_replay_with_id_rotation_sync.assert_not_called()
    if snapshot_only:
        app._automation_confirm_cleanup_after_replay_sync.assert_not_called()
        app._automation_cleanup_current_app_sync.assert_not_called()
        app._process_watch_begin.assert_not_called()
        assert app._process_watch_context is None
        assert app._logcat_proc is listener
    else:
        app._automation_confirm_cleanup_after_replay_sync.assert_called_once()
        app._automation_cleanup_current_app_sync.assert_called_once()
        app._process_watch_begin.assert_called_once()
    assert old.read_bytes() == original
    if snapshot_only or cleanup_ok:
        app._automation_comment_success.assert_called_once()
        app._automation_handle_replay_result.assert_called_once()
        assert app._automation_report_path != str(old)
        assert store.load(app._automation_report_path)['result_code'] == 'AGGREGATION_REPLAY_SUCCESS'
    else:
        app._automation_comment_success.assert_not_called()
        app._automation_handle_replay_result.assert_not_called()



def test_parameter_extraction_displays_fields_before_optional_replay_check(monkeypatch):
    a=object.__new__(APKToolApp)
    a._manual_fields_extract_running=False;a.pkg_entry=SimpleNamespace(get=lambda:'com.demo')
    a.status_label=Mock();a._set_buttons_state=Mock();a._console_cmd=Mock();a._console_line=Mock()
    a.manual_replay_status_var=Mock();order=[]
    a._show_fields_popup=lambda r:order.append('popup')
    a._start_manual_replay_watch=lambda *args:order.append('automatic-watch')
    a._safe_after=lambda _,fn,*args:fn(*args)
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    monkeypatch.setattr('gui.check_device',lambda:True)
    monkeypatch.setattr('gui.get_app_uid',lambda _: (True,'10001'))
    monkeypatch.setattr('gui.extract_logcat_fields',lambda **kw:dict(FIELDS,ok=True))
    a._on_extract_fields()
    assert order==['popup','automatic-watch']
    assert '当前回放尚未核验' in a.manual_replay_status_var.set.call_args_list[0].args[0]
    assert not a._manual_fields_extract_running


def test_busy_device_lease_skips_optional_probe_without_a_false_task_error(monkeypatch,tmp_path):
    from contextlib import contextmanager
    a=app_for_check(tmp_path)
    @contextmanager
    def busy():yield False
    monkeypatch.setattr('gui.execution_for',lambda _:SimpleNamespace(try_hold=busy))
    monkeypatch.setattr('gui.threading.Thread',lambda target,**kw:SimpleNamespace(start=target))
    probe=Mock();monkeypatch.setattr('gui.check_current_device_replay',probe)
    a._on_verify_adb_replay()
    probe.assert_not_called();a._apply_verified_adb_replay_context.assert_not_called()
    assert '设备流程繁忙' in a.manual_replay_status_var.set.call_args.args[0]


def test_empty_snapshot_check_does_not_hide_original_task_on_next_attempt(tmp_path):
    store=AutomationReportStore(str(tmp_path));old=report(store)
    probe=store.begin_task(package_name='com.demo',appid='app-one',task_gid='task-one',mode='manual_replay_check')
    store.finish(probe,status='needs_review',result_code='CURRENT_REPLAY_NOT_VERIFIED')
    c=current_task_context(store,'com.demo','app-one')
    assert c['path']==old


@pytest.mark.parametrize('code', ['AGGREGATION_ALREADY_ADAPTED', 'PARAMETER_RETRY_HELD'])
def test_batch_skip_does_not_replace_last_executed_report(tmp_path, code):
    store = AutomationReportStore(str(tmp_path))
    old = report(store)
    skipped = store.begin_task(package_name='com.demo', appid='app-one', task_gid='task-one', mode='batch')
    store.finish(skipped, status='skipped', result_code=code)
    assert current_task_context(store, 'com.demo', 'app-one')['path'] == old


def test_a_newer_task_outcome_still_blocks_after_an_empty_check(tmp_path):
    store=AutomationReportStore(str(tmp_path));report(store)
    p=report(store,code='BLACKLISTED');d=store.load(p)
    d['updated_at']=datetime.fromtimestamp(time.time()+1).astimezone().isoformat();store._write(p,d)
    probe=store.begin_task(package_name='com.demo',appid='app-one',task_gid='task-one',mode='manual_replay_check')
    store.finish(probe,status='needs_review',result_code='CURRENT_REPLAY_NOT_VERIFIED')
    assert current_task_context(store,'com.demo','app-one') is None


def test_saved_sprunki_manual_display_is_verified_without_request_start_fragment():
    logs=(Path(__file__).parent/'fixtures/replay_callbacks/sprunki_manual.txt').read_text().splitlines()
    assert not any('load_start' in l for l in logs)
    r=verified_current_display(logs,ReplayExpectation.from_values('b25c6501d76ab463','','MAX'),
        pid='15609',now=NOW,allow_loaded_anchor=True)
    assert r['code']=='AGGREGATION_REPLAY_SUCCESS'
    assert r['interstitial']['displayed'] and not r['rewarded']['displayed']


def test_same_second_conflicting_outcomes_are_ambiguous_not_selected_by_filename(tmp_path):
    store=AutomationReportStore(str(tmp_path));a=report(store);b=report(store,code='BLACKLISTED')
    first=store.load(a);second=store.load(b);second['updated_at']=first['updated_at'];store._write(b,second)
    assert current_task_context(store,'com.demo','app-one') is None
