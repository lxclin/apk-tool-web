from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import io
import json
import queue
import subprocess
import sys

import pytest

from ad_replay import (AdReplayEvaluator, ReplayExpectation, run_ad_replay_check,
                       _start_logcat_reader, LogcatReadFailure)
from automation_diagnostics import replay_snapshot
from replay_archive_recheck import recheck_archive

NOW = datetime(2026, 10, 27, 17, 5, 19).timestamp()
START = NOW-332
EX = ReplayExpectation.from_values('d2541dc29f9cf7b1', '69ab14ecdaa737e1', 'MAX聚合')
LOGS = (Path(__file__).parent/'fixtures/replay_callbacks/ring_same_round.txt').read_text().splitlines()


def setup(tmp_path, logs=None):
    report = tmp_path/'automation_reports/2026-10-27/current.json'
    path = tmp_path/'automation_logs/2026-10-27/current.logcat.log'
    meta = {'uid': '10239', 'device_serial': 'serial-one', 'status': 'recording',
            'had_interruptions': False, 'gaps': []}
    recorder = SimpleNamespace(package='com.example.game', uid='10239', device_serial='serial-one',
        path=path, snapshot=lambda: dict(meta), replay_lines=lambda: list(LOGS if logs is None else logs))
    config = {'data': [{'packageName': 'com.example.game', 'appId': 'app-one', 'taskUUID': 'mediation_test_snow'}]}
    def run(cmd, **kw):
        args = cmd[3:] if '-s' in cmd else cmd[1:]
        if args == ['get-serialno']: value = 'serial-one'
        elif args[:2] == ['shell', 'cat']: value = json.dumps(config)
        elif args[:4] == ['shell', 'pm', 'list', 'packages']: value = 'package:com.example.game uid:10239'
        elif args[:2] == ['shell', 'ps']: value = 'PID NAME\n12097 com.example.game\n'
        elif args[:2] == ['shell', 'date']: value = str(int(NOW))
        else: raise AssertionError(cmd)
        return SimpleNamespace(returncode=0, stdout=value)
    params = dict(recorder=recorder, report_path=report, package='com.example.game', appid='app-one',
        uid='10239', expectation=EX, started_at=START, adb='adb', stop_event=Event(), runner=Mock(side_effect=run))
    result = {'ok': False, 'code': 'REPLAY_NOT_TRIGGERED', 'elapsed_seconds': 330.2,
              'live_log_diagnostics': {'lines_received': 12, 'structured_events': 0},
              'interstitial': {'required': True, 'displayed': False},
              'rewarded': {'required': True, 'displayed': False}}
    return params, result, meta, config


def test_real_two_format_success_recovers_false_negative_and_keeps_live_audit(tmp_path):
    args, result, _, _ = setup(tmp_path)
    new = recheck_archive(result, **args)
    assert new['ok'] and new['code'] == 'AGGREGATION_REPLAY_SUCCESS'
    assert new['interstitial']['displayed'] and new['rewarded']['displayed']
    assert new['archive_recheck']['original_code'] == 'REPLAY_NOT_TRIGGERED'
    assert new['live_log_diagnostics'] == result['live_log_diagnostics']
    assert new['elapsed_seconds'] == 330.2 and not result['ok']
    assert 'same-run' in new['current_display_verification']['source']
    commands = [x.args[0] for x in args['runner'].call_args_list]
    assert not any('logcat' in cmd for cmd in commands)  # uses the existing archive
    assert all('-s' in cmd and cmd[2] == 'serial-one' for cmd in commands[1:])
    assert all(not any(x in cmd for x in ['am', 'monkey', 'settings', 'put']) for cmd in commands)
    summary = replay_snapshot(new, round_number=1)
    assert summary['archive_recheck']['recovered'] and summary['live_log_diagnostics']['lines_received'] == 12


