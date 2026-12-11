from copy import deepcopy
from datetime import datetime, date
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sdk_runtime_guard import (record, empty_detection_evidence, LevelPlayInitRecovery,
                               DETECTION_CODE)
from ad_replay import AdReplayEvaluator, ReplayExpectation
from adb_pusher import parse_autodetector_fields
from automation_adaptation import (detection_field_issue, has_completed_empty_detection,
    non_game_empty_backend_note, is_suspected_white_package, detect_aggregation_with_one_retry)

LAUNCH = datetime(2026, 10, 26, 11, 8, 0).timestamp()


def line(body, sec=20, *, pid=42, tag='[ZG:D]', level='D'):
    return f'10-26 11:08:{sec:06.3f} {pid} {pid} {level} {tag} : {body}'


def event(status, sec=20, *, session='old', pid=42, **kw):
    d = {'status': status, 'platform': 'LEVEL_PLAY', 'adUnitId': 'unit-1',
         'adType': 'interstitial', 'session_id': session}
    d.update(kw)
    return line('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps(d), sec, pid=pid)


def failure(sec=20, **kw):
    return event('load_failed', sec, errorCode=625,
                 errorMessage='Load must be called after init success callback', **kw)


def initialized(sec=20.25, pid=42):
    return line('AnyAdsService:OnSdkInitializationCompleted(LevelPlayConfiguration)', sec,
                tag='Unity', level='I', pid=pid)


def process(guard, ev, text):
    guard.observe(text, ev); ev.feed(text); guard.observe(text, ev)


def started():
    now = [0]
    ev = AdReplayEvaluator(ReplayExpectation.from_values('unit-1', '', 'LevelPlay聚合'))
    guard = LevelPlayInitRecovery(LAUNCH, clock=lambda: now[0])
    process(guard, ev, failure())
    return now, ev, guard


def test_real_bracketed_log_tag_and_invalid_timestamp():
    assert record(line('ZGSDK.test: body'))[3:] == ('[ZG:D]', 'ZGSDK.test: body')
    assert record(line('body').replace('10-26', '99-99')) is None


def test_init_callback_does_not_imply_display_or_clear_failure():
    _, ev, guard = started()
    process(guard, ev, initialized())
    assert guard.waiting(ev) and guard.ready_at is not None
    assert ev.result()['code'] == 'SDK_INITIALIZATION_NOT_READY'
    assert not ev.result()['interstitial']['displayed']
    assert ev.result()['initialization_recovery']['init_callback_observed']


def test_same_process_callback_then_fresh_request_resumes_real_display_validation():
    _, ev, guard = started()
    process(guard, ev, initialized())
    process(guard, ev, event('load_start', 34, session='fresh'))
    assert ev.invocation_failure is None and guard.recovered and not ev.complete
    process(guard, ev, event('load_success', 35, session='fresh'))
    process(guard, ev, event('display_success', 36, session='fresh'))
    assert ev.result()['ok'] and ev.result()['interstitial']['displayed']


@pytest.mark.parametrize('mutation', ['other-pid', 'old-session', 'wrong-id', 'wrong-platform', 'copied', 'no-init'])
def test_foreign_or_unverified_new_request_cannot_clear_625(mutation):
    _, ev, guard = started()
    if mutation != 'no-init': process(guard, ev, initialized())
    kwargs = {'session': 'fresh'}
    if mutation == 'other-pid': kwargs['pid'] = 43
    if mutation == 'old-session': kwargs['session'] = 'old'
    if mutation == 'wrong-id': kwargs['adUnitId'] = 'other-unit'
    if mutation == 'wrong-platform': kwargs['platform'] = 'MAX'
    text = event('load_start', 34, **kwargs)
    if mutation == 'copied': text = text.replace('ZGSDK.mediationEvent:', 'ZGSDK.AutoMediaDetect: ZGSDK.mediationEvent:')
    process(guard, ev, text)
    assert ev.invocation_failure and not guard.recovered


def test_fresh_load_success_without_init_log_is_evidence_of_recovery_but_not_display():
    _, ev, guard = started()
    process(guard, ev, event('load_success', 34, session='fresh'))
    assert ev.invocation_failure is None and not ev.complete


def test_repeated_625_does_not_extend_grace_or_clear_existing_failure():
    now, ev, guard = started()
    now[0] = 44
    process(guard, ev, failure(44, session='repeat'))
    now[0] = 45
    assert not guard.waiting(ev) and ev.invocation_failure


def test_old_launch_logs_do_not_start_grace():
    ev = AdReplayEvaluator(ReplayExpectation.from_values('unit-1', '', 'LevelPlay聚合'))
    guard = LevelPlayInitRecovery(LAUNCH + 30)
    process(guard, ev, failure())
    assert guard.started is None


PATH_WARNING = 'ClassLoader referenced unknown path: /data/user_de/0/com.google.android.gms/app_chimera/m/123/dl-AdsFdrDynamite.integ.apk'


def module_errors(pid=42):
    return [line(PATH_WARNING, 1, pid=pid, tag='System', level='W'),
            line('Failed to create module context.', 1.1, pid=pid, tag='DynamiteLoaderV2Impl', level='E')]


def negative_report(pid=42):
    return [line('ZGSDK.AutoDetector: ' + s, 50, pid=pid, tag='[ZG:I]', level='I') for s in [
        '最终判断: 未检测到主要聚合平台', '=== 详细检测结果 ===', '应用类型: Unity',
        '归因平台: AppsFlyer', '日志分析:']]


def test_paired_module_errors_prevent_high_install_empty_business_write():
    fields = parse_autodetector_fields(module_errors() + negative_report())
    fields['_google_play_installs'] = 10_000_000
    assert fields['_sdk_detection_evidence']['admob_module_load_failed']['pid'] == '42'
    assert detection_field_issue(fields)[0] == DETECTION_CODE
    assert not has_completed_empty_detection(fields)
    assert not non_game_empty_backend_note(fields)
    fields['_google_play_installs'] = 1000
    assert not is_suspected_white_package(fields)


@pytest.mark.parametrize('logs', [module_errors(43), module_errors()[:1], module_errors()[1:],
    [line('Some wrapper: ' + PATH_WARNING, 1, tag='System', level='W'), module_errors()[1]],
    [line(PATH_WARNING, 1, tag='WrongTag'), module_errors()[1]],
])
def test_partial_foreign_or_quoted_errors_do_not_invent_environment_issue(logs):
    f = parse_autodetector_fields(logs + negative_report())
    assert not f.get('_sdk_detection_evidence')


def test_target_admob_load_success_clears_old_module_error_pair():
    logs = module_errors() + [event('load_success', 10, platform='ADMOB')] + negative_report()
    assert not parse_autodetector_fields(logs).get('_sdk_detection_evidence')


def test_new_detector_round_cannot_inherit_old_errors():
    start = line('ZGSDK.AutoDetector: 开始聚合平台检测...', 10, tag='[ZG:I]', level='I')
    assert not parse_autodetector_fields(module_errors() + [start] + negative_report()).get('_sdk_detection_evidence')


def test_known_mediation_results_are_not_blocked_by_adapter_module_errors():
    logs = module_errors() + [l.replace('未检测到主要聚合平台', 'MAX聚合（强关系证据确认）') for l in negative_report()]
    assert not parse_autodetector_fields(logs).get('_sdk_detection_evidence')


def test_real_empty_with_no_environment_evidence_keeps_business_rule():
    f = parse_autodetector_fields(negative_report()); f['_google_play_installs'] = 10_000_000
    assert detection_field_issue(f)[0] == 'AGGREGATION_TYPE_EMPTY'
    assert '1000w' in non_game_empty_backend_note(f)


def scheduler_failure_round(pid, *, recovery=()):
    return [
        line('ZGSDK.AutoDetector: 开始聚合平台检测...', 1, pid=pid),
        line('ZGSDK.scheduledAds: startTask', 2, pid=pid),
        line('ZGSDK.scheduledAds: startShowAd', 33, pid=pid),
        line('ZGSDK.scheduledAds: start task failed: adMediation = null', 33,
             pid=pid, tag='[ZG:E]', level='E'),
        *recovery,
        *negative_report(pid),
    ]


@pytest.mark.parametrize(('retry_logs', 'expected'), [
    (scheduler_failure_round(43), DETECTION_CODE),
    (scheduler_failure_round(42), 'AGGREGATION_TYPE_EMPTY'),
    (negative_report(43), 'AGGREGATION_TYPE_EMPTY'),
    (scheduler_failure_round(43, recovery=[event('load_start', 37, pid=43)]),
     'AGGREGATION_TYPE_EMPTY'),
])
def test_aborted_scheduler_needs_two_distinct_empty_runs(retry_logs, expected):
    first = parse_autodetector_fields(scheduler_failure_round(42))
    second = parse_autodetector_fields(retry_logs)
    first['_google_play_installs'] = second['_google_play_installs'] = 10_000_000
    assert detection_field_issue(first)[0] == 'AGGREGATION_TYPE_EMPTY'
    result = detect_aggregation_with_one_retry(
        'com.demo.game', lambda: second, first_fields=first,
        restart_app=lambda _: (True, '重启完成'), wait_seconds=0,
    )
    assert result['code'] == expected and result['attempts'] == 2
    if expected == DETECTION_CODE:
        assert 'adMediation=null' in result['message']
        assert not non_game_empty_backend_note(result['fields'])


def test_environment_result_does_not_restart_app_or_retry_detection():
    f = parse_autodetector_fields(module_errors() + negative_report())
    restart = Mock(); extract = Mock(return_value=f)
    result = detect_aggregation_with_one_retry('com.example.game', extract, first_fields=f, restart_app=restart)
    assert result['code'] == DETECTION_CODE and result['attempts'] == 1
    restart.assert_not_called(); extract.assert_not_called()


def test_status_restore_reset_and_daily_exclusion():
    from auto_asana.main import classify_precheck_workflow_stages, RESETTABLE_PRECHECK_STATUSES
    from daily_summary import DailyComment, classify_task_comments, render_daily_summary
    text = f'【APK Tool 自动化适配：{DETECTION_CODE}】\n聚合类型和广告ID未取得，SDK模块加载异常，需人工检查'
    stages = classify_precheck_workflow_stages([{'text': text, 'resource_subtype': 'comment_added'}])
    assert stages.workflow_status == 'SDK环境待复检' and stages.workflow_status in RESETTABLE_PRECHECK_STATUSES
    result = classify_task_comments('com.demo', [DailyComment(text)])
    assert result['aggregation_state'] == 'review'
    assert 'com.demo' not in render_daily_summary(date(2026, 10, 26), [], [
        {'package_name': 'com.demo', 'state': 'review', 'reason': result['aggregation_reason']}], [])


@pytest.mark.parametrize('prefix', ['110007', '110332'])
def test_real_cube_and_dreamtile_failures_become_sdk_environment_review(prefix):
    paths = list(Path('automation_logs/2026-10-26').glob(prefix + '*.log'))
    if not paths: pytest.skip('local raw log archive')
    fields = parse_autodetector_fields(paths[0].read_text().splitlines())
    assert detection_field_issue(fields)[0] == DETECTION_CODE


def test_real_mgif_callback_arrives_after_625_and_does_not_fake_display():
    paths = list(Path('automation_logs/2026-10-26').glob('110700*.log'))
    if not paths: pytest.skip('local raw log archive')
    ev = AdReplayEvaluator(ReplayExpectation.from_values('12x7ojivrjcu8tiz', '', 'LevelPlay聚合'))
    guard = LevelPlayInitRecovery(datetime(2026, 10, 26, 11, 8, 15).timestamp(), clock=lambda: 0)
    for text in paths[0].read_text().splitlines():
        if (r := record(text)) and r[1] == '11548': process(guard, ev, text)
    assert guard.ready_at > guard.failure_at
    assert guard.waiting(ev) and not ev.complete


def run_listener(monkeypatch, logs, *, budget=None, timeout=60):
    import ad_replay
    tick = [0.0]
    def mono():
        tick[0] += .2
        return tick[0]
    monkeypatch.setattr(ad_replay.time, 'monotonic', mono)
    monkeypatch.setattr(ad_replay.time, 'time', lambda: LAUNCH)
    monkeypatch.setattr(ad_replay, 'REPLAY_LOG_QUEUE_POLL_SECONDS', 0)
    monkeypatch.setattr(ad_replay, 'force_stop_app', lambda _: (True, 'ok'))
    proc = Mock(); proc.stdout = Mock(); proc.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *a: proc)
    close = Mock(); monkeypatch.setattr(ad_replay, 'stop_logcat_stream', close)
    def reader(_proc, q):
        for text in logs: q.put(text)
        q.put(None)
    monkeypatch.setattr(ad_replay, '_start_logcat_reader', reader)
    monkeypatch.setattr(ad_replay.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout='', stderr=''))
    monitor = SimpleNamespace(reset=lambda *, launch_started_at: None, poll=lambda: {'ok': True}, observe_log_line=lambda _: None)
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', lambda *a, **kw: monitor)
    monkeypatch.setattr(ad_replay, 'current_budget', lambda: budget)
    result = ad_replay.run_ad_replay_check('com.example.game', '10000',
        ReplayExpectation.from_values('unit-1', '', 'LevelPlay聚合'), timeout_seconds=timeout)
    close.assert_called_once()
    return result


def test_actual_listener_keeps_reading_after_625_then_accepts_real_fresh_display(monkeypatch):
    result = run_listener(monkeypatch, [failure(), initialized(), event('load_start', 34, session='fresh'),
        event('load_success', 35, session='fresh'), event('display_success', 36, session='fresh')])
    assert result['ok'] and result['initialization_recovery']['fresh_request_observed']


def test_listener_without_recovery_stops_after_bounded_grace(monkeypatch):
    result = run_listener(monkeypatch, [failure(), initialized()], timeout=120)
    assert result['code'] == 'SDK_INITIALIZATION_NOT_READY' and not result['ok']
    assert 44 <= result['elapsed_seconds'] <= 48


def test_grace_cannot_exceed_shared_remaining_budget(monkeypatch):
    class Budget:
        calls = 0
        @property
        def remaining(self):
            self.calls += 1
            return 60 if self.calls == 1 else 0
    budget = Budget()
    result = run_listener(monkeypatch, [failure()], budget=budget)
    assert result['code'] == 'SDK_INITIALIZATION_NOT_READY'
    assert result['elapsed_seconds'] < 5
