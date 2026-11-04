from copy import deepcopy
import json

import pytest

from chain_acceptance import (RECEIPT_FIELDS, audit_report, read_local_receipt,
                              summarize_chains)
from automation_diagnostics import analyze_reports, render_text


def event(stage, details=None, *, diagnostic=None, status='', at='2026-10-28T10:01:00+08:00'):
    return {'stage': stage, 'at': at, 'data': {'details': details or {},
            'diagnostic': diagnostic or {}, 'status': status}}


def replay(inter=True, reward=True, *, code='AGGREGATION_REPLAY_SUCCESS'):
    return event('replay_attempt', {'code': code, 'ok': code.startswith('AGGREGATION_REPLAY_'),
        'interstitial': {'required': True, 'displayed': inter},
        'rewarded': {'required': True, 'displayed': reward}})


def report(*, events=None, **kwargs):
    return {'package_name': 'com.example.game', 'mode': 'batch', 'loaded_rules_version': 'v53',
            'status': 'success', 'result_code': 'AGGREGATION_REPLAY_SUCCESS',
            'started_at': '2026-10-28T10:00:00+08:00', 'finished_at': '2026-10-28T10:05:00+08:00',
            '_report_path': '/tmp/example.json', 'events': events if events is not None else [replay()],
            **kwargs}


def receipt():
    payload = {key: None for key in RECEIPT_FIELDS}
    payload.update(package_name='com.example.game', aggr_platform='admob',
                   aggr_chaping_id='secret-inter', aggr_jilishipin_id='secret-reward',
                   af_key='RealAlphabeticKey', activity_main_page='com.example.Main')
    return {'package_name': 'com.example.game', 'created_at': '2026-10-28T10:00:30+08:00',
            'verified': True, 'submitted': payload, 'after': deepcopy(payload)}


def submitted(**kwargs):
    kwargs.setdefault('diagnostic', {'af_key_check': {'status': 'verified'}})
    return event('backend_submitted', {'snapshot_path': '/tmp/receipt.json'}, status='success', **kwargs)


def check_receipt(data=None, *, submission=None):
    return audit_report(report(events=[submission or submitted(), replay()]),
                        receipt_loader=lambda path: data if data is not None else receipt())['backend']


def codes(check):
    return {issue['code'] for issue in check['issues']}


def test_full_success_and_partial_success_follow_existing_business_rule():
    assert audit_report(report())['replay']['status'] == 'consistent'
    row = report(events=[replay(True, False, code='AGGREGATION_REPLAY_PARTIAL_SUCCESS')],
                 result_code='AGGREGATION_REPLAY_PARTIAL_SUCCESS')
    assert audit_report(row)['replay']['status'] == 'consistent'


@pytest.mark.parametrize('inter,reward', [(False, False), (True, False), (False, True)])
def test_full_success_requires_saved_display_records_for_all_required_formats(inter, reward):
    assert codes(audit_report(report(events=[replay(inter, reward)]))['replay']) == {
        'REPLAY_SUCCESS_WITHOUT_DISPLAY_RECORD'}


def test_successful_formats_can_be_locked_across_rotation_rounds():
    row = report(events=[replay(True, False, code='REPLAY_TIMEOUT'), replay(False, True)])
    assert audit_report(row)['replay']['status'] == 'consistent'


def test_environment_failure_display_flag_cannot_supply_missing_success_format():
    row = report(events=[replay(True, False, code='ADMOB_RESTORE_FAILED'), replay(False, True)])
    assert codes(audit_report(row)['replay']) == {'REPLAY_SUCCESS_WITHOUT_DISPLAY_RECORD'}


def test_missing_terminal_code_is_unknown_even_when_legacy_display_flags_exist():
    row = report(events=[replay(code='')])
    assert audit_report(row)['replay']['status'] == 'unknown'


@pytest.mark.parametrize('status,code', [('success', 'AGGREGATION_REPLAY_SUCCESS'),
    ('failed', 'AD_REPLAY_FAILED')])
