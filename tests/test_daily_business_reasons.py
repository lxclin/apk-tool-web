from datetime import date
import json
from pathlib import Path


def test_detector_report_incomplete_has_review_text_and_never_business_failure():
    from automation_timing import DETECTION_REVIEW_CODES
    from auto_asana.main import _AUTOMATION_CODE_STATUSES
    code='DETECTION_REPORT_INCOMPLETE'
    assert code in DETECTION_REVIEW_CODES
    assert _AUTOMATION_CODE_STATUSES[code]=='参数提取异常'
    result=classify_task_comments('com.demo',[DailyComment(
        f'【APK Tool 自动化适配：{code}】\n检测器本轮未输出最终判断（动态检测未完成），需复检；不要据此判定聚合类型')])
    assert result['aggregation_state']=='review'
    assert result['aggregation_reason']=='检测器未输出完整报告，需重新检测'

import pytest

from daily_summary import DailyComment, classify_task_comments, render_daily_summary


@pytest.mark.parametrize('reason', [
    '本机无法下载，当前可用渠道 Aptoide、APKPure 均确认无包；未检查渠道：APKCombo（自动兜底暂时停用）；全网无包，暂不适配',
    '全网无包，加黑',
])
def test_no_package_is_short_not_adapted_even_with_backend_blacklist_diagnostics(reason):
    result = classify_task_comments('com.demo', [DailyComment(
        '【APK Tool 页面预检：ALL_NETWORK_NO_PACKAGE】\n' + reason
        + '\n后台同步待确认：加黑部分生效，A2 已关闭，Block 原因未确认')])
    assert result['aggregation_state'] == 'not_adapted'
    assert result['aggregation_reason'] == '全网无包，暂不适配'


@pytest.mark.parametrize('reason', ['应用内购，无广告，加黑', '需要邮箱登录才能适配，加黑'])
def test_backend_partial_comment_keeps_original_business_reason(reason):
    result = classify_task_comments('com.demo', [
        DailyComment(reason + '\n后台原因：Block 原因未确认'),
        DailyComment('【APK Tool 自动化适配：PRECHECK_BLACKLIST_PARTIAL】\n'
                     '加黑部分生效，待补确认：A2 已关闭；Block 原因未保存；包缓存刷新成功'),
    ])
    assert result['aggregation_state'] == 'blacklist'
    assert result['aggregation_reason'] == reason
    text = render_daily_summary(date(2026, 10, 23), [], [
        {'package_name': 'com.demo', 'state': result['aggregation_state'],
         'reason': result['aggregation_reason']}], [])
    assert reason in text
    assert 'A2' not in text and 'Block' not in text and '部分生效' not in text
    assert ('1个应用内购无广告' if '内购' in reason else '1个需要邮箱登录') in text


def test_sync_diagnostics_alone_do_not_invent_a_blacklist_reason():
    result = classify_task_comments('com.demo', [DailyComment(
        '【APK Tool 自动化适配：PRECHECK_BLACKLIST_PARTIAL】\n加黑部分生效，待补确认：A2 已关闭')])
    assert result['aggregation_state'] == ''


def test_later_manual_success_still_overrides_business_issue():
    result = classify_task_comments('com.demo', [
        DailyComment('全网无包，暂不适配'), DailyComment('聚合适配通过')])
    assert result['aggregation_state'] == 'success'


def test_requested_ten_issue_totals_use_business_reasons():
    reasons = (['疑似白包，暂不适配'] * 3
               + ['聚合类型识别为空（下载量已经超过1000w），暂不适配'] * 3
               + ['包体闪退，暂不适配']
               + ['全网无包，暂不适配\n后台同步待确认：加黑部分生效'] * 2
               + ['应用内购，无广告，加黑\n后台原因：Block 原因未确认'])
    issues = []
    for i, reason in enumerate(reasons):
        result = classify_task_comments(f'com.demo{i}', [DailyComment(reason)])
        issues.append({'package_name': f'com.demo{i}', 'state': result['aggregation_state'],
                       'reason': result['aggregation_reason']})
    text = render_daily_summary(date(2026, 10, 23), [], issues, [])
    assert ('10个聚合适配问题:9个暂不适配，其中3个疑似白包、3个未识别聚合类型或广告ID、'
            '2个全网无包、1个包体闪退或运行异常；1个加黑，其中1个应用内购无广告') in text
    assert 'Block' not in text and '部分生效' not in text


def test_saved_halacam_comments_preserve_iap_reason():
    archive = Path(__file__).resolve().parents[1] / 'diagnostics/log_review_20261023_afternoon/asana_today.json'
    if not archive.exists():
        pytest.skip('Local historical Asana snapshot is unavailable')
    task = next(row for row in json.loads(archive.read_text()) if 'com.halacam.android' in row['name'])
    comments = [DailyComment(s['text']) for s in task['stories'] if s.get('resource_subtype') == 'comment_added']
    result = classify_task_comments('com.halacam.android', comments)
    assert result['aggregation_state'] == 'blacklist'
    assert result['aggregation_reason'] == '应用内购，无广告，加黑'
