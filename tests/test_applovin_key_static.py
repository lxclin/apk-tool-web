"""Offline regressions for the MAX SDK Key static APK fallback."""
import base64
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from max_preferences import (
    _KEY_CACHE,
    _applovin_key_like,
    extract_applovin_key_from_apk,
    supplement_applovin_sdk_key_static,
)


@pytest.fixture(autouse=True)
def _clear_key_cache():
    _KEY_CACHE.clear()
    yield
    _KEY_CACHE.clear()


def uleb(n):
    out = b''
    while True:
        b = n & 0x7f
        n >>= 7
        out += bytes([b | 0x80]) if n else bytes([b])
        if not n:
            return out


def make_dex(strings, applovin=True):
    body = b''
    offsets = []
    base = 0x40 + 4 * len(strings)
    for s in strings:
        offsets.append(base + len(body))
        body += uleb(len(s)) + s + b'\x00'
    header = bytearray(0x40)
    struct.pack_into('<II', header, 0x38, len(strings), 0x40)
    table = b''.join(struct.pack('<I', off) for off in offsets)
    ref = b'Lcom/applovin/sdk/AppLovinSdk;' if applovin else b'Lcom/example/Other;'
    return bytes(header) + table + body + ref


def make_apk(path, dexes):
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in dexes.items():
            z.writestr(name, data)


def key_string(seed=1):
    raw = bytes(((i * 37 + seed * 11) % 251) + 2 for i in range(64))
    return base64.urlsafe_b64encode(raw).rstrip(b'=')


KEY = key_string()
assert len(KEY) == 86 and _applovin_key_like(KEY)

IDENTIFIER = b'internal_static_bidmachine_protobuf_sdk_analytics_v2_Monitor_Record_fieldAccessorTable'
assert len(IDENTIFIER) == 86


def test_fingerprint_rejects_structured_and_non_keys():
    assert not _applovin_key_like(IDENTIFIER)
    assert not _applovin_key_like(b'DIAGNOSTIC_EVENT_TYPE_NATIVE_INITIALIZATION_COMPLETED_EVENT_REQUEST_SUCCESS_TIME_VALUE')
    assert not _applovin_key_like(KEY + b'A')          # 87 chars
    assert not _applovin_key_like(KEY[:-1] + b'=')     # padding char not allowed


def test_extract_unique_key(tmp_path):
    apk = tmp_path / 'base.apk'
    make_apk(apk, {'classes.dex': make_dex([b'hello', KEY, IDENTIFIER, b'x' * 5]),
                   'classes2.dex': make_dex([b'other'])})
    assert extract_applovin_key_from_apk(str(apk)) == KEY.decode()


def test_extract_requires_applovin_reference(tmp_path):
    apk = tmp_path / 'base.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY], applovin=False)})
    with pytest.raises(ValueError, match='AppLovin'):
        extract_applovin_key_from_apk(str(apk))


def test_extract_fails_closed_on_multiple_candidates(tmp_path):
    apk = tmp_path / 'base.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY, key_string(2)])})
    with pytest.raises(ValueError, match='不唯一'):
        extract_applovin_key_from_apk(str(apk))


def test_extract_fails_closed_without_candidates(tmp_path):
    apk = tmp_path / 'base.apk'
    make_apk(apk, {'classes.dex': make_dex([IDENTIFIER, b'short'])})
    with pytest.raises(ValueError):
        extract_applovin_key_from_apk(str(apk))


class FakeDevice:
    def __init__(self, apk_bytes, fail_pull=False):
        self.apk_bytes = apk_bytes
        self.fail_pull = fail_pull
        self.pulls = []
        self.stamp = '100:200'

    def runner(self, args, capture_output=True, text=True, timeout=2, **kw):
        assert 0 < timeout <= 45
        cmd = args[1:]
        if '--uid' in cmd:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360\n')
        if cmd[1:3] == ['pm', 'path']:
            return SimpleNamespace(returncode=0, stdout='package:/data/app/x/com.demo-yyy/base.apk\n')
        if len(cmd) > 1 and cmd[1] == 'stat':
            if '%s:%Y:%i' in cmd:
                return SimpleNamespace(returncode=0, stdout=f'{len(self.apk_bytes)}:{self.stamp}')
            assert '%s' in cmd
            return SimpleNamespace(returncode=0, stdout=f'{len(self.apk_bytes)}')
        if cmd == ['get-serialno']:
            return SimpleNamespace(returncode=0, stdout='SERIAL1\n')
        if cmd[0] == 'pull':
            self.pulls.append(cmd[2])
            if self.fail_pull:
                return SimpleNamespace(returncode=1, stdout='')
            Path(cmd[2]).write_bytes(self.apk_bytes)
            return SimpleNamespace(returncode=0, stdout='pulled')
        raise AssertionError(f'unexpected command {args}')


