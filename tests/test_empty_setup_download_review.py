from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from automation_adaptation import (
    GOOGLE_PLAY_LOW_INSTALL_THRESHOLD, detection_field_issue,
    prepare_empty_setup_download_review,
)
from gui import APKToolApp


def detection():
    return {'ok': False, 'code': 'DETECTION_SDK_ENVIRONMENT_REVIEW', 'attempts': 2,
            'message': '首轮和重启复检的广告触发均因 adMediation=null 中止，未观察到广告请求，需复检插件初始化',
            'fields': {'ok': True, '最终判断': '', '归因平台': 'AppsFlyer, Adjust',
                '插屏聚合id': '', '激励视频聚合id': '',
                '_autodetector_report_complete': True,
                '_autodetector_final_verdict': '未检测到主要聚合平台',
                '_aggregation_detection_attempts': 2,
                '_detector_mediation_setup_failure_pid': '27306',
                '_detection_environment_review': True,
                '_detection_environment_code': 'DETECTION_SDK_ENVIRONMENT_REVIEW',
                '_runtime_code': 'DETECTION_SDK_ENVIRONMENT_REVIEW'}}


def app():
    return SimpleNamespace(
        _automation_raw_log_archive=None, _automation_report_path='', _automation_context_version='',
        _automation_current_package_name=lambda: 'com.cipher.ironhalcyon',
        _automation_log=Mock(), _safe_after=Mock(),
        _automation_recheck_before_failure_sync=lambda d: d)


@pytest.mark.parametrize('installs,expected', [(100000, 'SUSPECTED_WHITE_PACKAGE'),
    (179999, 'SUSPECTED_WHITE_PACKAGE'), (180000, 'AGGREGATION_TYPE_EMPTY'),
    (199999, 'AGGREGATION_TYPE_EMPTY'), (100_000_000, 'AGGREGATION_TYPE_EMPTY')])
def test_twice_empty_setup_checks_installs_at_unchanged_180k_boundary(installs, expected):
    original = detection()
    saved = deepcopy(original)
    with patch('gui.fetch_google_play_install_count', return_value={
        'ok': True, 'installs': installs, 'display': f'{installs}+'}) as fetch:
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(app(), original)
    fetch.assert_called_once()
    assert GOOGLE_PLAY_LOW_INSTALL_THRESHOLD == 180000
    assert result['code'] == expected and not result['ok']
    assert result['fields']['_google_play_installs'] == installs
    assert result['fields']['_plugin_initialization_diagnostic']['pid'] == '27306'
    assert 'adMediation=null' in result['message']
    assert detection_field_issue(result['fields'])[0] == expected
    assert original == saved


def test_install_fetch_failure_keeps_empty_detection_without_guessing_low_count():
    with patch('gui.fetch_google_play_install_count', return_value={
        'ok': False, 'code': 'GOOGLE_PLAY_INSTALLS_QUERY_FAILED', 'message': '查询失败'}):
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(app(), detection())
    assert result['code'] == 'AGGREGATION_TYPE_EMPTY'
    assert '下载量读取失败' in result['message']
    assert 'adMediation=null' in result['message']
    assert '_google_play_installs' not in result['fields']


@pytest.mark.parametrize('extra', [
    {'最终判断': 'MAX聚合'}, {'插屏聚合id': '1b925f0d161bbc68'},
    {'_runtime_code': 'APP_CRASHED'}, {'_autodetector_report_complete': False},
    {'_device_supplements_deferred': True}, {'_supplement_cadence_deferred': True},
    {'_sdk_detection_evidence': {'admob_module_load_failed': {'pid': '27306'}}},
    {'_foreground_review_required': {'status': 'other_foreground'}},
    {'_network_blocking_dialog': {'confirmed': True}},
    {'_detector_mediation_setup_failure_pid': ''}, {'_aggregation_evidence_conflict': 'MAX/TopOn'},
    {'_detection_retry_regression': {'changed': True}},
])
def test_other_evidence_and_incomplete_detection_do_not_take_new_path(extra):
    original = detection()
    original['fields'].update(extra)
    assert prepare_empty_setup_download_review(original) is original
    with patch('gui.fetch_google_play_install_count') as fetch:
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(app(), original)
    assert result['code'] == original['code']
    fetch.assert_not_called()


def test_one_attempt_does_not_take_new_path():
    original = detection()
    original['attempts'] = original['fields']['_aggregation_detection_attempts'] = 1
    assert prepare_empty_setup_download_review(original) is original


def test_fresh_parameters_recovered_before_classification_take_priority():
    a = app()
    recovered = {'ok': True, 'code': 'AGGREGATION_FIELDS_RECONCILED',
                 'fields': {'最终判断': 'MAX聚合', '插屏聚合id': '1b925f0d161bbc68'}}
    a._automation_recheck_before_failure_sync = lambda d: recovered
    with patch('gui.fetch_google_play_install_count', return_value={'ok': True, 'installs': 1000}):
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(a, detection())
    assert result is recovered


def test_archive_gap_after_setup_failure_cannot_be_classified_as_white_package():
    a = app()
    a._automation_raw_log_archive = Mock()
    a._automation_raw_log_archive.snapshot.return_value = {
        'status': 'recording', 'had_interruptions': True, 'gaps': [{'reason': 'EOF'}]}
    a._automation_report_event = Mock()
    with patch('gui.fetch_google_play_install_count') as fetch:
        result = APKToolApp._automation_apply_suspected_white_package_rule_sync(a, detection())
    assert result['code'] == 'DETECTION_LOG_INCOMPLETE'
    assert result['fields']['_plugin_initialization_diagnostic']
    fetch.assert_not_called()
