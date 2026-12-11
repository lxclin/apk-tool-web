"""Offline regression for final-read deadlines and same-run display handoff."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess

import pytest

from automation_adaptation import (detect_aggregation_with_one_retry, detection_field_issue,
    verify_backend_for_replay_via_api, build_backend_submission_payload, _find_backend_package_record)
from automation_timing import ElapsedBudget, operation_budget, operation_timeout
from detection_display_handoff import handoff_identity, current_process_crashed


PACKAGE = 'com.example.game'


def fields(attribution='Adjust'):
    return {'ok': True, '最终判断': 'MAX聚合（强关系证据确认）',
            '初始Activity': PACKAGE+'.MainActivity', '归因平台': attribution,
            'SDK列表': [{'名称': 'AppLovin', 'key': 'example-max-key'}],
            '插屏聚合id': '0123456789abcdef', '激励视频聚合id': 'fedcba9876543210',
            '_detector_package': PACKAGE, '_detector_pid': '42',
            '_autodetector_report_complete': True, '_af_key_status': 'missing'}


def test_final_read_reuses_outer_timer_and_does_not_retry_logcat_internally():
    from gui import APKToolApp
    app = SimpleNamespace(_cached_uid='10123', _automation_raw_log_archive=None,
                          _automation_report_event=Mock())
    with operation_budget(12) as outer, patch('gui.extract_logcat_fields') as read:
        def observe(**kwargs):
            with operation_budget(50, reuse_parent=True) as current:
                assert current is outer
            assert kwargs['attempts'] == 1 and kwargs['timeout_seconds'] == 4
            assert kwargs['optional_af_budget_seconds'] == 3
            return {'ok': True}
        read.side_effect = observe
        APKToolApp._automation_extract_logcat_fields(app, force_supplements=True)


def test_reuse_parent_cannot_expand_a_smaller_child_allowance():
    with operation_budget(90), operation_budget(12, reuse_parent=True):
        assert 0 < operation_timeout(90) <= 12


def test_timeout_after_log_parse_keeps_fields_and_does_not_retry_transport():
    import adb_pusher
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')) as run, \
         patch('adb_pusher.parse_autodetector_fields', return_value=fields()), \
         patch('adb_pusher.supplement_applovin_sdk_key_static',
               side_effect=subprocess.TimeoutExpired('supplement', 12)), \
         patch('adb_pusher.get_adb_connection_state') as state:
        result = adb_pusher.extract_logcat_fields(uid='10123', attempts=3)
    assert result['插屏聚合id'] == fields()['插屏聚合id']
    assert result['_supplement_timeout_stage'] == 'applovin_key_static'
    assert result['_device_supplements_deferred'] and not result['ok']
    assert '_runtime_code' not in result
    assert run.call_count == 1
    state.assert_not_called()


@pytest.mark.parametrize('read_seconds,expected', [(11, True), (13, False)])
def test_post_read_runtime_check_does_not_retroactively_expire_completed_read(read_seconds, expected):
    now = [0]
    def timer(seconds):
        return ElapsedBudget(seconds, clock=lambda: now[0], wall_clock=lambda: now[0])
    def read():
        now[0] += read_seconds
        return fields()
    calls = [0]
    def runtime():
        calls[0] += 1
        if calls[0] == 2:
            now[0] += 3
        return {'ok': True}
    with patch('automation_timing.ElapsedBudget', side_effect=timer):
        result = detect_aggregation_with_one_retry(PACKAGE, fields,
            first_fields=dict(fields(), _device_supplements_deferred=True),
            final_supplement_fields=read, runtime_check=runtime,
            restart_app=Mock(), sleep=lambda _: None)
    assert result['ok'] is expected
    if not expected:
        assert result['code'] == 'DETECTION_SUPPLEMENT_FAILED'


@pytest.mark.parametrize('attribution,limit', [('Adjust, AppsFlyer', 3), ('AppsFlyer', 12)])
def test_required_activity_precedes_optional_af_and_af_only_keeps_full_budget(attribution, limit):
    import adb_pusher
    order = []
    data = fields(attribution)
    def activity(value, *args, **kwargs):
        order.append('activity')
        return value
    def af(value, *args, **kwargs):
        order.append('af')
        assert 0 < operation_timeout(30) <= limit
        if limit == 12:
            assert operation_timeout(30) > 10
        return value
    with ExitStack() as stack:
        stack.enter_context(patch('adb_pusher.get_adb_path', return_value='adb'))
        stack.enter_context(patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')))
        stack.enter_context(patch('adb_pusher.parse_autodetector_fields', return_value=data))
        stack.enter_context(patch('adb_pusher.supplement_applovin_sdk_key_static', side_effect=lambda f,*a,**k:f))
        stack.enter_context(patch('adb_pusher.supplement_initial_activity', side_effect=activity))
        stack.enter_context(patch('adb_pusher.supplement_af_key', side_effect=af))
        with operation_budget(12):
            result = adb_pusher.extract_logcat_fields(uid='10123', optional_af_budget_seconds=3)
    assert order == ['activity', 'af']
    assert result['_af_key_status'] == 'missing'  # no candidate promotion


@pytest.mark.parametrize('extra', [
    {'_autodetector_report_complete': False}, {'_device_supplements_deferred': True},
    {'_detector_package': 'com.other.app'}, {'_detector_pid': ''},
    {'_runtime_code': 'APP_CRASHED'}, {'_af_key_status': 'conflict'},
    {'_detection_environment_review': True}, {'_foreground_review_required': True},
    {'_max_prefs_pending_validation': True}, {'初始Activity': ''},
    {'_aggregation_evidence_conflict': 'platform mismatch'},
])
def test_unconfirmed_parameters_never_qualify_for_handoff(extra):
    assert handoff_identity(dict(fields(), **extra), PACKAGE) is None


def test_missing_af_remains_missing_and_field_changes_invalidate_identity():
    data = fields('AppsFlyer')
    before = deepcopy(data)
    assert detection_field_issue(data)[0] == 'AF_KEY_EMPTY'
    identity = handoff_identity(data, PACKAGE)
    assert identity and data == before
    assert handoff_identity(dict(data, 插屏聚合id='1111111111111112'), PACKAGE) != identity


def test_backend_handoff_check_allows_only_existing_af_trial_and_stays_read_only():
    data=fields('AppsFlyer')
    record=build_backend_submission_payload(deepcopy(data),PACKAGE)
    with patch('automation_adaptation._find_backend_package_record',return_value=record) as read:
        result=verify_backend_for_replay_via_api(data,PACKAGE,api_url='http://example.test/list',
            x_token='configured',token='configured',allow_missing_af_key=True,timeout_seconds=4)
        assert result['ok']
        assert read.call_args.kwargs['timeout_seconds']==4
        assert read.call_args.kwargs['total_timeout_seconds']==4
        read.reset_mock()
        assert not verify_backend_for_replay_via_api(data,PACKAGE,api_url='http://example.test/list',
            x_token='configured',token='configured')['ok']
        read.assert_not_called()


def test_short_readback_budget_is_shared_across_pages_and_does_not_apply_ten_second_floor():
    now=[0]
    timeouts=[]
    def post(*args,**kwargs):
        timeouts.append(kwargs['timeout'])
        now[0]+=2
        page=kwargs['json']['page']
        record={'package_name':PACKAGE if page==2 else 'com.other.app','id':str(page)}
        return SimpleNamespace(raise_for_status=lambda:None,
            json=lambda:{'code':200,'data':{'total':2,'data':[record]}})
    with patch('automation_adaptation.time.monotonic',side_effect=lambda:now[0]), \
         pytest.raises(ValueError,match='总时间预算'):
        _find_backend_package_record(SimpleNamespace(post=post),list_url='http://example.test/list',
            headers={},query={'package_name':PACKAGE,'limit':1},timeout_seconds=3,total_timeout_seconds=3)
    assert timeouts==[3,1]


@pytest.mark.parametrize('extra', [{'_af_key_status':'conflict'}, {'初始Activity':''},
                                 {'_runtime_code':'APP_CRASHED'}])
def test_optional_backend_check_does_not_bypass_other_field_guards(extra):
    with patch('automation_adaptation._find_backend_package_record') as read:
        result=verify_backend_for_replay_via_api(dict(fields('AppsFlyer'),**extra),PACKAGE,
            api_url='http://example.test/list',x_token='configured',token='configured',allow_missing_af_key=True)
    assert not result['ok']
    read.assert_not_called()


@pytest.mark.parametrize('proof,skipped', [(None, False), ({'verified': True}, True)])
def test_handoff_only_skips_detector_restart_and_never_marks_af_or_replay_success(proof, skipped):
    restart = Mock(return_value=(True, 'restarted'))
    data = fields('AppsFlyer')
    result = detect_aggregation_with_one_retry(PACKAGE, lambda:dict(data), first_fields=data,
        restart_app=restart, wait_seconds=0, sleep=lambda _: None,
        detection_display_handoff=Mock(return_value=proof))
    assert not result['ok'] and result['code'] == 'AF_KEY_EMPTY'
    assert result['fields'].get('_af_key_status') == 'missing'
    assert bool(result['fields'].get('_detection_restart_skipped_display')) == skipped
    assert restart.call_count == (0 if skipped else 1)


def test_cancellation_during_handoff_keeps_cancellation_and_never_restarts():
    stop = Event(); restart = Mock()
    def capture(_):
        stop.set()
        return {'verified': True}
    result = detect_aggregation_with_one_retry(PACKAGE, fields, first_fields=fields('AppsFlyer'),
        stop_event=stop, restart_app=restart, detection_display_handoff=capture)
    assert result['code'] == 'AUTOMATION_STOPPED' and not result['ok']
    restart.assert_not_called()


def test_crash_after_handoff_is_not_hidden_by_earlier_display():
    result = detect_aggregation_with_one_retry(PACKAGE, fields, first_fields=fields('AppsFlyer'),
        detection_display_handoff=lambda _: {'verified': True},
        runtime_check=lambda: {'ok':False, 'code':'APP_CRASHED', 'message':'new native crash'})
    assert not result['ok'] and result['code'] == 'APP_CRASHED'


def host(tmp_path):
    from gui import APKToolApp, RawLogArchive
    app = object.__new__(APKToolApp)
    recorder = object.__new__(RawLogArchive)
    recorder.uid='10123'; recorder.package=PACKAGE; recorder.device_serial='serial-1'
    recorder.path=tmp_path/'automation_logs'/'2026-11-09'/'report.logcat.log'
    recorder.snapshot=Mock(return_value={'status':'recording', 'had_interruptions':False,
                                        'uid':'10123', 'device_serial':'serial-1'})
    recorder.detection_lines=Mock(return_value=[])
    recorder.display_observations=Mock(return_value=[{'platform':'max', 'ad_type':'interstitial',
        'ad_unit_id':'0123456789abcdef'}])
    app._automation_raw_log_archive=recorder
    app._automation_report_path=str(tmp_path/'automation_reports'/'2026-11-09'/'report.json')
    app._automation_context_version=1; app._automation_launch_started_at=1
    app._automation_fields=fields(); app._automation_stop_event=Event()
    app._automation_current_package_name=lambda:PACKAGE
    app._automation_current_appid=lambda:'appid-1'
    app._automation_report_event=Mock()
    for name in ['cp_adapt_api_url_var','cp_adapt_x_token_var','cp_adapt_token_var']:
        setattr(app,name,SimpleNamespace(get=lambda:'configured'))
    return app


def verified(pid='42'):
    return {'ok':True,'code':'AGGREGATION_REPLAY_PARTIAL_SUCCESS',
            'interstitial':{'required':True,'displayed':True},
            'rewarded':{'required':True,'displayed':False},
            'current_display_verification':{'pid':pid}}


def test_capture_and_reuse_both_check_backend_device_and_do_not_launch(tmp_path):
    from gui import APKToolApp
    app=host(tmp_path)
    with patch('gui.app_data_dir',return_value=tmp_path), \
         patch('gui.get_adb_path',return_value='adb'), \
         patch('gui.verify_backend_for_replay_via_api',return_value={'ok':True}) as backend, \
         patch('gui.check_current_device_replay',side_effect=lambda *a,**k:verified()) as device, \
         patch.object(APKToolApp,'_automation_replay_with_id_rotation_bounded_sync') as launch:
        proof=app._automation_detection_display_sync()
        assert proof['verified']
        result=app._automation_replay_with_id_rotation_sync()
    assert result['detection_display_reused'] and result['interstitial']['displayed']
    assert not result['rewarded']['displayed']
    assert backend.call_count==2 and device.call_count==2
    assert device.call_args.kwargs['expected_serial']=='serial-1'
    assert device.call_args.kwargs['not_before']==1
    events=[c for c in app._automation_report_event.call_args_list if c.args[0]=='replay_attempt']
    assert events[0].kwargs['details']['source']=='same_run_detection_display_handoff'
    assert result['replay_timing']['rounds']==[]
    launch.assert_not_called()


@pytest.mark.parametrize('change', ['unchanged', 'changed_before', 'changed_after', 'other_ad_unit',
                                    'unverified', 'older_run', 'other_report'])
def test_late_display_reuse_requires_unchanged_backend_write_for_current_run(tmp_path, change):
    from datetime import datetime, timezone
    from automation_adaptation import derive_backend_submit_url
    from gui import APKToolApp

    app = host(tmp_path)
    app._automation_launch_started_at = 1000
    app.cp_adapt_api_url_var = SimpleNamespace(get=lambda: 'http://example.test/cp_adapt/list')
    recorder = app._automation_raw_log_archive
    observations = recorder.display_observations.return_value
    recorder.display_observations.return_value = []
    fields_now = app._automation_fields
    fields_now['插屏聚合id'] += ', aedcba9876543210'
    payload = build_backend_submission_payload(fields_now, PACKAGE)
    receipt = {'package_name': PACKAGE, 'verified': change != 'unverified',
               'endpoint': derive_backend_submit_url(app.cp_adapt_api_url_var.get()),
               'created_at': datetime.fromtimestamp(999 if change == 'older_run' else 1001, timezone.utc).isoformat(),
               **{stage: dict(payload) for stage in ('before', 'submitted', 'after')}}
    if change == 'changed_before':
        receipt['before']['aggr_chaping_id'] = '1111111111111111'
    if change == 'changed_after':
        receipt['after']['aggr_chaping_id'] = '1111111111111111'
    if change == 'other_ad_unit':
        for stage in ('before', 'submitted', 'after'):
            receipt[stage]['aggr_chaping_id'] = 'aedcba9876543210'
    accepted = change == 'unchanged'
    with patch('gui.app_data_dir', return_value=tmp_path), \
         patch('gui.get_adb_path', return_value='adb'), \
         patch('detection_display_handoff.read_local_receipt', return_value=receipt), \
         patch('gui.verify_backend_for_replay_via_api', return_value={'ok': True}) as backend, \
         patch('gui.check_current_device_replay', return_value=verified()) as device, \
         patch.object(APKToolApp, '_automation_replay_with_id_rotation_bounded_sync', return_value={'ok': False}) as launch:
        assert app._automation_detection_display_sync() is None
        app._automation_replay_candidate_receipt = (
            'another-report' if change == 'other_report' else app._automation_report_path,
            app._automation_context_version, tmp_path / 'receipt.json')
        recorder.display_observations.return_value = observations
        result = app._automation_replay_with_id_rotation_sync()
    assert bool(result.get('detection_display_reused')) is accepted
    assert launch.called is not accepted
    assert backend.called is accepted and device.called is accepted
    if accepted:
        assert '_automation_replay_candidate_receipt' not in app.__dict__
        assert device.call_args.args[4].ids_for('interstitial') == ('0123456789abcdef',)
        events = [call for call in app._automation_report_event.call_args_list if call.args[0] == 'detection_display_reused']
        assert events[0].kwargs['details']['unchanged_backend_receipt_used']


@pytest.mark.parametrize('retry', [False, True])
def test_submission_receipt_is_eligible_for_late_display_only_without_retry(tmp_path, retry):
    app = host(tmp_path)
    app._automation_set_batch_stage = Mock()
    app.cp_adapt_assign_var = SimpleNamespace(get=lambda: 'rain')
    receipt = str(tmp_path / 'receipt.json')
    success = {'ok': True, 'snapshot_path': receipt}

    def execute(operation, **kwargs):
        if retry:
            with pytest.raises(RuntimeError, match='连接异常'):
                operation()
        return operation()

    responses = [{'ok': False, 'message': '连接异常'}, success] if retry else [success]
    with patch('gui.private_feature_enabled', return_value=True), \
         patch('gui.submit_backend_via_api', side_effect=responses), \
         patch('gui.is_transient_automation_error', return_value=True), \
         patch('gui.run_with_retry', side_effect=execute):
        assert app._automation_submit_backend_sync() == success
    assert app._automation_last_backend_receipt == receipt
    expected = (app._automation_report_path, app._automation_context_version, receipt)
    assert app.__dict__.get('_automation_replay_candidate_receipt') == (None if retry else expected)


@pytest.mark.parametrize('change', ['backend', 'pid', 'fields', 'context', 'archive-gap', 'cancel', 'crash'])
def test_reuse_falls_back_when_any_identity_or_runtime_evidence_changes(tmp_path,change):
    app=host(tmp_path)
    with patch('gui.app_data_dir',return_value=tmp_path), \
         patch('gui.get_adb_path',return_value='adb'), \
         patch('gui.verify_backend_for_replay_via_api',return_value={'ok':True}) as backend, \
         patch('gui.check_current_device_replay',side_effect=lambda *a,**k:verified()) as device:
        assert app._automation_detection_display_sync()
        if change=='backend':backend.return_value={'ok':False}
        if change=='pid':device.side_effect=lambda *a,**k:verified('99')
        if change=='fields':app._automation_fields['激励视频聚合id']='1111111111111112'
        if change=='context':app._automation_context_version=2
        if change=='archive-gap':app._automation_raw_log_archive.snapshot.return_value['had_interruptions']=True
        if change=='cancel':app._automation_stop_event.set()
        if change=='crash':app._automation_raw_log_archive.detection_lines.return_value=[
            '11-09 12:00:10.000 99 99 F DEBUG : Cmdline: '+PACKAGE,
            '11-09 12:00:10.000 99 99 F DEBUG : pid: 42, tid: 42, name: UnityMain  >>> '+PACKAGE+' <<<',
            '11-09 12:00:10.000 99 99 F DEBUG : signal 6 (SIGABRT), code -1 (SI_QUEUE)']
        assert app._automation_detection_display_sync(reuse=True) is None


def test_capture_cannot_reuse_existing_backend_mismatch_or_compatibility_trial(tmp_path):
    app=host(tmp_path)
    with patch('gui.app_data_dir',return_value=tmp_path), \
         patch('gui.verify_backend_for_replay_via_api',return_value={'ok':False}), \
         patch('gui.check_current_device_replay') as device:
        assert app._automation_detection_display_sync() is None
        app.admob_compatibility_var=SimpleNamespace(get=lambda:True)
        assert app._automation_detection_display_sync() is None
        device.assert_not_called()


@pytest.mark.parametrize('tag,level,body,expected', [
    ('AndroidRuntime','E','FATAL EXCEPTION: main',True),
    ('libc','F','Fatal signal 6 (SIGABRT)',True),
    ('CRASH','E','signal 11 (SIGSEGV)',True),
    ('example.game','F','java_vm_ext.cc:594] JNI DETECTED ERROR IN APPLICATION',True),
    ('[ZG:D]','D','ZGSDK.AutoDetector: quoted Fatal signal 6',False),
    ('Unity','I','NoSuchFieldException during optional reflection',False),
])
def test_refusal_guard_uses_actual_crash_records_not_copied_sdk_text(tag,level,body,expected):
    line=f'11-09 12:00:10.000 42 42 {level} {tag} : {body}'
    assert current_process_crashed([line],PACKAGE,'42') is expected
    assert not current_process_crashed([line],PACKAGE,'99')
