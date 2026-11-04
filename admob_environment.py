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
# A module failure is only credited inside one process lifetime, so a late
# ``errorCode 0`` report (GMA often needs tens of seconds) still pairs with the
# module lines that explain it.
MODULE_EVIDENCE_WINDOW = 120
_AMBIGUOUS_MODULE_FAILURE = re.compile(r'Failed to load code for module')
_STRONG_MODULE_FAILURE = re.compile(
    r'Failed to create module context\.|Remote load failed\. No local fallback found\.')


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


def _module_failure(line):
    """Module failures must name an Ads module to count for any diagnosis."""
    if _STRONG_MODULE_FAILURE.search(line):
        return True
    return bool(_AMBIGUOUS_MODULE_FAILURE.search(line) and 'dl-Ads' in line)


class AdmobModuleEvidence:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.paths = {}
        self.failures = {}
        self.target_failures = {}

    def feed(self, line):
        owner = _OWNER.match(line)
        if not owner:
            return
        pid = owner[1]
        event = parse_mediation_event(line)
        if event and str(event.get('platform', '')).upper() == 'ADMOB':
            status = event.get('status')
            if status in {'load_success', 'display_success', 'rewarded'}:
                self.paths.pop(pid, None)
                self.failures.pop(pid, None)
                self.target_failures.pop(pid, None)
            elif status == 'load_failed' and str(event.get('errorCode')) in {'0', '3'}:
                # Keep both the module-failure code and the ordinary no-fill
                # code: GMA reports the same missing module either way.
                self.target_failures[pid] = (self.target_failures.get(pid, []) + [{
                    'ad_type': ('rewarded' if event.get('adType') in {'reward', 'rewarded'}
                                else str(event.get('adType') or '')),
                    'ad_unit_id': str(event.get('adUnitId') or ''),
                    'error_code': str(event.get('errorCode')),
                    'error_message': str(event.get('errorMessage') or '')[:120],
                }])[-8:]
        if 'ZGSDK.' not in line:
            path = _PATH.search(line)
            if path:
                self.paths[pid] = (path[1], self.clock())
            if _module_failure(line):
                self.failures[pid] = self.clock()
        if len(self.paths) > 16:
            self.paths = {pid: self.paths[pid]} if pid in self.paths else {}
        if len(self.failures) > 16:
            self.failures = {pid: self.failures[pid]} if pid in self.failures else {}
        if len(self.target_failures) > 16:
            self.target_failures = ({pid: self.target_failures[pid]}
                                    if pid in self.target_failures else {})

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
        if (not path or self.clock() - at > MODULE_EVIDENCE_WINDOW
                or self.clock() - self.failures.get(pid, -1000) > MODULE_EVIDENCE_WINDOW):
            return None
        return {'pid': pid, 'module_path': path}

    def module_attribution(self, expectation):
        """Attribute a failed request to a same-process module failure.

        Attribution never enables the compatibility trial (that stays gated on
        ``candidate``), because a failed request alone cannot prove the module
        was the cause. It only keeps operators from reading environmental
        breakage as a plain no-fill or untriggered ad slot.
        """
        if expectation.platform_log_token != 'admob':
            return None
        now = self.clock()
        for pid, failures in sorted(self.target_failures.items()):
            path, at = self.paths.get(pid, ('', -1000))
            failed_at = self.failures.get(pid, -1000)
            if (not path or failed_at < 0 or now - at > MODULE_EVIDENCE_WINDOW
                    or now - failed_at > MODULE_EVIDENCE_WINDOW):
                continue
            hits = [item for item in failures
                    if item['ad_type'] in expectation.required_types
                    and item['ad_unit_id'] in expectation.ids_for(item['ad_type'])]
            if not hits:
                continue
            return {
                'pid': pid, 'module_path': path, 'module_load_failed': True,
                'suspected_isolation': True, 'trial_executed': False,
                'target_failures': hits[-4:],
                'summary': '同一进程 Google 动态广告模块加载失败，目标广告位随后请求失败；'
                           '疑似 AdMob 模块隔离，本次未自动解除隔离，需人工复检',
            }
        return None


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


