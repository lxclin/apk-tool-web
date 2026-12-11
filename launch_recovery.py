"""Failure-only launch policy shared by precheck and aggregation detection."""
import re

from foreground_state import apply_foreground_review


def device_error_code(error):
    """Recognize ADB transport messages, not an SDK's unrelated 'offline'."""
    text = str(error or '')
    for code, pattern in (
        ('ADB_NO_DEVICE', r'no devices/emulators found|device [\'\"][^\'\"\n]+[\'\"] not found'),
        ('ADB_OFFLINE', r'device offline'),
        ('ADB_UNAUTHORIZED', r'device unauthorized|device still authorizing'),
        ('ADB_MULTIPLE_DEVICES', r'more than one device/emulator'),
    ):
        if re.search(r'(?:\badb:\s*(?:error:\s*)?|^\s*(?:error:\s*)?)(?:' + pattern + r')(?=$|\s|[.:])', text, re.I | re.M):
            return code
    return ''


def can_retry_explicit(details):
    return bool(details.get('device_state') == 'device'
        and re.fullmatch(r'[A-Za-z0-9_.:-]+', str(details.get('device_serial') or ''))
        and details.get('device_serial') not in {'unknown', 'offline'}
        and not details.get('device_code')
        and details.get('status') not in {'cancelled', 'invalid_package', 'device_unavailable'}
        and details.get('install_state') == 'installed'
        and details.get('launcher_status') == 'resolved'
        and details.get('process_state') == 'not_observed'
        and not (details.get('crash_evidence') or {}).get('crashed')
        and details.get('reason_code') not in {
            'PERMISSION_DENIED', 'PAIRIP_KEY_IMPORT_PENDING', 'PLAY_INSTALL_SOURCE_REVIEW',
            'SYSTEM_START_BLOCKED', 'SYSTEM_FORCE_STOP'})


def confirmed_restart_after_timeout(details, package, serial):
    """A command timeout is recoverable only with fresh owned system evidence."""
    focus = details.get('foreground') or {}
    pids = details.get('pids') or []
    return bool(details.get('package_name') == package
        and details.get('device_serial') == serial and serial
        and details.get('device_state') == 'device' and not details.get('device_code')
        and details.get('time_verified') is True
        and details.get('status') not in {'cancelled', 'device_unavailable', 'invalid_package'}
        and details.get('install_state') == 'installed'
        and details.get('process_state') == 'running' and len(pids) == 1
        and focus.get('status') == 'target_foreground' and focus.get('package') == package
        and not (details.get('crash_evidence') or {}).get('crashed')
        and any(row.get('tag') == 'am_proc_start'
                and str(row.get('subject_pid')) == str(pids[0])
                for row in details.get('system_events', [])))


def apply_launch_diagnostics(detection, details):
    """Keep startup/transport observations separate from package verdicts."""
    fields = dict(detection.get('fields') or {})
    fields['_launch_diagnostics'] = details
    result = dict(detection, fields=fields)
    if details.get('device_code'):
        result.update(ok=False, code=details['device_code'],
                      message='设备连接不可用，已停止启动检查；本次不形成包体失败结论。')
        fields['_runtime_code'] = result['code']
    elif (details.get('time_verified') and (details.get('crash_evidence') or {}).get('crashed')
          and (details.get('process_state') == 'not_observed'
               or str(details['crash_evidence'].get('pid') or '') in {str(p) for p in details.get('pids', [])})):
        crash = details['crash_evidence']
        code = 'INJECTION_NETWORK_REVIEW' if crash.get('injected_network_failure') else 'APP_CRASHED'
        result.update(ok=False, code=code, message=('注入网络线程崩溃，需人工检查'
                      if code == 'INJECTION_NETWORK_REVIEW' else '本轮日志确认目标应用崩溃：' + str(crash.get('reason') or '运行异常')))
        if crash.get('summary'):
            result['message'] += '\n关键崩溃日志：\n' + crash['summary']
        fields['_runtime_code'] = code
    elif (details.get('reason_code') in {'PLAY_STORE_FOREGROUND', 'SYSTEM_DIALOG_FOREGROUND'}
          and not (details.get('crash_evidence') or {}).get('crashed')):
        focus = details['foreground']
        result = apply_foreground_review(result, {
            'status': 'other_foreground', 'samples': [focus], 'launch_diagnosis': True})
        if detection.get('message'):
            result['message'] += '\n本轮启动记录：' + str(detection['message'])
        check = ('核对商店提示、安装来源及是否发生广告跳转，再重新启动应用。'
                 if details['reason_code'] == 'PLAY_STORE_FOREGROUND'
                 else '核对该系统弹窗的内容和所属应用，处理后重新启动。')
        result['message'] += '\n人工检查：' + check
    return result
