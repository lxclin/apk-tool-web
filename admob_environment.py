"""Failure-only GMA diagnosis and opt-in, journaled single-package trials."""
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from mediation_events import parse_mediation_event
from replay_rotation_policy import REVIEW_CODES as REPLAY_BUDGET_CODES

CHANGE = '143937733'
ISOLATION = 'ADMOB_MODULE_ISOLATION'
LOAD_FAILED = 'ADMOB_MODULE_LOAD_FAILED'
RESTORE_FAILED = 'ADMOB_COMPAT_RESTORE_FAILED'
VERIFIED = 'ADMOB_COMPAT_VERIFIED_REVIEW'
UNVERIFIED = 'ADMOB_COMPAT_UNVERIFIED_REVIEW'
ENV_CODES = {ISOLATION, LOAD_FAILED, RESTORE_FAILED, VERIFIED, UNVERIFIED}
_LOCK = threading.Lock()
_OWNER = re.compile(r'^\d{2}-\d{2}\s+\S+\s+(\d+)\s+\d+\s+[VDIWEF]\s')
_PATH = re.compile(r'ClassLoader referenced unknown path: (/data/user_de/\d+/com\.google\.android\.gms/app_chimera/m/[A-Za-z0-9_-]+/dl-Ads[A-Za-z0-9_.-]+\.apk)(?:\s|$)')


def _call(adb, serial, args, runner, timeout=2):
    result = runner([adb, *(['-s', serial] if serial else []), *args],
                    capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('设备命令未完成')
    return result.stdout.strip()


def _identity(adb, serial, package, uid, runner):
    if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package) or not str(uid).isdigit():
        raise ValueError('包名或UID无效')
    rows = _call(adb, serial, ['shell', 'pm', 'list', 'packages', '--uid', str(uid)], runner)
    entries = re.findall(r'^package:([^\s]+)(?: uid:(\d+))?\s*$', rows, re.M)
    if len(entries) != 1 or entries[0][0] != package or entries[0][1] not in {'', str(uid)}:
        raise ValueError('目标包与UID归属不唯一')


class AdmobModuleEvidence:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.paths = {}
        self.failures = {}

    def feed(self, line):
        owner = _OWNER.match(line)
        if not owner:
            return
        pid = owner[1]
        event = parse_mediation_event(line)
        if (event and str(event.get('platform', '')).upper() == 'ADMOB'
                and event.get('status') in {'load_success', 'display_success', 'rewarded'}):
            self.paths.pop(pid, None)
            self.failures.pop(pid, None)
        if 'ZGSDK.' not in line:
            path = _PATH.search(line)
            if path:
                self.paths[pid] = (path[1], self.clock())
            if ('Failed to create module context.' in line
                    or 'Remote load failed. No local fallback found.' in line):
                self.failures[pid] = self.clock()
        if len(self.paths) > 16:
            self.paths = {pid: self.paths[pid]} if pid in self.paths else {}
        if len(self.failures) > 16:
            self.failures = {pid: self.failures[pid]} if pid in self.failures else {}

    def candidate(self, line, expectation):
        if any(tag in line for tag in ('ZGSDK.Auto', 'ZGSDK.mDetector')):
            return None
        event = parse_mediation_event(line)
        owner = _OWNER.match(line)
        if (not owner or not event or expectation.platform_log_token != 'admob'
                or str(event.get('platform', '')).upper() != 'ADMOB'
                or event.get('status') != 'load_failed' or str(event.get('errorCode')) != '0'
                or str(event.get('errorMessage', '')).strip().casefold() != 'internal error.'):
            return None
        kind = 'rewarded' if event.get('adType') in {'reward', 'rewarded'} else event.get('adType')
        if kind not in expectation.required_types or event.get('adUnitId') not in expectation.ids_for(kind):
            return None
        pid = owner[1]
        path, at = self.paths.get(pid, ('', -1000))
        if not path or self.clock() - at > 30 or self.clock() - self.failures.get(pid, -1000) > 30:
            return None
        return {'pid': pid, 'module_path': path}


