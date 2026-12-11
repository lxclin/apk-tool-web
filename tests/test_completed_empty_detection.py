"""Completed negative reports must not be mistaken for missing detector output."""
from unittest.mock import Mock, patch

import pytest

from adb_pusher import parse_autodetector_fields
from automation_adaptation import (detect_aggregation_with_one_retry,
    detection_field_issue, empty_aggregation_download_note,
    has_completed_empty_detection, has_partial_aggregation_evidence)


def report():
    contents = ['开始聚合平台检测...', '最终判断: 未检测到主要聚合平台',
        '=== 详细检测结果 ===', '应用类型: Native', 'AppLovin:',
        'SDK Key: static-sdk-key', '激励视频聚合id: 未找到',
        '插屏聚合id: 未找到', '归因平台: AppsFlyer', '日志分析:']
    return [f'10-19 13:13:14.499  1614  1675 I [ZG:I] : ZGSDK.AutoDetector: {c}' for c in contents]


def fields():
    return parse_autodetector_fields(report())


def test_complete_negative_with_sdk_key_can_use_download_note():
    data = fields()
    assert has_completed_empty_detection(data)
    assert not has_partial_aggregation_evidence(data)
    data['_google_play_installs'] = 10_000_000
    note = '聚合类型识别为空（下载量已经超过1000w），暂不适配'
    assert empty_aggregation_download_note(data) == note
    assert detection_field_issue(data) == ('AGGREGATION_TYPE_EMPTY', note)


@pytest.mark.parametrize('extra', [
    {'插屏聚合id':'real-unit'}, {'_topon_init_call_detected':True},
    {'_admob_assets_pending_validation':True}, {'_max_prefs_pending_validation':True},
    {'_topon_presets_pending_validation':True}, {'_tradplus_config_candidate':True},
    {'_aggregation_evidence_conflict':'conflict'}, {'_invalid_ad_ids_rejected':True},
    {'_runtime_code':'LOGCAT_READ_FAILED'}, {'_detection_environment_review':True},
    {'_foreground_review_required':True}, {'_network_blocking_dialog':{'confirmed':True}},
    {'_device_supplements_deferred':True}, {'聚合运行证据':['native init']},
    {'最终判断':'MAX聚合'}, {'ok':False},
])
def test_strong_evidence_and_environment_protections_remain(extra):
    data = {**fields(), '_google_play_installs':10_000_000, **extra}
    assert not has_completed_empty_detection(data)
    assert not empty_aggregation_download_note(data)


def test_partial_footer_and_new_round_cannot_inherit_completion():
    for lines in (report()[:-1], report()+report()[:2], report()+report()[:1]):
        data = parse_autodetector_fields(lines)
        assert not has_completed_empty_detection(data)
        assert has_partial_aggregation_evidence(data) or not data.get('_autodetector_report_complete')


def test_slow_complete_negative_reaches_business_issue_after_bounded_retry():
    now = [0]
    def extract():
        now[0] += 96
        return fields()
    result = detect_aggregation_with_one_retry('com.example.game', extract,
        restart_app=lambda _: (True, 'restarted'), initial_wait_seconds=90,
        wait_seconds=60, grace_seconds=0,
        clock=lambda:now[0], wall_clock=lambda:now[0],
        sleep=lambda seconds:now.__setitem__(0,now[0]+seconds))
    assert result['code'] == 'AGGREGATION_TYPE_EMPTY'
    assert result['attempts'] == 2
    assert result['fields']['_detection_retry_exhausted']
    assert not result['fields'].get('_detection_environment_review')


def test_incomplete_slow_negative_reports_detector_incomplete():
    now = [0]
    def extract():
        now[0] += 96
        return parse_autodetector_fields(report()[:-1])
    result = detect_aggregation_with_one_retry('com.example.game', extract,
        initial_wait_seconds=90, clock=lambda:now[0], wall_clock=lambda:now[0])
    assert result['code'] == 'DETECTION_REPORT_INCOMPLETE'


def test_gui_download_lookup_resolves_completed_key_only_result():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_current_package_name = lambda:'claptofind.find.myphone'
    app._safe_after = Mock()
    app._automation_log = Mock()
    with patch('gui.fetch_google_play_install_count',return_value={
            'ok':True,'installs':10_000_000,'display':'1000w+'}) as fetch:
        result = app._automation_apply_suspected_white_package_rule_sync({
            'ok':False,'code':'AGGREGATION_TYPE_EMPTY','attempts':1,'fields':fields()})
    fetch.assert_called_once()
    assert result['code'] == 'AGGREGATION_TYPE_EMPTY'
    assert result['message'] == '聚合类型识别为空（下载量已经超过1000w），暂不适配'
