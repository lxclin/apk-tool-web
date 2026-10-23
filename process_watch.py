"""Read-only, device-bound lifecycle monitoring for tool-owned workflows."""
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import json
import os
import re
import subprocess
import threading
import time
import uuid

PACKAGE = re.compile(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+')
SERIAL = re.compile(r'[A-Za-z0-9_.:-]+')


class ProcessWatch:
    def __init__(self, adb, directory, *, interval=15, runner=subprocess.run,
                 clock=time.monotonic, on_status=None, on_alert=None):
        self.adb, self.directory = adb, Path(directory)
        self.interval = max(1, interval)
        self.runner, self.clock = runner, clock
        self.on_status, self.on_alert = on_status, on_alert
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.entries = OrderedDict()
        self.thread = None
        self.session = uuid.uuid4().hex[:10]
        self.device_errors = {}
        self.disk_error_reported = False
        self._last_status = None

    def resolve_serial(self):
        """Only a uniquely selected device may receive lifecycle attribution."""
        try:
            r = self.runner([self.adb, 'get-serialno'], capture_output=True, text=True, timeout=1.2)
            serial = (r.stdout or '').strip()
            if r.returncode == 0 and SERIAL.fullmatch(serial) and serial not in {'unknown', 'offline'}:
                return serial
        except (OSError, subprocess.SubprocessError):
            pass
        self._callback(self.on_status, '进程监控：设备未确认，暂不记录本轮')
        return ''

    @staticmethod
    def _callback(callback, value):
        if callback:
            try:
                callback(value)
            except Exception:
                pass

    def _write(self, event):
        """Bound each daily journal to two 5 MiB files; retain 14 days."""
        try:
            now = datetime.now().astimezone()
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f'process-watch-{now:%Y-%m-%d}.jsonl'
            line = json.dumps({'at': now.isoformat(timespec='seconds'), 'session': self.session, **event}, ensure_ascii=False) + '\n'
            if path.exists() and path.stat().st_size + len(line.encode()) > 5 * 1024 * 1024:
                old = path.with_suffix('.previous.jsonl')
                os.replace(path, old)
            with path.open('a', encoding='utf-8') as f:
                f.write(line)
            cutoff = time.time() - 14 * 86400
            for old in self.directory.glob('process-watch-*.jsonl'):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
        except OSError:
            if not self.disk_error_reported:
                self.disk_error_reported = True
                self._callback(self.on_alert, '进程监控：本地记录写入失败，适配继续')

    def begin(self, package, *, source, report='', serial=None, start_thread=True):
        if not PACKAGE.fullmatch(str(package or '')):
            return None
        serial = serial or self.resolve_serial()
        if not SERIAL.fullmatch(str(serial or '')) or serial in {'unknown', 'offline'}:
            return None
        with self.lock:
            key = (serial, package)
            prior = self.entries.pop(key, {})
            entry = {'serial': serial, 'package': package, 'source': source, 'report': report,
                     'token': uuid.uuid4().hex[:12], 'revision': prior.get('revision', 0) + 1,
                     'phase': 'active', 'cleanup': None, 'completed_at': None,
                     'pids': [], 'presence_streak': 0, 'anomaly': '', 'observed': False,
                     'launch_requests': 0, 'cleanup_attempts': 0}
            self.entries[key] = entry
            # Keep active work. Completed entries are bounded in memory.
            while len(self.entries) > 512:
                victim = next((k for k, e in self.entries.items() if e['phase'] != 'active'), None)
                if victim is None:
                    del self.entries[key]
                    self._callback(self.on_alert, '进程监控：跟踪容量已满，本轮未加入')
                    return None
                del self.entries[victim]
            self._write({'event': 'workflow_begin', **deepcopy(entry)})
            context = {'serial': serial, 'package': package, 'token': entry['token']}
            if start_thread and (self.thread is None or not self.thread.is_alive()) and not self.stop_event.is_set():
                self.thread = threading.Thread(target=self._loop, daemon=True, name='process-watch')
                self.thread.start()
            return context

    def note(self, context, event, **details):
        if not context:
            return
        with self.lock:
            entry = self.entries.get((context['serial'], context['package']))
            if entry is None or entry['token'] != context['token']:
                return
            entry['revision'] += 1
            if event == 'launch_requested':
                entry.update(phase='active', cleanup=None, completed_at=None,
                             presence_streak=0, anomaly='')
                entry['launch_requests'] += 1
            elif event == 'workflow_finished':
                entry.update(phase='completed', completed_at=self.clock())
            elif event == 'cleanup_result':
                entry.update(phase='completed', cleanup=bool(details.get('verified')),
                             completed_at=self.clock(), presence_streak=0, anomaly='')
                entry['cleanup_attempts'] += 1
                if details.get('verified'):
                    entry['pids'] = []
            self._write({'event': event, 'serial': entry['serial'], 'package': entry['package'],
                         'source': entry['source'], 'report': entry['report'], **details})

    def poll_once(self):
        with self.lock:
            captured = deepcopy(list(self.entries.values()))
        for serial in sorted({e['serial'] for e in captured}):
            try:
                r = self.runner([self.adb, '-s', serial, 'shell', 'ps', '-A', '-o', 'PID,NAME'],
                                capture_output=True, text=True, timeout=3)
                if r.returncode or not re.search(r'\bPID\s+NAME\b', r.stdout or ''):
                    raise ValueError('process list unavailable')
                processes = []
                for line in r.stdout.splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[0].isdigit():
                        processes.append((int(parts[0]), parts[1]))
                if not processes:
                    raise ValueError('empty process table is not exit evidence')
            except (OSError, ValueError, subprocess.SubprocessError):
                with self.lock:
                    if not self.device_errors.get(serial):
                        self._write({'event': 'device_unavailable', 'serial': serial})
                    self.device_errors[serial] = True
                continue
            with self.lock:
                if self.device_errors.pop(serial, None):
                    self._write({'event': 'device_recovered', 'serial': serial})
                for old in (e for e in captured if e['serial'] == serial):
                    entry = self.entries.get((serial, old['package']))
                    # Ignore a sample acquired while a launch/cleanup was occurring.
                    if entry is None or entry['revision'] != old['revision'] or entry['token'] != old['token']:
                        continue
                    package = entry['package']
                    pids = sorted({pid for pid, name in processes if name == package or name.startswith(package + ':')})
                    previous_pids = entry['pids']
                    if not entry['observed'] or pids != previous_pids:
                        self._write({'event': 'process_observed', 'serial': serial, 'package': package,
                                     'phase': entry['phase'], 'pids': pids, 'report': entry['report']})
                    entry.update(pids=pids, observed=True,
                                 observed_at=datetime.now().astimezone().isoformat(timespec='seconds'))
                    if entry['phase'] == 'completed' and self.clock() - entry['completed_at'] >= 10:
                        entry['presence_streak'] = entry['presence_streak'] + 1 if pids else 0
                        issue = ('reappeared_after_cleanup' if entry['cleanup'] is True else
                                 'still_running_after_cleanup' if entry['cleanup'] is False else
                                 'running_after_stage_end') if entry['presence_streak'] >= 2 else ''
                        if issue != entry['anomaly']:
                            if issue:
                                self._write({'event': issue, 'serial': serial, 'package': package,
                                             'pids': pids, 'report': entry['report'], 'source': entry['source']})
                                label = {'reappeared_after_cleanup': '确认关闭后又出现进程，启动来源待核查',
                                         'still_running_after_cleanup': '清理未确认后仍有进程',
                                         'running_after_stage_end': '阶段结束后仍有进程，关闭未获确认'}[issue]
                                self._callback(self.on_alert, f'进程监控：{package}（{serial}）{label}')
                            elif entry['anomaly'] and not pids:
                                self._write({'event': 'anomaly_cleared', 'serial': serial, 'package': package})
                            entry['anomaly'] = issue
        self._publish_status()

    def snapshot(self):
        with self.lock:
            return {'updated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                    'entries': deepcopy(list(self.entries.values())),
                    'unavailable_devices': sorted(self.device_errors)}

    def _publish_status(self):
        snap = self.snapshot()
        states = snap['entries']
        available = [e for e in states if e['serial'] not in snap['unavailable_devices']]
        text = (f"进程监控：跟踪 {len(states)} 个包｜进行中 {sum(e['phase'] == 'active' for e in states)}"
                f"｜已结束无进程 {sum(e['phase'] == 'completed' and e['observed'] and not e['pids'] for e in available)}"
                f"｜结束后仍运行 {sum(bool(e['anomaly']) for e in available)}"
                f"｜设备不可读 {len(snap['unavailable_devices'])}")
        if text != self._last_status:
            self._last_status = text
            self._callback(self.on_status, text)
        try:
            with self.lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                path = self.directory / f'latest-{self.session}.json'
                tmp = path.with_suffix('.tmp')
                tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding='utf-8')
                os.replace(tmp, path)
                cutoff = time.time() - 14 * 86400
                for old in self.directory.glob('latest-*.json'):
                    if old.stat().st_mtime < cutoff:
                        old.unlink()
        except OSError:
            pass

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception:
                # Monitoring must never abort the adaptation worker.
                self._callback(self.on_status, '进程监控：读取异常，稍后重试')
            if self.stop_event.wait(self.interval):
                break

    def stop(self):
        self.stop_event.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=0.1)
