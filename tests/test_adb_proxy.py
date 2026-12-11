"""adb_proxy 与 adb_pusher 去重后的绑定回归测试。

代理不再维护自己的 ADB 命令构建、流式执行、设备检测和 zip 检测副本；
以下断言锁定代理符号必须直接引用 adb_pusher 的核心实现，
防止未来复制粘贴回潮后两份实现再次漂移。
"""

import pytest


class TestProxyReusesCoreImplementations:
    def test_run_stream_is_core_implementation(self):
        import adb_proxy
        import adb_pusher

        assert adb_proxy._run_stream is adb_pusher.run_stream

    def test_check_device_is_core_implementation(self):
        import adb_proxy
        import adb_pusher

        assert adb_proxy._check_device is adb_pusher.check_device

    @pytest.mark.parametrize(
        "proxy_name,core_name",
        [
            ("_build_push_config", "build_push_config_cmd"),
            ("_build_zygote_build", "build_zygote_build_cmd"),
            ("_build_get_uid", "build_get_uid_cmd"),
            ("_build_clear_cache", "build_clear_cache_cmd"),
            ("_build_force_stop", "build_force_stop_cmd"),
            ("_build_open_app", "build_open_app_cmd"),
        ],
    )
    def test_command_builders_are_core_implementations(
        self, proxy_name, core_name
    ):
        import adb_proxy
        import adb_pusher

        assert getattr(adb_proxy, proxy_name) is getattr(adb_pusher, core_name)

    def test_zip_contains_apks_is_shared(self):
        import adb_proxy
        import adb_pusher

        assert adb_proxy.zip_contains_apks is adb_pusher.zip_contains_apks
        # 旧内部名仍指向同一实现
        assert adb_pusher._zip_contains_apks is adb_pusher.zip_contains_apks

    def test_logcat_wrappers_use_core_stream(self):
        import adb_proxy
        import adb_pusher

        assert adb_proxy.start_logcat_stream is adb_pusher.start_logcat_stream
        assert adb_proxy.stop_logcat_stream is adb_pusher.stop_logcat_stream


class TestProxyUidExtractionParity:
    """代理 get_uid 流程改用核心 extract_uid_from_dumpsys 后行为不变。"""

    @pytest.mark.parametrize(
        "line,expected",
        [
            ("    userId=10255    pkg=com.foo", "10255"),
            ("    appId=10142", "10142"),
            ("no uid in this line", None),
        ],
    )
    def test_single_line_extraction(self, line, expected):
        import adb_proxy

        assert adb_proxy.extract_uid_from_dumpsys(line) == expected


class TestCoreZygoteBuildCommand:
    """代理 zygote_build 现在与桌面版一致：构建后串联权限修复。"""

    def test_zygote_build_includes_permission_fix(self):
        import adb_pusher

        cmd = adb_pusher.build_zygote_build_cmd("/tmp/wd")
        joined = " ".join(cmd)
        assert "zygote_build.sh" in joined
        assert "chmod" in joined

    def test_clear_cache_forces_stop_first(self):
        import adb_pusher

        cmd = adb_pusher.build_clear_cache_cmd("com.foo")
        joined = " ".join(cmd)
        assert "force-stop" in joined
        assert "pm clear" in joined


@pytest.mark.parametrize('status,target,has_url,has_key', [
    ('candidate', 'com.example.game', True, False),
    ('verified', 'com.example.game', True, True),
    ('verified', 'com.other.game', False, False),
])
def test_web_extraction_prefill_uses_package_bound_verified_af_key(monkeypatch, status, target, has_url, has_key):
    import asyncio
    import json
    from urllib.parse import parse_qs, urlsplit

    import adb_proxy
    from af_key_validation import SDK_RUNTIME_KEY

    package = 'com.example.game'
    key = 'ExampleDeveloperKey'
    fields = {'ok': True, '_detector_package': package, 'af_key': key, '_af_key_status': status}
    if status == 'verified':
        fields['_af_key_evidence'] = [{'package': package, 'source': SDK_RUNTIME_KEY, 'value': key}]

    class Socket:
        def __init__(self):
            self.responses = []

        async def __aiter__(self):
            yield json.dumps({'type': 'extract_fields', 'package_name': target})

        async def send(self, raw):
            self.responses.append(json.loads(raw))

    monkeypatch.setattr(adb_proxy, '_check_device', lambda: True)
    monkeypatch.setattr(adb_proxy, '_extract_fields', lambda: fields)
    monkeypatch.setattr(adb_proxy, '_stop_logcat', lambda: None)
    ws = Socket()
    asyncio.run(adb_proxy.handle_connection(ws))
    result = next(item for item in ws.responses if item['type'] == 'extracted_fields')
    assert result['af_key'] == key
    assert result['_backend_af_key'] == (key if has_key else '')
    assert bool(result.get('backend_prefill_url')) is has_url
    if has_url:
        query = parse_qs(urlsplit(result['backend_prefill_url']).fragment.partition('?')[2])
        assert query['package_name'] == [target]
        assert query.get('af_key') == ([key] if has_key else None)


def test_web_attempts_installed_sdk_check_for_a_candidate_without_runtime_build(monkeypatch):
    from unittest.mock import Mock
    import adb_proxy

    package = 'com.example.game'
    key = 'ExampleDeveloperKey'
    fields = {'ok': True, '_detector_package': package, 'af_key': key,
              '_af_key_status': 'candidate', '_af_key_runtime_slots': [{'value': key}]}
    supplement = Mock(return_value={**fields, '_af_key_status': 'verified'})
    monkeypatch.setattr(adb_proxy, 'get_app_uid', lambda package: (True, '10123'))
    monkeypatch.setattr(adb_proxy, 'supplement_af_key', supplement)
    assert adb_proxy._web_af_key_fields(fields, package)['_backend_af_key'] == key
    assert supplement.call_args.kwargs['expected_package'] == package
    assert not adb_proxy._web_af_key_fields(fields, 'com.other.game')['_backend_af_key']
    supplement.assert_called_once()


def test_web_complete_report_without_candidate_uses_shared_af_supplement(monkeypatch):
    from unittest.mock import Mock

    import adb_proxy
    from af_key_validation import apply_verified_key

    package = 'com.example.game'
    key = 'ExampleUnityDeveloperKey'
    fields = {'ok': True, '_detector_package': package, '_autodetector_report_complete': True,
              '归因平台': 'AppsFlyer', '_af_key_status': 'missing', 'af_key': ''}
    supplement = Mock(return_value=apply_verified_key(fields, [
        {'source': 'unity_android_config', 'package': package, 'value': key}]))
    lookup_uid = Mock(return_value=(True, '10123'))
    monkeypatch.setattr(adb_proxy, 'get_app_uid', lookup_uid)
    monkeypatch.setattr(adb_proxy, 'supplement_af_key', supplement)
    assert adb_proxy._web_af_key_fields(fields, package)['_backend_af_key'] == key
    assert not adb_proxy._web_af_key_fields(fields, 'com.other.game')['_backend_af_key']
    partial = dict(fields, _autodetector_report_complete=False)
    assert not adb_proxy._web_af_key_fields(partial, package)['_backend_af_key']
    lookup_uid.assert_called_once_with(package)
    supplement.assert_called_once()