def test_terminal_result_contradictions_are_found_in_both_directions(status, code):
    opposite = 'REPLAY_TIMEOUT' if status == 'success' else 'AGGREGATION_REPLAY_SUCCESS'
    row = report(status=status, result_code=code, events=[replay(),
        event('replay_rotation_finished', {'code': opposite})])
    assert codes(audit_report(row)['replay']) == {'REPLAY_RESULT_CONTRADICTION'}


@pytest.mark.parametrize('code', ['REPLAY_ENVIRONMENT_REVIEW', 'REPLAY_CANCELLED',
    'ADMOB_RESTORE_FAILED', 'USER_STOPPED', 'APP_CRASHED', 'AF_KEY_EMPTY'])
def test_protected_or_non_replay_failure_not_overridden_by_earlier_success(code):
    row = report(status='needs_review', result_code=code)
    assert audit_report(row)['replay']['status'] == 'not_applicable'


@pytest.mark.parametrize('value', [None, 'true', 1])
def test_legacy_or_ill_typed_display_metadata_stays_unknown(value):
    row = report(events=[replay(value, value)])
    assert audit_report(row)['replay']['status'] == 'unknown'


def test_prior_or_archive_metadata_alone_is_not_formal_replay_evidence():
    row = report(events=[event('pre_replay_display_evidence', {'observations': [{'displayed': True}]}),
        event('replay_archive_recheck', {'recovered': True, 'verified_types': ['rewarded']})])
    assert audit_report(row)['replay']['status'] == 'unknown'


def test_new_unfinished_replay_cannot_borrow_earlier_terminal_result():
    row = report(events=[replay(), event('replay_started')])
    assert audit_report(row)['replay']['status'] == 'unknown'


def test_running_attempt_is_pending_and_manual_replay_needs_no_submission():
    row = audit_report(report(status='running'))
    assert row['replay']['status'] == row['backend']['status'] == 'pending'
    assert audit_report(report(mode='manual_replay'))['backend']['status'] == 'not_applicable'


def test_verified_same_attempt_receipt_and_pure_letter_key_are_consistent():
    assert check_receipt()['status'] == 'consistent'


def test_readback_mismatch_lists_only_field_names_never_values():
    data = receipt()
    data['after']['af_key'] = 'DifferentSecretKey'
    check = check_receipt(data)
    assert codes(check) == {'BACKEND_READBACK_MISMATCH'}
    assert check['issues'][0]['fields'] == ['af_key']
    assert 'Secret' not in json.dumps(check)


@pytest.mark.parametrize('part', ['submitted', 'after', 'root'])
def test_receipt_identity_cannot_cross_packages(part):
    data = receipt()
    (data if part == 'root' else data[part])['package_name'] = 'com.other.game'
    assert codes(check_receipt(data)) == {'BACKEND_RECEIPT_PACKAGE_MISMATCH'}


@pytest.mark.parametrize('time', ['2026-10-27T10:00:30+08:00', '2026-10-28T10:02:00+08:00'])
def test_old_or_future_receipt_is_not_attributed_to_this_submission(time):
    data = receipt()
    data['created_at'] = time
    assert codes(check_receipt(data)) == {'BACKEND_RECEIPT_OUTSIDE_ATTEMPT'}


@pytest.mark.parametrize('time', [None, '', 'invalid', '2026-10-28T10:00:30'])
def test_unusable_receipt_time_is_insufficient_not_business_failure(time):
    data = receipt()
    data['created_at'] = time
    assert check_receipt(data)['status'] == 'unknown'


def test_microsecond_receipt_time_within_event_second_is_not_a_future_receipt():
    data = receipt()
    data['created_at'] = '2026-10-28T10:01:00.999999+08:00'
    assert check_receipt(data)['status'] == 'consistent'


def test_incomplete_receipt_does_not_pass_as_fully_verified():
    data = receipt()
    del data['after']['activity_main_page']
    assert check_receipt(data)['status'] == 'unknown'


def test_missing_historical_package_identity_is_insufficient_not_wrong_package():
    data = receipt()
    data.pop('package_name')
    assert check_receipt(data)['status'] == 'unknown'


def test_unverified_receipt_is_flagged_despite_successful_submission_event():
    data = receipt()
    data['verified'] = False
    assert codes(check_receipt(data)) == {'BACKEND_RECEIPT_NOT_VERIFIED'}


