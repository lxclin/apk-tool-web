from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from automation_diagnostics import (
    analyze_reports,
    field_snapshot,
    render_text,
    replay_snapshot,
    package_attempt_histories,
)


def test_history_retains_crash_before_permission_blocker_on_same_device():
    first = _report('com.demo', 'failed', 'APP_CRASHED', 1,
        fields={'_launch_diagnostics': {'device_serial': 'device-A',
                'crash_evidence': {'crashed': True, 'rule_id': 'NATIVE_SIGNAL'}}})
    second = _report('com.demo', 'needs_review', 'APP_FOREGROUND_NOT_CONFIRMED', 2,
        fields={'_foreground_review_required': {'status': 'other_foreground'}},
        events=[{'stage':'raw_log_archive_started','data':{'details':{'device_serial':'device-A'}}}])
    first['loaded_rules_version']='old-loaded'; second['loaded_rules_version']='new-loaded'
    rows=package_attempt_histories([second,first])
    assert len(rows)==1 and rows[0]['observations_changed'] and rows[0]['crash_recorded_in_history']
    assert [a['loaded_rules_version'] for a in rows[0]['attempts']]==['old-loaded','new-loaded']
    assert rows[0]['attempts'][-1]['foreground_review']
    assert not rows[0]['attempts'][-1]['crash_recorded']
    assert '历史记录过崩溃是' in render_text(analyze_reports([second,first]))


def test_unknown_mixed_and_other_device_attempts_are_never_merged():
    reports=[_report('com.demo','needs_review','REVIEW',i) for i in range(6)]
    reports[2]['device_serial']='device-A'
    reports[3]['device_serial']='device-B'
    reports[4]['device_serial']='device-A'
    reports[4]['fields']={'_launch_diagnostics':{'device_serial':'device-B'}}
    reports[5]['device_serial']='device-A'
    rows=package_attempt_histories(reports)
    assert len(rows)==5
    assert sorted(len(r['attempts']) for r in rows)==[1,1,1,1,2]
    assert len([r for r in rows if r['device_identity']=='unknown'])==2
    assert len([r for r in rows if r['device_identity']=='conflicting'])==1


def test_incidental_anr_rule_without_confirmed_crash_does_not_create_crash_history():
    report=_report('com.demo','failed','APP_LAUNCH_NOT_CONFIRMED',1,
        fields={'_launch_diagnostics':{'device_serial':'device-A','crash_evidence':{
            'crashed':False,'rule_id':'ANR','summary':'private log with secret-id'}}})
    rows=package_attempt_histories([report])
    assert not rows[0]['crash_recorded_in_history']
    assert 'private log' not in str(rows) and 'secret-id' not in str(rows)


def test_close_service_error_is_reported_independently_of_replay_success():
    events=[{'stage':'replay_attempt','data':{'details':{'close_service_diagnostics':[{
        'pid':'1234','ad_type':'interstitial','http_statuses':[500],'error_count':3,
        'source':'close_coordinate_http_response_during_complete_display'}]}}}]
    result=analyze_reports([_report('com.demo','success','AGGREGATION_REPLAY_PARTIAL_SUCCESS',1,events=events)])
    assert result['latest_local_statuses']=={'success':1}
    assert [f['code'] for f in result['findings']]==['CLOSE_COORDINATE_SERVICE_ERROR']


def test_unverified_http_codes_do_not_invent_close_service_failure():
    for row in [
        {'http_statuses':[400],'error_count':3,'source':'close_coordinate_http_response_during_complete_display'},
        {'http_statuses':[500],'error_count':0,'source':'close_coordinate_http_response_during_complete_display'},
        {'http_statuses':[500],'error_count':3,'source':'unverified_log_substring'},
    ]:
        events=[{'stage':'replay_attempt','data':{'details':{'close_service_diagnostics':[row]}}}]
        assert not analyze_reports([_report('com.demo','failed','REPLAY_NOT_TRIGGERED',1,events=events)])['findings']


