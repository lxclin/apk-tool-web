from threading import Event
from unittest.mock import Mock

import pytest

from automation_adaptation import build_backend_submission_payload, validate_backend_fields
from backend_write_guard import FIELDS, BackendWriteJournal
from multi_mediation import INSERT, REWARD, admob_preferences_trial, trial_candidates
from multi_platform_workflow import PlatformTrialBackend, run_platform_trials, same_record


PACKAGE = 'com.example.multimediation'
PARAMS = {
    'max': {INSERT: '0123456789abcdef', REWARD: 'fedcba9876543210'},
    'topon': {INSERT: 'n1exampleinter', REWARD: 'n1examplereward'},
}


def candidates():
    return trial_candidates({
        '_multi_mediation_parameters': PARAMS,
        '最终判断': 'TopOn聚合',
        '初始Activity': PACKAGE + '.Launcher',
        '归因平台': 'Adjust',
        'AppLovin SDK Key': 'K' * 86,
    }, PACKAGE)


def record(platform='topon'):
    data = dict.fromkeys(FIELDS)
    data.update(package_name=PACKAGE, aggr_platform=platform, ps='manual note',
                aggr_chaping_id=PARAMS[platform][INSERT], aggr_jilishipin_id=PARAMS[platform][REWARD])
    return data


class FakeBackend:
    package = PACKAGE

    def __init__(self, current=None, params=PARAMS):
        self.current = record() if current is None else current
        self.params = params
        self.state = None
        self.writes = []
        self.restores = 0

    def read(self):
        return dict(self.current)

    def load_pending(self):
        return self.state

    def submit(self, fields, *, original, previous, **kwargs):
        if not same_record(previous, self.current):
            return {'ok': False, 'code': 'BACKEND_PROTECTION_FAILED', 'message': 'changed'}
        payload = build_backend_submission_payload(fields, self.package)
        changes = {key: payload[key] for key in ('aggr_platform', 'aggr_chaping_id', 'aggr_jilishipin_id')}
        platform = changes['aggr_platform']
        assert changes['aggr_chaping_id'] == self.params[platform][INSERT]
        assert changes['aggr_jilishipin_id'] == self.params[platform][REWARD]
        self.current.update(changes)
        self.state = {'original': original, 'previous': previous, 'proposed': self.read()}
        self.writes.append(platform)
        return {'ok': True, 'backend_record': self.read()}

    def restore(self):
        if not self.state:
            return {'ok': True, 'code': 'NO_PENDING_TRIAL'}
        if not any(same_record(row, self.current) for row in self.state.values()):
            return {'ok': False, 'code': 'BACKEND_PROTECTION_FAILED', 'review': True}
        self.current = self.state['original']
        self.state = None
        self.restores += 1
        return {'ok': True, 'code': 'PLATFORM_TRIAL_RESTORED'}

    def finish(self):
        self.state = None


def run(backend, replay, stop=None):
    return run_platform_trials(backend, PARAMS, candidates(),
        stop_event=stop or Event(), replay=replay, admit=lambda *_: True,
        cleanup=lambda: True, report=Mock())


def result(code, *, ok=False, displayed=False):
    return {'ok': ok, 'code': code, 'replay_environment': 'normal',
            'interstitial': {'displayed': displayed}, 'rewarded': {'displayed': False}}


@pytest.fixture
def admob_fields():
    app_id = 'ca-app-pub-5390451356176712~7615025814'
    units = {INSERT: 'ca-app-pub-5390451356176712/3908603144',
             REWARD: 'ca-app-pub-5390451356176712/5046054833'}
    return {
        '最终判断': 'AdMob聚合（目标包聚合配置候选，待验证）',
        '初始Activity': PACKAGE + '.Launcher', '归因平台': 'Adjust', **units,
        '广告ID识别来源': 'admob_preferences',
        '广告ID来源详情': {kind: {'package': PACKAGE, 'platform': 'admob'} for kind in units},
        '_detector_package': PACKAGE, '_autodetector_report_complete': True,
        '_admob_prefs_pending_validation': True, '_admob_prefs_app_id': app_id,
        '_admob_config_app_id': app_id,
        '_admob_prefs_ad_units': {kind: [unit] for kind, unit in units.items()},
    }


