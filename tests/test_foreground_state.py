from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess
import threading

import pytest

from foreground_state import (probe_foreground_state, apply_foreground_review,
                              REVIEW_CODE, REVIEW_STATUS)

PACKAGE = 'com.example.game'


def runner_for(windows, activities=b'', pid=b'1234'):
    windows = iter(windows)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        assert 0 < kwargs['timeout'] <= 1.2
        if 'window' in args:
            out = next(windows)
        elif 'activity' in args:
            out = activities
        else:
            assert args[-2:] == ['pidof', PACKAGE]
            out = pid
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(returncode=0, stdout=out)
    return run, calls


def focused(package=PACKAGE):
    return f'mCurrentFocus=Window{{123 u0 {package}/.MainActivity}}'.encode()


def test_two_target_samples_without_ocr_or_app_actions():
    run, calls = runner_for([focused(), focused()])
    result = probe_foreground_state('adb', PACKAGE, runner=run, sleep=lambda _: None)
    assert result['confirmed']
    assert result['status'] == 'target_foreground'
    assert len(result['samples']) == 2
    assert all(s['pids'] == [1234] for s in result['samples'])
    assert all('pidof' in c or c[2:5] == ['dumpsys', 'window', 'windows'] for c in calls)


def test_missing_focus_falls_back_to_resumed_activity():
    run, calls = runner_for([b'mCurrentFocus=null', b''],
                            b'mResumedActivity: ActivityRecord{123 u0 com.example.game/.MainActivity t1}')
    result = probe_foreground_state('adb', PACKAGE, runner=run, sleep=lambda _: None)
    assert result['confirmed']
    assert all(s['source'] == 'activity' for s in result['samples'])
    assert sum('activity' in c for c in calls) == 2


@pytest.mark.parametrize('other', ['com.other', 'android'])
def test_other_focused_window_wins_over_stale_resumed_target(other):
    run, calls = runner_for([focused(other), focused(other)],
                            b'topResumedActivity=ActivityRecord{123 u0 com.example.game/.MainActivity t1}')
    result = probe_foreground_state('adb', PACKAGE, runner=run, sleep=lambda _: None)
    assert not result['confirmed']
    assert result['status'] == 'other_foreground'
    assert result['samples'][0]['package'] == other
    assert not any('activity' in c for c in calls)


@pytest.mark.parametrize('windows,activities,status', [
    ([b'no focus', b''], b'no activity', 'focus_unavailable'),
    ([focused(), focused('com.other'), focused(), focused('com.other')], b'', 'focus_changed'),
    ([focused() + b'\n' + focused('com.other')] * 2, b'', 'focus_ambiguous'),
    ([subprocess.TimeoutExpired('adb', 1)] * 2, b'', 'focus_unavailable'),
])
def test_unavailable_changing_and_ambiguous_states_are_reviewable(windows, activities, status):
    run, _ = runner_for(windows, activities)
    result = probe_foreground_state('adb', PACKAGE, runner=run, sleep=lambda _: None)
    assert not result['confirmed']
    assert result['status'] == status


def test_deadline_and_cancellation_are_bounded():
    times = iter([0, 9, 9, 9, 9, 9, 9, 9, 9, 9])
    runner = Mock()
    result = probe_foreground_state('adb', PACKAGE, runner=runner, sleep=lambda _: None,
                                    monotonic=lambda: next(times))
    assert not result['confirmed']
    runner.assert_not_called()
    stop = threading.Event()
    stop.set()
    result = probe_foreground_state('adb', PACKAGE, runner=runner, stop_event=stop)
    assert result['status'] == 'cancelled'
    runner.assert_not_called()


def app_for_review():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_report_path = 'run.json'
    app._automation_stop_event = threading.Event()
    app._automation_current_package_name = lambda: PACKAGE
    app._automation_report_event = Mock()
    app._automation_comment_review = Mock()
    return app


def empty_detection():
    return {'ok': False, 'code': 'AGGREGATION_TYPE_EMPTY', 'attempts': 2,
            'fields': {'最终判断': '', '应用类型': 'Native'}}


