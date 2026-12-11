from pathlib import Path
from types import SimpleNamespace
import os
import subprocess
import sys
import time
from threading import Lock
from unittest.mock import Mock, patch
import pytest
from automation_log_archive import RawLogArchive, cleanup_archives


@pytest.mark.parametrize('marker', ['开始聚合平台检测', '开始自动化聚合平台检测'])
def test_archive_exposes_both_detector_round_markers(marker):
    start = f'12-02 17:11:28.972 4995 5983 I [ZG:I] : ZGSDK.AutoDetector: {marker}...'
    tail = '12-02 17:12:58.889 4995 5216 I [ZG:I] : ZGSDK.AutoDetector: 日志分析:'
    archive = SimpleNamespace(_lock=Lock(), _lines=['previous process callback', start, tail])
    assert RawLogArchive.detection_lines(archive) == [start, tail]


def test_save_current_automation_log_as_utf8(tmp_path):
    from gui import APKToolApp

    destination = tmp_path / '适配日志.txt'
    log = '[10:00:00] 广告回放待验证\n'
    app = SimpleNamespace(
        automation_log_text=Mock(get=Mock(return_value=log)),
        root=Mock(), status_label=Mock(),
    )
    with patch('gui.filedialog.asksaveasfilename', return_value=str(destination)):
        APKToolApp._automation_save_current_log(app)

    app.automation_log_text.get.assert_called_once_with('1.0', 'end-1c')
    assert destination.read_bytes() == log.encode('utf-8')
    assert str(destination) in app.status_label.config.call_args.kwargs['text']


def test_open_automation_log_directory_uses_report_store_parent(tmp_path):
    from gui import APKToolApp

    report_dir = tmp_path / 'Application Support' / 'APK Tool' / 'automation_reports'
    archive_dir = report_dir.with_name('automation_logs')
    with patch('gui.AUTOMATION_REPORT_DIR', str(report_dir)), \
            patch('gui.sys.platform', 'darwin'), patch('gui.subprocess.Popen') as open_folder:
        APKToolApp._automation_open_log_directory(SimpleNamespace(root=Mock()))

    assert archive_dir.is_dir()
    open_folder.assert_called_once_with(['open', str(archive_dir)])