@pytest.mark.parametrize('displayed', [True, False])
@pytest.mark.parametrize('mixed', [True, False])
def test_admob_candidate_uses_guarded_trial_and_only_keeps_verified_write(admob_fields, displayed, mixed):
    if mixed:
        admob_fields.update(最终判断='', 广告ID识别来源='', **{INSERT: '', REWARD: ''},
                            _topon_config_candidate=True, _topon_sdk_candidate=True,
                            _admob_prefs_candidate=True, _admob_prefs_package=PACKAGE)
    known, trials = admob_preferences_trial(admob_fields, PACKAGE)
    assert len(trials) == 1
    platform, fields, af_only = trials[0]
    assert platform == 'admob' and not af_only
    assert validate_backend_fields(admob_fields, PACKAGE)
    assert validate_backend_fields(fields, PACKAGE)
    assert not validate_backend_fields(fields, PACKAGE, allow_admob_preferences_trial=True)
    original = dict.fromkeys(FIELDS)
    original.update(package_name=PACKAGE, ps='manual note')
    backend = FakeBackend(current=dict(original), params=known)
    replay = Mock(return_value=result(
        'AGGREGATION_REPLAY_PARTIAL_SUCCESS' if displayed else 'REPLAY_TIMEOUT',
        ok=displayed, displayed=displayed))
    outcome = run_platform_trials(backend, known, trials, stop_event=Event(), replay=replay,
                                  admit=lambda *_: True, cleanup=lambda: True, report=Mock())
    assert outcome['ok'] == displayed
    assert backend.writes == ['admob']
    assert backend.restores == (0 if displayed else 1)
    assert backend.current['ps'] == 'manual note'
    assert backend.current['aggr_platform'] == ('admob' if displayed else None)


@pytest.mark.parametrize('changes', [
    {'_detector_package': 'com.other.app'},
    {'_admob_config_app_id': 'ca-app-pub-5390451356176712~7654321098'},
    {'_autodetector_report_complete': False},
    {'_runtime_code': 'APP_CRASHED'},
    {'_topon_config_candidate': True},
    {INSERT: 'ca-app-pub-5390451356176712/0987654321'},
])
def test_admob_candidate_requires_matching_complete_package_evidence(admob_fields, changes):
    assert admob_preferences_trial(dict(admob_fields, **changes), PACKAGE) == ({}, [])


@pytest.mark.parametrize('changes', [
    {'最终判断': 'TopOn聚合（有效策略已确认）'},
    {'_topon_init_call_detected': True},
    {'_topon_config_scope': {'package': PACKAGE, 'app_id': 'h12345678'}},
    {'_topon_presets_pending_validation': True},
    {'_aggregation_evidence_conflict': 'multiple providers'},
    {'_sdk_detection_evidence': {'admob_module_load_failed': True}},
    {'_admob_prefs_package': 'com.other.app'},
    {'_admob_prefs_ad_units': {INSERT: ['ca-app-pub-1111111111111111/3908603144']}},
])
def test_topon_mixed_admob_trial_requires_owned_config_and_no_strong_conflict(admob_fields, changes):
    admob_fields.update(最终判断='', 广告ID识别来源='', **{INSERT: '', REWARD: ''},
                        _topon_config_candidate=True, _topon_sdk_candidate=True,
                        _admob_prefs_candidate=True, _admob_prefs_package=PACKAGE)
    assert admob_preferences_trial(dict(admob_fields, **changes), PACKAGE) == ({}, [])


@pytest.mark.parametrize('code', ['AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'])
def test_max_wins_first_even_when_original_and_detection_are_topon(code):
    backend = FakeBackend()
    replay = Mock(return_value=result(code, ok=True, displayed=True))
    assert run(backend, replay)['winning_platform'] == 'max'
    assert replay.call_args.args[0] == 'max'
    assert backend.writes == ['max'] and backend.restores == 0
    assert backend.current['ps'] == 'manual note' and backend.state is None


def test_normal_max_no_display_tries_topon_and_retains_verified_winner():
    backend = FakeBackend()
    replay = Mock(side_effect=[result('REPLAY_TIMEOUT'),
                               result('AGGREGATION_REPLAY_SUCCESS', ok=True, displayed=True)])
    assert run(backend, replay)['winning_platform'] == 'topon'
    assert backend.writes == ['max', 'topon'] and backend.state is None


@pytest.mark.parametrize(('code', 'writes'), [
    ('REPLAY_NOT_TRIGGERED', ['max', 'topon']),
    ('APP_CRASHED', ['max']),
    ('LOGCAT_ENDED', ['max']),
    ('REPLAY_CONFIGURATION_CHANGED', ['max']),
])
def test_no_success_restores_original_and_environment_blockers_do_not_switch(code, writes):
    backend = FakeBackend()
    outcome = run(backend, Mock(return_value=result(code)))
    assert not outcome['ok'] and backend.writes == writes
    assert backend.current == record() and backend.restores == 1 and backend.state is None


