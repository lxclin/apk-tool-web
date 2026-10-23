"""Confirmed TradPlus without usable placements is a business terminal."""
from types import SimpleNamespace
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from automation_adaptation import (
    TRADPLUS_AD_IDS_EMPTY_CODE as CODE,
    TRADPLUS_AD_IDS_EMPTY_NOTE as NOTE,
    detection_field_issue, reconcile_detection_result,
    build_aggregation_assessment, detect_aggregation_with_one_retry,
)


def fields(**extra):
    return {'最终判断': 'TradPlus聚合（日志与配置综合分析确认）',
            '初始Activity': 'com.demo.MainActivity', '归因平台': 'Adjust, Singular',
            'TradPlus APP ID': 'example-app-id', 'TradPlus SDK版本': '16.7.0.1',
            '激励视频聚合id': '', '插屏聚合id': '', **extra}


def test_confirmed_empty_is_note_only_even_without_af_key():
    f = fields(**{'归因平台': 'AppsFlyer, Adjust'})
    assert detection_field_issue(f) == (CODE, NOTE)
    assessment = build_aggregation_assessment(f)
    assert assessment['submit_mode'] == 'note_only'
    assert assessment['terminal_outcome'] == 'not_adapted'


@pytest.mark.parametrize('key', ['插屏聚合id', '激励视频聚合id'])
def test_one_usable_placement_preserves_normal_adaptation(key):
    assert detection_field_issue(fields(**{key: 'tp-valid-placement'})) is None


@pytest.mark.parametrize('verdict', ['待确认（TradPlus）', 'TradPlus聚合（待验证）', '未检测到主要聚合平台'])
def test_candidates_are_not_terminal(verdict):
    assert detection_field_issue(fields(**{'最终判断': verdict}))[0] != CODE


@pytest.mark.parametrize('extra, expected', [
    ({'_foreground_review_required': True}, 'APP_FOREGROUND_NOT_CONFIRMED'),
    ({'_aggregation_evidence_conflict': 'conflict'}, 'AGGREGATION_RESULT_INCOMPLETE'),
    ({'_tradplus_explicit_pending_validation': True}, 'AGGREGATION_RESULT_INCOMPLETE'),
    ({'_invalid_ad_ids_rejected': True}, 'AGGREGATION_RESULT_INCOMPLETE'),
    ({'归因平台': 'Singular'}, 'UNSUPPORTED_ATTRIBUTION'),
])
def test_existing_review_and_attribution_priority(extra, expected):
    assert detection_field_issue(fields(**extra))[0] == expected


def test_final_ids_can_reconcile_earlier_terminal():
    result = reconcile_detection_result({'ok': False, 'code': CODE,
                                        'fields': fields(**{'插屏聚合id': 'tp-valid'})})
    assert result['ok'] is True


def test_no_restart_for_confirmed_empty_after_normal_collection():
    restart = MagicMock()
    result = detect_aggregation_with_one_retry(
        'com.demo', lambda: fields(), first_fields=fields(),
        initial_wait_seconds=0, restart_app=restart)
    assert result['code'] == CODE
    assert result['fields']['_adaptation_terminal'] is True
    restart.assert_not_called()


def handler_stub():
    return SimpleNamespace(
        _automation_stop_event=Event(), _automation_fields=fields(),
        _automation_current_package_name=lambda: 'com.demo',
        cp_adapt_api_url_var=MagicMock(), cp_adapt_x_token_var=MagicMock(),
        cp_adapt_token_var=MagicMock(), cp_adapt_assign_var=MagicMock(),
        _automation_fill_asana_sync=MagicMock(),
        _automation_comment_business_outcome=MagicMock(),
        _automation_mark_failed=MagicMock(), _automation_comment_failure=MagicMock(),
        _safe_after=MagicMock(), _automation_set_status=MagicMock(),
        _automation_precheck_item_id='', _automation_write_sheet_outcome_sync=MagicMock())


@pytest.mark.parametrize('ok', [True, False])
def test_handler_preserves_parameters_and_requires_backend_verification(ok):
    from gui import APKToolApp
    app = handler_stub()
    with patch('gui.clear_backend_adaptation_via_api', return_value={'ok': ok}) as submit:
        assert APKToolApp._automation_complete_tradplus_empty_ids_sync(app) is False
    assert submit.call_args.kwargs['preserve_parameters'] is True
    assert submit.call_args.kwargs['note'] == NOTE
    if ok:
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_missing_aggregation=True, terminal_note=NOTE)
        assert app._automation_comment_business_outcome.call_args.args[0] == CODE
        app._automation_write_sheet_outcome_sync.assert_called_once_with('not_adapted', NOTE)
        app._automation_mark_failed.assert_not_called()
    else:
        app._automation_comment_business_outcome.assert_not_called()
        app._automation_write_sheet_outcome_sync.assert_not_called()
        app._automation_mark_failed.assert_called_once()


def test_asana_reload_preserves_terminal_business_status():
    from auto_asana.main import classify_precheck_workflow_stages
    stages = classify_precheck_workflow_stages([
        {'text': f'【APK Tool 自动化适配：{CODE}】\n{NOTE}',
         'created_at': '2026-10-22T10:00:00Z'}])
    assert stages.final_business_status == NOTE
    assert stages.backend_submission_status == '备注已提交'
