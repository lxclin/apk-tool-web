"""Concrete capture/supplement failures, independent of business verdicts."""
import re
from log_transport import redact_text

LOG_CODE = 'DETECTION_LOG_INCOMPLETE'
SUPPLEMENT_CODE = 'DETECTION_SUPPLEMENT_FAILED'
LOG_STATUS = '日志采集异常'
SUPPLEMENT_STATUS = '参数补查失败'


def safe_detail(text):
    value = redact_text(str(text or ''))
    value = re.sub(r'(?i)(\b(?:af_key|sdk_key|app_key|token)\s*[:=]\s*)[^\s,;]+', r'\1[REDACTED]', value)
    value = re.sub(r'\bhttps?://\S+', '[地址已省略]', value)
    return value[:400]


def archive_failure(archive, start_error=None):
    archive = archive if isinstance(archive, dict) else {}
    status = archive.get('status')
    reason = archive.get('last_stream_reason') or ''
    if start_error:
        detail = '原始日志归档未能启动：' + safe_detail(start_error)
    elif status == 'size_limit_reached':
        detail = '原始日志达到单次保存上限，后续日志未被完整记录'
    elif status in {'write_failed', 'finalize_failed'} or reason == 'ARCHIVE_IO_ERROR':
        detail = '原始日志文件' + ('归档失败' if status == 'finalize_failed' else '写入失败')
    elif reason == 'PACKAGE_UID_CHANGED':
        detail = '目标包与UID的对应关系发生变化，日志恢复已停止'
    elif status == 'recovering':
        detail = '日志采集流中断，本次检查时自动恢复尚未完成，不能将中断区间视为完整记录'
    elif status == 'recording' and archive.get('had_interruptions'):
        detail = '日志采集曾中断；连接虽已恢复，本轮仍有日志缺口'
    else:
        labels = {'ADB_DEVICE_OFFLINE':'原设备离线', 'ADB_DEVICE_UNAUTHORIZED':'原设备未授权',
                  'ADB_DEVICE_NOT_AVAILABLE':'原设备连接不可用', 'ADB_UID_LOOKUP_FAILED':'目标UID归属查询失败',
                  'ADB_RECOVERY_QUERY_FAILED':'日志恢复时设备查询失败', 'ADB_STREAM_EOF':'Logcat采集流已结束'}
        detail = labels.get(reason, '本轮原始日志采集不完整')
    attempted = archive.get('recovery_attempts')
    maximum = archive.get('max_recovery_attempts')
    if isinstance(attempted, int) and isinstance(maximum, int) and maximum > 0:
        detail += f'；自动恢复已尝试{attempted}/{maximum}次'
    return (f'检测未完成：{detail}。不能据此认定没有聚合或判定白包，已有参数保留。'
            '\n人工检查：核对设备连接、日志采集和本地保存状态，恢复后重新检测。')


def supplement_failure(latest, attempts, budget):
    detail = safe_detail(latest.get('error')) or ('设备补查仍未完成' if latest.get('_device_supplements_deferred') else '设备参数读取未完成')
    return (f'检测未完成：最终设备参数补查失败（读取{attempts}次，总预算{int(budget)}秒）：{detail}。'
            '已有候选保留，不自动回填。\n人工检查：核对设备连接及参数读取错误后重新检测；不能据此判定没有聚合。')
