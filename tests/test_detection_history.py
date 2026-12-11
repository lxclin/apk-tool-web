from copy import deepcopy
from unittest.mock import Mock
import threading

import pytest

from automation_adaptation import (detect_aggregation_with_one_retry,
    detection_field_issue, format_aggregation_fields, format_detection_review_evidence,
    validate_backend_fields, build_backend_submission_payload)
from detection_history import DetectionHistory, MAX_SNAPSHOTS, REVIEW_CODE

PACKAGE = 'com.example.history'


def snapshot(**changes):
    return dict({'ok': True, '最终判断': 'MAX聚合（强关系证据确认）',
        '初始Activity': PACKAGE + '.Main', '归因平台': 'AppsFlyer', 'af_key': '',
        'AppLovin SDK Key': 'private-sdk-key',
        '插屏聚合id': '1234567890abcdef', '激励视频聚合id': 'abcdef1234567890',
        '_autodetector_report_complete': True, '_detector_package': PACKAGE,
        '_detector_pid': '12001', '_af_key_status': 'missing'}, **changes)


def run(first, second, **options):
    return detect_aggregation_with_one_retry(PACKAGE, lambda: deepcopy(second),
        first_fields=deepcopy(first), restart_app=lambda _: (True, 'mock restart'),
        initial_wait_seconds=0, wait_seconds=0, sleep=lambda _: None, **options)


@pytest.mark.parametrize('new_platform', ['MAX聚合（强关系证据确认）', 'AdMob聚合（自动化检测确认）', '未检测到主要聚合平台'])
def test_retry_empty_keeps_first_parameters_without_copying_them_to_current_fields(new_platform):
    result = run(snapshot(), snapshot(**{'最终判断': new_platform, '插屏聚合id': '',
        '激励视频聚合id': '', '_detector_pid': '12002', 'AppLovin SDK Key': ''}))
    assert result['code'] == REVIEW_CODE and not result['ok']
    fields = result['fields']
    first = fields['_detection_round_history'][0]
    assert first['parameters']['插屏聚合id'] == '1234567890abcdef'
    assert first['parameters']['激励视频聚合id'] == 'abcdef1234567890'
    assert first['parameters']['AppLovin SDK Key'] == 'private-sdk-key'
    assert first['pid'] == '12001' and first['attempt'] == 1
    assert fields['插屏聚合id'] == fields['激励视频聚合id'] == ''
    assert fields['AppLovin SDK Key'] == ''
    assert fields['最终判断'] == ('' if new_platform == '未检测到主要聚合平台' else new_platform)
    assert detection_field_issue(fields)[0] == REVIEW_CODE
    assert validate_backend_fields(fields, PACKAGE, allow_missing_af_key=True)


def test_platform_change_with_complete_second_parameters_still_requires_review():
    second = snapshot(**{'最终判断': 'AdMob聚合（自动化检测确认）',
        '插屏聚合id': 'ca-app-pub-1234567890123456/1234567890', '激励视频聚合id': '',
        'af_key': 'valid-AF-key', '_af_key_status': 'verified', '_detector_pid': '12002'})
    result = run(snapshot(), second)
    assert result['code'] == REVIEW_CODE
    assert '主聚合由MAX变为AdMob' in result['message']
    assert validate_backend_fields(result['fields'], PACKAGE)


def test_one_format_lost_does_not_silently_approve_remaining_format():
    result = run(snapshot(), snapshot(**{'激励视频聚合id': '', 'af_key': 'valid-AF-key', '_af_key_status': 'verified'}))
    assert result['code'] == REVIEW_CODE
    assert result['fields']['_detection_retry_regression']['lost_formats'] == ['激励视频聚合id']


@pytest.mark.parametrize('change', [
    {'_autodetector_report_complete': False}, {'_detector_package': 'com.other.app'},
    {'_detector_pid': ''}, {'_max_prefs_pending_validation': True},
    {'_aggregation_evidence_conflict': 'ambiguous'},
    {'最终判断': 'MAX聚合（推断）'}, {'_aggregation_type_inferred': True},
    {'插屏聚合id': 'inter', '激励视频聚合id': 'video'},
])
def test_unconfirmed_first_snapshot_does_not_manufacture_regression(change):
    result = run(snapshot(**change), snapshot(**{'插屏聚合id': '', '激励视频聚合id': ''}))
    assert not result['fields'].get('_detection_retry_regression')
    assert result['code'] != REVIEW_CODE


