"""Bounded local audit of tool-issued app lifecycle commands; never log raw argv.

A successful command records an issued operation, not a crash diagnosis or proof
that no other actor could have stopped the app at the same instant.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
import warnings
from app_paths import app_data_dir

ROOT = app_data_dir() / 'device_operation_history'
_CONTEXT = ContextVar('apk_operation_context', default={})
_LOCK = threading.RLock()
PACKAGE = re.compile(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+')
SERIAL = re.compile(r'[A-Za-z0-9_.:-]+')
LABELS = {'force_stop': '强制停止应用', 'clear_data': '清除应用数据', 'launch': '启动应用'}
MAX_BYTES = 2 * 1024 * 1024


@contextmanager
def operation_context(source, reason='', report=''):
    token = _CONTEXT.set({'source': str(source)[:120], 'reason': str(reason)[:160],
                          'report': str(report)[:256]})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def _caller_path():
    frames = []
    frame = sys._getframe(1)
    while frame and len(frames) < 6:
        module = frame.f_globals.get('__name__', '')
        if module != __name__ and module in {'gui', 'adb_pusher', 'ad_replay', 'automation_adaptation', 'adb_proxy', 'server'}:
            frames.append(module + '.' + frame.f_code.co_name)
        frame = frame.f_back
    return frames


def _direct(command):
    """Return one exact supported ADB lifecycle action, without arbitrary shell parsing."""
    if not command or Path(str(command[0])).name != 'adb':
        return None
    args = list(command[1:]); serial = ''
    if len(args) >= 2 and args[0] == '-s':
        serial, args = args[1], args[2:]
    if not args or args.pop(0) != 'shell':
        return None
    action = package = ''
    if len(args) == 3 and args[:2] == ['am', 'force-stop']:
        action, package = 'force_stop', args[2]
    elif len(args) == 3 and args[:2] == ['pm', 'clear']:
        action, package = 'clear_data', args[2]
    elif args[:1] == ['monkey'] and '-p' in args:
        at = args.index('-p') + 1
        if at < len(args): action, package = 'launch', args[at]
    elif args[:2] == ['am', 'start'] and '-n' in args:
        at = args.index('-n') + 1
        if at < len(args): action, package = 'launch', args[at].split('/')[0]
    if not action or not PACKAGE.fullmatch(str(package)):
        return None
    if serial and (not SERIAL.fullmatch(serial) or serial in {'unknown', 'offline'}):
        return None
    return {'action': action, 'package': package, 'serial': serial}


def actions_for(command):
    direct = _direct(command)
    if direct:
        return [direct]
    # Legacy data-clear builders use two ADB commands joined by &&. Only this
    # exact pair is audited; no raw script or quoted secret is ever persisted.
    if len(command) == 3 and command[:2] == ['sh', '-c']:
        try:
            tokens = shlex.split(command[2])
            at = tokens.index('&&')
            a, b = _direct(tokens[:at]), _direct(tokens[at+1:])
            if (a and b and a['action'] == 'force_stop' and b['action'] == 'clear_data'
                    and a['package'] == b['package'] and a['serial'] == b['serial']):
                return [a, b]
        except (ValueError, TypeError):
            pass
    return []


def _append(directory, record):
    """Per-host-process file, one atomic append; two bounded files and 14 days."""
    try:
        with _LOCK:
            directory = Path(directory); directory.mkdir(parents=True, exist_ok=True)
            path = directory / f'operations-{datetime.now():%Y-%m-%d}-{os.getpid()}.jsonl'
            data = (json.dumps(record, ensure_ascii=False, separators=(',', ':'))+'\n').encode()
            if path.exists() and path.stat().st_size + len(data) > MAX_BYTES:
                os.replace(path, path.with_suffix('.previous.jsonl'))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            cutoff = time.time() - 14*86400
            for old in directory.glob('operations-*.jsonl'):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
        return True
    except OSError:
        return False


class CommandAudit:
    """Capture on the calling thread, finish after actual command completion."""
    def __init__(self, command, *, serial='', directory=None, resolver=None, source='', reason=''):
        self.command = list(command)
        self.actions = actions_for(self.command)
        self.directory = Path(directory) if directory is not None else ROOT
        self.rows = []
        self.finished = False
        self.audit_ok = True
        if not self.actions:
            return
        context = _CONTEXT.get()
        from recognition_rules import RULESET_VERSION
        callers = _caller_path()
        generic = {'_run_adb', 'run_stream', '_run_command', '_automation_run_command_sync', '_run'}
        owner = next((c for c in callers if c.rsplit('.', 1)[-1] not in generic), '')
        source = context.get('source') or source or owner or 'tool.unspecified'
        reason = context.get('reason') or reason
        selected = self.actions[0]['serial'] or serial
        if not selected and resolver:
            try:
                selected = resolver(self.command if _direct(self.command) else shlex.split(self.command[2]))
            except (OSError, ValueError, subprocess.SubprocessError):
                selected = ''
        if not SERIAL.fullmatch(str(selected or '')) or selected in {'unknown', 'offline'}:
            selected = ''
        # Pin an otherwise default-device command to the device just resolved.
        # Never rewrite an existing explicit selector or an arbitrary script.
        if selected and not self.actions[0]['serial']:
            if _direct(self.command):
                self.command[1:1] = ['-s', selected]
            else:
                parts = shlex.split(self.command[2]); at = parts.index('&&')
                first, second = parts[:at], parts[at+1:]
                first[1:1] = ['-s', selected]; second[1:1] = ['-s', selected]
                self.command[2] = shlex.join(first)+' && '+shlex.join(second)
        batch = uuid.uuid4().hex
        for action in self.actions:
            row = {'id': uuid.uuid4().hex, 'batch': batch, 'event':'requested',
                   'at_unix':time.time(), 'host_pid':os.getpid(), 'thread':threading.current_thread().name[:80],
                   'loaded_rules_version':RULESET_VERSION,
                   'serial':action['serial'] or selected, 'package':action['package'], 'action':action['action'],
                   'source':source, 'reason':reason or LABELS[action['action']], 'call_path':callers,
                   'command_scope':'compound' if len(self.actions)>1 else 'single'}
            if context.get('report'): row['report'] = context['report']
            self.rows.append(row)
            if not _append(self.directory, row): self.audit_ok = False

    def finish(self, returncode=None, *, host_command_pid=None, error_type=''):
        if self.finished:
            return
        self.finished = True
        for row in self.rows:
            saved = _append(self.directory, dict(row, event='finished', ended_at_unix=time.time(),
                returncode=returncode if isinstance(returncode, int) else None,
                host_command_pid=host_command_pid if isinstance(host_command_pid, int) else None,
                error_type=error_type[:80], effect_verified=False))
            if not saved: self.audit_ok = False
        if not self.audit_ok:
            try:
                warnings.warn('设备操作审计未保存完整，不改变原命令结果；操作来源可能无法追溯', RuntimeWarning)
            except Exception:
                pass  # Even warning-as-error policies cannot abort device cleanup.


def resolve_command_serial(command, runner):
    """Only an audited mutation requests this single bounded identity query."""
    if not command or Path(str(command[0])).name != 'adb': return ''
    r = runner([command[0], 'get-serialno'], capture_output=True, text=True, timeout=0.8)
    return str(r.stdout or '').strip() if r.returncode == 0 else ''


def run_audited(command, *, runner=None, serial='', source='', reason='', **kwargs):
    runner = runner or subprocess.run
    audit = CommandAudit(command, serial=serial, source=source, reason=reason,
                         resolver=lambda cmd: resolve_command_serial(cmd, runner))
    try:
        result = runner(audit.command, **kwargs)
    except BaseException as exc:
        audit.finish(error_type=type(exc).__name__)
        raise
    audit.finish(result.returncode)
    return result


def recent_stop_match(package, serial, at_unix, *, not_before, directory=None):
    """Time association only, scoped to device/package/current attempt, not identity proof."""
    if not PACKAGE.fullmatch(str(package or '')) or not SERIAL.fullmatch(str(serial or '')):
        return None
    rows = []
    try:
        files = sorted((Path(directory) if directory is not None else ROOT).glob('operations-*.jsonl'),
                       key=lambda p:p.stat().st_mtime, reverse=True)[:32]
        for path in files:
            if path.stat().st_size > MAX_BYTES: continue
            for line in path.read_text(encoding='utf-8').splitlines():
                try: row = json.loads(line)
                except ValueError: continue
                if not isinstance(row, dict): continue
                if (row.get('package') == package and row.get('serial') == serial
                        and row.get('event') == 'finished' and row.get('returncode') == 0
                        and row.get('command_scope') in {'single', 'compound'}
                        and not_before <= row.get('at_unix', -1) <= at_unix
                        and at_unix <= row.get('ended_at_unix', -1)+2
                        and at_unix-row['at_unix'] <= 15):
                    rows.append(row)
    except (OSError, TypeError, ValueError):
        return None
    stops = [r for r in rows if r.get('action') in {'force_stop','clear_data'}]
    # The exact force-stop && clear-data pair is one operator intent. A
    # successful compound shell exit confirms both commands returned zero;
    # partial/failed compounds above never establish this association.
    groups = {r.get('batch') or r['id'] for r in stops}
    if len(groups) != 1:
        return None
    row = min(stops, key=lambda r:(r.get('action') != 'force_stop', r['at_unix']))
    if any(r.get('action') == 'launch' and r['at_unix'] >= row['at_unix'] for r in rows):
        return None
    return {k:row[k] for k in ('id','source','reason','at_unix','ended_at_unix','action')} | {'association':'time_window_only'}
