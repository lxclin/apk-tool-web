"""Bounded, read-only foreground evidence for inconclusive detection runs."""
import re
import subprocess
import time
from permission_recovery import CONTROLLERS
from automation_errors import specific_review_status
from automation_timing import operation_timeout

REVIEW_CODE = 'APP_FOREGROUND_NOT_CONFIRMED'
REVIEW_STATUS = '页面检查原因未记录'
COMPONENT = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)/([A-Za-z0-9_.$]+)')


def command_text(value):
    """Normalize textual command output without decoding text twice."""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode('utf-8', errors='replace')
    if value is None:
        return ''
    raise ValueError('command output is not text or bytes')


FOCUS_STEAL_STATUSES = {'other_foreground', 'focus_changed'}


def needs_foreground_recovery(check, *, controllers=CONTROLLERS):
    """A live target that lost focus to a third-party app can be reopened.

    A missing process stays a launch problem, and a permission dialog cannot be
    dismissed by reopening the app, so neither case is recoverable here.
    """
    if not isinstance(check, dict) or check.get('confirmed'):
        return False
    if check.get('status') not in FOCUS_STEAL_STATUSES:
        return False
    samples = [sample for sample in (check.get('samples') or []) if isinstance(sample, dict)]
    if len(samples) < 2:
        return False
    if not all(sample.get('process_state') == 'running' and sample.get('pids') for sample in samples):
        return False
    return all(str(sample.get('package') or '') not in controllers for sample in samples)


def permission_dialog_blocking(check, *, controllers=CONTROLLERS):
    """True when the only page in front is the system permission prompt.

    Only the notification prompt is ever dismissed by the caller; storage or
    camera prompts change app behaviour and are left to a human.
    """
    if not isinstance(check, dict) or check.get('confirmed'):
        return False
    if check.get('status') not in {'other_foreground', 'target_not_focused'}:
        return False
    samples = [sample for sample in (check.get('samples') or []) if isinstance(sample, dict)]
    return len(samples) >= 2 and all(
        str(sample.get('package') or '') in controllers for sample in samples)


def restore_foreground(check, *, open_target, probe, attempts=2, on_attempt=None, stop_event=None):
    """Reopen the live target a bounded number of times; never tap foreign UI."""
    attempt = 0
    while attempt < attempts and needs_foreground_recovery(check):
        if stop_event is not None and stop_event.is_set():
            return check
        attempt += 1
        try:
            open_target()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            if on_attempt:
                on_attempt(attempt, 'failed', check, exc)
            return check
        check = probe()
        if not isinstance(check, dict):
            return {'confirmed': False, 'status': 'focus_unavailable', 'samples': []}
        if on_attempt:
            status = ('cancelled' if check.get('status') == 'cancelled' else
                      'recovered' if check.get('confirmed') else 'retry')
            on_attempt(attempt, status, check, None)
        if check.get('confirmed') or check.get('status') == 'cancelled':
            break
    return check


def foreground_occupier(check):
    """Name the app that took the foreground, for bounded reporting."""
    for sample in reversed((check or {}).get('samples') or []):
        package = str((sample or {}).get('package') or '')
        if package:
            return package[:120]
    return ''


class EarlyForegroundGuard:
    """Bounded checks while evidence is absent, including after initial focus."""
    def __init__(self):
        self.next_check = 15.0
        self.reopened = False
        self.finished = False
        self.check_count = 0
        self.reopen_attempts = 0
        self.permission_recovery_attempted = False

    def due(self, elapsed, *, has_evidence):
        return not self.finished and not has_evidence and elapsed >= self.next_check

    def observe(self, check, elapsed):
        self.check_count += 1
        self.next_check = elapsed + 15.0
        samples = check.get('samples') or []
        stable_other = (
            check.get('status') == 'other_foreground' and len(samples) == 2
            and all(s.get('status') == 'other_foreground' for s in samples)
            and bool(samples[0].get('package'))
            and samples[0].get('package') == samples[1].get('package')
        )
        if not stable_other:
            if check.get('confirmed') and check.get('status') == 'target_foreground':
                self.reopened = False
            # Focus can be lost later (e.g. a delayed first-run dialog).
            # Unknown samples never prove a blocker, nor stop future checks.
            self.finished = self.check_count >= 5
            return 'continue'
        if samples[0].get('package') in CONTROLLERS:
            # The caller already attempted its safe first-run dialog handler.
            # Reopening cannot authorize a permission or dismiss its choice.
            self.finished = True
            return 'review'
        if self.reopened or self.reopen_attempts >= 2:
            self.finished = True
            return 'review'
        self.reopened = True
        self.reopen_attempts += 1
        self.next_check = elapsed + 8.0
        return 'reopen'


