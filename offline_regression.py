"""Run offline tests from a complete working-tree snapshot with a hard deadline.

Usage: python3 offline_regression.py --timeout 180 [-- tests/test_example.py -q]
No production process, device configuration or source file is changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time


OFFLINE_PLUGIN = '''import pytest
from offline_regression import install_offline_guard
guard = None
def pytest_configure(config):
    global guard
    guard = pytest.MonkeyPatch()
    install_offline_guard(guard)
def pytest_unconfigure(config):
    if guard is not None:
        guard.undo()
'''


def install_offline_guard(monkeypatch):
    """Install before collection; mocks in individual tests still take priority."""
    import socket
    import shlex
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    lookup = socket.getaddrinfo
    popen = subprocess.Popen
    local = {'127.0.0.1', 'localhost', '::1'}

    def check_address(address):
        if isinstance(address, tuple) and str(address[0]) not in local:
            raise OSError('External network disabled for offline regression')

    def guarded_connect(sock, address):
        check_address(address)
        return connect(sock, address)

    def guarded_connect_ex(sock, address):
        check_address(address)
        return connect_ex(sock, address)

    def guarded_lookup(host, *args, **kwargs):
        if host is not None and str(host) not in local:
            raise OSError('External DNS disabled for offline regression')
        return lookup(host, *args, **kwargs)

    class GuardedPopen(popen):
        def __init__(self, args, *a, **kw):
            tokens = shlex.split(args) if isinstance(args, str) else args
            if isinstance(tokens, (list, tuple)) and any(
                    Path(str(token)).name == 'adb' for token in tokens):
                raise OSError('Real ADB disabled for offline regression')
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(socket.socket, 'connect', guarded_connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', guarded_connect_ex)
    monkeypatch.setattr(socket, 'getaddrinfo', guarded_lookup)
    monkeypatch.setattr(subprocess, 'Popen', GuardedPopen)


def snapshot_files(source):
    from release_check import REQUIRED_FILES
    names = subprocess.check_output(
        ['git', '-C', str(source), 'ls-files', '-z'], text=True).split('\0')
    # Include current Python additions and test fixtures, without copying unrelated
    # APK downloads, diagnostics, settings, credentials or old bytecode.
    names += [str(p.relative_to(source)) for p in source.glob('*.py')]
    names += [str(p.relative_to(source)) for p in (source/'tests').rglob('*.py')]
    names += [str(p.relative_to(source)) for p in (source/'tests/fixtures').rglob('*.json')]
    # The release manifest includes small generated runtime assets that Git
    # intentionally ignores. They are required for a complete release check.
    names += list(REQUIRED_FILES)
    return sorted({n for n in names if n and '__pycache__' not in Path(n).parts
                   and Path(n).suffix not in {'.pyc', '.pyo'}})


def copy_snapshot(source, target, names):
    manifest = {}
    for name in names:
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Snapshot paths must be relative to the project')
        src, dst = source/relative, target/relative
        if not src.is_file():
            raise FileNotFoundError(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Copy source bytes, never a previous snapshot or its __pycache__.
        shutil.copyfile(src, dst)
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        if hashlib.sha256(dst.read_bytes()).hexdigest() != digest:
            raise OSError(f'Snapshot checksum mismatch: {name}')
        manifest[name] = digest
    return manifest


def run_bounded(command, *, cwd, log_path, timeout, env=None):
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    with log_path.open('w') as output:
        process = subprocess.Popen(command, cwd=cwd, env=env,
            stdout=output, stderr=subprocess.STDOUT, start_new_session=os.name != 'nt')
        try:
            return {'returncode': process.wait(timeout=timeout), 'timed_out': False}
        except subprocess.TimeoutExpired:
            # Only the newly created test process group is terminated.
            if os.name == 'nt':
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return {'returncode': 124, 'timed_out': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timeout', type=float, default=180)
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('pytest_args', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error('--timeout must be positive')
    source = Path(__file__).resolve().parent
    output = args.output_dir or source/'diagnostics'/('offline_regression_'+time.strftime('%Y%m%d_%H%M%S'))
    output = output.resolve(); output.mkdir(parents=True, exist_ok=True)
    snapshot = Path(tempfile.mkdtemp(prefix='apk-tool-offline-'))
    manifest = copy_snapshot(source, snapshot, snapshot_files(source))
    (snapshot/'_offline_guard.py').write_text(OFFLINE_PLUGIN)
    (output/'manifest.json').write_text(json.dumps(manifest, indent=2))
    tests = args.pytest_args
    if tests[:1] == ['--']:
        tests = tests[1:]
    command = [sys.executable, '-B', '-m', 'pytest', '-p', '_offline_guard',
               '-o', 'faulthandler_timeout=20', *(tests or ['tests', '-q'])]
    env = dict(os.environ, PYTHONPATH=str(snapshot), PYTHONDONTWRITEBYTECODE='1',
               PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    started = time.monotonic()
    print(f'Offline snapshot: {snapshot}\nTest log: {output/"pytest.log"}', flush=True)
    result = run_bounded(command, cwd=snapshot, log_path=output/'pytest.log',
                         timeout=args.timeout, env=env)
    result.update(snapshot=str(snapshot), elapsed_seconds=round(time.monotonic()-started, 3),
                  copied_files=len(manifest), source_cache_copied=False,
                  external_network_blocked=True, real_adb_blocked=True)
    (output/'result.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)
    return result['returncode']


if __name__ == '__main__':
    raise SystemExit(main())
