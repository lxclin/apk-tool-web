"""Concrete capture/supplement failures, independent of business verdicts."""
import re
from log_transport import redact_text
from recognition_rules import AUTODETECTOR_ROUND_START

LOG_CODE = 'DETECTION_LOG_INCOMPLETE'
SUPPLEMENT_CODE = 'DETECTION_SUPPLEMENT_FAILED'
LOG_STATUS = '日志采集异常'
SUPPLEMENT_STATUS = '参数补查失败'

_PROGRESS_LINE = re.compile(
    r'^(?P<at>(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?)\s+'
    r'(?P<pid>\d+)\s+\d+\s+[VDIWEF]\s+'
    r'\[ZG:[DIWE]\]\s*:\s*ZGSDK\.(?P<tag>AutoDetector|AutoMediaDetect):\s+(?P<body>.*)$')
_PHASES = {
    '开始智能日志分析': 'smart_log_analysis',
    '执行静态分析检测': 'static_analysis',
    '执行动态运行时检测': 'runtime_detection',
    '最终判断': 'report_output',
}
_ASYNC_PENDING = re.compile(r'异步任务(?:开始，当前|完成，剩余)待完成任务数[:：]\s*(\d{1,4})\s*$')
_STATIC_METHOD = re.compile(
    r'^(detectSDKFiles|analyzeLibDirectory|analyzeDexFiles|detectManifestConfig|detectDexClasses) (begin|end)(?:[.：:]|$)')
_STATIC_METHOD_LABELS = {
    'detectSDKFiles': 'SDK 文件检测',
    'analyzeLibDirectory': '原生库扫描',
    'analyzeDexFiles': 'DEX 文件扫描',
    'detectManifestConfig': 'Manifest 配置扫描',
    'detectDexClasses': 'DEX 类扫描',
}
_STATIC_EVIDENCE = re.compile(r'^(AdMob APK静态取证|TopOn APK调用取证)(开始|完成)(?:[.：:]|$)')
_ART_LINE = re.compile(
    r'^(?P<at>(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+'
    r'(?P<pid>\d+)\s+(?P<tid>\d+)\s+(?P<level>[EF])\s+(?P<tag>[^:]+):\s*(?P<body>.*)$')
_ART_BAD_MUTEX = re.compile(r'mutex-inl\.h:\d+\]\s+Check failed:\s+!bad_mutexes_held')


def _static_step(body):
    if match := _STATIC_METHOD.match(body):
        return _STATIC_METHOD_LABELS[match[1]], 'started' if match[2] == 'begin' else 'finished'
    if match := _STATIC_EVIDENCE.match(body):
        return match[1], 'started' if match[2] == '开始' else 'finished'
    if re.match(r'^executeCommand (?:begin|end)[：:]unzip\b', body):
        return 'APK 解包', 'started' if body.startswith('executeCommand begin') else 'finished'
    if body.startswith('Dex静态检测到 '):
        return 'DEX 文件扫描', 'observed'
    return None


def _elapsed_seconds(start, end):
    def clock(at):
        hour, minute, second = at.split()[-1].split(':')
        return int(hour) * 3600 + int(minute) * 60 + float(second)
    elapsed = clock(end) - clock(start)
    if elapsed < -43200:
        elapsed += 86400
    return round(max(0, elapsed), 3)


def detector_progress(lines, pid):
    """Remember the latest named step in the current detector process."""
    progress = {}
    static_started_at = ''
    static_step_starts = {}
    for line in lines:
        if 'ZGSDK.AutoDetector:' not in line and 'ZGSDK.AutoMediaDetect:' not in line:
            continue
        match = _PROGRESS_LINE.fullmatch(line.strip())
        if not match or match['pid'] != pid:
            continue
        if match['tag'] == 'AutoDetector':
            name = re.split(r'[.：:]', match['body'], maxsplit=1)[0]
            if phase := _PHASES.get(name):
                progress = {'phase': phase, 'at': match['at'], 'pid': pid}
                if phase == 'static_analysis':
                    static_started_at = match['at']
                    static_step_starts.clear()
        elif progress.get('phase') == 'static_analysis' and (step := _static_step(match['body'])):
            name, state = step
            progress.update(at=match['at'], static_step=name, static_step_state=state,
                            static_elapsed_seconds=_elapsed_seconds(static_started_at, match['at']))
            progress.pop('static_step_elapsed_seconds', None)
            if state == 'started':
                static_step_starts[name] = match['at']
            elif started_at := static_step_starts.get(name):
                progress['static_step_elapsed_seconds'] = _elapsed_seconds(started_at, match['at'])
        elif progress.get('phase') == 'runtime_detection' and (pending := _ASYNC_PENDING.fullmatch(match['body'])):
            progress.update(at=match['at'], pending=int(pending[1]))
    return progress