def test_cancellation_after_max_write_restores_without_trying_topon():
    backend = FakeBackend()
    stop = Event()
    def replay(*_):
        stop.set()
        return result('REPLAY_CANCELLED')
    assert not run(backend, replay, stop)['ok']
    assert backend.writes == ['max'] and backend.current == record()


def test_pending_request_does_not_trigger_fallback():
    backend = FakeBackend()
    active = result('REPLAY_TIMEOUT')
    active['rewarded']['request_in_flight'] = True
    assert not run(backend, Mock(return_value=active))['ok']
    assert backend.writes == ['max'] and backend.current == record()


def test_concurrent_edit_blocks_fallback_and_rollback():
    backend = FakeBackend()
    def replay(*_):
        backend.current['ps'] = 'new edit while playing'
        return result('REPLAY_TIMEOUT')
    outcome = run(backend, replay)
    assert outcome['code'] == 'BACKEND_PROTECTION_FAILED'
    assert backend.writes == ['max'] and backend.restores == 0
    assert backend.current['ps'] == 'new edit while playing' and backend.state


def test_backend_recovery_reuses_saved_baseline_only_for_owned_trial(tmp_path, monkeypatch):
    backend = PlatformTrialBackend(PACKAGE, api_url='https://backend.invalid/cp_adapt/list',
        x_token='test', token='test', user_name='test', journal=BackendWriteJournal(tmp_path))
    original, proposed = record(), record('max')
    backend.prepare(original, original, proposed)
    monkeypatch.setattr(backend, 'read', lambda: dict(proposed, ps='another editor'))
    restore = Mock(return_value={'ok': True})
    monkeypatch.setattr('multi_platform_workflow.clear_backend_adaptation_via_api', restore)
    assert not backend.restore()['ok']
    restore.assert_not_called()
    assert backend.path.exists()
    monkeypatch.setattr(backend, 'read', lambda: proposed)
    assert backend.restore()['ok']
    assert restore.call_args.kwargs['expected_record'] == proposed
    assert restore.call_args.kwargs['restore_record'] == original
    assert not backend.path.exists()


def test_guarded_switch_replaces_aggregation_as_a_set_and_retains_other_fields(tmp_path, monkeypatch):
    from automation_adaptation import prepare_protected_backend_write

    original = dict(record(), af_key='ExistingVerifiedKey', activity_guide_page='guide')
    payload = dict(original, aggr_platform='max', aggr_chaping_id=None,
        aggr_jilishipin_id=PARAMS['max'][REWARD], af_key=None, ps=None, activity_guide_page=None)
    journal = BackendWriteJournal(tmp_path)
    kwargs = dict(api_url='https://backend.invalid/cp_adapt/list', headers={},
                  payload=payload, timeout_seconds=10, journal=journal,
                  expected_record=original, platform_trial=True)
    monkeypatch.setattr('automation_adaptation._find_backend_package_record', lambda *a, **k: original)
    prepared, _ = prepare_protected_backend_write(object(), **kwargs)
    assert prepared['aggr_platform'] == 'max' and prepared['aggr_chaping_id'] is None
    assert prepared['af_key'] == original['af_key']
    assert prepared['ps'] == original['ps'] and prepared['activity_guide_page'] == 'guide'

    monkeypatch.setattr('automation_adaptation._find_backend_package_record',
                        lambda *a, **k: dict(original, ps='another editor'))
    with pytest.raises(ValueError, match='后台记录已变化'):
        prepare_protected_backend_write(object(), **kwargs)


def test_acceptance_checks_only_the_winning_platforms_required_formats():
    from chain_acceptance import _replay_check

    def event(platform, code, inter, reward):
        return {'stage': 'replay_attempt', 'data': {'details': {
            'platform': platform, 'code': code, 'interstitial': inter, 'rewarded': reward}}}
    missing = {'required': True, 'displayed': False}
    displayed = {'required': True, 'displayed': True}
    attempts = [event('max', 'REPLAY_TIMEOUT', missing, missing),
                event('topon', 'AGGREGATION_REPLAY_SUCCESS', {}, displayed)]
    assert _replay_check({'status': 'success', 'result_code': 'AGGREGATION_REPLAY_SUCCESS'},
                         attempts)['status'] == 'consistent'
