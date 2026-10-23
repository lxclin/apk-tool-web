from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import adb_pusher
from automation_timing import operation_budget


HELPERS = ('probe_installed_apk', 'supplement_admob_preferences', 'supplement_family_config',
           'supplement_max_preferences', 'apply_topon_preset_candidates', 'supplement_admob_assets')
COMPLETE = {'ok': True, '最终判断': 'admob聚合（自动化检测确认）',
            '插屏聚合id': 'ca-app-pub-1710697774717409/2895043681',
            '激励视频聚合id': 'ca-app-pub-1710697774717409/3078673251'}


@pytest.mark.parametrize('complete, supplements, expected', [
    (False, False, 0), (False, True, 6), (True, True, 0), (True, False, 0),
])
def test_fast_results_skip_device_probes_but_missing_full_results_keep_them(complete, supplements, expected):
    fields = dict(COMPLETE) if complete else {'ok': True, '最终判断': '未检测到主要聚合平台'}
    with ExitStack() as stack:
        stack.enter_context(patch('adb_pusher.get_adb_path', return_value='adb'))
        run = stack.enter_context(patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')))
        stack.enter_context(patch('adb_pusher.parse_autodetector_fields', return_value=fields))
        probes = [stack.enter_context(patch('adb_pusher.'+name, side_effect=lambda value, *a, **k: value)) for name in HELPERS]
        result = adb_pusher.extract_logcat_fields(uid='10131', include_device_supplements=supplements)
    assert sum(p.call_count for p in probes) == expected
    assert run.call_count == 1
    assert result['_device_supplements_deferred'] is bool(not complete and not supplements)
    for key, value in fields.items():
        assert result[key] == value


@pytest.mark.parametrize('verdict, inter, reward', [
    ('未检测到主要聚合平台', 'video', 'inter'),
    ('MAX聚合', 'video', 'inter'),
    ('MAX聚合', 'not-a-max-unit', 'also-invalid'),
    ('AdMob聚合', 'ca-app-pub-123/456', 'ca-app-pub-123/789'),
    ('AdMob聚合（目标包聚合配置候选，待验证）', COMPLETE['插屏聚合id'], COMPLETE['激励视频聚合id']),
    ('MAX聚合（根据 AppLovin SDK Key 与广告 ID 自动推断）', '0123456789abcdef', 'fedcba9876543210'),
])
def test_incomplete_invalid_or_candidate_results_do_not_skip_full_checks(verdict, inter, reward):
    assert not adb_pusher._complete_runtime_mediation({'最终判断': verdict, '插屏聚合id': inter, '激励视频聚合id': reward})


def test_supplement_commands_and_manifest_share_the_callers_remaining_budget():
    limits = []
    def runner(*a, **kwargs):
        limits.append(kwargs['timeout'])
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    def apk_probe(fields, adb, uid, *, manifest_reader, runner):
        runner(['adb', 'pull', 'base.apk'], timeout=30)
        manifest_reader('base.apk', timeout_seconds=30)
        return fields
    with ExitStack() as stack:
        stack.enter_context(patch('adb_pusher.get_adb_path', return_value='adb'))
        stack.enter_context(patch('adb_pusher.subprocess.run', side_effect=runner))
        stack.enter_context(patch('adb_pusher.parse_autodetector_fields', return_value={'ok': True}))
        manifest = stack.enter_context(patch('adb_pusher.dump_apk_android_manifest', return_value={'ok': True}))
        stack.enter_context(patch('adb_pusher.probe_installed_apk', side_effect=apk_probe))
        for name in HELPERS[1:]:
            stack.enter_context(patch('adb_pusher.'+name, side_effect=lambda value, *a, **k: value))
        with operation_budget(0.5):
            adb_pusher.extract_logcat_fields(uid='10131')
    assert len(limits) == 2 and all(0 < limit <= 0.5 for limit in limits)
    assert 0 < manifest.call_args.kwargs['timeout_seconds'] <= 0.5


def manual_app():
    app = SimpleNamespace(_manual_fields_extract_running=False, pkg_entry=Mock(), status_label=Mock(),
                          _set_buttons_state=Mock(return_value=1), _console_cmd=Mock(), _console_line=Mock(),
                          _show_fields_popup=Mock(), _safe_after=lambda delay, fn: fn())
    app.pkg_entry.get.return_value = 'com.example.game'
    return app


@pytest.mark.parametrize('deep', [False, True])
def test_button_defers_device_calls_to_worker_and_uses_requested_mode(deep):
    from gui import APKToolApp
    app = manual_app()
    with patch('gui.threading.Thread') as thread, \
         patch('gui.check_device', return_value=True) as device, \
         patch('gui.get_app_uid', return_value=(True, '10131')) as uid, \
         patch('gui.extract_logcat_fields', return_value=dict(COMPLETE)) as extract:
        APKToolApp._on_extract_fields(app, deep=deep)
        device.assert_not_called()
        uid.assert_not_called()
        assert app._manual_fields_extract_running
        APKToolApp._on_extract_fields(app, deep=deep)
        assert thread.call_count == 1
        thread.call_args.kwargs['target']()
    assert extract.call_args.kwargs['include_device_supplements'] is deep
    assert extract.call_args.kwargs['attempts'] == 1
    assert not app._manual_fields_extract_running
    assert app._show_fields_popup.call_args.args[0]['_manual_extraction']['mode'] == ('deep' if deep else 'log_first')
    assert app._set_buttons_state.call_args.args == (True, 1)


def test_uid_lookup_failure_never_falls_back_to_other_packages_logs():
    from gui import APKToolApp
    app = manual_app()
    with patch('gui.threading.Thread') as thread, patch('gui.check_device', return_value=True), \
         patch('gui.get_app_uid', return_value=(False, 'not installed')), patch('gui.extract_logcat_fields') as extract:
        APKToolApp._on_extract_fields(app)
        thread.call_args.kwargs['target']()
    extract.assert_not_called()
    assert not app._manual_fields_extract_running
    assert not app._show_fields_popup.call_args.args[0]['ok']


def test_default_button_automatically_enables_missing_parameter_supplements():
    from gui import APKToolApp
    app = manual_app()
    with patch('gui.threading.Thread') as thread, patch('gui.check_device', return_value=True), \
         patch('gui.get_app_uid', return_value=(True, '10131')), \
         patch('gui.extract_logcat_fields', return_value=dict(COMPLETE)) as extract:
        APKToolApp._on_extract_fields(app)
        thread.call_args.kwargs['target']()
    assert extract.call_args.kwargs['include_device_supplements'] is True
    assert extract.call_args.kwargs['supplement_session'] is not None
    assert app._show_fields_popup.call_args.args[0]['_manual_extraction']['mode'] == 'deep'


def test_worker_exception_releases_buttons_and_request_lock():
    from gui import APKToolApp
    app = manual_app()
    with patch('gui.threading.Thread') as thread, patch('gui.check_device', side_effect=OSError('offline')):
        APKToolApp._on_extract_fields(app)
        thread.call_args.kwargs['target']()
    assert not app._manual_fields_extract_running
    assert not app._show_fields_popup.call_args.args[0]['ok']
    assert app._set_buttons_state.call_args.args == (True, 1)


def test_switching_package_discards_late_results():
    from gui import APKToolApp
    app = manual_app()
    with patch('gui.threading.Thread') as thread, patch('gui.check_device', return_value=False):
        APKToolApp._on_extract_fields(app)
        app.pkg_entry.get.return_value = 'com.other.game'
        thread.call_args.kwargs['target']()
    app._show_fields_popup.assert_not_called()
    assert not app._manual_fields_extract_running
