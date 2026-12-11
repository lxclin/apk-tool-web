from copy import deepcopy
import json
import xml.etree.ElementTree as ET

import pytest

from max_preferences import parse_max_preferences
from max_bucket_config import current_max_initialization_evidence, apply_cache_candidates
from automation_adaptation import build_aggregation_assessment, detection_field_issue

LAUNCH = 1794909549642
RESPONSE = LAUNCH + 12000
CLASSES = ['com.applovin.mediation.adapters.GoogleMediationAdapter',
           'com.applovin.mediation.adapters.FacebookMediationAdapter']


def configs():
    mcode = f'2!v3!944004934.{RESPONSE}!opaque-token'
    return [dict(status=200, mcode=mcode, auto_init_adapters=[{'class': c} for c in CLASSES]),
            dict(status=200, mcode=mcode, signal_providers=[{'class': c} for c in CLASSES])]


def xml(pair, provider=None):
    root = ET.Element('map')
    ET.SubElement(root, 'long', name='com.applovin.sdk.last_launch_timestamp', value=str(LAUNCH))
    for name, body in zip(['auto_init_adapters', 'signal_providers'], pair):
        ET.SubElement(root, 'string', name='com.applovin.sdk.mediation.'+name).text = json.dumps(body)
    if provider:
        ET.SubElement(root, 'string', name='mediation_provider').text = provider
    return ET.tostring(root)


def test_same_session_max_responses_confirm_platform_without_guessing_id_types():
    prefs = parse_max_preferences(xml(configs()))
    proof = current_max_initialization_evidence(prefs, now_ms=RESPONSE+10000)
    assert proof and proof['adapter_classes'] == sorted(CLASSES)
    assert 'opaque-token' not in json.dumps(proof)
    result = apply_cache_candidates({'最终判断': '未检测到主要聚合平台'},
        ['0c1935ee7bd01c2b'], prefs, package='com.nebula.ropesort',
        runtime_evidence=[], initialization_evidence=proof)
    assert result['最终判断'].startswith('MAX聚合（本次SDK聚合响应')
    assert result['_max_cache_evidence']['platform_confirmed']
    assert not result.get('插屏聚合id') and not result.get('激励视频聚合id')
    assert detection_field_issue(result)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert not build_aggregation_assessment(result)['auto_submit']


@pytest.mark.parametrize('case', ['different_session', 'failed_response', 'only_signals',
    'test_only', 'foreign_class', 'non_max'])
def test_partial_conflicting_and_test_initialization_does_not_confirm_max(case):
    pair = configs()
    if case == 'different_session': pair[1]['mcode'] += '-different'
    if case == 'failed_response': pair[0]['status'] = 500
    if case == 'only_signals': pair[0].pop('auto_init_adapters')
    if case == 'test_only':
        for row in pair[0]['auto_init_adapters']: row['is_testing'] = True
    if case == 'foreign_class': pair[0]['auto_init_adapters'] = [{'class': 'com.other.Adapter'}]
    prefs = parse_max_preferences(xml(pair, provider='admob' if case == 'non_max' else None))
    assert current_max_initialization_evidence(prefs, now_ms=RESPONSE+1000) is None


@pytest.mark.parametrize('case', ['expired', 'future', 'before_launch', 'no_launch'])
def test_initialization_must_belong_to_this_launch_and_be_fresh(case):
    prefs = parse_max_preferences(xml(configs()))
    now = RESPONSE+1000
    if case == 'expired': now = LAUNCH+180001
    if case == 'future': now = RESPONSE-1
    if case == 'before_launch': prefs['timestamp'] = RESPONSE+1
    if case == 'no_launch': prefs['timestamp'] = 0
    assert current_max_initialization_evidence(prefs, now_ms=now) is None


@pytest.mark.parametrize('url', ['https://prod-mediate-events.applovin.com/1.0/event/serr?id=x',
    'https://prod-mediate-events.applovin.com.evil/1.0/event/serr?id=x',
    'https://example.com/1.0/event/serr?id=x'])
def test_consumed_auto_init_needs_exact_max_endpoint_and_multiple_native_adapters(url):
    pair = configs()
    pair[0] = {}
    pair[1]['serr_urls'] = [url]
    proof = current_max_initialization_evidence(parse_max_preferences(xml(pair)), now_ms=RESPONSE+1000)
    assert bool(proof) is url.startswith('https://prod-mediate-events.applovin.com/')
