"""Failure-only, bounded and target-scoped Android launch diagnostics."""
from datetime import datetime
import re
import math
import subprocess
import time

from automation_timing import ElapsedBudget
from crash_rules import classify_crash_log
from foreground_state import read_foreground_sample
from log_transport import redact_text
from device_operation_audit import recent_stop_match

LAUNCH_FAILURE_CODES = frozenset({'APP_LAUNCH_NOT_CONFIRMED', 'APP_EXITED_DURING_AUTOMATION',
                                  'AGGREGATION_RESTART_FAILED'})
PACKAGE = re.compile(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+')
EPOCH_LINE = re.compile(r'^\s*(\d{9,}(?:\.\d+)?)\s+(\d+)\s+(\d+)\s+([VDIWEFA])\s+([^:]+):\s?(.*)$')


def safe_line(text):
    text = redact_text(str(text))
    text = re.sub(r'\b(?:https?|intent|market)://\S+', '[URI]', text)
    text = re.sub(r'(?i)(\b(?:appsflyerKey|sdkKey|appKey|af_key|api_key|token)\s*[:=]\s*)[^\s,}\]]+', r'\1[REDACTED]', text)
    text = re.sub(r'\b(?:dat|extras)\s*=.*', '[intent details omitted]', text)
    return text[:512]


def summarize_launch_attempt(output, *, started_at, ended_at, error=False):
    text = str(output or '')[:16384]
    exit_code = re.search(r'\bexit=(-?\d+)\b', text)
    reasons = []
    for code, pattern in (
        ('NO_LAUNCHER', r'No activities found|No activity found'),
        ('ACTIVITY_NOT_FOUND', r'Error type 3|Activity class .* does not exist|unable to resolve Intent'),
        ('PERMISSION_DENIED', r'Permission Denial|SecurityException|not exported'),
        ('COMMAND_TIMEOUT', r'命令超时|timed out|TimeoutExpired'),
        ('DEVICE_OFFLINE', r'device offline'),
        ('DEVICE_UNAUTHORIZED', r'\bunauthorized\b'),
    ):
        if re.search(pattern, text, re.I):
            reasons.append(code)
    return {'method': 'monkey', 'started_at_unix': started_at, 'ended_at_unix': ended_at,
            'command_completed': not error, 'returncode': int(exit_code[1]) if exit_code else (None if error else 0),
            'findings': reasons,
            'summary': [safe_line(line) for line in text.splitlines() if re.search(
                r'Events injected:|No activit|Error type|Error:|Permission Denial|SecurityException|Status:|Activity:|命令超时', line, re.I)][:6]}


def _owned_system_message(tag, message, package):
    target = re.escape(package) + r'(?::[\w.]+)?(?![\w.])'
    if tag == 'am_proc_start':
        return bool(re.match(rf'\[\s*\d+,\s*\d+,\s*\d+,\s*{target}\s*,', message))
    if tag in {'am_crash', 'am_anr', 'am_proc_died', 'am_kill'}:
        return bool(re.match(rf'\[\s*\d+,\s*\d+,\s*{target}\s*[,\]]', message))
    if tag in {'ActivityManager', 'ActivityTaskManager'}:
        message = re.sub(r'\b(?:https?|intent|market)://\S+', '', message)
        message = re.split(r'\bextras\s*[=:({]', message, maxsplit=1)[0]
        component = re.search(r'\b(?:cmp|targetActivity|component)=([\w.]+)/[\w.$]+', message)
        if component:
            return component[1] == package
        return bool(re.search(
            rf'\bStart proc \d+:{target}/|\bProcess {target}\s+\(pid\s+\d+\)'
            rf'|\b(?:Failure starting process|Force stopping|Package)\s+{target}(?:\s|$)'
            rf'|\bKilling \d+:{target}/', message))
    if tag in {'libc', 'DEBUG'}:
        return bool(re.search(rf'>>>\s*{target}\s*<<<|in pid \d+\s*\({target}\)', message))
    return False


def scoped_system_records(raw, package, *, lower, upper, verified):
    rows = []
    for line in str(raw).splitlines():
        m = EPOCH_LINE.match(line)
        if m and lower <= float(m[1]) <= upper:
            rows.append({'timestamp': float(m[1]), 'pid': m[2], 'tid': m[3],
                         'level': m[4], 'tag': m[5].strip(), 'message': m[6]})
    target = re.escape(package) + r'(?::[\w.]+)?(?![\w.])'
    # AndroidRuntime stack lines must share the emitter and declared target PID.
    owned_pids = {r['pid'] for r in rows if r['tag'] == 'AndroidRuntime' and re.match(
        rf'\s*Process:\s*{target},\s*PID:\s*{r["pid"]}\b', r['message'])}
    owned = [r for r in rows if _owned_system_message(r['tag'], r['message'], package)
             or (r['tag'] == 'AndroidRuntime' and r['pid'] in owned_pids)]
    normalized = '\n'.join(
        f"{datetime.fromtimestamp(r['timestamp']).strftime('%m-%d %H:%M:%S.%f')[:-3]} "
        f"{r['pid']} {r['tid']} {r['level']} {r['tag']}: {r['message']}" for r in owned)
    crash = classify_crash_log(normalized, package) if verified else {}
    # Persist only relevant excerpts, never the unfiltered system buffer.
    records = []
    for row in owned[-24:]:
        record = {k: row[k] for k in ('timestamp', 'tag')} | {'message': safe_line(row['message'])}
        subject = re.match(r'\[\s*\d+,\s*(\d+),', row['message'])
        if row['tag'].startswith('am_') and subject:
            record['subject_pid'] = int(subject[1])
        records.append(record)
    if crash:
        crash = {k: (safe_line(v) if isinstance(v, str) else v) for k, v in crash.items()}
    return records, crash


def scoped_crash_evidence(raw, package, *, lower, upper):
    """Time-filter first, then let crash_rules own Java/native/lifecycle blocks.

    Keep complete DEBUG dumper blocks: the dumper PID is not the app PID and
    its package declaration and signal/backtrace may be separate records.
    """
    rows = [m for line in str(raw).splitlines() if (m := EPOCH_LINE.match(line))
            and lower <= float(m[1]) <= upper]
    normalized = '\n'.join(
        f"{datetime.fromtimestamp(float(m[1])).strftime('%m-%d %H:%M:%S.%f')[:-3]} "
        f"{m[2]} {m[3]} {m[4]} {m[5].strip()}: {m[6]}" for m in rows)
    return classify_crash_log(normalized, package)


def scoped_startup_evidence(raw, package, *, lower, upper, verified, known_pids=()):
    """Use only the current launch and independently identified target PIDs."""
    if not verified:
        return {}
    rows = [m for line in str(raw).splitlines() if (m := EPOCH_LINE.match(line))
            and lower <= float(m[1]) <= upper]
    owned = {str(pid) for pid in known_pids}
    marker = re.compile(r'nice_name_ptr\(' + re.escape(package) + r'\)|Process:\s*'
                        + re.escape(package) + r',\s*PID:\s*\d+\b|ApplicationInfo\{[^}]*\s'
                        + re.escape(package) + r'\}')
    owned.update(m[2] for m in rows if m[5].strip() in {'Zygote', 'AndroidRuntime', 'ZygoteHoleImpl', 'System.out'}
                 and marker.search(m[6]) and (m[5].strip() != 'AndroidRuntime'
                     or re.search(r'PID:\s*' + re.escape(m[2]) + r'\b', m[6])))
    # Keep each PID separate: an earlier launch cannot lend its exit to another.
    for pid in reversed(sorted(owned, key=lambda p: max((float(m[1]) for m in rows if m[2] == p), default=0))):
        target = [m for m in rows if m[2] == pid]
        exits = [m for m in target if re.search(r'\bSystem\.exit called, status:\s*0\b', m[6])]
        if not exits:
            continue
        before = [m for m in target if float(m[1]) <= float(exits[-1][1])]
        key_import = [m for m in before if m[5].strip() in {'KeyImport.Factory', 'KeyNotImported'}
                      and re.search(r'key not present|before key import is complete', m[6], re.I)]
        licensing = [m for m in before if m[5].strip() == 'LicenseClient'
                     and 'Local install check failed due to wrong installer' in m[6]]
        code, reason = ('PAIRIP_KEY_IMPORT_PENDING', 'PairIP 密钥导入未完成后主动退出，需核对商店获取及启动环境') if key_import else (
            ('PLAY_INSTALL_SOURCE_REVIEW', '本地安装来源校验未通过后主动退出，需人工核对 Google Play 获取状态') if licensing else
            ('APP_SELF_EXIT', '应用执行 System.exit(0) 主动退出，尚未确认具体触发原因'))
        evidence = (key_import[-2:] or licensing[-1:]) + exits[-1:]
        return {'reason_code': code, 'reason': reason, 'pid': int(pid),
                'evidence': [safe_line(m[5].strip()+': '+m[6]) for m in evidence]}
    return {}


def forced_stop_evidence(records, package):
    """A preparation stop before a later start cannot explain the later exit."""
    starts = [r['timestamp'] for r in records if r['tag'] == 'am_proc_start']
    candidates = [r for r in records if (
        r['tag'] in {'ActivityManager', 'ActivityTaskManager'}
        and re.match(r'Force stopping\s+'+re.escape(package)+r'(?:\s|$)', r['message'])) or (
        r['tag'] == 'am_kill' and re.match(r'\[\s*\d+,\s*\d+,\s*'+re.escape(package)+r'\s*,', r['message'])
        and 'stop ' in r['message'] and 'due to' in r['message'])]
    if not candidates:
        return None
    row = max(candidates, key=lambda r:r['timestamp'])
    if starts and max(starts) >= row['timestamp']:
        return None
    evidence = {'at_device_unix':row['timestamp'], 'message':row['message']}
    caller = re.search(r'\bfrom pid\s+(\d+)\b', row['message'])
    if caller:
        evidence['caller_pid'] = int(caller[1])
    return evidence


def collect_launch_failure_diagnostics(adb, package, *, started_at=None, attempts=(),
                                       device_serial=None, stop_event=None,
                                       runner=subprocess.run, clock=time.monotonic, wall_clock=time.time, budget_seconds=10):
    timer = ElapsedBudget(min(10, max(0, float(budget_seconds))), clock=clock, wall_clock=wall_clock)
    result = {'status': 'collected', 'package_name': package, 'reason_code': 'UNKNOWN',
              'reason': '尚未取得可确认的启动失败原因', 'queries': [], 'system_events': [],
              'launch_attempts': list(attempts)[-8:], 'time_verified': False,
              'system_buffer_line_limit': 300, 'persisted_event_limit': 24}
    if not PACKAGE.fullmatch(str(package or '')):
        return dict(result, status='invalid_package')
    if not adb:
        return dict(result, status='device_unavailable', device_code='ADB_NOT_FOUND')
    prefix = [adb]
    def query(args, label, timeout=1):
        if stop_event is not None and stop_event.is_set():
            result['status'] = 'cancelled'
            return None
        if timer.remaining <= 0:
            result['status'] = 'partial'
            return None
        try:
            response = runner([*prefix, *args], capture_output=True, text=True,
                              timeout=min(timeout, timer.remaining))
            result['queries'].append({'operation': label, 'status': 'ok' if response.returncode == 0 else 'failed',
                                      'returncode': response.returncode})
            return response
        except (OSError, subprocess.SubprocessError) as exc:
            result['queries'].append({'operation': label, 'status': 'unavailable', 'error_type': type(exc).__name__})
            return None
    serial = None
    if device_serial is None:
        serial = query(['get-serialno'], 'device_identity', 1.5)
        device_serial = (serial.stdout or '').strip() if serial and serial.returncode == 0 else ''
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', str(device_serial or '')) or device_serial in {'unknown', 'offline'}:
        if result['status'] == 'cancelled':
            return dict(result, timing=timer.snapshot())
        error = ((serial.stdout or '') + ' ' + (serial.stderr or '')).lower() if serial else ''
        error_type = result['queries'][-1].get('error_type') if result['queries'] else ''
        code = ('ADB_UNAUTHORIZED' if 'unauthorized' in error else 'ADB_OFFLINE' if 'offline' in error
                else 'ADB_MULTIPLE_DEVICES' if 'more than one' in error
                else 'ADB_NOT_FOUND' if error_type == 'FileNotFoundError'
                else 'ADB_SERVER_TIMEOUT' if error_type == 'TimeoutExpired' else 'ADB_NO_DEVICE')
        return dict(result, status='device_unavailable', device_code=code,
                    reason='设备连接不可用，无法核实应用启动', timing=timer.snapshot())
    prefix = [adb, '-s', device_serial]
    result['device_serial'] = device_serial
    state = query(['get-state'], 'device_state')
    state_text = ((state.stdout or '') + ' ' + (state.stderr or '')).strip().lower() if state else ''
    if not state or state.returncode != 0 or state.stdout.strip() != 'device':
        if result['status'] == 'cancelled':
            return dict(result, timing=timer.snapshot())
        code = ('ADB_UNAUTHORIZED' if 'unauthorized' in state_text else 'ADB_OFFLINE' if 'offline' in state_text
                else 'ADB_SERVER_TIMEOUT' if state is None else 'ADB_NO_DEVICE')
        return dict(result, status='device_unavailable', device_code=code,
                    reason='设备连接不可用，无法核实应用启动', timing=timer.snapshot())
    result['device_state'] = 'device'
    before = wall_clock()
    device_time = query(['shell', 'date', '+%s'], 'device_clock', 0.8)
    device_now = None
    if device_time and device_time.returncode == 0:
        try:
            device_now = float(device_time.stdout.strip())
            if not math.isfinite(device_now) or not 1e9 <= device_now <= 1e11:
                device_now = None
        except (ValueError, TypeError):
            pass
    host_now = wall_clock()
    verified = isinstance(started_at, (int, float)) and 0 <= host_now - started_at <= 600 and device_now is not None
    # Integer device time has up to one second uncertainty. Use the latest
    # possible lower bound so a previous launch's crash cannot become current.
    lower = started_at + (device_now + 1 - before) if verified else (device_now or 0) - 120
    logs = query(['logcat', '-v', 'epoch', '-b', 'system', '-b', 'events', '-b', 'crash', '-d', '-t', '300',
                  'ActivityManager:I', 'ActivityTaskManager:I', 'AndroidRuntime:E', 'libc:F', 'DEBUG:F',
                  'am_proc_start:I', 'am_proc_died:I', 'am_kill:I', 'am_crash:I', 'am_anr:I', '*:S'], 'target_system_events', 2.5)
    if logs and logs.returncode == 0 and device_now is not None:
        upper = device_now + 1 + max(0, wall_clock() - before)
        result['time_window'] = {'device_epoch_start': lower, 'device_epoch_end': upper,
                                 'scope': 'current_launch' if verified else 'recent_unverified'}
        result['system_events'], result['crash_evidence'] = scoped_system_records(
            (logs.stdout or '')[-131072:], package, lower=lower, upper=upper, verified=verified)
        result['time_verified'] = bool(verified)
    process = query(['shell', 'pidof', package], 'target_process', 0.8)
    if process is None or process.returncode not in (0, 1):
        result['process_state'] = 'unavailable'
    else:
        result['pids'] = [int(p) for p in (process.stdout or '').split() if p.isdigit()][:16]
        result['process_state'] = 'running' if result['pids'] else 'not_observed'
    launcher = query(['shell', 'cmd', 'package', 'resolve-activity', '--brief', '-a', 'android.intent.action.MAIN',
                      '-c', 'android.intent.category.LAUNCHER', package], 'launcher', 1)
    result['resolved_launchers'] = [s.strip() for s in (launcher.stdout or '').splitlines()
        if re.fullmatch(re.escape(package) + r'/[\w.$]+', s.strip())][:8] if launcher and launcher.returncode == 0 else []
    result['launcher_status'] = ('resolved' if result['resolved_launchers'] else 'not_resolved') if launcher and launcher.returncode == 0 else 'unavailable'
    installed = query(['shell', 'pm', 'path', package], 'installation', 0.8)
    result['install_state'] = ('installed' if 'package:' in (installed.stdout or '') else 'not_found') if installed and installed.returncode == 0 else 'unavailable'
    def focus_run(args):
        response = query(args, 'foreground', 0.8)
        if response is None or response.returncode != 0:
            raise ValueError('foreground unavailable')
        return (response.stdout or '').encode()
    result['foreground'] = read_foreground_sample(focus_run, package)
    if verified and result['process_state'] == 'not_observed' and not result.get('crash_evidence', {}).get('crashed'):
        main = query(['logcat', '-v', 'epoch', '-b', 'main', '-d', '-t', '1500'], 'target_startup_events', 2)
        if main and main.returncode == 0:
            pids = [row['subject_pid'] for row in result['system_events'] if row.get('subject_pid')]
            result['startup_evidence'] = scoped_startup_evidence((main.stdout or '')[-262144:], package,
                lower=lower, upper=device_now+1+max(0, wall_clock()-before), verified=verified, known_pids=pids)
    active_attempts = [a for a in result['launch_attempts'] if a.get('started_at_unix', 0) >= (started_at or host_now)]
    findings = {f for a in active_attempts for f in a.get('findings', [])}
    system = '\n'.join(e['message'] for e in result['system_events']) if verified else ''
    from permission_recovery import COMPONENT as PERMISSION_COMPONENT
    focus = result.get('foreground') or {}
    active_permission_prompt = (focus.get('status') == 'other_foreground'
        and re.fullmatch(PERMISSION_COMPONENT, f"{focus.get('package', '')}/{focus.get('activity', '')}"))
    if (result['process_state'] == 'running' and active_permission_prompt
            and not result.get('crash_evidence', {}).get('crashed')):
        result.update(reason_code='SYSTEM_DIALOG_FOREGROUND',
                      reason='目标进程已运行，系统权限页面占用前台；弹窗归属需另行核验')
    elif result['process_state'] == 'running':
        result.update(reason_code='PROCESS_NOW_RUNNING', reason='诊断时目标进程已存在，启动结果需复检')
    elif result.get('crash_evidence', {}).get('crashed'):
        result.update(reason_code='TARGET_CRASH_CONFIRMED', reason='本轮系统日志确认目标包崩溃')
    elif result.get('startup_evidence'):
        result.update(reason_code=result['startup_evidence']['reason_code'], reason=result['startup_evidence']['reason'])
    elif 'PERMISSION_DENIED' in findings or re.search(r'Permission Denial|not exported', system, re.I):
        result.update(reason_code='PERMISSION_DENIED', reason='启动被权限或组件导出限制拒绝')
    elif 'ACTIVITY_NOT_FOUND' in findings:
        result.update(reason_code='ACTIVITY_NOT_FOUND', reason='启动命令指向的 Activity 不存在或不可解析')
    elif 'NO_LAUNCHER' in findings:
        result.update(reason_code='NO_LAUNCHER', reason='启动命令未找到可启动入口，需核对入口 Activity')
    elif re.search(r'Failure starting process|currently frozen|Background activity start.*denied', system, re.I):
        result.update(reason_code='SYSTEM_START_BLOCKED', reason='系统记录到启动被阻止或进程创建失败')
    elif 'COMMAND_TIMEOUT' in findings:
        result.update(reason_code='COMMAND_TIMEOUT', reason='启动命令超时，未确认应用是否成功进入前台')
    elif verified and forced_stop_evidence(result['system_events'], package):
        forced = forced_stop_evidence(result['system_events'], package)
        result['forced_stop'] = forced
        result.update(reason_code='SYSTEM_FORCE_STOP', reason='本轮系统确认应用被强制停止，未发现崩溃证据；发起来源未确认')
        matched = recent_stop_match(package, device_serial,
            forced['at_device_unix']-(device_now-before), not_before=started_at)
        if matched:
            result['tool_operation_match'] = matched
            result['reason'] = '本轮系统确认应用被强制停止；同期工具记录：' + matched['reason'] + '（时间关联，非调用身份确认）'
    elif verified:
        starts = {r['subject_pid']: r['timestamp'] for r in result['system_events']
                  if r['tag'] == 'am_proc_start' and r.get('subject_pid')}
        if any(r['tag'] == 'am_proc_died' and r.get('subject_pid') in starts
               and r['timestamp'] >= starts[r['subject_pid']] for r in result['system_events']):
            result.update(reason_code='PROCESS_EXIT_WITHOUT_CRASH', reason='本轮目标进程启动后退出，未取得明确崩溃堆栈')
    if result['reason_code'] == 'UNKNOWN' and result.get('process_state') == 'not_observed':
        from permission_recovery import CONTROLLERS
        focus = result.get('foreground') or {}
        if focus.get('status') == 'other_foreground' and focus.get('package') == 'com.android.vending':
            result.update(reason_code='PLAY_STORE_FOREGROUND',
                          reason='启动检查时显示Google Play页面，未观察到目标进程；尚未确认页面切换原因')
        elif focus.get('status') == 'other_foreground' and focus.get('package') in CONTROLLERS:
            result.update(reason_code='SYSTEM_DIALOG_FOREGROUND',
                          reason='启动检查时系统权限页面占用前台，未观察到目标进程；弹窗归属需另行核验')
    result['timing'] = timer.snapshot()
    if result['status'] != 'cancelled' and (not result['time_verified'] or any(q.get('error_type') for q in result['queries'])):
        result['status'] = 'partial'
    return result


def format_launch_diagnostics(result):
    lines = [result.get('reason') or '启动失败原因未确认']
    if result.get('device_code'):
        lines.append('设备状态：' + result['device_code'])
    states = {'running': '当前存在', 'not_observed': '未观察到', 'unavailable': '读取失败'}
    lines.append('目标进程：' + states.get(result.get('process_state'), '未核实'))
    if result.get('resolved_launchers'):
        lines.append('解析入口：' + ', '.join(result['resolved_launchers']))
    elif result.get('launcher_status'):
        lines.append('解析入口：' + ('未解析到启动入口' if result['launcher_status'] == 'not_resolved' else '查询未完成'))
    if result.get('install_state') == 'not_found':
        lines.append('安装状态：诊断时未查到目标包安装路径')
    if result.get('foreground', {}).get('package'):
        lines.append('当前前台：' + result['foreground']['package'])
    if result.get('system_events'):
        label = '本轮目标系统记录' if result.get('time_verified') else '目标系统线索（时间未核实）'
        lines.append(label + '：\n' + '\n'.join(e['message'] for e in result['system_events'][-4:]))
    if result.get('startup_evidence'):
        lines.append('本轮启动线索：\n' + '\n'.join(result['startup_evidence'].get('evidence', [])))
    if result.get('tool_operation_match'):
        match = result['tool_operation_match']
        lines.append('同期工具操作来源：' + match['source'] + '；本地审计ID：' + match['id'])
    return '\n'.join(lines)
