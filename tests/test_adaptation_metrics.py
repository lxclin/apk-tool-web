from datetime import datetime, timedelta, timezone
import json

import pytest

from adaptation_metrics import metrics_by_version
from automation_diagnostics import analyze_reports, render_text


def event(stage, details=None, status=''):
    return {'stage': stage, 'data': {'status': status, 'details': details or {}}}


def report(version='v51', mode='batch', package='com.example.game', status='success', **kwargs):
    return {'loaded_rules_version': version, 'mode': mode, 'package_name': package,
            'status': status, 'result_code': 'AGGREGATION_REPLAY_SUCCESS',
            'started_at': '2026-10-28T10:00:00+08:00',
            'finished_at': '2026-10-28T10:02:00+08:00', 'events': [], **kwargs}


def test_versions_modes_repeated_attempts_and_running_reports_are_separated():
    rows = metrics_by_version([report(), report(status='running'), report('v50'), report(mode='manual_replay')])
    batch = next(r for r in rows if r['loaded_rules_version'] == 'v51' and r['mode'] == 'batch')
    assert len(rows) == 3
    assert batch['attempts'] == 2 and batch['packages'] == 1
    assert batch['running_attempts'] == 1 and batch['finished_attempts'] == 1
    assert batch['timed_finished_attempts'] == 1 and batch['finished_wall_seconds'] == 120
    assert batch['aggregation_success_attempts'] == 1


def test_probe_and_deferred_counts_use_saved_steps_without_raw_keys_or_ids():
    data = report(events=[event('device_supplements', {'steps': [
        {'device_commands': 4, 'elapsed_seconds': 0.25},
        {'device_commands': 3, 'elapsed_seconds': 0.5}]}),
        event('device_supplements_deferred'), event('device_supplements_deferred')],
        fields={'af_key': 'secret-key', '插屏聚合id': 'secret-id', '完整日志': 'secret-log'})
    row = metrics_by_version([data])[0]
    assert row['supplement_commands'] == 7 and row['supplement_passes'] == 1
    assert row['supplement_step_seconds'] == .75 and row['deferred_polls'] == 2
    assert 'secret' not in json.dumps(row)


def test_recovery_and_submission_events_count_once_per_report():
    evidence = {'recovered': True, 'verified_types': ['interstitial']}
    data = report(result_code='AGGREGATION_REPLAY_PARTIAL_SUCCESS', events=[
        event('replay_archive_recheck', evidence),
        event('replay_attempt', {'archive_recheck': evidence, 'code': 'AGGREGATION_REPLAY_PARTIAL_SUCCESS',
                                'live_log_diagnostics': {'matched_target_events': 0}}),
        event('replay_archive_recheck', evidence),
        event('backend_submitted', status='success'), event('backend_submitted', status='success')])
    row = metrics_by_version([data])[0]
    assert row['reports_with_archive_recovery'] == 1
    assert row['reports_with_backend_success'] == 1
    assert row['replay_attempts'] == 1 and row['partial_success_replay_attempts'] == 1
    assert row['replay_attempts_without_target_events'] == 1


def test_old_reports_missing_counters_are_not_mislabeled_as_zero_target_events():
    data = report(version=None, events=[event('replay_attempt', {'code': 'REPLAY_TIMEOUT'})])
    row = metrics_by_version([data])[0]
    assert row['loaded_rules_version'] == 'unknown'
    assert row['replay_attempts'] == 1 and row['replay_attempts_without_target_events'] == 0


@pytest.mark.parametrize('value', [None, 'bad', -1, float('nan'), float('inf')])
def test_invalid_target_event_counter_is_unknown_instead_of_zero(value):
    data = report(events=[event('replay_attempt', {'live_log_diagnostics': {'matched_target_events': value}})])
    assert metrics_by_version([data])[0]['replay_attempts_without_target_events'] == 0


@pytest.mark.parametrize('value', [None, '', 'bad', -10, float('inf'), float('nan'), {}])
def test_invalid_probe_values_do_not_poison_version_totals(value):
    data = report(events=[event('device_supplements', {'steps': [
        {'device_commands': value, 'elapsed_seconds': value}]})])
    row = metrics_by_version([data])[0]
    assert row['supplement_commands'] == 0 and row['supplement_step_seconds'] == 0


@pytest.mark.parametrize('finish', ['', None, 'invalid', '2026-10-28T09:00:00+08:00', '2026-10-28T10:03:00'])
def test_unusable_finish_times_are_not_treated_as_zero_duration_completed_samples(finish):
    row = metrics_by_version([report(finished_at=finish)])[0]
    assert row['timed_finished_attempts'] == 0 and row['finished_wall_seconds'] == 0


def test_parser_correction_is_counted_separately_from_replay_success():
    data = report(status='needs_review', fields={'_aggregation_platform_corrected': 'family_to_admob_parent'})
    row = metrics_by_version([data])[0]
    assert row['reports_with_platform_correction'] == 1
    assert row['aggregation_success_attempts'] == 0


def test_diagnostics_exposes_observational_metrics_without_claiming_causal_improvement():
    result = analyze_reports([report('v50'), report()], now=datetime(2026, 10, 28, 10, tzinfo=timezone(timedelta(hours=8))))
    assert len(result['version_metrics']) == 2
    assert '不能直接换算规则提升比例' in result['version_metrics_note']
    text = render_text(result)
    assert 'v50 / batch' in text and 'v51 / batch' in text
