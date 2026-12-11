"""No device I/O: exercise scheduling and final-read safety separately."""
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import adb_pusher
from automation_adaptation import detect_aggregation_with_one_retry, detection_field_issue
from supplement_cadence import SupplementCadence

SCOPE = ('report-1', 'serial-1', 'com.example.game', '10123')
START = '10-27 12:00:00.000 1234 1234 I [ZG:I] : ZGSDK.AutoDetector: 开始聚合平台检测...'


def deferred():
    return {'ok': True, '最终判断': '', '_device_supplements_deferred': True,
            '_supplement_cadence_deferred': True}


def complete():
    return {'ok': True, '最终判断': 'MAX聚合（强关系证据确认）',
            '初始Activity': 'com.example.game.MainActivity', '归因平台': 'Adjust',
            'SDK列表': [{'名称': 'AppLovin', 'key': 'example-key'}],
            '插屏聚合id': '094ea31ef0511830', '激励视频聚合id': '63cbdf4b1e7908b6',
            '_autodetector_report_complete': True}


@pytest.mark.parametrize('marker', ['开始聚合平台检测', '开始自动化聚合平台检测'])
def test_incomplete_polls_read_first_and_every_thirty_seconds_without_caching_fields(marker):
    now = [0]
    cadence = SupplementCadence(clock=lambda: now[0])
    reads = []
    for moment in range(0, 91, 5):
        now[0] = moment
        fields = {'最终判断': ''}
        if cadence.should_read(fields, [START.replace('开始聚合平台检测', marker)], scope=SCOPE):
            reads.append(moment)
        assert fields == {'最终判断': ''}
    assert reads == [0, 30, 60, 90]


def test_completed_report_checks_once_then_periodically_and_on_changed_parameters():
    now = [0]
    cadence = SupplementCadence(clock=lambda: now[0])
    fields = complete()
    assert cadence.should_read(fields, [START], scope=SCOPE)
    now[0] = 5
    assert not cadence.should_read(fields, [START], scope=SCOPE)
    fields['af_key'] = 'changed-source-candidate'
    assert cadence.should_read(fields, [START], scope=SCOPE)
    now[0] = 35
    assert cadence.should_read(fields, [START], scope=SCOPE)


@pytest.mark.parametrize('field', [
    {'_autodetector_report_complete': True}, {'最终判断': 'AdMob聚合'},
    {'插屏聚合id': 'new-id'}, {'激励视频聚合id': 'new-id'},
])
def test_complete_verdict_or_ids_never_wait_for_interval(field):
    cadence = SupplementCadence(clock=lambda: 0)
    assert cadence.should_read({}, [START], scope=SCOPE)
    assert not cadence.should_read({}, [START], scope=SCOPE)
    assert cadence.should_read(field, [START], scope=SCOPE)


@pytest.mark.parametrize('index', range(4))
def test_report_device_package_or_uid_change_triggers_fresh_read(index):
    cadence = SupplementCadence(clock=lambda: 0)
    assert cadence.should_read({}, [START], scope=SCOPE)
    scope = list(SCOPE)
    scope[index] += '-new'
    assert cadence.should_read({}, [START], scope=tuple(scope))


@pytest.mark.parametrize('line', [START.replace('1234', '5678'), START.replace('00.000', '01.000')])
def test_pid_or_detector_round_change_triggers_fresh_read(line):
    cadence = SupplementCadence(clock=lambda: 0)
    assert cadence.should_read({}, [START], scope=SCOPE)
    assert cadence.should_read({}, [START, line], scope=SCOPE)


def test_new_process_without_start_marker_is_not_throttled_as_the_old_round():
    cadence = SupplementCadence(clock=lambda: 0)
    assert cadence.should_read({}, [START], scope=SCOPE)
    line = START.replace('1234', '5678').replace('开始聚合平台检测...', '正在检测...')
    assert cadence.should_read({}, [START, line], scope=SCOPE)


@pytest.mark.parametrize('scope,lines,fields', [
    (None, [START], {}), (('', *SCOPE[1:]), [START], {}),
    (SCOPE, [], {}), (SCOPE, [START], {'_detector_package': 'com.other.app'}),
])
def test_missing_or_conflicting_identity_retains_full_probes(scope, lines, fields):
    cadence = SupplementCadence(clock=lambda: 0)
    for _ in range(2):
        assert cadence.should_read(fields, lines, scope=scope)


