"""A shared scheduler failure must not rotate IDs or hide recovered ads."""
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
import json

import pytest

from replay_activity import OwnedReplayActivityEvidence, CODE
from ad_replay import ReplayExpectation, is_replay_diagnostic_line

START = datetime(2026, 11, 2, 17, 31, 57).timestamp()
PACKAGE = 'com.demo'


def line(body, second, *, pid='42', tag='[ZG:D]', level='D'):
    stamp = datetime.fromtimestamp(START) + timedelta(seconds=second)
    return f'{stamp:%m-%d %H:%M:%S.%f}'[:-3] + f' {pid} 99 {level} {tag}: {body}'


def owner(second=1, *, package=PACKAGE, task='mediation_test_snow', **kwargs):
    return line(f"Test2 onApplicationCreated:app,config:AppConfig{{packageName='{package}', taskUUID='{task}'}}",
                second, tag='ZygoteHoleImpl', **kwargs)


def error(second, **kwargs):
    return line('ZGSDK.scheduledAds: start task failed: currentActivity = null', second,
                level='E', tag=kwargs.pop('tag', '[ZG:E]'), **kwargs)


def chain():
    return [owner(), line('ZGSDK.scheduledAds: startTask', 2),
            line('ZGSDK.scheduledAds: startShowAd', 15),
            *[error(sec) for sec in (16, 26, 36, 46)]]


def states(**kwargs):
    return [SimpleNamespace(request_observed=False, displayed=False, **kwargs)]


def collect(lines):
    guard = OwnedReplayActivityEvidence(START, PACKAGE)
    for text in lines:
        guard.feed(text)
    return guard


def test_fresh_owned_replay_chain_confirms_only_a_candidate_after_grace():
    guard = collect(chain())
    assert guard.candidates(START + 46, 46, states())['42']['count'] == 4
    assert not guard.candidates(START + 44, 44, states())
    assert not guard.candidates(START + 57, 57, states())


@pytest.mark.parametrize('mutation', [
    'missing-owner', 'other-package', 'wrong-task', 'quoted-owner', 'old-owner',
    'missing-start', 'missing-show', 'other-pid', 'quoted-error', 'wrong-tag',
    'old-errors', 'one-error', 'duplicates', 'short-burst'])
def test_unowned_stale_and_ambiguous_errors_do_not_end_replay(mutation):
    lines = chain()
    if mutation == 'missing-owner': lines = lines[1:]
    elif mutation == 'other-package': lines[0] = owner(package='com.other')
    elif mutation == 'wrong-task': lines[0] = owner(task='test_snow')
    elif mutation == 'quoted-owner': lines[0] = lines[0].replace('ZygoteHoleImpl:', '[ZG:D]: ZGSDK.AutoDetector:')
    elif mutation == 'old-owner': lines[0] = owner(second=-1)
    elif mutation == 'missing-start': del lines[1]
    elif mutation == 'missing-show': del lines[2]
    elif mutation == 'other-pid': lines[3:] = [error(s, pid='43') for s in (16, 26, 36, 46)]
    elif mutation == 'quoted-error': lines[3:] = [x.replace('ZGSDK.scheduledAds:', 'quoted ZGSDK.scheduledAds:') for x in lines[3:]]
    elif mutation == 'wrong-tag': lines[3:] = [x.replace('[ZG:E]', 'SdkLog') for x in lines[3:]]
    elif mutation == 'old-errors': lines[3:] = [error(s) for s in (-30, -20, -10)]
    elif mutation == 'one-error': lines[3:] = [error(46)]
    elif mutation == 'duplicates': lines[3:] = [error(46)] * 5
    elif mutation == 'short-burst': lines[3:] = [error(s) for s in (44, 45, 46)]
    assert not collect(lines).candidates(START + 46, 46, states())


@pytest.mark.parametrize('status', ['load_start', 'load_success', 'display_start', 'display_success', 'rewarded'])
def test_any_same_process_real_request_suppresses_no_request_conclusion(status):
    guard = collect(chain())
    guard.feed(line('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
        'status': status, 'platform': 'ADMOB', 'adType': 'interstitial',
        'adUnitId': 'unexpected-unit', 'session_id': 's'}), 47))
    assert not guard.candidates(START + 47, 47, states())
    # Repeating the same task config must not erase the observed request.
    guard.feed(owner(second=48))
    for text in [line('ZGSDK.scheduledAds: startTask', 49),
                 line('ZGSDK.scheduledAds: startShowAd', 50),
                 *[error(s) for s in (51, 61, 71)]]:
        guard.feed(text)
    assert not guard.candidates(START + 71, 71, states())


def test_scheduler_restart_or_other_task_invalidates_old_error_streak():
    guard = collect(chain())
    guard.feed(line('ZGSDK.scheduledAds: startTask', 47))
    assert not guard.candidates(START + 47, 47, states())
    guard.feed(owner(second=48, task='rec_window_test_snow'))
    for sec in (50, 60, 70): guard.feed(error(sec))
    assert not guard.candidates(START + 70, 70, states())


@pytest.mark.parametrize('state', [SimpleNamespace(request_observed=True, displayed=False),
                                 SimpleNamespace(request_observed=False, displayed=True)])