def format_compatibility_state(stage, details=None):
    details = details or {}
    messages = {
        'off': '未启用；本次未修改隔离设置',
        'armed': '已授权，尚未执行；需通过本页启动回放，ADB 手动打开应用不会触发',
        'missing_fields': '尚未执行：请先提取并校对本包的 AdMob 广告位参数',
        'baseline': '正常隔离环境回放中；确认隔离异常后才临时解除',
        'checking': '正在核对目标包、设备及原隔离设置；尚未修改',
        'applied': '已回读确认：本包临时解除隔离；正在新进程中对照回放',
        'skipped': '兼容对照未执行；本次未修改隔离设置',
        'trial_failed': '对照中断，正在核对并恢复原隔离设置',
        'restoring': '对照结束，正在恢复原隔离设置',
        'recovery_restored': '已回读确认：上次中断的隔离设置已恢复',
        'restored': '已回读确认：原隔离设置已恢复',
        'restore_failed': '原隔离设置恢复未确认；停止新回放，连接原设备后恢复',
        'no_pending': '没有待恢复记录；勾选授权不会立即解除隔离',
    }
    text = messages.get(stage, '兼容状态待确认')
    if stage == 'skipped' and details.get('baseline_code'):
        text += '；正常回放未确认隔离故障（' + str(details['baseline_code'])[:80] + '）'
    if stage == 'restored':
        formats = details.get('verified_formats') or []
        if formats:
            names = '、'.join({'interstitial': '插屏', 'rewarded': '激励视频'}.get(k, k) for k in formats)
            text += ('；兼容环境回放成功：' if details.get('compatibility_success') else '；兼容环境仅确认以下展示：') + names
            text += '；原隔离环境尚未验证通过'
        else:
            observed = details.get('observed_formats') or []
            if observed:
                names = '、'.join({'interstitial': '插屏', 'rewarded': '激励视频'}.get(k, k) for k in observed)
                text += '；本轮未通过，已观察到' + names + '展示，需核对本轮异常'
            else:
                text += '；对照未确认展示'
    return text


def optional_trial(result, replay, *, enabled, adb, package, uid, journal,
                   runner=subprocess.run, on_progress=None, stop_event=None, on_state=None):
    """Retry once only after confirmed isolation evidence and explicit opt-in."""
    def state(stage, **details):
        if on_state:
            try:
                on_state(stage, details)
            except Exception:
                pass  # UI notification must never interrupt restoration.
    if not enabled:
        return result
    if result.get('code') != ISOLATION:
        state('skipped', baseline_code=result.get('code'))
        return result
    evidence = result.get('admob_environment') or {}
    if not evidence.get('confirmed') or stop_event is not None and stop_event.is_set():
        state('skipped', reason='evidence_or_cancel')
        return result
    if not _LOCK.acquire(blocking=False):
        state('skipped', reason='busy')
        return dict(result, message='已有兼容测试正在执行，待复检')
    record = None
    outcome = result
    detail = {'attempted': False, 'restored': False, 'baseline_code': result.get('code')}
    try:
        state('checking')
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
        state('applied', package=package, device_serial=serial)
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
        detail['observed_formats'] = [k for k in ('interstitial', 'rewarded') if (outcome.get(k) or {}).get('displayed')]
        normal_end = (not outcome.get('platform_confirmation_pending') and (outcome.get('ok')
                      or outcome.get('code') in {'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED', *REPLAY_BUDGET_CODES}))
        if normal_end and any((outcome.get(k) or {}).get('displayed') for k in ('interstitial', 'rewarded')):
            detail['verified_formats'] = [k for k in ('interstitial', 'rewarded') if (outcome.get(k) or {}).get('displayed')]
            required = [k for k in ('interstitial', 'rewarded') if outcome.get(k) and outcome[k].get('required', True)]
            detail['compatibility_success'] = bool(required and all((outcome.get(k) or {}).get('displayed') for k in required))
            outcome = dict(outcome, ok=False, code=VERIFIED,
                replay_environment='single_package_compatibility', normal_environment_verified=False,
                compatibility_success=detail['compatibility_success'],
                message=('兼容环境回放成功' if detail['compatibility_success'] else '兼容环境部分广告已展示，尚未全部通过')
                    + '；结束后恢复原隔离设置，原隔离环境尚未验证通过，保留参数供复检')
        elif outcome.get('code') not in {'REPLAY_CANCELLED', 'AGGREGATION_TYPE_CHANGED_DURING_REPLAY', 'REPLAY_CONFIGURATION_CHANGED'}:
            outcome = dict(outcome, ok=False, code=UNVERIFIED,
                message='单包兼容回放未确认展示，保留参数与原始错误待复检；'+str(outcome.get('message') or '')[:200])
    except Exception as exc:
        unresolved = record is None and Path(journal).exists()
        state('trial_failed' if record is not None else 'restore_failed' if unresolved else 'skipped', reason='preparation_failed')
        outcome = dict(result, code=RESTORE_FAILED if unresolved else result.get('code'),
                       message='单包兼容测试未完成：'+str(exc)[:200])
    finally:
        if record is not None and Path(journal).exists():
            try:
                state('restoring')
                _restore(adb, record, journal, runner)
                detail['restored'] = True
                state('restored', verified_formats=detail.get('verified_formats', []),
                      observed_formats=detail.get('observed_formats', []),
                      compatibility_success=detail.get('compatibility_success', False))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError):
                state('restore_failed')
                outcome = dict(outcome, ok=False, code=RESTORE_FAILED,
                    message='隔离设置恢复未确认，已保留恢复记录；停止队列并恢复设备后再继续')
        outcome = dict(outcome, admob_compatibility=detail, admob_environment=evidence)
        if detail['attempted']:
            outcome = dict(outcome, replay_environment='single_package_compatibility',
                           normal_environment_verified=False)
        _LOCK.release()
    return outcome
