import copy
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

from apk_read_session import ApkReadSession, static_apk_identity
from apk_mediation_probe import probe_installed_apk, _CACHE as FEATURE_CACHE
from admob_assets import supplement_admob_assets, _CACHE as ASSET_CACHE

APP = 'ca-app-pub-5179928085266214~3751829785'
INTER = 'ca-app-pub-5179928085266214/6152005682'
REWARD = 'ca-app-pub-5179928085266214/1587997225'
PACKAGE = 'com.example.game'
MANIFEST = ('A: package="' + PACKAGE + '"\nE: meta-data\n'
            ' A: android:name="com.google.android.gms.ads.APPLICATION_ID"\n'
            ' A: android:value="' + APP + '"\nE: activity\n')


def make_device(tmp_path, *, asset=True):
    source = tmp_path / 'input.apk'
    with zipfile.ZipFile(source, 'w') as z:
        z.writestr('classes.dex', b'dex\nplain')
        if asset:
            z.writestr('assets/ads_config.json', json.dumps({'configs': {'enable': True, 'app_id': APP},
                'units': {'main': [{'network': 'admob', 'enable': True, 'ads_type': kind, 'unit_id': unit}
                    for kind, unit in [('inter', INTER), ('rewarded', REWARD)]]}}))
    calls = []
    state = {'stamp': '100:42', 'serial': 'device1', 'package': PACKAGE, 'uid': '10001',
             'path': '/data/app/version/base.apk', 'shared': False}
    def run(args, **kwargs):
        calls.append(args)
        if 'packages' in args:
            out = f"package:{state['package']} uid:{state['uid']}\n"
            if state['shared']: out += f"package:com.shared.game uid:{state['uid']}\n"
        elif 'path' in args: out = 'package:' + state['path'] + '\n'
        elif 'get-serialno' in args: out = state['serial']
        elif 'stat' in args:
            out = f"{source.stat().st_size}:{state['stamp']}" if '%s:%Y:%i' in args else str(source.stat().st_size)
        elif 'pull' in args: shutil.copyfile(source, args[-1]); out = ''
        else: raise AssertionError(args)
        return SimpleNamespace(returncode=0, stdout=out)
    reader = Mock(return_value={'ok': True, 'text': MANIFEST})
    return run, calls, state, reader


def snapshot():
    return {'最终判断': '未检测到主要聚合平台', '_admob_config_app_id': APP}


def pipeline(run, reader, *, session=None):
    fields = snapshot()
    probe_installed_apk(fields, 'adb', '10001', runner=run, manifest_reader=reader, session=session)
    supplement_admob_assets(fields, 'adb', '10001', runner=run, manifest_reader=reader, session=session)
    return fields


@pytest.mark.parametrize('asset,baseline_pulls', [(True, 2), (False, 4)])
def test_shared_static_reads_reduce_downloads_without_changing_results(tmp_path, asset, baseline_pulls):
    run, calls, state, reader = make_device(tmp_path, asset=asset)
    FEATURE_CACHE.clear(); ASSET_CACHE.clear()
    baseline = [pipeline(run, reader) for _ in range(3)]
    assert sum('pull' in c for c in calls) == baseline_pulls
    calls.clear(); reader.reset_mock()
    session = ApkReadSession()
    optimized = [pipeline(run, reader, session=session) for _ in range(3)]
    assert optimized == baseline
    assert sum('pull' in c for c in calls) == 1
    assert reader.call_count == 1
    assert session.hits == 5
    cached_dir = session._tmp.name
    session.close()
    assert not Path(cached_dir).exists()


@pytest.mark.parametrize('change', ['stamp', 'serial', 'path'])
def test_fresh_install_identity_invalidates_cache_even_when_size_unchanged(tmp_path, change):
    run, calls, state, reader = make_device(tmp_path)
    session = ApkReadSession()
    pipeline(run, reader, session=session)
    state[change] = {'stamp': '101:42', 'serial': 'device2', 'path': '/data/app/new/base.apk'}[change]
    pipeline(run, reader, session=session)
    assert sum('pull' in c for c in calls) == 2
    assert reader.call_count == 2
    session.close()


def test_unavailable_stamp_disables_cache_without_losing_detection(tmp_path):
    run, calls, state, reader = make_device(tmp_path)
    state['stamp'] = 'unsupported'
    session = ApkReadSession()
    assert pipeline(run, reader, session=session)['插屏聚合id'] == INTER
    assert pipeline(run, reader, session=session)['激励视频聚合id'] == REWARD
    assert sum('pull' in c for c in calls) == 4
    session.close()


def test_new_session_forces_fresh_read_and_shared_uid_never_reuses(tmp_path):
    run, calls, state, reader = make_device(tmp_path)
    first, second = ApkReadSession(), ApkReadSession()
    pipeline(run, reader, session=first)
    pipeline(run, reader, session=second)
    assert sum('pull' in c for c in calls) == 2
    state['shared'] = True
    fields = pipeline(run, reader, session=second)
    assert not fields.get('插屏聚合id')
    assert sum('pull' in c for c in calls) == 2
    first.close(); second.close()


