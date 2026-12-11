from pathlib import Path
import socket
import subprocess
import sys

import pytest

from offline_regression import copy_snapshot, install_offline_guard, run_bounded, snapshot_files


def test_snapshot_copies_current_source_and_nested_files_without_old_bytecode(tmp_path):
    source, target = tmp_path/'source', tmp_path/'snapshot'
    (source/'tests').mkdir(parents=True)
    (source/'__pycache__').mkdir()
    (source/'module.py').write_text('value = "new source"\n')
    (source/'tests/test_new.py').write_text('def test_new(): pass\n')
    (source/'__pycache__/module.pyc').write_bytes(b'old cache')
    manifest = copy_snapshot(source, target, ['module.py', 'tests/test_new.py'])
    assert (target/'module.py').read_text() == (source/'module.py').read_text()
    assert (target/'tests/test_new.py').is_file()
    assert not (target/'__pycache__').exists()
    assert set(manifest) == {'module.py', 'tests/test_new.py'}


def test_missing_source_fails_before_running_incomplete_snapshot(tmp_path):
    with pytest.raises(FileNotFoundError):
        copy_snapshot(tmp_path, tmp_path/'snapshot', ['missing.py'])


def test_snapshot_includes_required_generated_runtime_assets(tmp_path, monkeypatch):
    source = tmp_path/'source';source.mkdir()
    (source/'module.py').write_text('value = 1\n')
    (source/'assets').mkdir();(source/'assets/receiver.apk').write_bytes(b'test runtime asset')
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: 'module.py\0')
    monkeypatch.setattr('release_check.REQUIRED_FILES', ('assets/receiver.apk',))
    manifest = copy_snapshot(source, tmp_path/'snapshot', snapshot_files(source))
    assert 'assets/receiver.apk' in manifest
    assert (tmp_path/'snapshot/assets/receiver.apk').read_bytes() == b'test runtime asset'


@pytest.mark.parametrize('name', ['../escape.py', '/absolute.py'])
def test_snapshot_refuses_paths_outside_project(tmp_path, name):
    with pytest.raises(ValueError):
        copy_snapshot(tmp_path, tmp_path/'snapshot', [name])


def test_timed_out_child_is_reaped_and_log_is_kept(tmp_path):
    result = run_bounded([sys.executable, '-c', 'import time; print("started", flush=True); time.sleep(10)'],
                         cwd=tmp_path, log_path=tmp_path/'run.log', timeout=0.3)
    assert result == {'returncode': 124, 'timed_out': True}
    assert 'started' in (tmp_path/'run.log').read_text()


def test_normal_child_result_is_not_hidden(tmp_path):
    result = run_bounded([sys.executable, '-c', 'raise SystemExit(3)'],
                         cwd=tmp_path, log_path=tmp_path/'run.log', timeout=3)
    assert result == {'returncode': 3, 'timed_out': False}


def test_offline_guard_blocks_network_dns_and_real_adb(monkeypatch):
    install_offline_guard(monkeypatch)
    with socket.socket() as sock:
        with pytest.raises(OSError, match='External network'):
            sock.connect(('203.0.113.1', 443))
        with pytest.raises(OSError, match='External network'):
            sock.connect_ex(('203.0.113.1', 443))
    with pytest.raises(OSError, match='External DNS'):
        socket.getaddrinfo('example.invalid', 443)
    with pytest.raises(OSError, match='Real ADB'):
        subprocess.run(['/opt/homebrew/bin/adb', 'devices'])
    result = subprocess.run([sys.executable, '-c', 'print("local subprocess")'], capture_output=True, text=True)
    assert result.stdout.strip() == 'local subprocess'