def _report(package, status, code, minute, *, fields=None, events=None):
    started = datetime(2026, 9, 29, 10, minute, tzinfo=timezone(timedelta(hours=8)))
    return {
        "package_name": package,
        "report_id": str(minute),
        "status": status,
        "result_code": code,
        "started_at": started.isoformat(),
        "updated_at": started.isoformat(),
        "fields": fields or {},
        "events": events or [],
        "_report_path": f"/tmp/{package}-{minute}.json",
    }


def test_disconnected_cleanup_is_grouped_under_device_failure():
    event = {'stage': 'process_cleanup', 'data': {'status': 'failed',
             'details': {'reason': 'adb: no devices/emulators found'}}}
    report = _report('com.demo', 'interrupted', 'CLASH_VPN_DEVICE_UNAVAILABLE', 1,
                     events=[event])
    assert [row['code'] for row in analyze_reports([report])['findings']] == ['DEVICE_UNAVAILABLE']
    report['result_code'] = 'AGGREGATION_REPLAY_SUCCESS'
    assert [row['code'] for row in analyze_reports([report])['findings']] == ['PROCESS_CLEANUP_FAILED']


def test_field_and_replay_snapshots_omit_keys_ids_and_logs():
    fields = {
        "最终判断": "MAX聚合",
        "归因平台": "AppsFlyer, Adjust",
        "激励视频聚合id": "secret-ad-1, secret-ad-2",
        "插屏聚合id": "secret-interstitial",
        "af_key": "secret-af-key",
        "完整日志": "secret-logcat",
    }
    state = field_snapshot(fields)
    replay = replay_snapshot({
        "code": "REPLAY_TIMEOUT",
        "interstitial": {"required": True, "request_observed": True,
                         "displayed": False, "errors": ["No Fill"]},
    }, round_number=2)

    assert state["af_key_present"] is True
    assert state["rewarded_count"] == 2
    assert replay["interstitial"]["request_observed"] is True
    assert replay["interstitial"]["error_count"] == 1
    assert "secret" not in str(state) + str(replay)


def test_capture_gap_and_stage_overrun_are_visible_without_raw_logs():
    events = [
        {'stage': 'raw_log_archive_finished', 'data': {'details': {'status': 'stopped', 'had_interruptions': True}}},
        {'stage': 'operation_timing', 'data': {'details': {'elapsed_seconds': 540, 'budget_seconds': 120},
                                             'timing': {'wall_monotonic_gap_seconds': 60}}},
    ]
    result = analyze_reports([_report('com.demo', 'needs_review', 'DETECTION_LOG_INCOMPLETE', 0, events=events)])
    assert {f['code'] for f in result['findings']} == {
        'RAW_LOG_INTERRUPTED', 'STAGE_TIME_BUDGET_EXCEEDED', 'WALL_CLOCK_GAP'}


def test_old_launch_failure_without_diagnostic_is_flagged_and_new_one_is_not():
    reports = [_report('com.old', 'failed', 'APP_LAUNCH_NOT_CONFIRMED', 0),
               _report('com.new', 'failed', 'APP_LAUNCH_NOT_CONFIRMED', 1,
                       fields={'_launch_diagnostics': {'reason_code': 'NO_LAUNCHER', 'status': 'collected'}})]
    result = analyze_reports(reports)
    assert [(f['package_name'], f['code']) for f in result['findings']] == [
        ('com.old', 'LAUNCH_FAILURE_WITHOUT_SYSTEM_EVIDENCE')]