def test_extractor_defers_all_device_helpers_but_still_reads_and_parses_logcat():
    helpers = ('probe_installed_apk', 'supplement_admob_preferences', 'supplement_family_config',
               'supplement_max_preferences', 'apply_topon_preset_candidates', 'supplement_admob_assets',
               'supplement_firebase_ad_config', 'supplement_af_key', 'supplement_initial_activity')
    with ExitStack() as stack:
        stack.enter_context(patch('adb_pusher.get_adb_path', return_value='adb'))
        runner = stack.enter_context(patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(
            returncode=0, stdout=START, stderr='')))
        probes = [stack.enter_context(patch('adb_pusher.'+name)) for name in helpers]
        result = adb_pusher.extract_logcat_fields(uid='10123', supplement_gate=lambda *_: False)
    assert runner.call_count == 1
    assert all(not p.called for p in probes)
    assert result['_supplement_cadence_deferred']
    assert result['_device_supplements_deferred']
    assert detection_field_issue(result)[0] == 'DETECTION_REPORT_INCOMPLETE'


def test_bound_serial_applies_to_logcat_and_supplement_runner():
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=START, stderr='')) as run, \
         patch('adb_pusher.probe_installed_apk') as probe, \
         patch('adb_pusher.supplement_admob_preferences', side_effect=lambda f,*a,**k:f), \
         patch('adb_pusher.supplement_family_config', side_effect=lambda f,*a,**k:f), \
         patch('adb_pusher.supplement_max_preferences', side_effect=lambda f,*a,**k:f), \
         patch('adb_pusher.supplement_admob_assets', side_effect=lambda f,*a,**k:f), \
         patch('adb_pusher.supplement_firebase_ad_config', side_effect=lambda f,*a,**k:f):
        def simulated_probe(fields, adb, uid, **kwargs):
            kwargs['runner']([adb, 'shell', 'pm', 'path', 'com.example.game'])
            return fields
        probe.side_effect = simulated_probe
        with adb_pusher.bound_adb_serial('serial-1'):
            adb_pusher.extract_logcat_fields(uid='10123')
        assert all(call.args[0][:3] == ['adb', '-s', 'serial-1'] for call in run.call_args_list)
    assert adb_pusher._bound_device_serial.get() is None


def detect(reader, **kwargs):
    return detect_aggregation_with_one_retry('com.example.game', deferred,
        first_fields=deferred(), restart_app=Mock(return_value=(True, 'restarted')),
        wait_seconds=0, sleep=lambda _: None, final_supplement_fields=reader, **kwargs)


def test_final_read_recovers_parameters_without_restarting_or_merging_old_candidates():
    reader = Mock(return_value=complete())
    result = detect(reader)
    assert result['ok'] and result['attempts'] == 1
    assert result['fields']['插屏聚合id'] == complete()['插屏聚合id']
    assert '_supplement_cadence_deferred' not in result['fields']
    reader.assert_called_once()


@pytest.mark.parametrize('snapshot', [deferred(), {'ok': False, 'error': 'read timeout'}])
def test_failed_final_read_cannot_become_empty_platform_or_white_package(snapshot):
    result = detect(Mock(return_value=snapshot))
    assert not result['ok']
    assert result['code'] == 'DETECTION_SUPPLEMENT_FAILED'


def test_retry_end_forces_final_read_when_preceding_poll_was_deferred():
    reader = Mock(side_effect=[{'ok': True, '最终判断': ''}, complete()])
    result = detect(reader)
    assert result['ok'] and result['attempts'] == 2
    assert reader.call_count == 2


def test_cancellation_does_not_start_final_device_probe():
    event = Event(); event.set()
    reader = Mock()
    result = detect(reader, stop_event=event)
    assert not result['ok'] and result['code'] == 'AUTOMATION_STOPPED'
    reader.assert_not_called()


def test_cancellation_during_final_probe_cannot_accept_its_success():
    event = Event()
    def reader():
        event.set()
        return complete()
    result = detect(reader, stop_event=event)
    assert not result['ok'] and result['code'] == 'AUTOMATION_STOPPED'


