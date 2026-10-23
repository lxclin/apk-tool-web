from unittest.mock import Mock
import pytest

from automation_adaptation import PRECHECK_BLACKLIST_REASONS, submit_precheck_blacklist_via_api


MISSING = object()
PACKAGE = 'com.example.blacklist'


def response(body):
    result = Mock()
    result.json.return_value = body
    return result


def submit_with_readbacks(values, *, reason_matches=True, original_a2=True, partial_submit_response=False):
    reason = PRECHECK_BLACKLIST_REASONS['IAP_ONLY']
    original = {'package_name': PACKAGE, 'a2_open': original_a2, 'ps': '人工备注',
                'aggr_platform': 'max', 'aggr_chaping_id': 'old-inter', 'aggr_jilishipin_id': 'old-reward',
                'activity_main_page': 'com.example.Main', 'af_key': 'existing-key'}
    def listed(record):
        return response({'code': 200, 'data': {'data': [record], 'total': 1}})
    submitted = {**original, 'block_ps': reason, 'a2_open': False}
    post_responses = [listed(original), response({'code': 200, 'data':
                     {'block_ps': reason} if partial_submit_response else submitted})]
    for value in values:
        record = {**submitted, 'block_ps': reason if reason_matches else 'different reason'}
        if value is MISSING:
            record.pop('a2_open')
        else:
            record['a2_open'] = value
        post_responses.append(listed(record))
    session = Mock()
    session.post.side_effect = post_responses
    session.get.return_value = response({'code': 200, 'message': 'success'})
    result = submit_precheck_blacklist_via_api(
        {'code': 'IAP_ONLY', 'package_name': PACKAGE}, api_url='https://backend.test/cp_adapt/list',
        x_token='x', token='t', session=session, readback_attempts=len(values), readback_delay_seconds=0,
    )
    return result, session, original


@pytest.mark.parametrize('value', [True, None, 0, 'false', 'False', '', MISSING])
def test_reason_alone_cannot_confirm_blacklist_success_without_boolean_a2_false(value):
    result, session, _ = submit_with_readbacks([value])
    assert not result['ok']
    assert result['code'] == 'PRECHECK_BLACKLIST_PARTIAL'
    assert result['reason_verified'] is True
    assert result['a2_disable_verified'] is False
    assert 'A2' in result['message']
    assert session.post.call_args_list[1].kwargs['json']['a2_open'] is False


@pytest.mark.parametrize('original', [True, False])
def test_verified_blacklist_disables_a2_and_preserves_existing_adaptation_parameters(original):
    result, session, before = submit_with_readbacks([False], original_a2=original)
    assert result['ok'] and result['a2_disable_verified']
    payload = session.post.call_args_list[1].kwargs['json']
    assert payload['a2_open'] is False
    for key in ('ps', 'aggr_platform', 'aggr_chaping_id', 'aggr_jilishipin_id', 'activity_main_page', 'af_key'):
        assert payload[key] == before[key]
    session.get.assert_called_once()


def test_a2_false_without_matching_block_reason_is_not_success():
    result, _, _ = submit_with_readbacks([False], reason_matches=False)
    assert not result['ok']


def test_delayed_a2_update_succeeds_only_after_matching_readback():
    result, session, _ = submit_with_readbacks([True, False])
    assert result['ok'] and result['a2_disable_verified']
    assert session.post.call_count == 4


def test_partial_submit_echo_still_requires_authoritative_readback():
    result, session, _ = submit_with_readbacks([False], partial_submit_response=True)
    assert result['ok']
    assert session.post.call_count == 3


@pytest.mark.parametrize('verified, ok, expected', [(True, True, True), (False, True, False), (True, False, True), (None, True, False)])
def test_asana_claims_a2_closed_only_after_successful_readback(verified, ok, expected):
    from auto_asana.main import build_precheck_asana_comment
    comment = build_precheck_asana_comment({'code': 'IAP_ONLY', 'package_name': PACKAGE,
                                          'backend_blacklist': {'ok': ok, 'a2_disable_verified': verified}})
    assert ('A2 已关闭' in comment) is expected