def test_inconclusive_foreground_prevents_download_rule_and_repeated_probe():
    app = app_for_review()
    check = {'confirmed': False, 'status': 'other_foreground', 'samples': [
        {'source': 'window', 'package': 'com.other', 'activity': '.MainActivity'}]}
    with patch('gui.probe_foreground_state', return_value=check) as probe, \
         patch('gui.probe_network_dialog') as network, \
         patch('gui.fetch_google_play_install_count') as downloads:
        result = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
        again = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
    assert result['code'] == again['code'] == REVIEW_CODE
    assert 'com.other/.MainActivity' in result['message']
    assert result['fields']['_foreground_state'] == check
    probe.assert_called_once()
    network.assert_not_called()
    downloads.assert_not_called()
    app._automation_fields = result['fields']
    assert app._automation_complete_foreground_review_sync() is False
    assert app._automation_comment_review.call_args.args[0] == REVIEW_CODE
    assert app._automation_comment_review.call_args.args[2] == REVIEW_STATUS


def test_changed_focus_during_network_probe_cannot_become_white_package():
    app = app_for_review()
    with patch('gui.probe_foreground_state', return_value={'confirmed': True, 'status': 'target_foreground'}), \
         patch('gui.probe_network_dialog', return_value={'confirmed': False, 'status': 'focus_changed'}), \
         patch('gui.fetch_google_play_install_count') as downloads:
        result = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
        repeated = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
    assert result['code'] == REVIEW_CODE
    assert repeated['code'] == REVIEW_CODE
    assert result['fields']['_foreground_state']['status'] == 'focus_changed'
    downloads.assert_not_called()


def test_confirmed_foreground_keeps_existing_white_package_rule():
    app = app_for_review()
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_log = Mock()
    with patch('gui.probe_foreground_state', return_value={'confirmed': True, 'status': 'target_foreground'}), \
         patch('gui.probe_network_dialog', return_value={'confirmed': False, 'status': 'no_blocking_network_dialog'}), \
         patch('gui.fetch_google_play_install_count', return_value={'ok': True, 'installs': 10000, 'display': '1w+'}):
        result = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
    assert result['code'] == 'SUSPECTED_WHITE_PACKAGE'


@pytest.mark.parametrize('detection', [
    {'ok': True, 'fields': {'最终判断': 'MAX聚合', '插屏聚合id': '0123456789abcdef'}},
    {'ok': False, 'code': 'APP_CRASHED', 'fields': {}},
    {'ok': False, 'code': 'AGGREGATION_TYPE_EMPTY', 'attempts': 1, 'fields': {'ok': False}},
])
def test_success_runtime_failure_and_first_snapshot_do_not_probe(detection):
    app = app_for_review()
    with patch('gui.probe_foreground_state') as probe, patch('gui.probe_network_dialog') as network:
        app._automation_apply_suspected_white_package_rule_sync(detection)
    probe.assert_not_called()
    network.assert_not_called()


@pytest.mark.parametrize('installs', [10000, 1000000])
def test_guard_blocks_terminal_notes_and_submit_even_if_fields_are_later_complete(installs):
    from automation_adaptation import (detection_field_issue, is_suspected_white_package,
        empty_aggregation_download_note, non_game_empty_backend_note, build_aggregation_assessment,
        reconcile_detection_result)
    result = apply_foreground_review(empty_detection(), {'status': 'focus_unavailable'})
    fields = result['fields']
    fields['_google_play_installs'] = installs
    assert detection_field_issue(fields)[0] == REVIEW_CODE
    assert not is_suspected_white_package(fields)
    assert not empty_aggregation_download_note(fields)
    assert not non_game_empty_backend_note(fields)
    assert not build_aggregation_assessment(fields)['auto_submit']
    fields.update(最终判断='admob聚合', 插屏聚合id='ca-app-pub-1234567890123456/1234567890',
                  归因平台='Adjust', 初始Activity='com.example.game.MainActivity')
    assert not build_aggregation_assessment(fields)['auto_submit']
    assert reconcile_detection_result(result)['code'] == REVIEW_CODE


def test_review_status_survives_asana_refresh_and_is_resettable():
    from auto_asana.main import classify_precheck_workflow_stages, RESETTABLE_PRECHECK_STATUSES
    result = classify_precheck_workflow_stages([{
        'text': f'【APK Tool 自动化适配：{REVIEW_CODE}】\n前台状态未确认，待复检',
        'resource_subtype': 'comment_added',
    }])
    assert result.workflow_status == REVIEW_STATUS
    assert result.final_business_status == REVIEW_STATUS
    assert REVIEW_STATUS in RESETTABLE_PRECHECK_STATUSES


