"""Task-local, bounded reuse of verified static APK bytes and Manifest output."""
import copy
from pathlib import Path
import re
import tempfile
import subprocess


class ApkReadSession:
    def __init__(self):
        self._tmp = None
        self._key = None
        self._manifest = None
        self._static_results = {}
        self.hits = 0
        self.downloads = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self._tmp is not None:
            self._tmp.cleanup()
        self._tmp = self._key = self._manifest = None
        self._static_results.clear()

    def static_result(self, name, read):
        """Reuse only successful facts derived from the currently verified APK."""
        if self._key is None:
            return read()
        if name not in self._static_results:
            value = read()
            if len(self._static_results) >= 8:
                self._static_results.clear()
            self._static_results[name] = copy.deepcopy(value)
        return copy.deepcopy(self._static_results[name])

    def read(self, identity, *, size, package, pull, manifest_reader, timeout_seconds):
        """Identity must include fresh device/UID/path/size/mtime/inode evidence."""
        if not 0 < size <= 256 * 1024 * 1024:
            raise ValueError('APK 大小超过读取限制')
        if identity is not None and self._key == identity and self._tmp is not None:
            local = Path(self._tmp.name) / 'base.apk'
            if local.is_file() and local.stat().st_size == size:
                self.hits += 1
                return local, copy.deepcopy(self._manifest)
        self.close()
        tmp = tempfile.TemporaryDirectory(prefix='apk-read-session-')
        try:
            local = Path(tmp.name) / 'base.apk'
            pull(local)
            if local.stat().st_size != size:
                raise ValueError('APK 复制大小不一致')
            decoded = manifest_reader(str(local), timeout_seconds=timeout_seconds())
            if (not decoded.get('ok') or not re.search(
                    r'\bpackage="' + re.escape(package) + r'"', decoded.get('text', ''))):
                raise ValueError('Manifest 包名核验失败')
            self._tmp, self._key, self._manifest = tmp, identity, copy.deepcopy(decoded)
            self.downloads += 1
            return local, copy.deepcopy(decoded)
        except BaseException:
            tmp.cleanup()
            raise


def static_apk_identity(adb, serial, uid, package, remote, size, stamp):
    """Disable reuse on unavailable metadata; keep uncached inspection working."""
    if (not serial or serial in {'unknown', '????????????'}
            or not re.fullmatch(r'\d+:\d+', stamp.strip())):
        return None
    return (adb, serial, str(uid), package, remote, size, stamp.strip())


def read_apk_file_info(run, remote, *, with_identity):
    if with_identity:
        try:
            raw = run(['shell', 'stat', '-c', '%s:%Y:%i', remote]).strip()
            if re.fullmatch(r'\d+:\d+:\d+', raw):
                size, stamp = raw.split(':', 1)
                return int(size), stamp
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # Older devices may support only the original size query. Inspect them
    # without reuse rather than losing otherwise valid APK evidence.
    return int(run(['shell', 'stat', '-c', '%s', remote]).strip()), ''