def test_target_native_requests_or_displays_keep_original_observation(state):
    assert not collect(chain()).candidates(START + 46, 46, [state])


def fake_listener(monkeypatch, verdict='AdMob聚合', *, pid='42', queued_display=False, backlog=False):
    import ad_replay
    tick = [0.0]
    def monotonic():
        tick[0] += .4
        return tick[0]
    monkeypatch.setattr(ad_replay.time, 'monotonic', monotonic)
    monkeypatch.setattr(ad_replay.time, 'time', lambda: START + tick[0])
    monkeypatch.setattr(ad_replay, 'current_budget', lambda: None)
    monkeypatch.setattr(ad_replay, 'REPLAY_LOG_QUEUE_POLL_SECONDS', 0)
    stopped = Mock(return_value=(True, 'ok'))
    monkeypatch.setattr(ad_replay, 'force_stop_app', stopped)
    proc = Mock(); proc.poll.return_value = None
    monkeypatch.setattr(ad_replay, 'start_logcat_stream', lambda *a: proc)
    close = Mock(); monkeypatch.setattr(ad_replay, 'stop_logcat_stream', close)
    monkeypatch.setattr(ad_replay.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout='', stderr=''))
    monitor = SimpleNamespace(reset=lambda *, launch_started_at: None, poll=lambda: {'ok': True}, observe_log_line=lambda _: None)
    monkeypatch.setattr(ad_replay, 'PackageRuntimeMonitor', lambda *a, **kw: monitor)
    probe = Mock(return_value=pid); monkeypatch.setattr(ad_replay, 'main_process_pid', probe)
    ex = ReplayExpectation.from_values('unit', '', verdict)
    def reader(_, q):
        for text in chain(): q.put(text)
        if queued_display:
            if backlog:
                for _ in range(520): q.put(line('noise', 46))
            for status in ('load_start', 'load_success', 'display_start', 'display_success'):
                q.put(line('ZGSDK.mediationEvent: mediation_call_status extra = ' + json.dumps({
                    'status': status, 'platform': 'ADMOB', 'adType': 'interstitial',
                    'adUnitId': 'unit', 'session_id': 's'}), 46))
            # The error streak is already eligible when the first batch drains;
            # a display behind the 512-line cap must still be consumed first.
            tick[0] = 50.0
    monkeypatch.setattr(ad_replay, '_start_logcat_reader', reader)
    result = ad_replay.run_ad_replay_check(PACKAGE, '10001', ex, timeout_seconds=90)
    close.assert_called_once(); stopped.assert_called_once()
    return result, probe


@pytest.mark.parametrize('verdict', ['AdMob聚合', 'TopOn聚合', 'TradPlus聚合', 'LevelPlay聚合', 'IronSource聚合', 'Fyber聚合'])
def test_listener_extends_guard_to_supported_mediations(monkeypatch, verdict):
    result, probe = fake_listener(monkeypatch, verdict)
    assert result['code'] == CODE and not result['ok']
    assert 45 <= result['elapsed_seconds'] < 65
    assert result['runtime']['crashed'] is False
    assert result['interstitial']['expected_ids'] == ['unit']
    probe.assert_called_once()


@pytest.mark.parametrize('pid', ['', '99'])
def test_wrong_or_unreadable_current_main_process_does_not_end_early(monkeypatch, pid):
    result, probe = fake_listener(monkeypatch, pid=pid)
    assert result['code'] != CODE
    assert probe.call_count <= 3


@pytest.mark.parametrize('backlog', [False, True])
def test_real_display_and_queued_callbacks_prevent_activity_failure(monkeypatch, backlog):
    result, _ = fake_listener(monkeypatch, queued_display=True, backlog=backlog)
    assert result['ok'] and result['code'] == 'AGGREGATION_REPLAY_SUCCESS'


def test_activity_error_is_visible_without_platform_keyword():
    assert is_replay_diagnostic_line(error(46), ReplayExpectation.from_values('unit', '', 'AdMob聚合'))


def test_activity_failure_stops_id_rotation_without_resubmitting(monkeypatch):
    from gui import APKToolApp
    app = object.__new__(APKToolApp)
    app._automation_replay_id_candidates = {'interstitial': ['a', 'b', 'c']}
    app._automation_stop_event = Event()
    app._automation_fields = {'插屏聚合id': 'a'}
    app._automation_context_version = 1
    for name in ['_automation_report_event', '_safe_after', '_automation_log',
                 '_automation_render_fields', '_automation_fill_asana_sync']:
        setattr(app, name, Mock())
    app._automation_submit_backend_sync = Mock()
    app._automation_replay_sync = Mock(return_value={'ok': False, 'code': CODE,
        'interstitial': {'required': True, 'displayed': False, 'request_observed': False},
        'rewarded': {'required': False, 'displayed': False}})
    result = app._automation_replay_with_id_rotation_sync()
    assert result['code'] == CODE
    app._automation_replay_sync.assert_called_once()
    app._automation_submit_backend_sync.assert_not_called()
    assert app._automation_fields['插屏聚合id'] == 'a'