def test_crash_during_final_probe_cannot_accept_its_parameters():
    runtime = Mock(side_effect=[{'ok': True}, {'ok': False, 'code': 'APP_CRASHED', 'message': 'confirmed crash'}])
    result = detect(Mock(return_value=complete()), runtime_check=runtime)
    assert not result['ok'] and result['code'] == 'APP_CRASHED'


def test_late_log_only_complete_report_gets_full_validation_before_accepting():
    # First two final reads remain incomplete; the late footer exposes an AF Key
    # candidate, whose supplementary validation must still be performed.
    reader = Mock(side_effect=[{'ok': True, '最终判断': ''}, {'ok': True, '最终判断': '', '_topon_config_candidate': True}, complete()])
    late = dict(complete(), _device_supplements_deferred=True)
    result = detect(reader, final_extract_fields=Mock(return_value=late))
    assert result['ok'] and reader.call_count == 3


def test_manual_log_only_extraction_does_not_invoke_cadence_callback():
    gate = Mock()
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=START, stderr='')):
        adb_pusher.extract_logcat_fields(uid='10123', include_device_supplements=False, supplement_gate=gate)
    gate.assert_not_called()


def test_log_only_complete_ids_still_require_final_key_and_activity_validation():
    with patch('adb_pusher.get_adb_path', return_value='adb'), \
         patch('adb_pusher.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=START, stderr='')), \
         patch('adb_pusher.parse_autodetector_fields', return_value=complete()):
        result = adb_pusher.extract_logcat_fields(uid='10123', include_device_supplements=False)
    assert adb_pusher._complete_runtime_mediation(result)
    assert result['_device_supplements_deferred']


def gui_host(*, healthy=True):
    return SimpleNamespace(
        _cached_uid='10123', _automation_report_path='report-1',
        _automation_active_package_name='com.example.game',
        _automation_apk_read_session=SimpleNamespace(hits=0),
        _automation_record_archive_events=Mock(), _automation_report_event=Mock(),
        _automation_raw_log_archive=SimpleNamespace(
            uid='10123', package='com.example.game', device_serial='serial-1',
            detection_lines=lambda: [START],
            snapshot=lambda: {'status': 'recording', 'had_interruptions': not healthy}))


def test_gui_only_throttles_verified_active_task_and_final_read_bypasses_it():
    from gui import APKToolApp
    from automation_timing import operation_timeout
    app = gui_host()
    observed = []
    def reader(**options):
        gate = options.get('supplement_gate')
        observed.append((gate({}, [START]) if gate else None,
                         adb_pusher._bound_device_serial.get(), operation_timeout(30)))
        return {'ok': True}
    with patch('gui.extract_logcat_fields', side_effect=reader):
        APKToolApp._automation_extract_logcat_fields(app)
        APKToolApp._automation_extract_logcat_fields(app)
        APKToolApp._automation_extract_logcat_fields(app, force_supplements=True)
    assert [x[0] for x in observed] == [True, False, None]
    assert all(x[1] == 'serial-1' for x in observed)
    assert 10 < observed[2][2] <= 12


def test_gui_unhealthy_archive_does_not_enable_cadence():
    from gui import APKToolApp
    app = gui_host(healthy=False)
    with patch('gui.extract_logcat_fields', return_value={'ok': True}) as reader:
        APKToolApp._automation_extract_logcat_fields(app)
    assert 'supplement_gate' not in reader.call_args.kwargs


@pytest.mark.parametrize('code', ['CLASH_VPN_TIMEOUT', 'CLASH_VPN_PERMISSION_REQUIRED', 'AUTOMATION_STOPPED'])
def test_gui_preserves_vpn_failure_code_in_exception_and_report_event(code):
    from gui import APKToolApp, AutomationVPNUnavailable
    app = SimpleNamespace(_automation_set_batch_stage=Mock(), _automation_stop_event=Event(),
        _automation_report_event=Mock(), _safe_after=Mock(), _automation_log=Mock(),
        _automation_set_status=Mock())
    with patch('gui.ensure_clash_vpn_connected', return_value={'ok': False, 'code': code, 'message': 'specific reason'}):
        with pytest.raises(AutomationVPNUnavailable) as caught:
            APKToolApp._automation_ensure_clash_vpn_sync(app)
    assert caught.value.code == code and str(caught.value) == 'specific reason'
    assert app._automation_report_event.call_args.kwargs['details']['code'] == code