def test_failed_copy_and_manifest_are_not_negative_cached(tmp_path):
    session = ApkReadSession()
    source = tmp_path / 'input.apk'; source.write_bytes(b'data')
    pull = Mock(side_effect=subprocess.TimeoutExpired('adb', 1))
    reader = Mock(return_value={'ok': True, 'text': MANIFEST})
    kwargs = dict(size=4, package=PACKAGE, pull=pull, manifest_reader=reader, timeout_seconds=lambda: 1)
    with pytest.raises(subprocess.TimeoutExpired): session.read(('key',), **kwargs)
    assert session._tmp is None
    pull.side_effect = lambda target: shutil.copyfile(source, target)
    reader.return_value = {'ok': False}
    with pytest.raises(ValueError): session.read(('key',), **kwargs)
    reader.return_value = {'ok': True, 'text': MANIFEST}
    session.read(('key',), **kwargs)
    assert pull.call_count == 3
    session.close()


@pytest.mark.parametrize('serial,stamp', [('unknown', '1:2'), ('', '1:2'), ('dev', '')])
def test_ambiguous_identity_is_never_cacheable(serial, stamp):
    assert static_apk_identity('adb', serial, '10001', PACKAGE, '/base.apk', 4, stamp) is None


def test_dynamic_configuration_still_refreshes_and_records_step_timings(monkeypatch):
    import adb_pusher
    session = ApkReadSession()
    monkeypatch.setattr(adb_pusher, 'get_adb_path', lambda: 'adb')
    monkeypatch.setattr(adb_pusher.subprocess, 'run',
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout='', stderr=''))
    monkeypatch.setattr(adb_pusher, 'parse_autodetector_fields', lambda lines: snapshot())
    for name in ('probe_installed_apk', 'supplement_family_config', 'supplement_max_preferences',
                 'apply_topon_preset_candidates', 'supplement_admob_assets'):
        monkeypatch.setattr(adb_pusher, name, lambda fields, *args, **kwargs: fields)
    dynamic_calls = []
    def prefs(fields, adb, uid, *, runner):
        runner([adb, 'shell', 'read-dynamic-config'])
        dynamic_calls.append(1)
        fields['插屏聚合id'] = 'fresh-' + str(len(dynamic_calls))
        return fields
    monkeypatch.setattr(adb_pusher, 'supplement_admob_preferences', prefs)
    first = adb_pusher.extract_logcat_fields(uid='10001', supplement_session=session)
    second = adb_pusher.extract_logcat_fields(uid='10001', supplement_session=session)
    assert first['插屏聚合id'] == 'fresh-1' and second['插屏聚合id'] == 'fresh-2'
    assert 'firebase_ad_config' in {row['stage'] for row in second['_device_supplement_timings']}
    timing = next(row for row in second['_device_supplement_timings'] if row['stage'] == 'admob_preferences')
    assert timing['device_commands'] == 1
    assert timing['elapsed_seconds'] >= 0
    assert set(timing) == {'stage', 'device_commands', 'elapsed_seconds', 'apk_cache_hits'}
    session.close()


def test_gui_reuses_session_only_within_task_and_cleans_up_at_finish(monkeypatch):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._cached_uid = '10001'
    app._automation_raw_log_archive = None
    app._automation_report_path = 'task-report'
    app._automation_report_event = Mock()
    extract = Mock(return_value={'_device_supplement_timings': [{'stage': 'apk_features'}]})
    monkeypatch.setattr('gui.extract_logcat_fields', extract)
    app._automation_extract_logcat_fields()
    session = extract.call_args.kwargs['supplement_session']
    app._automation_extract_logcat_fields()
    assert extract.call_args.kwargs['supplement_session'] is session
    app._automation_report_event.assert_called_with('device_supplements',
        details={'steps': [{'stage': 'apk_features'}]})
    session.close = Mock(wraps=session.close)
    app._automation_report_path = ''
    app._automation_stop_log_archive = Mock()
    app._automation_finish_report('needs_review', 'test', 'test')
    session.close.assert_called_once()
    assert '_automation_apk_read_session' not in app.__dict__
    app._automation_report_path = 'next-task-report'
    app._automation_extract_logcat_fields()
    assert extract.call_args.kwargs['supplement_session'] is not session
    extract.call_args.kwargs['supplement_session'].close()


def test_static_dex_analysis_reuses_facts_but_does_not_cache_failures(tmp_path, monkeypatch):
    import apk_mediation_probe
    run, _, state, reader = make_device(tmp_path)
    inspect = Mock(wraps=apk_mediation_probe.inspect_apk)
    monkeypatch.setattr(apk_mediation_probe, 'inspect_apk', inspect)
    with ApkReadSession() as session:
        for _ in range(3): pipeline(run, reader, session=session)
        assert inspect.call_count == 1
        state['stamp'] = '102:43'
        pipeline(run, reader, session=session)
        assert inspect.call_count == 2
        failed = Mock(side_effect=[ValueError('invalid input'), {'valid': True}])
        with pytest.raises(ValueError): session.static_result('test', failed)
        assert session.static_result('test', failed) == {'valid': True}
        assert failed.call_count == 2