def test_batch_foreground_review_never_writes_parameters_or_terminal_outcome():
    from gui import APKToolApp
    app = app_for_review()
    app._automation_context_version = 1
    app._automation_save_checkpoint = Mock()
    app._automation_prepare_detection_sync = Mock(return_value={})
    app._automation_apply_manifest_attribution_fallback_sync = lambda result: result
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_render_fields = Mock()
    app._automation_log = Mock()
    app._automation_set_batch_stage = Mock()
    app._automation_fill_asana_sync = Mock()
    app._automation_submit_backend_sync = Mock()
    app._automation_complete_suspected_white_package_sync = Mock()
    app._automation_complete_non_game_empty_detection_sync = Mock()
    with patch('gui.detect_aggregation_with_one_retry', return_value=empty_detection()), \
         patch('gui.PackageRuntimeMonitor'), \
         patch('gui.probe_foreground_state', return_value={'confirmed': False, 'status': 'focus_unavailable'}), \
         patch('gui.clear_backend_adaptation_via_api') as clear:
        assert APKToolApp._automation_process_current_task_sync(app) is False
    assert app._automation_comment_review.call_args.args[0] == REVIEW_CODE
    app._automation_fill_asana_sync.assert_not_called()
    app._automation_submit_backend_sync.assert_not_called()
    app._automation_complete_suspected_white_package_sync.assert_not_called()
    app._automation_complete_non_game_empty_detection_sync.assert_not_called()
    clear.assert_not_called()


@pytest.mark.parametrize('state,phrase', [
    ('other_foreground', '检测时显示其他应用页面'),
    ('focus_unavailable', 'ADB未读到有效'),
    ('focus_changed', '页面发生切换'),
    ('focus_ambiguous', '系统返回多个前台页面'),
])
def test_concrete_detection_failure_message(state, phrase):
    from foreground_state import foreground_review_message
    message = foreground_review_message({'status': state})
    assert phrase in message
    assert '需人工检查' in message
    assert '前台状态未确认' not in message
    assert '暂不适配' not in message
    assert '闪退' not in message


def foreign_then_target(occupier='com.sqh.market'):
    """A live target whose foreground was taken by a third-party app."""
    return {'confirmed': False, 'status': 'other_foreground', 'samples': [
        {'status': 'other_foreground', 'source': 'activity', 'package': occupier,
         'activity': '.scripts.maintenance.AppMaintenanceDemoActivity',
         'pids': [8649], 'process_state': 'running'},
        {'status': 'other_foreground', 'source': 'activity', 'package': occupier,
         'activity': '.scripts.maintenance.AppMaintenanceDemoActivity',
         'pids': [8649], 'process_state': 'running'},
    ]}


def test_live_target_behind_another_app_is_recoverable():
    from foreground_state import needs_foreground_recovery
    assert needs_foreground_recovery(foreign_then_target())


@pytest.mark.parametrize('mutate', [
    lambda c: c.update(status='focus_unavailable'),
    lambda c: c.update(confirmed=True, status='target_foreground'),
    lambda c: c.update(samples=c['samples'][:1]),
    lambda c: [s.update(pids=[], process_state='not_observed') for s in c['samples']],
    lambda c: [s.update(package='com.android.permissioncontroller') for s in c['samples']],
    lambda c: [s.update(package='com.google.android.permissioncontroller') for s in c['samples']],
])
def test_recovery_is_refused_for_missing_process_or_permission_dialogs(mutate):
    from foreground_state import needs_foreground_recovery
    check = foreign_then_target()
    mutate(check)
    assert not needs_foreground_recovery(check)


def test_recovery_reopens_once_and_keeps_the_collected_detection():
    from foreground_state import restore_foreground
    opens, probes, events = [], [], []
    result = restore_foreground(
        foreign_then_target(),
        open_target=lambda: opens.append('monkey'),
        probe=lambda: (probes.append('probe') or {
            'confirmed': True, 'status': 'target_foreground', 'samples': [
                {'status': 'target_foreground', 'source': 'activity', 'package': PACKAGE,
                 'pids': [8649], 'process_state': 'running'}]}),
        on_attempt=lambda attempt, status, check, error: events.append((attempt, status)),
    )
    assert result['confirmed'] and opens == ['monkey'] and len(probes) == 1
    assert events == [(1, 'recovered')]


def test_recovery_stops_after_two_attempts_and_reports_the_last_check():
    from foreground_state import restore_foreground
    opens, events = [], []
    result = restore_foreground(
        foreign_then_target(),
        open_target=lambda: opens.append('monkey'),
        probe=lambda: foreign_then_target(),
        on_attempt=lambda attempt, status, check, error: events.append((attempt, status)),
    )
    assert not result['confirmed'] and opens == ['monkey', 'monkey']
    assert events == [(1, 'retry'), (2, 'retry')]


