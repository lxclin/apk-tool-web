"""No-package decisions must never enter the Block/A2 mutation path."""
from unittest.mock import Mock

import pytest

from automation_adaptation import submit_precheck_blacklist_via_api
from auto_asana.main import build_precheck_asana_comment, classify_precheck_workflow_stages
from workflow_engine import needs_precheck_backend_submission, precheck_task_status


def story(code, *, automation=False, text=''):
    kind = '自动化适配' if automation else '页面预检'
    return {'resource_subtype': 'comment_added', 'text': f'【APK Tool {kind}：{code}】\n{text}'}


@pytest.mark.parametrize('legacy', [{}, {'ok': True}, {'ok': False, 'message': '加黑部分生效'}])
def test_no_package_never_uses_blacklist_status_or_backend_metadata(legacy):
    result = {'code': 'ALL_NETWORK_NO_PACKAGE', 'package_name': 'com.example.missing',
              'backend_blacklist': legacy}
    assert not needs_precheck_backend_submission(result)
    assert precheck_task_status(result) == '全网无包'
    comment = build_precheck_asana_comment(result)
    assert '全网无包，暂不适配' in comment
    assert '后台同步' not in comment and '加黑' not in comment and 'A2' not in comment


def test_direct_blacklist_api_is_noop_for_missing_package():
    session = Mock()
    result = submit_precheck_blacklist_via_api(
        {'code': 'ALL_NETWORK_NO_PACKAGE', 'package_name': 'com.example.missing'},
        api_url='https://backend.test/list', x_token='test', token='test', session=session)
    assert result['code'] == 'NO_PACKAGE_ASANA_ONLY'
    assert session.mock_calls == []


@pytest.mark.parametrize('automation', [False, True])
@pytest.mark.parametrize('sync_code', ['PRECHECK_BLACKLIST_PARTIAL', 'PRECHECK_BLACKLIST_SUBMITTED',
                                      'PRECHECK_BLACKLIST_READBACK_FAILED'])
def test_historical_no_package_sync_does_not_override_business_decision(sync_code, automation):
    stages = classify_precheck_workflow_stages([
        story('ALL_NETWORK_NO_PACKAGE', automation=automation, text='全网无包，暂不适配\n后台同步：加黑部分生效'),
        story(sync_code, automation=True, text='加黑部分生效，A2 已关闭'),
    ])
    assert stages.workflow_status == '全网无包' and stages.terminal
    assert stages.final_business_status == '全网无包'
    assert not stages.backend_submission_status


@pytest.mark.parametrize('decision', [story('IAP_ONLY', text='应用内购，无广告，加黑'),
                                    {'text': '需要邮箱登录才能适配，加黑'}])
def test_real_blacklist_after_missing_package_still_takes_precedence(decision):
    stages = classify_precheck_workflow_stages([
        story('ALL_NETWORK_NO_PACKAGE'), decision,
        story('PRECHECK_BLACKLIST_PARTIAL', automation=True, text='加黑部分生效'),
    ])
    assert stages.final_business_status == '已加黑'
    assert stages.backend_submission_status == '加黑部分生效待确认'


def test_recheck_clears_old_missing_package_context():
    stages = classify_precheck_workflow_stages([
        story('ALL_NETWORK_NO_PACKAGE'), story('RECHECK_REQUESTED', automation=True),
        story('IAP_ONLY'), story('PRECHECK_BLACKLIST_PARTIAL', automation=True),
    ])
    assert stages.final_business_status == '已加黑'
    assert stages.backend_submission_status == '加黑部分生效待确认'
