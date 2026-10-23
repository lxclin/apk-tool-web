import pytest
from rule_evaluation import reviewed_metrics, sdk_anchors, ids
from recognition_rules import rule_identity, RULESET_VERSION
from automation_diagnostics import field_snapshot


def sample(predicted='unknown'):
    return {'file': 'day/run.logcat.log', 'sha256': 'same-input',
            'after': {'platform': predicted, 'ad_units': {'插屏聚合id': ['inter-real'], '激励视频聚合id': []}}}


def label(platform='max'):
    return {'day/run.logcat.log': {'platform': platform, 'sha256': 'same-input',
                                 'reviewer': 'independent-reviewer', 'basis': 'manual device verification'}}


def test_no_labels_never_claim_accuracy():
    result = reviewed_metrics([sample('max')], {}, 'after')
    assert result['correct_rate'] is None
    assert result['reviewed_runs'] == 0


def test_future_report_rule_identity_and_candidate_state_without_ids():
    identity = rule_identity()
    assert identity['version'] == RULESET_VERSION
    assert len(identity['disk_source_sha256']) == 64
    result = field_snapshot({'_recognition_rules': identity,
                             '_max_prefs_pending_validation': True, '激励视频聚合id': 'secret-id'})
    assert result['recognition_rules'] == identity
    assert result['candidate_pending_validation']
    assert 'secret-id' not in str(result)


def test_misses_wrong_platform_and_unknown_false_positives_distinguished():
    assert reviewed_metrics([sample()], label(), 'after')['missed_platform'] == 1
    assert reviewed_metrics([sample('admob')], label(), 'after')['wrong_platform'] == 1
    result = reviewed_metrics([sample('max')], label('none'), 'after')
    assert result['confirmed_absence_false_positives'] == 1
    assert result['correct_rate'] == 0
    assert reviewed_metrics([sample('max')], label('unknown'), 'after')['correct_rate'] is None


def test_stale_or_unreviewed_labels_rejected():
    labels = label()
    labels['day/run.logcat.log']['sha256'] = 'old-input'
    with pytest.raises(ValueError):
        reviewed_metrics([sample()], labels, 'after')
    labels = label()
    labels['day/run.logcat.log']['reviewer'] = ''
    with pytest.raises(ValueError):
        reviewed_metrics([sample()], labels, 'after')


def test_incomplete_id_truth_does_not_make_unseen_ids_errors():
    labels = label()
    labels['day/run.logcat.log']['ad_units'] = {'激励视频聚合id': ['reward-real']}
    result = reviewed_metrics([sample()], labels, 'after')
    assert result['reviewed_expected_ids'] == 1
    assert result['reviewed_ids_found'] == 0
    assert result['extra_ids_on_complete_labels'] == 0
    labels['day/run.logcat.log']['complete_ad_units'] = True
    assert reviewed_metrics([sample()], labels, 'after')['extra_ids_on_complete_labels'] == 1


def test_anchors_exclude_copies_old_rounds_other_pids_and_prepare_events():
    start = '10-16 09:00:00.000 123 123 I ZGSDK.AutoDetector: 开始聚合平台检测...'
    provider = '10-16 09:00:00.100 123 123 D AppLovinSdk: Mediation Provider: max'
    display = '10-16 09:00:00.200 123 123 D AppLovinSdk: [CommunicatorService] type=DID_DISPLAY, max_ad_unit_id=0123456789abcdef, ad_format=INTER'
    assert sdk_anchors([start, provider, display])['displayed_units']['插屏聚合id'] == ['0123456789abcdef']
    assert not sdk_anchors([start, provider, display, start.replace('123', '456')])['max_provider']
    result = sdk_anchors([start, provider.replace('AppLovinSdk:', 'ZGSDK.AutoMediaDetect: AppLovinSdk:'),
                          display.replace('DID_DISPLAY', 'WILL_DISPLAY')])
    assert not result['max_provider']
    assert not any(result['displayed_units'].values())


def test_measure_all_platform_ids_without_sdk_keys_or_placeholders():
    assert ids({'插屏聚合id': '1234567, b123456789abcde, inter', 'SDK Key': 'secret'}) == {
        '插屏聚合id': ['1234567', 'b123456789abcde'], '激励视频聚合id': []}


def test_evaluation_reads_received_layout_and_skips_incomplete_logs(tmp_path):
    from rule_evaluation import evaluate, ROOT
    import json
    baseline = tmp_path/'baseline'
    baseline.mkdir()
    for name in ('adb_pusher.py', 'automation_adaptation.py'):
        (baseline/name).write_bytes((ROOT/name).read_bytes())
    logs = tmp_path/'received'
    for run, status in (('a'*12, 'complete'), ('b'*12, 'partial')):
        folder = logs/('c'*32)/run
        folder.mkdir(parents=True)
        (folder/'logcat.log').write_text('ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台\n')
        (folder/'manifest.json').write_text(json.dumps({'package_name':'com.example.game', 'log_status':status}))
    result = evaluate(baseline, logs, tmp_path/'output', repeats=1)
    assert result['dataset_runs'] == 1
    assert result['samples'][0]['package'] == 'com.example.game'


def test_evaluation_excludes_local_recovered_and_still_recording_logs(tmp_path):
    from rule_evaluation import evaluate, ROOT
    import json
    baseline = tmp_path/'baseline'
    baseline.mkdir()
    for name in ('adb_pusher.py', 'automation_adaptation.py'):
        (baseline/name).write_bytes((ROOT/name).read_bytes())
    logs = tmp_path/'automation_logs'
    day = logs/'day'
    reports = tmp_path/'automation_reports'/'day'
    day.mkdir(parents=True)
    reports.mkdir(parents=True)
    for name, status, interrupted in [('clean', 'success', False), ('gap', 'success', True), ('active', 'running', False)]:
        (day/(name+'.logcat.log')).write_text('ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台\n')
        (reports/(name+'.json')).write_text(json.dumps({'status': status, 'events': [
            {'stage': 'raw_log_archive_finished', 'data': {'details': {'status': 'stopped', 'had_interruptions': interrupted}}}]}))
    result = evaluate(baseline, logs, tmp_path/'out', repeats=1)
    assert result['dataset_runs'] == 1
    assert result['samples'][0]['file'] == 'day/clean.logcat.log'