@pytest.mark.parametrize('key', ['currentLangCode', '1234567890', 'bad key'])
def test_bad_keys_in_saved_submission_are_detected(key):
    data = receipt()
    data['submitted']['af_key'] = data['after']['af_key'] = key
    assert codes(check_receipt(data)) == {'BACKEND_AF_KEY_INVALID'}


def test_candidate_key_cannot_ride_along_with_high_confidence_platform():
    sub = submitted(diagnostic={'af_key_check': {'status': 'candidate'}, 'aggregation': 'AdMob'})
    assert codes(check_receipt(submission=sub)) == {'BACKEND_AF_KEY_UNTRUSTED'}


def test_historical_key_without_saved_source_assessment_is_insufficient():
    assert check_receipt(submission=submitted(diagnostic={}))['status'] == 'unknown'


def test_empty_af_trial_and_single_selection_from_multiple_ids_are_allowed():
    data = receipt()
    data['submitted']['af_key'] = data['after']['af_key'] = None
    sub = submitted(diagnostic={'af_key_check': {'status': 'candidate'}, 'interstitial_count': 4})
    assert check_receipt(data, submission=sub)['status'] == 'consistent'


def test_advertisement_id_loss_detected_without_requiring_all_candidates_submitted():
    data = receipt()
    data['submitted']['aggr_chaping_id'] = data['after']['aggr_chaping_id'] = None
    sub = submitted(diagnostic={'interstitial_count': 4})
    assert codes(check_receipt(data, submission=sub)) == {'BACKEND_AD_ID_MISSING'}


def test_missing_or_failed_receipt_read_is_unknown():
    row = report(events=[submitted(), replay()])
    for loader in (lambda path: None, lambda path: {}):
        assert audit_report(row, receipt_loader=loader)['backend']['status'] == 'unknown'


def test_every_submission_in_attempt_is_checked_not_only_latest_success():
    bad = receipt()
    bad['after']['aggr_chaping_id'] = 'other-secret'
    row = report(events=[submitted(), submitted(), replay()])
    items = iter([bad, receipt()])
    result = audit_report(row, receipt_loader=lambda path: next(items))
    assert codes(result['backend']) == {'BACKEND_READBACK_MISMATCH'}


def test_summary_separates_actual_versions_modes_pending_and_unknown_without_mutation():
    rows = [report(), report(loaded_rules_version='v54'), report(mode='manual_replay'),
            report(status='running'), report(events=[])]
    before = deepcopy(rows)
    result = summarize_chains(rows)
    assert len(result['versions']) == 3
    assert result['counts']['replay'] == {'consistent': 3, 'pending': 1, 'unknown': 1}
    assert result['counts']['backend'] == {'unknown': 3, 'not_applicable': 1, 'pending': 1}
    assert rows == before


def test_diagnostics_uses_existing_entry_and_does_not_change_business_findings():
    row = report(events=[replay(False, False)], fields={'完整日志': 'raw-secret'})
    result = analyze_reports([row])
    assert result['findings'] == []
    text = render_text(result)
    assert '适配链路记录核对' in text and '缺少展示记录' in text
    assert 'raw-secret' not in text
    assert result['chain_acceptance']['counts']['replay'] == {'issue': 1}


def test_receipt_reader_restricts_location_handles_bad_json_and_symlinks(tmp_path):
    root = tmp_path / 'receipts'
    root.mkdir()
    inside, outside = root / 'receipt.json', tmp_path / 'secret.json'
    inside.write_text(json.dumps(receipt()))
    outside.write_text('{"secret":"never read"}')
    assert read_local_receipt(inside, root=root)['verified']
    assert read_local_receipt(outside, root=root) is None
    link = root / 'link.json'
    link.symlink_to(outside)
    assert read_local_receipt(link, root=root) is None
    inside.write_text('{bad json')
    assert read_local_receipt(inside, root=root) is None
    inside.write_bytes(b'\xff\xff')
    assert read_local_receipt(inside, root=root) is None
    inside.write_text('[]')
    assert read_local_receipt(inside, root=root) is None
    inside.write_text(' ' * (1024 * 1024 + 1))
    assert read_local_receipt(inside, root=root) is None