def test_recovery_never_reopens_when_the_process_is_gone_or_cancelled():
    from foreground_state import restore_foreground
    opens = []
    gone = foreign_then_target()
    for sample in gone['samples']:
        sample.update(pids=[], process_state='not_observed')
    assert restore_foreground(gone, open_target=lambda: opens.append('monkey'),
                              probe=lambda: foreign_then_target()) is gone
    stop = threading.Event(); stop.set()
    cancelled = foreign_then_target()
    assert restore_foreground(cancelled, open_target=lambda: opens.append('monkey'),
                              probe=lambda: foreign_then_target(), stop_event=stop) is cancelled
    assert opens == []


def test_recovery_tolerates_a_failed_reopen_without_tapping_foreign_ui():
    from foreground_state import restore_foreground
    events = []
    def boom():
        raise OSError('adb disconnected')
    check = foreign_then_target()
    result = restore_foreground(check, open_target=boom,
                                probe=lambda: pytest.fail('must not probe after a failed reopen'),
                                on_attempt=lambda attempt, status, current, error: events.append(status))
    assert result is check and events == ['failed']


def test_foreground_steal_by_live_third_party_app_is_recovered_inline():
    app = app_for_review()
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_log = Mock()
    app._automation_run_command_with_retry_sync = Mock()
    stolen = {'confirmed': False, 'status': 'other_foreground', 'samples': [
        {'source': 'activity', 'package': 'com.sqh.market', 'pids': [8649], 'process_state': 'running'}] * 2}
    recovered = {'confirmed': True, 'status': 'target_foreground', 'samples': [
        {'source': 'activity', 'package': PACKAGE, 'pids': [8649], 'process_state': 'running'}] * 2}
    with patch('gui.probe_foreground_state', side_effect=[stolen, recovered]) as probe, \
         patch('gui.probe_network_dialog', return_value={'confirmed': False, 'status': 'no_blocking_network_dialog'}), \
         patch('gui.fetch_google_play_install_count', return_value={'ok': True, 'installs': 1000, 'display': '1k+'}):
        result = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
    assert result['code'] != REVIEW_CODE
    assert probe.call_count == 2
    app._automation_run_command_with_retry_sync.assert_called_once()
    events = [call.args[0] for call in app._automation_report_event.call_args_list]
    assert 'foreground_recovery' in events
    assert result['fields']['_foreground_state']['status'] == 'target_foreground'


def permission_prompt(pids=(8649,)):
    return {'confirmed': False, 'status': 'other_foreground', 'samples': [
        {'source': 'activity', 'package': 'com.android.permissioncontroller',
         'activity': 'GrantPermissionsActivity', 'pids': list(pids),
         'process_state': 'running' if pids else 'not_observed'}] * 2}


def test_notification_prompt_is_dismissed_once_before_the_review_round():
    app = app_for_review()
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_log = Mock()
    app._cached_uid = '10372'
    recovered = {'confirmed': True, 'status': 'target_foreground', 'samples': [
        {'source': 'activity', 'package': PACKAGE, 'pids': [8649], 'process_state': 'running'}] * 2}
    with patch('gui.probe_foreground_state', side_effect=[permission_prompt(), recovered]) as probe, \
         patch('adb_pusher.retry_owned_notification_permission',
               return_value={'dismissed': True, 'code': 'NOTIFICATION_PERMISSION_DISMISSED'}) as dismiss, \
         patch('gui.probe_network_dialog', return_value={'confirmed': False, 'status': 'no_blocking_network_dialog'}), \
         patch('gui.fetch_google_play_install_count', return_value={'ok': True, 'installs': 1000, 'display': '1k+'}):
        result = app._automation_apply_suspected_white_package_rule_sync(empty_detection())
    assert result['code'] != REVIEW_CODE
    assert dismiss.call_count == 1 and probe.call_count == 2
    stages = [call.args[0] for call in app._automation_report_event.call_args_list]
    assert 'permission_dialog_recovery' in stages and 'permission_dialog_recheck' in stages


def test_foreign_app_prompt_is_not_treated_as_a_permission_dialog():
    from foreground_state import permission_dialog_blocking
    assert not permission_dialog_blocking(foreign_then_target())
    assert permission_dialog_blocking(permission_prompt())
    gone = permission_prompt(pids=())
    assert not permission_dialog_blocking(dict(gone, confirmed=True))