def read_foreground_sample(run, package):
    """A real focused window wins; use resumed activity only if focus is absent."""
    sources = (
        ('window', ['shell', 'dumpsys', 'window', 'windows'], ('mCurrentFocus',)),
        ('activity', ['shell', 'dumpsys', 'activity', 'activities'], ('topResumedActivity', 'mResumedActivity')),
    )
    for source, args, markers in sources:
        try:
            raw = command_text(run(args))
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        # Prefer the top-resumed marker if both are present (multi-window).
        for marker in markers:
            matches = {m.groups() for line in raw.splitlines() if re.search(r'\b' + marker + r'\s*[:=]', line)
                       for m in COMPONENT.finditer(line)}
            if len(matches) > 1:
                return {'status': 'focus_ambiguous', 'source': source}
            if matches:
                actual, activity = next(iter(matches))
                return {'status': 'target_foreground' if actual == package else 'other_foreground',
                        'source': source, 'package': actual, 'activity': activity}
    return {'status': 'focus_unavailable', 'source': 'window/activity'}


def probe_foreground_state(adb, package, *, runner=subprocess.run, sleep=time.sleep,
                           stop_event=None, monotonic=time.monotonic):
    """Two stable samples; allow two extra samples after a transition, <=8s."""
    if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package):
        return {'confirmed': False, 'status': 'invalid_package', 'samples': []}
    started = monotonic()
    try:
        deadline = started + operation_timeout(8)
    except subprocess.TimeoutExpired:
        return {'confirmed': False, 'status': 'focus_unavailable', 'samples': []}
    def run(args):
        if stop_event is not None and stop_event.is_set():
            raise ValueError('cancelled')
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError('deadline')
        result = runner([adb, *args], capture_output=True, timeout=min(1.2, remaining))
        if result.returncode:
            raise ValueError('unreadable')
        return result.stdout
    samples = []
    for index in range(4):
        if stop_event is not None and stop_event.is_set():
            return {'confirmed': False, 'status': 'cancelled', 'samples': samples}
        sample = read_foreground_sample(run, package)
        try:
            pids = command_text(run(['shell', 'pidof', package])).split()
            sample['pids'] = [int(pid) for pid in pids if pid.isdigit()][:16]
            sample['process_state'] = 'running' if sample['pids'] else 'not_observed'
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            sample['process_state'] = 'unavailable'
        samples.append(sample)
        if index >= 1:
            recent = samples[-2:]
            stable = (recent[0]['status'] == recent[1]['status']
                      and recent[0].get('package') == recent[1].get('package'))
            if stable or not any(s['status'] == 'target_foreground' for s in recent):
                break
        if index < 3:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return {'confirmed': False, 'status': 'focus_unavailable', 'samples': samples,
                        'elapsed_seconds': round(monotonic() - started, 3)}
            delay = min(0.3, remaining)
            if stop_event is not None:
                if stop_event.wait(delay):
                    return {'confirmed': False, 'status': 'cancelled', 'samples': samples}
            else:
                sleep(delay)
    confirmed = len(samples) >= 2 and all(s['status'] == 'target_foreground' for s in samples[-2:])
    status = ('target_foreground' if confirmed else 'focus_changed'
              if len({s['status'] for s in samples}) > 1 else samples[-1]['status'])
    return {'confirmed': confirmed, 'status': status, 'samples': samples,
            'elapsed_seconds': round(monotonic() - started, 3)}


def foreground_review_message(check):
    labels = {
        'other_foreground': '检测时显示其他应用页面，目标应用未在前台',
        'target_not_focused': '检查弹窗时目标应用已离开前台',
        'focus_changed': '检测期间页面发生切换，无法完成本轮检测',
        'focus_ambiguous': '系统返回多个前台页面，无法确定检测页面',
        'focus_unavailable': 'ADB未读到有效的当前页面信息',
        'cancelled': '页面检查已取消',
        'invalid_package': '目标包名格式无效，无法检查当前页面',
    }
    reason = labels.get(check.get('status'), '未取得有效的当前页面检查结果')
    samples = check.get('samples') or check.get('focus_samples') or []
    if (check.get('launch_diagnosis') and samples
            and all(sample.get('package') == 'com.android.vending' for sample in samples)):
        reason = '启动检查时显示Google Play页面，尚未确认目标应用持续运行；未取得明确崩溃证据'
    if (check.get('status') in {'other_foreground', 'target_not_focused'} and samples
            and all(sample.get('package') in CONTROLLERS for sample in samples)):
        reason = '系统权限弹窗占用前台，目标应用尚未进入检测页面'
        if check.get('permission_recovery'):
            reason += '；已进行一次有界复核，未确认恢复，不能据此判定闪退'
    details = []
    for sample in samples:
        actual = sample.get('package', '未知')
        activity = sample.get('activity', '')
        details.append(f"{actual}{('/' + activity) if activity else ''}（{sample.get('source', '未知来源')}）")
    status = specific_review_status(REVIEW_CODE, fields={'_foreground_review_required': check})
    return f"{status}：{reason}，需人工检查" + ('\n前台记录：' + ' → '.join(details) if details else '')


def apply_foreground_review(detection, check):
    fields = dict(detection.get('fields') or {})
    fields['_foreground_state'] = check
    fields['_foreground_review_required'] = check
    fields['_detection_environment_review'] = True
    fields['_runtime_code'] = REVIEW_CODE
    return dict(detection, ok=False, code=REVIEW_CODE,
                message=foreground_review_message(check), fields=fields)