def diagnose(adb, package, uid, candidate, *, runner=subprocess.run):
    """Bounded read-only queries; ambiguous evidence never enables a trial."""
    result = {'confirmed': False, 'status': 'module_loading_failed'}
    try:
        from adb_pusher import _bound_device_serial
        serial = _bound_device_serial.get() or _call(adb, None, ['get-serialno'], runner)
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown', '????????????'}:
            return result
        _identity(adb, serial, package, uid, runner)
        pid, path = candidate['pid'], candidate['module_path']
        if (not pid.isdigit() or not _PATH.fullmatch('ClassLoader referenced unknown path: '+path)
                or not path.startswith(f'/data/user_de/{int(uid)//100000}/')):
            return result
        pids = _call(adb, serial, ['shell', 'pidof', package], runner).split()
        if pid not in pids:
            return result
        size = _call(adb, serial, ['shell', 'su', '0', 'stat', '-c', '%s', path], runner)
        visible = _call(adb, serial, ['shell', 'su', '0', 'test', '-e', f'/proc/{pid}/root'+path], runner)
        result.update(status='module_visible', device_serial=serial)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError):
        # A failed `test -e` alone is ambiguous. Confirm absence with stat's
        # explicit ENOENT; permission errors and disconnection are not absence.
        if 'size' not in locals() or not size.isdigit() or not 0 < int(size) <= 64*1024*1024:
            return result
        try:
            check = runner([adb, '-s', serial, 'shell', 'su', '0', 'stat', '-c', '%s', f'/proc/{pid}/root'+path],
                           capture_output=True, text=True, timeout=2)
            if check.returncode and 'No such file or directory' in check.stderr:
                if pid in _call(adb, serial, ['shell', 'pidof', package], runner).split():
                    result.update(confirmed=True, status='module_hidden_by_process_view',
                                  device_serial=serial, pid=pid, module_path=path, actual_bytes=int(size))
        except (OSError, subprocess.SubprocessError, RuntimeError):
            pass
    return result


def _compat(adb, serial, package, runner):
    text = _call(adb, serial, ['shell', 'dumpsys', 'platform_compat'], runner, timeout=5)
    lines = [l for l in text.splitlines() if l.startswith('ChangeId('+CHANGE+';')]
    if len(lines) != 1 or 'name=APP_DATA_DIRECTORY_ISOLATION;' not in lines[0]:
        raise RuntimeError('无法确认隔离兼容项')
    values = set(re.findall(r'(?<![A-Za-z0-9_.])'+re.escape(package)+r'=(true|false)(?=[,}])', lines[0]))
    if len(values) > 1:
        raise RuntimeError('隔离兼容状态冲突')
    return next(iter(values), None)


def _active_task(adb, serial, package, runner):
    raw = _call(adb, serial, ['shell', 'cat', '/data/local/tmp/zygotehole/config.json'], runner)
    if len(raw) > 65536:
        raise ValueError('当前回放配置无法确认')
    rows = json.loads(raw).get('data', [])
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or rows[0].get('packageName') != package
            or not str(rows[0].get('taskUUID', '')).startswith('mediation_test_')):
        raise ValueError('当前手机已切换包体或录制模式，未执行兼容回放')


def _restore(adb, record, journal, runner):
    serial, package, previous = record['serial'], record['package'], record['previous']
    _identity(adb, serial, package, record['uid'], runner)
    current = _compat(adb, serial, package, runner)
    if current != previous:
        if current != 'false':
            raise RuntimeError('兼容设置已被其他操作更改，保留现场')
        action = {'true': 'enable', 'false': 'disable', None: 'reset'}[previous]
        _call(adb, serial, ['shell', 'am', 'compat', action, CHANGE, package], runner, timeout=5)
    if _compat(adb, serial, package, runner) != previous:
        raise RuntimeError('隔离设置恢复未确认')
    Path(journal).unlink()


def recover_pending(adb, journal, *, runner=subprocess.run):
    path = Path(journal)
    if not path.exists():
        return True
    if not adb:
        return False
    if not _LOCK.acquire(blocking=False):
        return False
    try:
        record = json.loads(path.read_text())
        if (record.get('change') != CHANGE or record.get('previous') not in {'true', 'false', None}
                or not re.fullmatch(r'[A-Za-z0-9_.:-]+', record.get('serial', ''))):
            return False
        _identity(adb, record['serial'], record['package'], record['uid'], runner)
        owner = record.get('owner_pid')
        if isinstance(owner, int) and owner != os.getpid():
            try:
                os.kill(owner, 0)
                return False  # Another running tool instance owns this trial.
            except ProcessLookupError:
                pass
        _restore(adb, record, journal, runner)
        return True
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError):
        return False
    finally:
        _LOCK.release()