def detector_stall_signature(fields):
    progress = fields.get('_detector_progress') or {}
    phase = progress.get('phase')
    if fields.get('_autodetector_result_seen') or fields.get('_autodetector_report_complete'):
        return None
    if phase == 'smart_log_analysis' or (phase == 'runtime_detection' and progress.get('pending', 0) > 0):
        return phase, progress.get('pending')
    return None


def detector_stall_scope(recorder, package, uid):
    if recorder is None or recorder.package != package or str(recorder.uid) != str(uid):
        return None
    archive = recorder.snapshot()
    if (archive.get('status') == 'recording' and archive.get('device_serial')
            and not archive.get('had_interruptions') and not archive.get('gaps')):
        return package, str(uid), archive['device_serial']
    return None


def detector_art_lock_abort(lines, package):
    """Match the ART assertion in the current detector round of a verified UID stream."""
    round_start = next((index for index in range(len(lines) - 1, -1, -1)
        if AUTODETECTOR_ROUND_START.search(lines[index])
        and _PROGRESS_LINE.fullmatch(lines[index].strip())), None)
    if round_start is None:
        return None
    start = _PROGRESS_LINE.fullmatch(lines[round_start].strip())
    process_tags = {package, package[-15:], 'art'}
    violations = {}
    for line in lines[round_start + 1:]:
        if 'Lock level violation:' not in line and 'bad_mutexes_held' not in line:
            continue
        match = _ART_LINE.fullmatch(line.strip())
        if (not match or match['pid'] != start['pid'] or match['at'] < start['at']
                or match['tag'].strip() not in process_tags):
            continue
        if match['level'] == 'E' and match['body'].startswith('Lock level violation:'):
            violations[match['tid']] = (match['at'], line.strip())
        elif match['level'] == 'F' and _ART_BAD_MUTEX.fullmatch(match['body']):
            previous = violations.get(match['tid'])
            if previous and previous[0] <= match['at'] and _elapsed_seconds(previous[0], match['at']) <= 1:
                return {'at': match['at'], 'pid': match['pid'], 'tid': match['tid'],
                        'round_started_at': start['at'], 'evidence': [previous[1], line.strip()]}
    return None


def detector_progress_note(fields):
    progress = fields.get('_detector_progress') or {}
    phase = progress.get('phase')
    if phase == 'smart_log_analysis':
        return '最后阶段：已开始智能日志分析，后续静态或动态检测日志未出现。'
    if phase == 'static_analysis':
        note = '最后阶段：已进入静态分析，后续动态检测日志未出现。'
        if step := progress.get('static_step'):
            state = {'started': '已开始', 'finished': '已结束', 'observed': '有扫描日志'}[
                progress['static_step_state']]
            note += f' 最后子任务：{step}（{state}）。静态阶段到该日志已过 {progress["static_elapsed_seconds"]:g} 秒。'
            if 'static_step_elapsed_seconds' in progress:
                note += f' 该子任务已记录 {progress["static_step_elapsed_seconds"]:g} 秒。'
        return note
    if phase == 'runtime_detection':
        pending = progress.get('pending')
        if pending is None:
            return '最后阶段：已开始动态运行时检测，尚未观察到最终报告。'
        return f'最后阶段：动态运行时检测，最近一次日志记录待完成异步任务 {pending} 个。'
    if phase == 'report_output':
        return '最后阶段：已输出最终判断，尚未观察到报告结束标记。'
    return ''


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
    if detail in {'设备补查总时间预算已用尽', '本轮检测预算已用尽'}:
        return (f'检测未完成：最终设备参数补查预算已用尽（读取{attempts}次，预算{budget:g}秒）。'
                '已有候选保留，待复检。')
    return (f'检测未完成：最终设备参数补查失败（读取{attempts}次，总预算{int(budget)}秒）：{detail}。'
            '已有候选保留，不自动回填。\n人工检查：核对设备连接及参数读取错误后重新检测；不能据此判定没有聚合。')