def test_first_round_success_and_independently_recovered_retry_stay_successful():
    good = snapshot(**{'af_key': 'valid-AF-key', '_af_key_status': 'verified'})
    restart = Mock()
    normal = detect_aggregation_with_one_retry(PACKAGE, lambda: good, restart_app=restart)
    assert normal['ok']
    restart.assert_not_called()
    result = run(snapshot(), good)
    assert result['ok'] and not result['fields'].get('_detection_retry_regression')
    assert any(r['attempt'] == 1 for r in result['fields']['_detection_round_history'])
    assert any(r['attempt'] == 2 for r in result['fields']['_detection_round_history'])


@pytest.mark.parametrize('code', ['APP_CRASHED', 'ADB_NO_DEVICE', 'LOGCAT_READ_FAILED',
    'DETECTION_STAGE_TIMEOUT', 'DETECTION_SDK_ENVIRONMENT_REVIEW'])
def test_runtime_device_and_reader_failure_keep_priority_and_first_evidence(code):
    failed = snapshot(**{'ok': False, '_runtime_code': code, 'error': 'blocked',
        '插屏聚合id': '', '激励视频聚合id': ''})
    result = run(snapshot(), failed)
    assert result['code'] == code
    assert result['fields']['_detection_round_history'][0]['parameters']['插屏聚合id']
    assert not result['ok']


def test_cancel_during_retry_preserves_first_without_claiming_new_display():
    stop = threading.Event()
    def restart(_):
        stop.set()
        return True, 'cancelled after mocked restart'
    result = detect_aggregation_with_one_retry(PACKAGE, lambda: {}, first_fields=snapshot(),
        restart_app=restart, stop_event=stop, initial_wait_seconds=0, wait_seconds=0)
    assert result['code'] == 'AUTOMATION_STOPPED'
    assert result['fields']['_detection_round_history'][0]['parameters']['插屏聚合id']
    assert all(row['attempt'] == 1 for row in result['fields']['_detection_round_history'])


def test_history_is_deep_copied_bounded_and_does_not_contain_raw_logs():
    history = DetectionHistory(PACKAGE)
    first = snapshot(**{'完整日志': 'private large raw log'})
    history.observe(first, 'initial')
    first['插屏聚合id'] = ''
    for i in range(50):
        history.observe(snapshot(**{'初始Activity': str(i), '_detector_pid': str(13000+i)}), 'poll')
    result = history.finish({'ok': True, 'code': 'ok', 'fields': snapshot()})
    rows = result['fields']['_detection_round_history']
    assert len(rows) <= MAX_SNAPSHOTS + 1
    assert rows[0]['parameters']['插屏聚合id'] == '1234567890abcdef'
    assert 'private large raw log' not in str(rows)


def test_old_execution_history_does_not_block_or_supply_current_parameters():
    old = run(snapshot(), snapshot(**{'插屏聚合id': '', '激励视频聚合id': ''}))['fields']
    new = snapshot(**{'af_key': 'valid-AF-key', '_af_key_status': 'verified',
        '_detection_round_history': old['_detection_round_history'],
        '_detection_retry_regression': old['_detection_retry_regression']})
    result = detect_aggregation_with_one_retry(PACKAGE, lambda: new, first_fields=new)
    assert result['ok'] and not result['fields'].get('_detection_retry_regression')
    assert all(r['attempt'] == 1 for r in result['fields']['_detection_round_history'])


def test_display_and_asana_evidence_label_historical_ids_without_leaking_keys():
    result = run(snapshot(), snapshot(**{'插屏聚合id': '', '激励视频聚合id': '', 'AppLovin SDK Key': ''}))
    for text in (format_aggregation_fields(result['fields']), format_detection_review_evidence(result['fields'])):
        assert '历史候选插屏聚合id（不自动回填）' in text
        assert '1234567890abcdef' in text and 'private-sdk-key' not in text
        assert '需人工检查' in text


