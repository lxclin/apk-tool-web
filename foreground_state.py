"""Bounded, read-only foreground evidence for inconclusive detection runs."""
import re
import subprocess
import time

REVIEW_CODE = 'APP_FOREGROUND_NOT_CONFIRMED'
REVIEW_STATUS = '自动化检测异常'
COMPONENT = re.compile(r'\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)/([A-Za-z0-9_.$]+)')


class EarlyForegroundGuard:
    """One stalled-start check, plus one check after a bounded reopen."""
    def __init__(self):
        self.next_check = 15.0
        self.reopened = False
        self.finished = False

    def due(self, elapsed, *, has_evidence):
        return not self.finished and not has_evidence and elapsed >= self.next_check

    def observe(self, check, elapsed):
        samples = check.get('samples') or []
        stable_other = (
            check.get('status') == 'other_foreground' and len(samples) == 2
            and all(s.get('status') == 'other_foreground' for s in samples)
            and bool(samples[0].get('package'))
            and samples[0].get('package') == samples[1].get('package')
        )
        if not stable_other:
            self.finished = True
            return 'continue'
        if self.reopened:
            self.finished = True
            return 'review'
        self.reopened = True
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
            raw = run(args).decode('utf-8', errors='replace')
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
    deadline = started + 8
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
            pids = run(['shell', 'pidof', package]).decode().split()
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
    details = []
    for sample in samples:
        actual = sample.get('package', '未知')
        activity = sample.get('activity', '')
        details.append(f"{actual}{('/' + activity) if activity else ''}（{sample.get('source', '未知来源')}）")
    return f"自动化检测异常：{reason}，需人工检查" + ('\n前台记录：' + ' → '.join(details) if details else '')


def apply_foreground_review(detection, check):
    fields = dict(detection.get('fields') or {})
    fields['_foreground_state'] = check
    fields['_foreground_review_required'] = check
    fields['_detection_environment_review'] = True
    fields['_runtime_code'] = REVIEW_CODE
    return dict(detection, ok=False, code=REVIEW_CODE,
                message=foreground_review_message(check), fields=fields)
