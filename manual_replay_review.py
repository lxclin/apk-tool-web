"""Resolve a manual ADB replay against its latest recorded task, never by name alone."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import re
import time

from ad_replay import ReplayExpectation
from automation_adaptation import (is_inferred_aggregation_result,
    is_inferred_max_aggregation_result, applovin_key_gate_issue,
    _find_backend_package_record, derive_backend_list_url)
from auto_asana.main import extract_up2_appid
import requests


_RECOVERABLE_DETECTIONS = {
    'AGGREGATION_TYPE_EMPTY_NOT_ADAPTED', 'AGGREGATION_RESULT_INCOMPLETE',
    'DETECTION_SDK_ENVIRONMENT_REVIEW', 'DETECTION_REPORT_INCOMPLETE',
}


def read_manual_max_replay_fields(package, appid, *, api_url, x_token, token):
    """Read back a manually saved MAX configuration for this exact task."""
    if not all((appid, api_url, x_token, token)):
        return None
    with requests.Session() as http:
        record = _find_backend_package_record(http, list_url=derive_backend_list_url(api_url),
            headers={'X-Token': x_token, 'token': token, 'Content-Type': 'application/json;charset=UTF-8'},
            query={'is_adapted': 'all', 'hide_remarked': False, 'hide_no_up2_appid': False,
                   'assign': '', 'package_name': package, 'limit': 100},
            timeout_seconds=6, total_timeout_seconds=8)
    if (not record or record.get('package_name') != package or extract_up2_appid(record) != appid
            or str(record.get('is_adapted')).lower() not in {'true', '1'}
            or str(record.get('block_ps') or '').strip() or record.get('aggr_platform') != 'max'):
        return None
    units = [str(record.get(key) or '').strip().lower()
             for key in ('aggr_chaping_id', 'aggr_jilishipin_id')]
    if (not any(units) or any(unit and not re.fullmatch(r'[a-f0-9]{16}', unit) for unit in units)
            or units[0] == units[1]):
        return None
    return {'最终判断': 'MAX聚合', '插屏聚合id': units[0], '激励视频聚合id': units[1],
            '归因平台': str(record.get('attribution_platform') or ''),
            '初始Activity': str(record.get('activity_main_page') or ''),
            'AppLovin SDK Key': str(record.get('manual_applovin_sdk_key') or '')}


CHECK_MESSAGES = {
    'INVALID_TASK': '请先填写当前包名和 UP2 AppID',
    'NO_RECENT_TASK': '没有今天或昨天的可关联任务；请先在自动化适配中带入并校对任务',
    'REPORT_UNREADABLE': '本地任务记录读取失败；请检查记录文件后重试',
    'REPORT_CONFLICT': '最新任务记录存在冲突，无法确定应同步哪一项',
    'TASK_EXPIRED': '任务已超过可补验时间，请重新执行本包回放',
    'APPID_CHANGED': '当前 AppID 与最新任务不一致，请先校对任务',
    'TASK_RUNNING': '最新任务尚未结束，请等待任务结束后再核验',
    'NOT_REPLAY_TASK': '最新记录未进入聚合回放；请先提取并校对参数，再执行回放',
    'UNCONFIRMED_PARAMETERS': '聚合类型或参数仍有冲突或未确认，不能直接补记成功',
    'NO_AD_IDS': '任务缺少可核验的目标广告 ID，请先补齐参数',
    'DEVICE_UNCONFIRMED': '设备或应用 UID 未确认，请检查 ADB 连接及应用安装状态',
    'DEVICE_CHANGED': '设备已切换，本次未同步；请重新核验当前设备',
    'CONFIG_MISMATCH': '手机当前配置与本包、AppID 或聚合回放模式不匹配，请先校对配置',
    'UID_MISMATCH': '应用 UID 归属不唯一，本次未同步；请检查应用安装状态',
    'PROCESS_NOT_RUNNING': '目标应用当前未运行，无法核验近期展示；请先手动复测',
    'PROCESS_AMBIGUOUS': '目标主进程无法唯一确认，请等待应用稳定后重试',
    'CLOCK_MISMATCH': '手机与电脑时间相差超过2分钟，请校准后重试',
    'NO_LOGS': '未读到目标应用日志，请在本包手动复测后及时核验',
    'LOG_LIMIT': '本次日志超过读取上限，请在广告展示后及时核验',
    'LOG_CALLBACK_UNREADABLE': '目标广告回调包含无法解码的字节，展示证据不完整，请重新采集核验',
    'NO_TARGET_EVENTS': '近期日志未找到本任务目标广告位的有效请求或展示，请先手动复测',
    'DISPLAY_NOT_CONFIRMED': '已找到目标广告请求，但没有近期完整展示链；仅加载成功不能补记回放成功',
    'TARGET_LOAD_FAILED': '目标广告请求存在失败，尚未确认真实展示',
    'IDENTITY_CHANGED': '核验期间应用进程或手机配置发生变化，本次未同步；请重试',
    'READ_TIMEOUT': '读取设备日志超时，请检查 ADB 连接后重试',
    'READ_FAILED': '设备或日志读取失败，请检查 ADB 连接后重试',
    'CANCELLED': '本次核验已停止',
}


def replay_check_failure_message(diagnostic):
    data = diagnostic or {}
    message = CHECK_MESSAGES.get(data.get('code'), '本次未确认近期真实展示')
    if data.get('code') == 'TARGET_LOAD_FAILED' and data.get('failure_reason'):
        message += '：' + str(data['failure_reason'])[:160].replace('\n', ' ')
    return message + '；原任务结果未更改'


def current_task_context(store, package, appid, *, now=None, diagnostics=None, delivery_only=False,
                         allow_backend_recovery=False, bound_task_gid=''):
    """A newer non-replay outcome or changed AppID invalidates the old target."""
    def reject(code):
        if diagnostics is not None:
            diagnostics.update(code=code)
        return None
    if (not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package) or not appid):
        return reject('INVALID_TASK')
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now)
    rows = []
    for offset in (0, 1):
        folder = Path(store.directory) / (day - timedelta(days=offset)).strftime('%Y-%m-%d')
        paths = sorted(folder.glob(f'*_{package}_*.json'), reverse=True)
        for path in paths[:128]:
            try:
                if path.stat().st_size > 8 * 1024 * 1024:
                    return reject('REPORT_UNREADABLE')
                report = store.load(str(path))
                if not report or report.get('package_name') != package:
                    continue
                # An optional snapshot miss is diagnostic, not a new business
                # failure. It must not prevent retrying the original task.
                if (report.get('mode') == 'manual_replay_check'
                        and report.get('result_code') == 'CURRENT_REPLAY_NOT_VERIFIED'):
                    continue
                if report.get('status') == 'skipped' and report.get('result_code') in {
                        'AGGREGATION_ALREADY_ADAPTED', 'PARAMETER_RETRY_HELD'}:
                    continue
                stamp = datetime.fromisoformat(report['updated_at']).timestamp()
                rows.append((stamp, str(path), report))
            except (OSError, KeyError, TypeError, ValueError):
                return reject('REPORT_UNREADABLE')
    if not rows:
        if allow_backend_recovery and not delivery_only and str(bound_task_gid).isdigit():
            return {'path': '', 'package': package, 'appid': appid,
                    'task_gid': str(bound_task_gid), 'updated_at': '',
                    'not_before': 0, 'backend_recovery': True}
        return reject('NO_RECENT_TASK')
    stamp, path, report = max(rows, key=lambda row: (row[0], row[1]))
    # Second-resolution report timestamps can tie. Never choose an arbitrary
    # older success over a newer blacklist/task change in the same second.
    identity = lambda r: (r.get('appid'), r.get('task_gid'), r.get('status'),
                          r.get('result_code'), r.get('fields'))
    if any(at == stamp and identity(other) != identity(report) for at, _, other in rows):
        return reject('REPORT_CONFLICT')
    if not now-48*3600 <= stamp <= now+5:
        return reject('TASK_EXPIRED')
    if report.get('appid') != appid:
        return reject('APPID_CHANGED')
    if not report.get('finished_at') or report.get('status') == 'running':
        return reject('TASK_RUNNING')
    code = str(report.get('result_code') or '')
    if (allow_backend_recovery and not delivery_only and code in _RECOVERABLE_DETECTIONS
            and report.get('status') in {'skipped', 'failed', 'needs_review'}
            and str(report.get('task_gid') or '').isdigit()):
        try:
            lower = datetime.fromisoformat(report['finished_at']).timestamp()
        except (TypeError, ValueError):
            return reject('REPORT_UNREADABLE')
        return {'path': path, 'package': package, 'appid': appid,
                'task_gid': str(report['task_gid']), 'updated_at': report['updated_at'],
                'not_before': lower, 'backend_recovery': True}
    if (report.get('status') not in {'success', 'failed', 'needs_review', 'deferred_retry'}
            or not code.startswith(
                ('REPLAY_', 'AD_REPLAY_', 'AGGREGATION_REPLAY_', 'SDK_'))):
        return reject('NOT_REPLAY_TASK')
    if delivery_only:
        # Delivering an immutable success is not a new replay/submission.
        # A successful missing-AF/inferred-platform trial can legitimately
        # retain its original field flags; do not reinterpret it as failure.
        if (report.get('status') != 'success' or report.get('result_code') not in
                {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}):
            return reject('NOT_REPLAY_TASK')
        return {'path': path, 'task_gid': str(report.get('task_gid') or ''),
                'updated_at': report['updated_at']}
    fields = deepcopy(report.get('fields') or {})
    if (not isinstance(fields, dict) or fields.get('_runtime_code')
            or fields.get('_aggregation_evidence_conflict')
            or is_inferred_aggregation_result(fields) or is_inferred_max_aggregation_result(fields)
            or applovin_key_gate_issue(fields)):
        return reject('UNCONFIRMED_PARAMETERS')
    verdict = str(fields.get('最终判断') or '')
    if (not re.match(r'^(?:max|applovin|topon|anythink|tradplus|admob|levelplay|ironsource|fyber)\s*聚合', verdict, re.I)
            or any(word in verdict for word in ('候选', '推断', '待确认', '待验证'))):
        return reject('UNCONFIRMED_PARAMETERS')
    expectation = ReplayExpectation.from_values(fields.get('插屏聚合id'),
        fields.get('激励视频聚合id'), fields.get('最终判断'))
    if not expectation.required_types or not expectation.platform_log_token:
        return reject('NO_AD_IDS')
    try:
        lower = datetime.fromisoformat(report['finished_at']).timestamp()
    except (TypeError, ValueError):
        return reject('REPORT_UNREADABLE')
    if diagnostics is not None:
        diagnostics.update(code='TASK_MATCHED')
    return {'path': path, 'package': package, 'appid': appid,
        'task_gid': str(report.get('task_gid') or ''), 'fields': fields,
        'not_before': lower, 'updated_at': report['updated_at'],
        'expectation': expectation}


def display_check_message(result):
    if not result or not result.get('ok'):
        return '本次未确认近期真实展示；原任务结果未更改'
    formats = [label for kind, label in (('interstitial', '插屏'), ('rewarded', '激励'))
               if (result.get(kind) or {}).get('displayed')]
    return '当前日志已确认' + '、'.join(formats) + '展示成功；点击“核验并同步回放结果”更新任务'