def test_diagnostics_find_unchanged_af_retry_and_reversed_provisional_result():
    af_fields = {
        "最终判断": "MAX聚合", "归因平台": "AppsFlyer, Adjust",
        "af_key": "", "激励视频聚合id": "secret-id",
    }
    reports = [
        _report("com.af", "deferred_retry", "AF_KEY_EMPTY", 1, fields=af_fields),
        _report("com.af", "failed", "AF_KEY_EMPTY", 2, fields=af_fields),
        _report("com.provisional", "needs_review", "SUSPECTED_WHITE_PACKAGE_REVIEW", 3),
        _report("com.provisional", "success", "AGGREGATION_REPLAY_SUCCESS", 4),
    ]
    result = analyze_reports(reports, now=datetime(2026, 9, 29, 12, tzinfo=timezone(timedelta(hours=8))))

    assert result["attempts"] == 4
    assert result["packages"] == 2
    assert result["latest_local_statuses"] == {"failed": 1, "success": 1}
    assert {(item["package_name"], item["code"]) for item in result["findings"]} == {
        ("com.af", "RETRY_NO_PROGRESS"),
        ("com.provisional", "PROVISIONAL_RESULT_REVERSED"),
    }
    assert "secret-id" not in render_text(result)


def test_replay_failure_with_unchanged_fields_is_not_mislabeled_detection_retry():
    fields = {"最终判断": "MAX聚合", "激励视频聚合id": "one"}
    reports = [
        _report("com.replay", "deferred_retry", "AD_REPLAY_FAILED", 1, fields=fields),
        _report("com.replay", "failed", "AD_REPLAY_FAILED", 2, fields=fields),
    ]
    assert analyze_reports(reports)["findings"] == []


def test_running_report_without_heartbeat_and_many_replay_rounds():
    now = datetime(2026, 9, 29, 12, tzinfo=timezone(timedelta(hours=8)))
    report = _report(
        "com.slow", "running", "", 1,
        events=[{"stage": "replay_started"}] * 3,
    )
    result = analyze_reports([report], now=now)
    assert {item["code"] for item in result["findings"]} == {
        "REPORT_NO_HEARTBEAT", "MANY_REPLAY_ROUNDS",
    }


def test_cleanup_failure_is_visible_even_if_older_report_says_success():
    report = _report(
        "com.example", "success", "AGGREGATION_REPLAY_SUCCESS", 1,
        events=[{"stage": "process_cleanup", "data": {"status": "failed"}}],
    )
    findings = analyze_reports([report])["findings"]
    assert [item["code"] for item in findings] == ["PROCESS_CLEANUP_FAILED"]


def test_gui_report_event_accepts_retry_details_without_tk_window():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_report_path = "/tmp/current.json"
    app._automation_fields = {"af_key": "secret-key", "激励视频聚合id": "secret-id"}
    app._automation_report_store = MagicMock()

    app._automation_report_event(
        "retry", "稍后重试", status="retrying",
        details={"operation": "backend_submit", "attempt": 2},
    )

    args, kwargs = app._automation_report_store.add_event.call_args
    assert args == ("/tmp/current.json", "retry")
    assert kwargs["data"]["status"] == "retrying"
    assert kwargs["data"]["details"]["attempt"] == 2
    assert "fields" not in kwargs["data"]
    assert "secret" not in str(kwargs["data"])


def test_gui_diagnostics_button_reads_local_reports_only():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_log = MagicMock()
    with patch("gui.load_reports", return_value=[]):
        app._automation_show_recent_diagnostics()

    message = app._automation_log.call_args.args[0]
    assert "自动适配异常诊断" in message
    assert "仅基于本地自动执行报告" in message


def test_replay_snapshot_keeps_module_attribution_without_raw_ids():
    snap = replay_snapshot({
        'ok': False, 'code': 'REPLAY_TIMEOUT', 'elapsed_seconds': 70.5,
        'admob_module_attribution': {
            'pid': '2833', 'module_path': '/data/user_de/0/x/dl-AdsFoo.apk',
            'module_load_failed': True, 'suspected_isolation': True,
            'trial_executed': False, 'summary': '疑似 AdMob 模块隔离',
            'target_failures': [{'ad_type': 'interstitial',
                                 'ad_unit_id': 'ca-app-pub-1/2', 'error_code': '3'}],
        },
    }, round_number=1)
    attribution = snap['admob_module_attribution']
    assert attribution == {'pid': '2833', 'suspected_isolation': True,
                           'module_load_failed': True, 'trial_executed': False,
                           'error_codes': ['3']}
    assert 'ca-app-pub' not in str(snap) and 'dl-Ads' not in str(snap)