def optional_trial(result, replay, *, enabled, adb, package, uid, journal,
                   runner=subprocess.run, on_progress=None, stop_event=None):
    """Retry once only after confirmed isolation evidence and explicit opt-in."""
    if not enabled or result.get('code') != ISOLATION:
        return result
    evidence = result.get('admob_environment') or {}
    if not evidence.get('confirmed') or stop_event is not None and stop_event.is_set():
        return result
    if not _LOCK.acquire(blocking=False):
        return dict(result, message='已有兼容测试正在执行，待复检')
    record = None
    outcome = result
    detail = {'attempted': False, 'restored': False, 'baseline_code': result.get('code')}
    try:
        path = Path(journal)
        if path.exists():
            raise RuntimeError('存在未恢复的隔离兼容记录，请先恢复')
        serial = evidence['device_serial']
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial):
            raise ValueError('设备序列号无效')
        _identity(adb, serial, package, uid, runner)
        _active_task(adb, serial, package, runner)
        previous = _compat(adb, serial, package, runner)
        if previous == 'false':
            raise RuntimeError('当前已关闭该包隔离，不能重复执行相同试验')
        prepared = {'change': CHANGE, 'serial': serial, 'package': package,
                  'uid': str(uid), 'previous': previous, 'owner_pid': os.getpid()}
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('x') as f:
            os.chmod(path, 0o600)
            record = prepared
            json.dump(record, f);f.flush();os.fsync(f.fileno())
        detail['attempted'] = True
        _call(adb, serial, ['shell', 'am', 'compat', 'disable', CHANGE, package], runner, timeout=5)
        if _compat(adb, serial, package, runner) != 'false':
            raise RuntimeError('单包兼容设置未生效')
        if on_progress:
            on_progress('已临时启用当前包的 AdMob 兼容回放，结束后恢复隔离设置')
        from adb_pusher import bound_adb_serial
        if stop_event is not None and stop_event.is_set():
            outcome = dict(result, ok=False, code='REPLAY_CANCELLED', message='用户已停止兼容回放')
        else:
            _active_task(adb, serial, package, runner)
            with bound_adb_serial(serial):
                outcome = replay()
        detail['trial_code'] = outcome.get('code')
        normal_end = (not outcome.get('platform_confirmation_pending') and (outcome.get('ok')
                      or outcome.get('code') in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED', *REPLAY_BUDGET_CODES}))
        if normal_end and any((outcome.get(k) or {}).get('displayed') for k in ('interstitial', 'rewarded')):
            detail['verified_formats'] = [k for k in ('interstitial', 'rewarded') if (outcome.get(k) or {}).get('displayed')]
            outcome = dict(outcome, ok=False, code=VERIFIED,
                message='单包兼容回放已确认真实展示；原隔离设置恢复后仍需确认运行环境，保留参数待复检')
        elif outcome.get('code') not in {'REPLAY_CANCELLED', 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY'}:
            outcome = dict(outcome, ok=False, code=UNVERIFIED,
                message='单包兼容回放未确认展示，保留参数与原始错误待复检；'+str(outcome.get('message') or '')[:200])
    except Exception as exc:
        unresolved = record is None and Path(journal).exists()
        outcome = dict(result, code=RESTORE_FAILED if unresolved else result.get('code'),
                       message='单包兼容测试未完成：'+str(exc)[:200])
    finally:
        if record is not None and Path(journal).exists():
            try:
                _restore(adb, record, journal, runner)
                detail['restored'] = True
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError):
                outcome = dict(outcome, ok=False, code=RESTORE_FAILED,
                    message='隔离设置恢复未确认，已保留恢复记录；停止队列并恢复设备后再继续')
        outcome = dict(outcome, admob_compatibility=detail, admob_environment=evidence)
        _LOCK.release()
    return outcome
