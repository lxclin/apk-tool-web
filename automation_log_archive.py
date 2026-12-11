"""Bounded raw UID Logcat archives, independent of the filtered detector UI."""
from pathlib import Path
import atexit
import os
import re
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from uuid import uuid4
from recognition_rules import AUTODETECTOR_ROUND_START
from replay_reporting import DisplayObservations

MAX_RUN_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
RETENTION_DAYS = 14


def cleanup_archives(directory, *, now=None, max_total=MAX_TOTAL_BYTES):
    root = Path(directory)
    now = time.time() if now is None else now
    files = []
    for p in root.glob('*/*.logcat.log*'):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            st = p.stat()
            if now - st.st_mtime > RETENTION_DAYS * 86400:
                p.unlink()
            elif p.name.endswith('.logcat.log'):
                files.append((st.st_mtime, st.st_size, p))
        except OSError:
            continue
    total = sum(size for _, size, _ in files)
    for _, size, p in sorted(files):
        if total <= max_total:
            break
        try:
            p.unlink()
            total -= size
        except OSError:
            pass


class RawLogArchive:
    def __init__(self, adb, uid, report_path, package, *, max_bytes=MAX_RUN_BYTES,
                 device_serial=None, recovery_delays=(0.5, 1.0), start_at='1'):
        if not str(uid).isdigit() or int(uid) < 10000:
            raise ValueError('原始日志归档需要有效应用 UID')
        if device_serial is None:
            serial = subprocess.run([adb, 'get-serialno'], capture_output=True, text=True, timeout=3)
            device_serial = (serial.stdout or '').strip() if serial.returncode == 0 else ''
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', str(device_serial or '')) or device_serial in {'unknown', 'offline'}:
            raise ValueError('无法确认日志采集设备')
        self._adb = [adb, '-s', device_serial]
        self.package = package
        self.device_serial = device_serial
        lookup = subprocess.run([*self._adb, 'shell', 'pm', 'list', 'packages', '--uid', str(uid)], capture_output=True, text=True, timeout=3)
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', lookup.stdout or '', re.M)
        if lookup.returncode or [(p, u) for p, u in rows if not u or u == str(uid)] not in [[(package, '')], [(package, str(uid))]]:
            raise ValueError('日志归档 UID 未唯一对应目标包')
        report = Path(report_path).absolute()
        root = report.parent.parent.parent / 'automation_logs'
        cleanup_archives(root)
        folder = root / report.parent.name
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / (report.stem + '.logcat.log')
        self.partial = Path(str(self.path) + '.partial')
        self.limit = max_bytes
        self.bytes = 0
        self.status = 'recording'
        self.uid = str(uid)
        self._lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._events = deque(maxlen=32)
        self._stderr_tail = b''
        self._stderr_thread = None
        self.recovery_delays = tuple(recovery_delays)[:2]
        self.recovery_attempts = 0
        self.had_interruptions = False
        self.last_stream_reason = ''
        self.gaps = []
        self.last_data_at = None
        self.proc = None
        self._start_at = start_at
        self._lines = deque()
        self._prior_detector_lines = deque(maxlen=512)
        self._display_observations = DisplayObservations()
        self._tail_bytes = 0
        self._pending = b''
        self.stop_event = threading.Event()
        handle = self.partial.open('xb')
        try:
            self._spawn()
        except Exception:
            handle.close()
            self.partial.unlink(missing_ok=True)
            raise
        self.thread = threading.Thread(target=self._read, args=(handle,), daemon=True)
        atexit.register(self.stop)
        self.thread.start()

    @classmethod
    def for_manual_replay(cls, adb, uid, report_dir, package, *, device_serial):
        """Create a separate raw file without creating an automation verdict."""
        if not re.fullmatch(r'[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+', package):
            raise ValueError('无法确认手动回放包名')
        if (not re.fullmatch(r'[A-Za-z0-9_.:-]+', device_serial)
                or device_serial in {'unknown', 'offline'}):
            raise ValueError('无法确认手动回放设备')
        stamp = subprocess.run([adb, '-s', device_serial, 'shell', "date '+%m-%d %H:%M:%S.%N'"],
                               capture_output=True, text=True, timeout=3)
        match = re.fullmatch(r'(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\d*', (stamp.stdout or '').strip())
        if stamp.returncode or not match:
            raise ValueError('无法确认设备日志起始时间')
        now = datetime.now().astimezone()
        serial_label = device_serial.replace(':', '_')
        filename = f'{now:%H%M%S}_{package}_manual_{serial_label}_{uuid4().hex[:8]}.json'
        path = Path(report_dir) / f'{now:%Y-%m-%d}' / filename
        return cls(adb, uid, path, package, device_serial=device_serial, start_at=match[1])

    def _spawn(self):
        with self._proc_lock:
            if self.stop_event.is_set():
                return False
            # Recovery appends from near now; gaps remain explicit, no buffer clear.
            self._stderr_tail = b''
            self.proc = subprocess.Popen(
                [*self._adb, 'logcat', '--uid', self.uid, '-v', 'threadtime', '-T', self._start_at],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._start_at = '1'
            proc = self.proc
            self._stderr_thread = threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True)
            self._stderr_thread.start()
            return True

    def _drain_stderr(self, proc):
        if proc.stderr is None:
            return
        try:
            while True:
                chunk = os.read(proc.stderr.fileno(), 4096)
                if not chunk:
                    break
                with self._lock:
                    self._stderr_tail = (self._stderr_tail + chunk)[-4096:]
        except (OSError, ValueError):
            pass

    def _event(self, stage, **details):
        with self._lock:
            self._events.append({'stage': stage, 'details': {'at_unix': time.time(), **details}})

    def pop_events(self):
        with self._lock:
            events = list(self._events)
            self._events.clear()
            return events

    def _close_process(self):
        self._terminate()
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.5)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()

    def _recover(self):
        self.had_interruptions = True
        self._close_process()
        error = self._stderr_tail.decode('utf-8', errors='replace').lower()
        reason = ('ADB_DEVICE_OFFLINE' if 'offline' in error else
                  'ADB_DEVICE_UNAUTHORIZED' if 'unauthorized' in error else 'ADB_STREAM_EOF')
        self.last_stream_reason = reason
        gap = {'started_at_unix': time.time(), 'reason': reason, 'exit_code': self.proc.returncode}
        self.gaps.append(gap)
        self._event('raw_log_stream_ended', reason=reason, exit_code=self.proc.returncode)
        deadline = time.monotonic() + 10
        self.status = 'recovering'
        while self.recovery_attempts < len(self.recovery_delays) and not self.stop_event.is_set():
            delay = max(0, min(1, self.recovery_delays[self.recovery_attempts]))
            self.recovery_attempts += 1
            if self.stop_event.wait(delay):
                break
            try:
                def query(args):
                    if self.stop_event.is_set():
                        raise ValueError('capture stopped')
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('recovery deadline')
                    return subprocess.run([*self._adb, *args], capture_output=True, text=True, timeout=min(2, remaining))
                state = query(['get-state'])
                if state.returncode or (state.stdout or '').strip() != 'device':
                    self.last_stream_reason = 'ADB_DEVICE_NOT_AVAILABLE'
                    self._event('raw_log_recovery_failed', attempt=self.recovery_attempts, reason=self.last_stream_reason)
                    continue
                lookup = query(['shell', 'pm', 'list', 'packages', '--uid', self.uid])
                rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', lookup.stdout or '', re.M)
                if lookup.returncode:
                    self.last_stream_reason = 'ADB_UID_LOOKUP_FAILED'
                    self._event('raw_log_recovery_failed', attempt=self.recovery_attempts, reason=self.last_stream_reason)
                    continue
                if [(p, u) for p, u in rows if not u or u == self.uid] not in [[(self.package, '')], [(self.package, self.uid)]]:
                    self.last_stream_reason = 'PACKAGE_UID_CHANGED'
                    self._event('raw_log_recovery_failed', attempt=self.recovery_attempts, reason=self.last_stream_reason)
                    break
                if not self._spawn():
                    break
                gap['recovered_at_unix'] = time.time()
                gap['gap_seconds'] = round(gap['recovered_at_unix'] - gap['started_at_unix'], 3)
                self._event('raw_log_stream_recovered', attempt=self.recovery_attempts, gap_seconds=gap['gap_seconds'])
                self.status = 'recording'
                self._pending = b''
                return True
            except (OSError, ValueError, subprocess.SubprocessError):
                if self.stop_event.is_set():
                    break
                self.last_stream_reason = 'ADB_RECOVERY_QUERY_FAILED'
                self._event('raw_log_recovery_failed', attempt=self.recovery_attempts, reason=self.last_stream_reason)
        self.status = 'stopped' if self.stop_event.is_set() else 'stream_ended'
        gap['final_reason'] = self.last_stream_reason
        return False

    def _read(self, handle):
        try:
            with handle:
                # On stop, terminate the producer and drain bytes still queued
                # in its pipe so the final ad callback reaches the file.
                while True:
                    chunk = os.read(self.proc.stdout.fileno(), 65536)
                    if not chunk:
                        if self.stop_event.is_set():
                            self.status = 'stopped'
                            break
                        if self._recover():
                            continue
                        break
                    self.last_data_at = time.time()
                    with self._lock:
                        self._pending += chunk
                        parts = self._pending.split(b'\n')
                        self._pending = parts.pop()[-65536:]
                        for part in parts:
                            line = part[-16384:].decode('utf-8', errors='replace')
                            self._display_observations.feed(line)
                            self._lines.append(line)
                            self._tail_bytes += len(line)
                        while self._tail_bytes > 4 * 1024 * 1024:
                            self._tail_bytes -= len(self._lines.popleft())
                    remaining = self.limit - self.bytes
                    handle.write(chunk[:remaining])
                    handle.flush()
                    self.bytes += min(len(chunk), remaining)
                    if self.bytes >= self.limit:
                        self.status = 'size_limit_reached'
                        break
        except (OSError, ValueError):
            self.status = 'stopped' if self.stop_event.is_set() else 'write_failed'
            if not self.stop_event.is_set():
                self.last_stream_reason = 'ARCHIVE_IO_ERROR'
                self._event('raw_log_archive_error', reason=self.last_stream_reason)
        finally:
            self._close_process()
            if self.status == 'recording':
                self.status = 'stopped'
            try:
                self.partial.replace(self.path)
                cleanup_archives(self.path.parent.parent)
            except OSError:
                self.status = 'finalize_failed'

    def _terminate(self):
        try:
            with self._proc_lock:
                proc = self.proc
            if proc is not None and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def stop(self):
        atexit.unregister(self.stop)
        self.stop_event.set()
        self._terminate()
        self.thread.join(timeout=3)
        return self.snapshot()

    def snapshot(self):
        return {'path': str(self.path if self.path.exists() else self.partial),
                'uid': self.uid, 'bytes': self.bytes, 'status': self.status,
                'device_serial': self.device_serial, 'had_interruptions': self.had_interruptions,
                'recovery_attempts': self.recovery_attempts, 'max_recovery_attempts': len(self.recovery_delays),
                'last_stream_reason': self.last_stream_reason, 'last_data_at_unix': self.last_data_at,
                'gaps': [dict(gap) for gap in self.gaps],
                'max_bytes': self.limit, 'retention_days': RETENTION_DAYS,
                'scope': 'target UID raw Logcat; starts at detection/replay preparation'}

    def reset_detection_window(self):
        with self._lock:
            # Keep a bounded comparison baseline, separate from normal parsing.
            # It cannot become current fields without live revalidation.
            if not hasattr(self, '_prior_detector_lines'):
                self._prior_detector_lines = deque(maxlen=512)
            self._prior_detector_lines.extend(line for line in self._lines
                                              if 'ZGSDK.AutoDetector:' in line)
            self._lines.clear()
            self._tail_bytes = 0
            self._pending = b''

    def reconciliation_lines(self):
        """Previous detector evidence plus current raw lines, for final checks only."""
        with self._lock:
            return list(getattr(self, '_prior_detector_lines', ())) + list(self._lines)

    def detection_lines(self):
        with self._lock:
            lines = list(self._lines)
        # Do not serve trailing callbacks from a previous process while a
        # restarted detector has not begun its own round yet.
        start = next((i for i, line in enumerate(lines) if AUTODETECTOR_ROUND_START.search(line)), None)
        return lines[start:] if start is not None else []

    def display_observations(self):
        """Frozen evidence, retained across detector-window resets for this task."""
        with self._lock:
            return self._display_observations.snapshot()

    def replay_lines(self):
        """Bounded tail including callbacks even if no detector footer exists."""
        with self._lock:
            return list(self._lines)