def fields_max(key_missing=True):
    return {'最终判断': 'MAX聚合（强关系证据确认）', '归因平台': 'Adjust',
            '插屏聚合id': '3b222a1d6a6406e6', '激励视频聚合id': 'f40f68ee9b1fd192',
            'SDK列表': [{'名称': 'AppLovin', 'key': '未找到' if key_missing else 'existing'}]}


def test_supplement_fills_key_from_apk(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes())
    result = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert result['AppLovin SDK Key'] == KEY.decode()
    assert '唯一' in result['_applovin_key_static_read']
    detail = result['广告ID来源详情']['AppLovin SDK Key']
    assert detail['platform'] == 'max' and 'dex' in detail['source']


def test_supplement_uses_cache_within_ttl(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes())
    first = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert first['AppLovin SDK Key'] == KEY.decode() and len(dev.pulls) == 1
    fresh = {'最终判断': 'MAX聚合（强关系证据确认）', 'SDK列表': [{'名称': 'AppLovin', 'key': '未找到'}]}
    second = supplement_applovin_sdk_key_static(fresh, 'adb', '10360', runner=dev.runner)
    assert second['AppLovin SDK Key'] == KEY.decode()
    assert len(dev.pulls) == 1  # served from cache


def test_missing_key_analysis_is_cached_but_apk_identity_change_rechecks(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([IDENTIFIER])})
    dev = FakeDevice(apk.read_bytes())
    first = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    second = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert '没有 SDK Key 候选' in first['_applovin_key_static_read']
    assert '分析缓存' in second['_applovin_key_static_read']
    assert len(dev.pulls) == 1
    dev.stamp = '101:201'
    supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert len(dev.pulls) == 2


def test_failed_copy_remains_retryable(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes(), fail_pull=True)
    supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    dev.fail_pull = False
    recovered = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert recovered['AppLovin SDK Key'] == KEY.decode()
    assert len(dev.pulls) == 2


def test_changed_apk_during_read_is_not_cached(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes())
    def runner(args, **kwargs):
        result = dev.runner(args, **kwargs)
        if args[1] == 'pull':
            dev.stamp = '102:202'
        return result
    result = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=runner)
    assert not result.get('AppLovin SDK Key')
    assert not _KEY_CACHE
    assert '发生变化' in result['_applovin_key_static_read']


def test_no_file_identity_disables_reuse(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes())
    def runner(args, **kwargs):
        if '%s:%Y:%i' in args:
            return SimpleNamespace(returncode=1, stdout='')
        return dev.runner(args, **kwargs)
    for _ in range(2):
        result = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=runner)
        assert result['AppLovin SDK Key'] == KEY.decode()
    assert len(dev.pulls) == 2
    assert not _KEY_CACHE


@pytest.mark.parametrize('base', [
    fields_max(key_missing=False),
    {'最终判断': 'TopOn聚合'},
    {'最终判断': 'MAX聚合（待验证）'},
    {'最终判断': 'MAX聚合（强关系证据确认）', '_runtime_code': 'LOGCAT_READ_FAILED'},
])
def test_supplement_noop_when_gate_not_met(base, tmp_path):
    def fail(args, **kw):
        raise AssertionError('should not run device commands')
    fields = supplement_applovin_sdk_key_static(dict(base), 'adb', '10360', runner=fail)
    assert not fields.get('AppLovin SDK Key')


def test_supplement_fails_closed_without_key_on_error(tmp_path):
    apk = tmp_path / 'real.apk'
    make_apk(apk, {'classes.dex': make_dex([KEY])})
    dev = FakeDevice(apk.read_bytes(), fail_pull=True)
    fields = supplement_applovin_sdk_key_static(fields_max(), 'adb', '10360', runner=dev.runner)
    assert not fields.get('AppLovin SDK Key')
    assert '未完成' in fields['_applovin_key_static_read']


def test_supplement_result_satisfies_gate():
    from automation_adaptation import applovin_key_gate_issue, get_applovin_sdk_key
    fields = fields_max()
    assert applovin_key_gate_issue(fields) == ('APPLOVIN_SDK_KEY_EMPTY', 'AppLovin SDK Key为空，暂不适配')
    fields['AppLovin SDK Key'] = KEY.decode()
    assert get_applovin_sdk_key(fields) == KEY.decode()
    assert applovin_key_gate_issue(fields) is None


def test_static_key_reaches_the_backend_payload_despite_sdk_list_placeholder():
    from automation_adaptation import build_backend_submission_payload

    fields = fields_max()
    fields["归因平台"] = "AppsFlyer"
    fields["SDK列表"] = [{"名称": "AppLovin", "key": "未找到"}]
    package = "com.example.browser"
    assert build_backend_submission_payload(fields, package)["manual_applovin_sdk_key"] is None

    fields["AppLovin SDK Key"] = KEY.decode()
    assert build_backend_submission_payload(fields, package)["manual_applovin_sdk_key"] == KEY.decode()