def test_history_cannot_change_backend_payload_or_empty_af_trial_gate():
    result = run(snapshot(), snapshot(**{'激励视频聚合id': '', 'af_key': 'valid-AF-key', '_af_key_status': 'verified'}))
    fields = result['fields']
    assert validate_backend_fields(fields, PACKAGE, allow_missing_af_key=True)
    payload = build_backend_submission_payload(fields, PACKAGE)
    assert 'abcdef1234567890' not in str(payload)
    assert '_detection_round_history' not in payload


def test_late_and_supplement_readers_are_observed_separately():
    history = DetectionHistory(PACKAGE)
    first = snapshot()
    history.observe(first, 'first_fields')
    history.attempt = 2
    history.observe(snapshot(**{'插屏聚合id': '', '激励视频聚合id': ''}), 'final_extract_fields')
    history.observe(snapshot(**{'af_key': 'valid-AF-key', '_af_key_status': 'verified'}), 'final_supplement_fields')
    result = history.finish({'ok': True, 'code': 'recovered', 'fields': snapshot(**{'af_key': 'valid-AF-key', '_af_key_status': 'verified'})})
    assert result['ok'] and not result['fields'].get('_detection_retry_regression')
    assert {r['source'] for r in result['fields']['_detection_round_history']} >= {'first_fields', 'final_extract_fields', 'final_supplement_fields'}


@pytest.mark.parametrize('failed_write', [False, True])
def test_gui_uses_existing_review_outcome_and_keeps_history_in_asana(failed_write):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    result = run(snapshot(), snapshot(**{'插屏聚合id': '', '激励视频聚合id': ''}))
    app._automation_fields = result['fields']
    app._automation_fill_asana_sync = Mock(side_effect=RuntimeError('unavailable') if failed_write else None)
    app._automation_comment_review = Mock()
    app._automation_current_package_name = lambda: PACKAGE
    app._safe_after = Mock()
    assert app._automation_complete_detection_review_sync(result) is False
    app._automation_fill_asana_sync.assert_called_once()
    args = app._automation_comment_review.call_args.args
    assert args[0] == REVIEW_CODE and args[2] == '复检广告ID缺失'
    assert '历史候选插屏聚合id（不自动回填）' in args[1]
    assert 'private-sdk-key' not in args[1]


def test_saved_report_retains_history_and_diagnostic_summary_has_no_keys(tmp_path):
    from automation_report import AutomationReportStore
    from automation_diagnostics import field_snapshot
    result = run(snapshot(), snapshot(**{'插屏聚合id': '', '激励视频聚合id': ''}))
    store = AutomationReportStore(str(tmp_path))
    path = store.begin_task(package_name=PACKAGE)
    store.finish(path, status='needs_review', result_code=REVIEW_CODE,
                 data={'fields': result['fields']})
    fields = store.load(path)['fields']
    assert fields['_detection_round_history'][0]['parameters']['AppLovin SDK Key'] == 'private-sdk-key'
    summary = field_snapshot(fields)
    assert summary['detection_retry_changed'] is True
    assert summary['detection_history_count'] >= 2
    assert 'private-sdk-key' not in str(summary) and '1234567890abcdef' not in str(summary)


def test_same_family_label_change_does_not_create_false_platform_conflict():
    result = run(snapshot(**{'最终判断': 'IronSource聚合（日志确认）'}),
        snapshot(**{'最终判断': 'LevelPlay聚合（运行时确认）',
                    'af_key': 'valid-AF-key', '_af_key_status': 'verified'}))
    assert result['ok']
    assert not result['fields'].get('_detection_retry_regression')


def test_completed_supplement_before_restart_preserves_both_formats_as_baseline():
    history = DetectionHistory(PACKAGE)
    history.observe(snapshot(**{'激励视频聚合id': ''}), 'first_fields')
    history.observe(snapshot(), 'final_supplement_fields')
    history.attempt = 2
    result = history.finish({'ok': False, 'code': 'AF_KEY_EMPTY',
        'fields': snapshot(**{'插屏聚合id': '', '激励视频聚合id': '', '_detector_pid': '12002'})})
    assert result['fields']['_detection_retry_regression']['lost_formats'] == ['插屏聚合id', '激励视频聚合id']