def test_raw_capture_bounded_and_associated_with_report(tmp_path):
    report = tmp_path / 'automation_reports' / '2026-10-15' / '101010_com.demo_abc.json'
    report.parent.mkdir(parents=True)
    real_popen = subprocess.Popen
    commands = []
    def child(args, **kwargs):
        commands.append(args)
        return real_popen([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(b"raw\\n"*100);sys.stdout.flush()'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    with patch('automation_log_archive.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360\n')), patch('automation_log_archive.subprocess.Popen', side_effect=child):
        rec = RawLogArchive('adb', '10360', report, 'com.demo', max_bytes=100, device_serial='test-device')
        rec.thread.join(timeout=3)
        result = rec.stop()
    assert result['status'] == 'size_limit_reached'
    assert Path(result['path']).read_bytes() == (b'raw\n' * 25)
    assert result['bytes'] == 100
    assert Path(result['path']).parent == tmp_path / 'automation_logs' / '2026-10-15'
    assert commands == [['adb', '-s', 'test-device', 'logcat', '--uid', '10360', '-v', 'threadtime', '-T', '1']]
    assert '-c' not in commands[0]


def test_manual_runs_keep_requests_failures_and_displays_in_separate_files(tmp_path):
    real_popen = subprocess.Popen
    commands = []
    bodies = []
    for pid in ('1234', '4321'):
        lines = [f'12-10 16:36:08.353 {pid} 100 D [ZG:D] : ZGSDK.mediationEvent: '
                 f'mediation_call_status extra = {{"adType":"{kind}","status":"{status}"}}\n'
                 for kind in ('interstitial', 'reward')
                 for status in ('load_start', 'load_failed', 'display_success')]
        bodies.append(''.join(lines).encode())

    def query(args, **kwargs):
        stdout = ('12-10 16:36:08.352502001\n' if args[4].startswith('date')
                  else 'package:com.demo uid:10360\n')
        return SimpleNamespace(returncode=0, stdout=stdout)

    def child(args, **kwargs):
        payload = bodies[len(commands)]
        commands.append(args)
        return real_popen([sys.executable, '-c', 'import sys,time; '
                           f'sys.stdout.buffer.write({payload!r});sys.stdout.flush();time.sleep(30)'],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    paths = []
    with patch('automation_log_archive.subprocess.run', side_effect=query), \
            patch('automation_log_archive.subprocess.Popen', side_effect=child):
        for payload in bodies:
            rec = RawLogArchive.for_manual_replay(
                'adb', '10360', tmp_path/'automation_reports', 'com.demo', device_serial='g99')
            try:
                wait_for(lambda: rec.bytes == len(payload))
            finally:
                result = rec.stop()
            path = Path(result['path'])
            assert path.read_bytes() == payload
            assert path.parent.parent == tmp_path/'automation_logs'
            assert '_manual_g99_' in path.name
            paths.append(path)
    assert paths[0] != paths[1]
    assert all(command[-2:] == ['-T', '12-10 16:36:08.352'] and '-c' not in command
               for command in commands)


@pytest.mark.parametrize('output', ['package:com.demo uid:10360\npackage:com.other uid:10360\n', 'package:com.other uid:10360\n', ''])
def test_shared_or_wrong_uid_does_not_start_capture(tmp_path, output):
    with patch('automation_log_archive.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=output)), patch('automation_log_archive.subprocess.Popen') as start:
        with pytest.raises(ValueError):
            RawLogArchive('adb', '10360', tmp_path/'reports'/'date'/'report.json', 'com.demo', device_serial='test-device')
        start.assert_not_called()


def test_cleanup_retention_capacity_and_active_files(tmp_path):
    folder = tmp_path/'2026-10-15'
    folder.mkdir()
    for name, age in [('old.logcat.log', 15*86400), ('first.logcat.log', 10), ('second.logcat.log', 5), ('running.logcat.log.partial', 1), ('unrelated.txt', 15*86400)]:
        p = folder/name
        p.write_bytes(b'x'*10)
        os.utime(p, (2000000-age, 2000000-age))
    cleanup_archives(tmp_path, now=2000000, max_total=10)
    assert not (folder/'old.logcat.log').exists()
    assert not (folder/'first.logcat.log').exists()
    assert (folder/'second.logcat.log').exists()
    assert (folder/'running.logcat.log.partial').exists()
    assert (folder/'unrelated.txt').exists()


def test_stop_terminates_idle_process_and_finalizes_file(tmp_path):
    real_popen = subprocess.Popen
    with patch('automation_log_archive.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360')), patch('automation_log_archive.subprocess.Popen', side_effect=lambda *a, **k: real_popen([sys.executable, '-c', 'import time;time.sleep(30)'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)):
        rec = RawLogArchive('adb', '10360', tmp_path/'automation_reports'/'2026-10-15'/'report.json', 'com.demo', device_serial='test-device')
        result = rec.stop()
    assert rec.proc.poll() is not None
    assert not rec.thread.is_alive()
    assert Path(result['path']).exists()
    assert result['status'] == 'stopped'


def test_gui_archive_failure_is_reported_without_failing_adaptation():
    from gui import APKToolApp
    app = SimpleNamespace(_automation_report_path='/tmp/report.json', _automation_raw_log_archive=None,
                          _automation_current_package_name=lambda: 'com.demo',
                          _automation_report_event=Mock(), _safe_after=Mock(), _automation_log=Mock())
    with patch('gui.RawLogArchive', side_effect=OSError('disk unavailable')):
        APKToolApp._automation_start_log_archive(app, '10360')
    assert app._automation_report_event.call_args.args[0] == 'raw_log_archive_failed'


def test_gui_stops_recorder_and_records_archive_metadata():
    from gui import APKToolApp
    recorder = Mock()
    recorder.stop.return_value = {'path':'/tmp/raw.logcat.log','status':'stopped','bytes':42}
    app = SimpleNamespace(_automation_raw_log_archive=recorder, _automation_report_event=Mock())
    APKToolApp._automation_stop_log_archive(app)
    recorder.stop.assert_called_once()
    assert app._automation_raw_log_archive is None
    assert app._automation_report_event.call_args.kwargs['details']['bytes'] == 42


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert predicate()


def test_stream_recovery_appends_same_device_and_marks_gap(tmp_path):
    real_popen = subprocess.Popen
    children, commands = [], []
    def child(args, **kwargs):
        commands.append(args)
        code = ('import sys;print("before",flush=True);sys.stderr.write("device offline\\n");sys.exit(7)'
                if not children else 'import time;print("after",flush=True);time.sleep(30)')
        p = real_popen([sys.executable, '-c', code], **kwargs)
        children.append(p)
        return p
    def query(args, **kwargs):
        assert args[:3] == ['adb', '-s', 'test-device']
        return SimpleNamespace(returncode=0, stdout='device\n' if args[-1] == 'get-state' else 'package:com.demo uid:10360\n')
    with patch('automation_log_archive.subprocess.run', side_effect=query), patch('automation_log_archive.subprocess.Popen', side_effect=child):
        rec = RawLogArchive('adb', '10360', tmp_path/'automation_reports'/'day'/'run.json', 'com.demo',
                            device_serial='test-device', recovery_delays=(0, 0))
        try:
            wait_for(lambda: rec.bytes >= len(b'before\nafter\n'))
        finally:
            result = rec.stop()
    assert Path(result['path']).read_bytes() == b'before\nafter\n'
    assert result['had_interruptions'] and result['recovery_attempts'] == 1
    assert result['gaps'][0]['reason'] == 'ADB_DEVICE_OFFLINE'
    assert 'recovered_at_unix' in result['gaps'][0]
    assert len(commands) == 2 and commands[0] == commands[1]
    assert all('-c' not in args for args in commands)
    assert [e['stage'] for e in rec.pop_events()] == ['raw_log_stream_ended', 'raw_log_stream_recovered']
    assert all(p.poll() is not None for p in children)


@pytest.mark.parametrize('changed_uid', [False, True])
def test_recovery_is_limited_and_never_follows_changed_uid(tmp_path, changed_uid):
    real_popen = subprocess.Popen
    lookups = []
    commands = []
    def query(args, **kwargs):
        if args[-1] == 'get-state':
            return SimpleNamespace(returncode=0, stdout='device' if changed_uid else 'offline')
        lookups.append(args)
        return SimpleNamespace(returncode=0, stdout='package:com.other uid:10360' if changed_uid and len(lookups) > 1 else 'package:com.demo uid:10360')
    def child(args, **kwargs):
        commands.append(args)
        return real_popen([sys.executable, '-c', 'print("one")'], **kwargs)
    with patch('automation_log_archive.subprocess.run', side_effect=query), patch('automation_log_archive.subprocess.Popen', side_effect=child):
        rec = RawLogArchive('adb', '10360', tmp_path/'automation_reports'/'day'/'run.json', 'com.demo',
                            device_serial='test-device', recovery_delays=(0, 0))
        rec.thread.join(timeout=3)
        result = rec.stop()
    assert result['status'] == 'stream_ended'
    assert result['recovery_attempts'] == (1 if changed_uid else 2)
    assert result['last_stream_reason'] == ('PACKAGE_UID_CHANGED' if changed_uid else 'ADB_DEVICE_NOT_AVAILABLE')
    assert len(commands) == 1


def test_stop_during_recovery_cancels_respawn(tmp_path):
    real_popen = subprocess.Popen
    with patch('automation_log_archive.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360')), \
         patch('automation_log_archive.subprocess.Popen', side_effect=lambda *args, **kwargs: real_popen([sys.executable, '-c', 'pass'], **kwargs)) as start:
        rec = RawLogArchive('adb', '10360', tmp_path/'automation_reports'/'day'/'run.json', 'com.demo',
                            device_serial='test-device', recovery_delays=(1, 1))
        wait_for(lambda: rec.status == 'recovering')
        result = rec.stop()
    assert start.call_count == 1
    assert result['status'] == 'stopped'
    assert not rec.thread.is_alive()


def test_stderr_is_drained_without_blocking_and_is_bounded(tmp_path):
    real_popen = subprocess.Popen
    code = 'import sys,time;sys.stderr.buffer.write(b"x"*200000);sys.stderr.flush();print("ok",flush=True);time.sleep(30)'
    with patch('automation_log_archive.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360')), \
         patch('automation_log_archive.subprocess.Popen', side_effect=lambda *args, **kwargs: real_popen([sys.executable, '-c', code], **kwargs)):
        rec = RawLogArchive('adb', '10360', tmp_path/'automation_reports'/'day'/'run.json', 'com.demo', device_serial='test-device')
        try:
            wait_for(lambda: rec.bytes == 3)
        finally:
            result = rec.stop()
    assert len(rec._stderr_tail) <= 4096
    assert Path(result['path']).read_bytes() == b'ok\n'
