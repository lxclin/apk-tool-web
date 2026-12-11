"""Concrete, bounded descriptions of tool errors; never an APK verdict."""
import re

TOOL_ERROR_CODE = 'TOOL_EXECUTION_ERROR'
TOOL_ERROR_CODES = frozenset({TOOL_ERROR_CODE, 'AUTOMATION_FAILED'})
BACKEND_PACKAGE_NOT_FOUND = 'BACKEND_PACKAGE_NOT_FOUND'
PACKAGE_DELISTED_STATUS = '包体已下架'
ART_RUNTIME_REVIEW_CODE = 'DETECTION_ART_RUNTIME_REVIEW'
ART_RUNTIME_REVIEW_STATUS = '设备 ART 运行时异常待复检'
PARAMETER_REVIEW_CODES = frozenset({'DETECTION_REPORT_INCOMPLETE', 'DETECTION_SUPPLEMENT_FAILED'})


def is_backend_package_missing(code, message=''):
    """Business label for confirmed CP-list absence, including old comments."""
    if code == BACKEND_PACKAGE_NOT_FOUND:
        return True
    if code != 'BACKEND_PROTECTION_FAILED':
        return False
    reason = _first_reason(message)
    return bool(re.fullmatch(
        r'后台数据保护检查未通过，未(?:写入|清空参数)：后台未找到精确包名，未执行写入', reason))


def execution_error_message(exc, phase=''):
    stage = str(phase or '执行任务').strip()[:80]
    detail = str(exc).strip() or '异常未提供说明'
    return (f'工具执行异常（{stage}）：{type(exc).__name__}: {detail}\n'
            '人工检查：请检查上述阶段的错误和本轮日志，处理后重试；本次未确认包体适配结论。')


def execution_error_status(message=''):
    """Keep the phase / original error visible, including old comment formats."""
    lines = [line.strip() for line in str(message or '').splitlines()
             if line.strip() and not line.strip().startswith('【APK Tool')]
    detail = lines[0] if lines else '错误原因未记录，请查看本轮日志'
    detail = re.sub(r'^自动化(?:执行|适配)?失败\s*[：:]?\s*', '', detail)
    if not detail.startswith('工具执行异常'):
        detail = '工具执行异常：' + detail
    return detail[:120]


def is_execution_error_status(status):
    return str(status or '').startswith('工具执行异常')


SPECIFIC_REVIEW_CODES = frozenset({
    'APP_FOREGROUND_NOT_CONFIRMED', 'PRECHECK_TASK_EXCEPTION', 'DETECTION_RETRY_CHANGED',
})
FOREGROUND_REVIEW_STATUSES = {
    'other_foreground': '检测时进入其他应用',
    'target_not_focused': '检测时进入其他应用',
    'focus_changed': '检测页面切换',
    'focus_ambiguous': '当前页面信息冲突',
    'focus_unavailable': '当前页面信息读取失败',
    'cancelled': '页面检查已取消',
    'invalid_package': '目标包名无效',
}
SPECIFIC_REVIEW_STATUSES = frozenset({
    *FOREGROUND_REVIEW_STATUSES.values(), '系统权限弹窗阻挡检测', '启动后停留Google Play',
    '复检聚合类型变化', '复检广告ID缺失', '复检聚合类型变化且广告ID缺失', '两轮检测结果不一致', '页面检查原因未记录',
    ART_RUNTIME_REVIEW_STATUS,
})


def _first_reason(message):
    return next((line.strip() for line in str(message or '').splitlines()
                 if line.strip() and not line.strip().startswith('【APK Tool')), '')


def specific_review_status(code, message='', fields=None):
    """Describe existing evidence without changing result codes or retry gates."""
    fields = fields if isinstance(fields, dict) else {}
    reason = _first_reason(message)
    if code == 'PRECHECK_TASK_EXCEPTION':
        reason = re.sub(r'^自动化检测异常\s*[：:]?\s*', '', reason)
        if not reason.startswith('预检程序异常'):
            reason = '预检程序异常：' + (reason or '错误原因未记录')
        return reason[:120]
    if code == 'DETECTION_RETRY_CHANGED':
        change = fields.get('_detection_retry_regression') or {}
        platform = bool(change.get('platform_changed') or re.search(r'主聚合由.+变为', reason))
        lost = bool(change.get('lost_formats') or '在复检中未取得' in reason)
        if platform and lost:
            return '复检聚合类型变化且广告ID缺失'
        return '复检聚合类型变化' if platform else '复检广告ID缺失' if lost else '两轮检测结果不一致'
    if code != 'APP_FOREGROUND_NOT_CONFIRMED':
        return None
    check = fields.get('_foreground_review_required') or fields.get('_foreground_state') or {}
    if isinstance(check, dict) and check:
        from permission_recovery import CONTROLLERS
        samples = check.get('samples') or check.get('focus_samples') or []
        if check.get('launch_diagnosis') and samples and all(s.get('package') == 'com.android.vending' for s in samples):
            return '启动后停留Google Play'
        if (check.get('status') in {'other_foreground', 'target_not_focused'} and samples
                and all(s.get('package') in CONTROLLERS for s in samples)):
            return '系统权限弹窗阻挡检测'
        return FOREGROUND_REVIEW_STATUSES.get(check.get('status'), '页面检查原因未记录')
    # Older Asana comments contain prose rather than structured observations.
    patterns = (
        ('系统权限弹窗阻挡检测', ('系统权限弹窗占用前台', '系统权限弹窗阻挡检测')),
        ('启动后停留Google Play', ('启动检查时显示Google Play', '启动后停留Google Play')),
        ('检测页面切换', ('检测期间页面发生切换', '检测页面切换')),
        ('当前页面信息冲突', ('系统返回多个前台页面', '当前页面信息冲突')),
        ('检测时进入其他应用', ('检测时显示其他应用页面', '检查弹窗时目标应用已离开前台', '检测时进入其他应用')),
        ('当前页面信息读取失败', ('ADB未读到有效的当前页面信息', '当前页面信息读取失败')),
        ('页面检查已取消', ('页面检查已取消',)),
        ('目标包名无效', ('目标包名格式无效', '目标包名无效')),
    )
    return next((label for label, clues in patterns if any(c in reason for c in clues)), '页面检查原因未记录')


def is_specific_review_status(status):
    return str(status or '') in SPECIFIC_REVIEW_STATUSES or str(status or '').startswith('预检程序异常')