@pytest.mark.parametrize('kind,token', [('interstitial', 'interstitial'), ('rewarded', 'reward')])
def test_verified_one_format_archive_uses_existing_partial_success_rule(tmp_path, kind, token):
    from ad_replay import accept_single_format_replay
    logs = [line for line in LOGS if f'"adType":"{token}"' in line]
    args, result, _, _ = setup(tmp_path, logs)
    other = 'rewarded' if kind == 'interstitial' else 'interstitial'
    result[other].update(request_observed=True, errors=['No Fill'], last_failure_code='3')
    updated = recheck_archive(result, **args)
    accepted = accept_single_format_replay(updated)
    assert accepted['ok'] and accepted['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert accepted['partial_success'] and accepted[kind]['displayed']
    assert not accepted[other]['displayed'] and accepted[other]['required']
    assert accepted[other]['errors'] == ['No Fill']
    assert accepted[other]['last_failure_code'] == '3'
    assert updated['archive_recheck']['verified_types'] == [kind]
    assert updated['archive_recheck']['unverified_types'] == [other]
    assert not result['ok']


@pytest.mark.parametrize('platform,token', [('AdMob', 'ADMOB'), ('TopOn', 'TOPON'),
                                          ('TradPlus', 'TRADPLUS'), ('LevelPlay', 'LEVEL_PLAY')])
def test_partial_recovery_applies_to_other_supported_platforms(tmp_path, platform, token):
    logs = [line.replace('"MAX"', f'"{token}"') for line in LOGS if '"adType":"interstitial"' in line]
    args, result, _, _ = setup(tmp_path, logs)
    args['expectation'] = ReplayExpectation.from_values(EX.interstitial_ids[0], EX.rewarded_ids[0], platform)
    new = recheck_archive(result, **args)
    assert new['ok'] and new['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert new['interstitial']['displayed'] and not new['rewarded']['displayed']


def test_partial_recovery_records_unseen_format_requests_and_failure_from_archive(tmp_path):
    logs = [line for line in LOGS if '"adType":"interstitial"' in line]
    request = next(line for line in LOGS if '"adType":"reward"' in line and '"status":"load_start"' in line)
    failure = request.replace('17:02:22.533', '17:02:23.533').replace('"status":"load_start"', '"status":"load_failed"').replace('"errorCode":0', '"errorCode":204').replace('"errorMessage":""', '"errorMessage":"No fill"')
    args, result, _, _ = setup(tmp_path, logs+[request, failure])
    new = recheck_archive(result, **args)
    assert new['ok'] and not new['rewarded']['displayed']
    assert new['rewarded']['request_observed']
    assert new['rewarded']['last_failure_code'] == '204'
    assert any('No Fill' in value for value in new['rewarded']['errors'])


def test_archive_request_metadata_does_not_promote_an_isolated_display_callback(tmp_path):
    logs = [line for line in LOGS if '"adType":"interstitial"' in line]
    logs += [line for line in LOGS if '"adType":"reward"' in line and '"status":"display_success"' in line]
    args, result, _, _ = setup(tmp_path, logs)
    new = recheck_archive(result, **args)
    assert new['ok'] and new['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert not new['rewarded']['displayed'] and new['archive_recheck']['verified_types'] == ['interstitial']


@pytest.mark.parametrize('failure', ['before_round', 'other_pid', 'wrong_unit', 'invocation_error', 'platform_pending'])
def test_partial_display_still_requires_current_identity_and_no_blocking_error(tmp_path, failure):
    logs = [line for line in LOGS if '"adType":"interstitial"' in line]
    if failure == 'other_pid': logs = [line.replace('12097 ', '99999 ') for line in logs]
    if failure == 'wrong_unit': logs = [line.replace('d2541dc29f9cf7b1', 'abcdef0123456789') for line in logs]
    if failure == 'invocation_error':
        logs += ['10-27 17:04:30.000 12097 12097 D [ZG:D] : ZGSDK.mediationEvent: mediation_call_status extra = '+json.dumps({
            'status': 'mediation_call_failed', 'platform': 'MAX', 'adType': 'reward',
            'adUnitId': EX.rewarded_ids[0], 'session_id': 'failed-session',
            'errorCode': -1, 'errorMessage': 'VerifyError'})]
    args, result, _, _ = setup(tmp_path, logs)
    if failure == 'before_round': args['started_at'] = NOW-60
    if failure == 'platform_pending': result['platform_confirmation_pending'] = True
    assert not recheck_archive(result, **args)['ok']


def test_existing_live_partial_display_is_preserved_without_extra_queries(tmp_path):
    from ad_replay import accept_single_format_replay
    args, result, _, _ = setup(tmp_path, [])
    result['interstitial']['displayed'] = True
    new = recheck_archive(result, **args)
    assert new is result
    assert accept_single_format_replay(new)['ok']
    args['runner'].assert_not_called()


@pytest.mark.parametrize('code', ['APP_CRASHED', 'LOGCAT_ENDED', 'LOGCAT_READ_FAILED',
    'APP_RUNTIME_INJECTION_FAILED', 'SDK_INITIALIZATION_NOT_READY', 'REPLAY_CANCELLED',
    'ADMOB_DATA_DIRECTORY_ISOLATION', 'ADMOB_COMPATIBILITY_REVIEW', 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY'])
def test_restricted_results_are_never_promoted(tmp_path, code):
    args, result, _, _ = setup(tmp_path); result['code'] = code
    assert recheck_archive(result, **args) is result
    args['runner'].assert_not_called()


@pytest.mark.parametrize('field,value', [('ok', True), ('replay_not_started', True),
                                       ('admob_compatibility', {'attempted': True})])
def test_unstarted_compatibility_or_existing_success_is_not_rewritten(tmp_path, field, value):
    args, result, _, _ = setup(tmp_path); result[field] = value
    assert recheck_archive(result, **args) is result
    args['runner'].assert_not_called()


@pytest.mark.parametrize('change', ['wrong_package', 'wrong_uid', 'wrong_serial', 'wrong_report',
    'stopped_archive', 'archive_gap', 'archive_recovered', 'cancelled'])
def test_uncertain_archive_identity_or_health_does_not_touch_device(tmp_path, change):
    args, result, meta, _ = setup(tmp_path)
    if change == 'wrong_package': args['recorder'].package = 'com.other.game'
    if change == 'wrong_uid': args['recorder'].uid = '10240'
    if change == 'wrong_serial': meta['device_serial'] = 'serial-two'
    if change == 'wrong_report': args['report_path'] = tmp_path/'automation_reports/2026-10-27/other.json'
    if change == 'stopped_archive': meta['status'] = 'stopped'
    if change == 'archive_gap': meta['gaps'] = [{'reason': 'EOF'}]
    if change == 'archive_recovered': meta['had_interruptions'] = True
    if change == 'cancelled': args['stop_event'].set()
    assert not recheck_archive(result, **args)['ok']
    args['runner'].assert_not_called()


@pytest.mark.parametrize('change', ['no_display', 'split_session', 'wrong_unit',
    'wrong_platform', 'wrong_pid', 'before_replay', 'new_round', 'load_only'])
def test_wrong_round_target_or_incomplete_chains_cannot_promote(tmp_path, change):
    logs = list(LOGS)
    if change == 'no_display': logs = [x for x in logs if 'display_success' not in x]
    if change == 'split_session':
        import re
        logs = [re.sub(r'("session_id":")', r'\1other-', x) if 'display_success' in x else x for x in logs]
    if change == 'wrong_unit': logs = [x.replace('69ab14ecdaa737e1', 'abcdef0123456789').replace('d2541dc29f9cf7b1', 'abcdef9876543210') for x in logs]
    if change == 'wrong_platform': logs = [x.replace('"MAX"', '"TOPON"') for x in logs]
    if change == 'wrong_pid': logs = [x.replace('12097 12097', '12098 12098').replace('12097 12415', '12098 12415') for x in logs]
    if change == 'load_only': logs = [x for x in logs if '"status":"load_' in x]
    args, result, _, _ = setup(tmp_path, logs)
    if change == 'before_replay': args['started_at'] = NOW-60
    if change == 'new_round': args['started_at'] = NOW-20
    assert not recheck_archive(result, **args)['ok']


@pytest.mark.parametrize('change', ['serial', 'uid', 'config', 'pid_changed', 'config_changed', 'skew', 'timeout', 'archive_changed', 'stop_during_query'])
def test_readback_identity_changes_fail_closed(tmp_path, change):
    args, result, meta, config = setup(tmp_path)
    original = args['runner'].side_effect
    reads = {'config': 0, 'pid': 0}
    def run(cmd, **kw):
        response = original(cmd, **kw)
        if change == 'timeout': raise subprocess.TimeoutExpired(cmd, 1)
        if 'get-serialno' in cmd and change == 'serial': response.stdout = 'other'
        if 'packages' in cmd and change == 'uid': response.stdout += '\npackage:com.other'
        if 'cat' in cmd:
            reads['config'] += 1
            if change == 'config' or change == 'config_changed' and reads['config'] == 2:
                response.stdout = json.dumps({'data': [{'packageName': 'com.other', 'appId': 'app-one', 'taskUUID': 'mediation_test_snow'}]})
        if 'ps' in cmd:
            reads['pid'] += 1
            if change == 'pid_changed' and reads['pid'] == 2: response.stdout = 'PID NAME\n12098 com.example.game'
        if 'date' in cmd and change == 'skew': response.stdout = str(NOW-300)
        if change == 'archive_changed': meta['had_interruptions'] = True
        if change == 'stop_during_query': args['stop_event'].set()
        return response
    args['runner'].side_effect = run
    assert not recheck_archive(result, **args)['ok']


def test_missing_archive_chains_need_no_extra_device_queries(tmp_path):
    args, result, _, _ = setup(tmp_path, [])
    assert not recheck_archive(result, **args)['ok']
    args['runner'].assert_not_called()


def test_archive_recheck_cannot_extend_the_shared_rotation_budget(tmp_path, monkeypatch):
    args, result, _, _ = setup(tmp_path)
    monkeypatch.setattr('replay_archive_recheck.current_budget', lambda: SimpleNamespace(remaining=0.5))
    new = recheck_archive(result, **args)
    assert not new['ok'] and new['archive_recheck']['reason'] == 'replay_budget_exhausted'
    args['runner'].assert_not_called()


def test_reader_exception_is_explicit_even_while_adb_process_is_alive():
    class Broken:
        def __iter__(self):
            raise UnicodeDecodeError('utf8', b'\xff', 0, 1, 'invalid byte')
    proc = SimpleNamespace(stdout=Broken())
    q = queue.Queue(); thread = _start_logcat_reader(proc, q); thread.join(timeout=1)
    assert isinstance(q.get_nowait(), LogcatReadFailure)
    assert q.get_nowait() is None


def test_live_listener_returns_reader_failure_instead_of_waiting_for_timeout():
    class Broken:
        def __iter__(self): raise OSError('stream interrupted')
    proc = Mock(stdout=Broken()); proc.poll.return_value = None
    monitor = Mock(); monitor.poll.return_value = {'ok': True}; monitor.observe_log_line.return_value = None
    with patch('ad_replay.start_logcat_stream', return_value=proc), \
         patch('ad_replay.PackageRuntimeMonitor', return_value=monitor), \
         patch('ad_replay.force_stop_app', return_value=(True, 'ok')), \
         patch('ad_replay.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')), \
         patch('ad_replay.stop_logcat_stream'):
        result = run_ad_replay_check('com.example.game', '10239', EX, timeout_seconds=10)
    assert result['code'] == 'LOGCAT_READ_FAILED' and result['log_reader_error'] == 'OSError'
    assert result['elapsed_seconds'] < 2


def test_logcat_stream_fixes_framing_and_invalid_utf8_is_replaced():
    import adb_pusher
    real_popen = subprocess.Popen
    calls = []
    def spawn(cmd, **kw):
        calls.append((cmd, kw))
        return real_popen([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(b"bad\\xff\\nvalid\\n")'], **kw)
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run'), patch('adb_pusher.subprocess.Popen', side_effect=spawn):
        proc = adb_pusher.start_logcat_stream('', '10239')
        try: lines = list(proc.stdout); proc.wait(timeout=2)
        finally: proc.stdout.close()
    assert lines == ['bad\ufffd\n', 'valid\n']
    assert calls[0][0][-5:] == ['logcat', '-v', 'threadtime', '--uid', '10239']
    assert calls[0][1]['errors'] == 'replace'


def test_live_event_counters_are_key_free_and_snapshot_is_frozen():
    evaluator = AdReplayEvaluator(EX)
    for row in LOGS: evaluator.feed(row)
    result = evaluator.result(); counters = result['live_log_diagnostics']
    assert counters['structured_events'] == len(LOGS) and counters['display_events'] == 2
    assert counters['matched_target_events'] > 2
    evaluator.feed('another line')
    assert counters['lines_received'] == len(LOGS)
    assert EX.interstitial_ids[0] not in json.dumps(replay_snapshot(result, round_number=1))


def test_gui_checks_archive_before_reporting_a_live_failure(tmp_path, monkeypatch):
    import gui
    from automation_log_archive import RawLogArchive
    args, result, _, _ = setup(tmp_path)
    recorder = object.__new__(RawLogArchive)
    for key in ('path', 'package', 'uid', 'device_serial', 'snapshot', 'replay_lines'):
        setattr(recorder, key, getattr(args['recorder'], key))
    app = object.__new__(gui.APKToolApp)
    app._automation_fields = {'最终判断': 'MAX聚合', 'SDK列表': [{'名称': 'AppLovin', 'key': 'valid-sdk-key'}],
        '插屏聚合id': EX.interstitial_ids[0], '激励视频聚合id': EX.rewarded_ids[0]}
    app._automation_stop_event = Event(); app._automation_raw_log_archive = recorder
    app._automation_report_path = args['report_path']
    app._automation_current_package_name = lambda: args['package']
    app._automation_current_appid = lambda: args['appid']
    app.automation_replay_timeout_var = Mock(); app.automation_replay_timeout_var.get.return_value = 300
    for name in ('_automation_set_batch_stage', '_automation_ensure_clash_vpn_sync', '_safe_after',
                 '_automation_start_log_archive', '_automation_report_event', '_process_watch_note'):
        setattr(app, name, Mock())
    monkeypatch.setattr(gui, 'app_data_dir', lambda: tmp_path)
    monkeypatch.setattr(gui, 'get_app_uid', lambda _: (True, '10239'))
    monkeypatch.setattr(gui, 'get_adb_path', lambda: 'adb')
    monkeypatch.setattr(gui, 'run_ad_replay_check', lambda *a, **kw: result)
    def recover(original, archive, **kw):
        assert archive is recorder and kw['expectation'] == EX
        assert kw['started_at'] > 0
        return dict(original, ok=True, code='AGGREGATION_REPLAY_SUCCESS',
                    archive_recheck={'recovered': True}, message='archive success')
    monkeypatch.setattr('replay_archive_recheck.recheck_archive', recover)
    new = app._automation_replay_sync()
    assert new['ok'] and any(call.args[0] == 'replay_archive_recheck' for call in app._automation_report_event.call_args_list)


@pytest.fixture(autouse=True)
def fixed_wall_clock(monkeypatch):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
