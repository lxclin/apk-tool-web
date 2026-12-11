"""Cache synchronization must not erase a verified terminal business reason."""
import threading
from unittest.mock import Mock

import pytest

from auto_asana.main import (automation_failure_status, classify_precheck_workflow_stages,
                             classify_precheck_workflow_status)

BUSINESS = '疑似白包，暂不适配'
COMBINED = BUSINESS + '（后台缓存待同步）'
MESSAGE = BUSINESS + '\n现象：后台参数及备注已回读确认，A2缓存刷新重试后仍未完成。\n人工检查：核对A2缓存服务；本包保留待补步骤，后续任务继续。\n包名：cll.nddgewue.nccbb'


def story(code, message, time='2026-11-13T09:11:20Z'):
    return {'type': 'comment', 'resource_subtype': 'comment_added', 'created_at': time,
            'text': f'【APK Tool 自动化适配：{code}】\n{message}'}


def test_saved_white_package_cache_pending_restores_exact_business_and_sync_status():
    comments = [story('BACKEND_CLEAR_CACHE_PENDING', MESSAGE)]
    result = classify_precheck_workflow_stages(comments)
    assert classify_precheck_workflow_status(comments) == (COMBINED, True)
    assert result.workflow_status == COMBINED
    assert result.aggregation_detection_status == BUSINESS
    assert result.final_business_status == BUSINESS
    assert result.backend_submission_status == '后台缓存待同步'
    assert result.interstitial_replay_status == result.rewarded_replay_status == ''
    assert automation_failure_status('BACKEND_CLEAR_CACHE_PENDING', MESSAGE) == COMBINED


@pytest.mark.parametrize('message', ['', 'A2缓存刷新失败', '例如疑似白包，暂不适配，需要重新核对',
    '无法确认业务结论\n历史备注：疑似白包，暂不适配'])
def test_generic_cache_pending_never_invents_white_package_or_failure(message):
    result = classify_precheck_workflow_stages([story('BACKEND_CLEAR_CACHE_PENDING', message)])
    assert result.workflow_status == '后台缓存待同步'
    assert result.backend_submission_status == '后台缓存待同步'
    assert not result.final_business_status
    assert not result.aggregation_detection_status
    assert automation_failure_status('BACKEND_CLEAR_CACHE_PENDING', message) == '后台缓存待同步'


def test_successful_cache_resume_removes_only_pending_display():
    comments = [story('BACKEND_CLEAR_CACHE_PENDING', MESSAGE),
                story('SUSPECTED_WHITE_PACKAGE', BUSINESS, '2026-11-13T10:00:00Z')]
    result = classify_precheck_workflow_stages(list(reversed(comments)))
    assert result.workflow_status == result.final_business_status == BUSINESS
    assert result.backend_submission_status == '提交成功'
    assert '待同步' not in result.workflow_status


def test_pending_status_survives_page_precheck_and_later_success_supersedes():
    comments = [story('BACKEND_CLEAR_CACHE_PENDING', MESSAGE),
                {'created_at': '2026-11-13T09:20:00Z', 'text': '【APK Tool 页面预检：APKCOMBO_AVAILABLE】\n有包'}]
    assert classify_precheck_workflow_status(comments) == (COMBINED, True)
    comments.append(story('AGGREGATION_REPLAY_SUCCESS', '聚合适配成功', '2026-11-13T10:00:00Z'))
    assert classify_precheck_workflow_status(comments)[0] == '聚合适配成功'


def test_blacklist_lock_and_real_readback_failure_unchanged():
    comments = [{'created_at': '2026-11-13T08:00:00Z', 'text': '已加黑'},
                story('BACKEND_CLEAR_CACHE_PENDING', MESSAGE)]
    assert classify_precheck_workflow_status(comments)[0] == '已加黑'
    failed = classify_precheck_workflow_stages([story('BACKEND_READBACK_FAILED', '回读失败')])
    assert failed.workflow_status == failed.backend_submission_status == '后台回读待确认'


def test_live_verified_pending_uses_same_status_without_stopping_batch():
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_stop_event = threading.Event()
    app._automation_batch_active = True
    app._automation_current_package_name = lambda: 'cll.nddgewue.nccbb'
    app._automation_clear_inferred_backend_sync = Mock(return_value={
        'ok': False, 'cache_pending': True, 'backend_readback_verified': True})
    app._safe_after = lambda _, fn, *args: fn(*args)
    app._automation_log = Mock()
    app._automation_comment_review = Mock()
    app._automation_fill_asana_sync = Mock()
    app._automation_mark_failed = Mock()
    assert app._automation_complete_suspected_white_package_sync('证据') is False
    code, message, status = app._automation_comment_review.call_args.args
    assert code == 'BACKEND_CLEAR_CACHE_PENDING' and status == COMBINED
    assert classify_precheck_workflow_status([story(code, message)])[0] == status
    assert not app._automation_stop_event.is_set()
    app._automation_mark_failed.assert_not_called()
    app._automation_clear_inferred_backend_sync.assert_called_once_with(note=BUSINESS)
