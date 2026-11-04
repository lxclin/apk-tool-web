from copy import deepcopy
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import Mock

import pytest

from initial_activity import supplement_initial_activity

PKG = 'com.example.unitygame'
UID = '10077'
SERIAL = 'test-device'
FIELDS = {'ok': True, '最终判断': 'MAX聚合（强关系证据确认）', '初始Activity': '',
          '插屏聚合id': '1234567890abcdef', '激励视频聚合id': 'abcdef1234567890',
          '归因平台': 'Adjust', 'SDK列表': [{'名称': 'AppLovin', 'key': 'test-sdk-key'}],
          '_autodetector_report_complete': True}


def runner_for(component=PKG+'/com.google.firebase.MessagingUnityPlayerActivity', *,
               owners=None, rc=0, timeout=False):
    identities = iter(owners or [f'package:{PKG} uid:{UID}'] * 2)
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[-1] == 'get-serialno':
            return CompletedProcess(cmd, 0, SERIAL, '')
        assert cmd[:3] == ['adb', '-s', SERIAL]
        if '--uid' in cmd:
            return CompletedProcess(cmd, 0, next(identities), '')
        assert 'resolve-activity' in cmd
        assert kwargs['timeout'] <= 2
        if timeout:
            raise TimeoutExpired(cmd, 2)
        return CompletedProcess(cmd, rc, 'priority=0 preferredOrder=0\n'+component, '')
    return run, calls


@pytest.mark.parametrize('component,expected', [
    (PKG+'/com.google.firebase.MessagingUnityPlayerActivity', 'com.google.firebase.MessagingUnityPlayerActivity'),
    (PKG+'/.MainActivity', PKG+'.MainActivity'),
    (PKG+'/MainActivity', PKG+'.MainActivity'),
    (PKG+'/com.unity3d.player.UnityPlayerActivity', 'com.unity3d.player.UnityPlayerActivity'),
])
def test_fill_only_missing_activity_from_unique_uid_launcher(component, expected):
    before = deepcopy(FIELDS)
    run, calls = runner_for(component)
    result = supplement_initial_activity(before, 'adb', UID, runner=run)
    assert result['初始Activity'] == expected
    assert before == FIELDS
    assert {k:v for k,v in result.items() if k not in ('初始Activity', '_initial_activity_lookup')} == {
        k:v for k,v in FIELDS.items() if k != '初始Activity'}
    assert result['_initial_activity_lookup']['status'] == 'resolved'
    assert len(calls) == 4
    from automation_adaptation import validate_backend_fields
    assert '缺少初始 Activity' not in validate_backend_fields(result, PKG)


@pytest.mark.parametrize('component', [
    'No activity found', 'com.android.intentresolver/.ResolverActivity',
    PKG+'/.One\n'+PKG+'/.Two', PKG+'/Invalid;Activity', PKG+'/foo/bar', '',
])
def test_ambiguous_or_foreign_component_remains_missing(component):
    run, _ = runner_for(component)
    result = supplement_initial_activity(FIELDS, 'adb', UID, runner=run)
    assert not result['初始Activity']
    assert result['_initial_activity_lookup']['status'] == 'unavailable'


@pytest.mark.parametrize('owners', [
    ['package:com.example.first\npackage:com.example.second'],
    [''], ['package:com.example.other uid:99999'],
    [f'package:{PKG}', 'package:com.example.reinstalled'],
])
def test_uid_ownership_must_be_unique_and_stable(owners):
    run, _ = runner_for(owners=owners)
    result = supplement_initial_activity(FIELDS, 'adb', UID, runner=run)
    assert not result['初始Activity']


@pytest.mark.parametrize('changes', [{'初始Activity': 'com.original.RealActivity'}, {'ok': False},
                                     {'最终判断': '未检测到主要聚合平台'}])
def test_existing_activity_and_failed_or_empty_detection_do_not_query(changes):
    fields = {**FIELDS, **changes};run = Mock()
    assert supplement_initial_activity(fields, 'adb', UID, runner=run) is fields
    run.assert_not_called()


@pytest.mark.parametrize('options', [{'rc': 1}, {'timeout': True}])
def test_device_query_failure_preserves_missing_field_and_original_result(options):
    run, _ = runner_for(**options)
    result = supplement_initial_activity(FIELDS, 'adb', UID, runner=run)
    assert result['ok'] and not result['初始Activity']
    assert result['_initial_activity_lookup']['status'] == 'unavailable'


def test_bound_serial_is_used_without_device_rediscovery():
    run, calls = runner_for()
    result = supplement_initial_activity(FIELDS, 'adb', UID, serial=SERIAL, runner=run)
    assert result['初始Activity'] and len(calls) == 3
    assert all(c[:3] == ['adb', '-s', SERIAL] for c in calls)


def test_completed_fast_detection_still_fills_activity(monkeypatch):
    import adb_pusher as a
    run, calls = runner_for()
    def device(cmd, **kwargs):
        if 'logcat' in cmd:
            return CompletedProcess(cmd, 0, 'captured detector report', '')
        return run(cmd, **kwargs)
    monkeypatch.setattr(a, 'get_adb_path', lambda: 'adb')
    monkeypatch.setattr(a.subprocess, 'run', device)
    monkeypatch.setattr(a, 'parse_autodetector_fields', lambda lines: deepcopy(FIELDS))
    probe = Mock()
    monkeypatch.setattr(a, 'probe_installed_apk', probe)
    result = a.extract_logcat_fields(uid=UID)
    assert result['初始Activity'] == 'com.google.firebase.MessagingUnityPlayerActivity'
    assert result['_device_supplement_timings'][0]['stage'] == 'initial_activity'
    assert result['_device_supplement_timings'][0]['device_commands'] == 4
    probe.assert_not_called()
    calls.clear()
    fast = a.extract_logcat_fields(uid=UID, include_device_supplements=False)
    assert not fast['初始Activity'] and not calls
