import copy
import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import pytest
from admob_preferences import parse_admob_preferences, supplement_admob_preferences
from automation_adaptation import detection_field_issue, build_aggregation_assessment, empty_aggregation_download_note

APP = 'ca-app-pub-2168678535449922~6909782023'
INTER = 'ca-app-pub-2168678535449922/9959620182'
REWARD = 'ca-app-pub-2168678535449922/5235962456'


def config():
    return {'app_id': APP, 'ad_unit_id_settings': [
        {'ad_unit_id': INTER, 'format': 'interstitial', 'is_mediation': True, 'mediation_config': {'ad_networks': [{'adapter_class_names': ['com.example.Adapter']}]}},
        {'ad_unit_id': REWARD, 'format': 'rewarded', 'is_mediation': True, 'mediation_config': {'ad_networks': [{'adapter_class_names': ['com.example.Adapter']}]}}
    ]}


def xml(body):
    root = ET.Element('map')
    ET.SubElement(root, 'string', name='app_settings_json').text = json.dumps(body)
    return ET.tostring(root, encoding='unicode')


def fake_runner(body, shared=False, root_fallback=False):
    def run(args, **kwargs):
        assert 0 < kwargs['timeout'] <= 2
        if '--uid' in args:
            text = 'package:com.demo uid:10360\n'
            if shared:
                text += 'package:com.other uid:10360\n'
        elif 'run-as' in args and root_fallback:
            return SimpleNamespace(returncode=1, stdout='')
        else:
            text = xml(body)
        return SimpleNamespace(returncode=0, stdout=text)
    return run


def test_per_unit_marker_works_without_top_level_marker():
    result = parse_admob_preferences(xml(config()), APP)
    assert result['ad_units'] == {'插屏聚合id': [INTER], '激励视频聚合id': [REWARD]}


@pytest.mark.parametrize('marker', [False, None, 'true', 1])
def test_marker_must_be_boolean_true(marker):
    body = config()
    for u in body['ad_unit_id_settings']:
        u['is_mediation'] = marker
    assert not any(parse_admob_preferences(xml(body))['ad_units'].values())


@pytest.mark.parametrize('strategy', [{}, {'ad_networks': []}, {'ad_networks': ['word']}, {'ad_networks': [{}]}, None])
def test_empty_or_invalid_strategies_are_not_evidence(strategy):
    body = config()
    for u in body['ad_unit_id_settings']:
        u['mediation_config'] = strategy
    assert not any(parse_admob_preferences(xml(body))['ad_units'].values())


@pytest.mark.parametrize('kind', ['native', 'banner', 'app_open_ad'])
def test_non_target_formats_not_used(kind):
    body = config()
    for u in body['ad_unit_id_settings']:
        u['format'] = kind
    assert not any(parse_admob_preferences(xml(body))['ad_units'].values())


def test_root_marker_alone_does_not_confirm_units():
    body = config()
    body['is_mediation'] = True
    for u in body['ad_unit_id_settings']:
        del u['is_mediation']
    assert not any(parse_admob_preferences(xml(body))['ad_units'].values())


def test_id_type_conflict_and_app_id_conflict_rejected():
    body = config()
    body['ad_unit_id_settings'][1]['ad_unit_id'] = INTER
    with pytest.raises(ValueError):
        parse_admob_preferences(xml(body))
    with pytest.raises(ValueError):
        parse_admob_preferences(xml(config()), APP[:-1] + '4')


def test_wrong_publisher_and_app_id_as_unit_excluded():
    body = config()
    body['ad_unit_id_settings'][0]['ad_unit_id'] = APP
    body['ad_unit_id_settings'][1]['ad_unit_id'] = 'ca-app-pub-0000000000000000/5235962456'
    assert not any(parse_admob_preferences(xml(body))['ad_units'].values())


def test_xml_entities_and_rewarded_video_alias():
    body = config()
    body['extra'] = '<>&'
    body['ad_unit_id_settings'][1]['format'] = 'rewarded_video'
    assert parse_admob_preferences(xml(body))['ad_units']['激励视频聚合id'] == [REWARD]


@pytest.mark.parametrize('fallback', [False, True])
def test_unknown_platform_restored_as_pending_not_auto_submission(fallback):
    fields = {'最终判断': '未检测到主要聚合平台', '初始Activity': 'com.demo.Main', '归因平台': 'Adjust', '_google_play_installs': 1000000}
    supplement_admob_preferences(fields, 'adb', '10360', runner=fake_runner(config(), root_fallback=fallback))
    assert fields['插屏聚合id'] == INTER
    assert fields['激励视频聚合id'] == REWARD
    assert fields['_admob_prefs_pending_validation']
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert build_aggregation_assessment(fields)['auto_submit'] is False
    assert empty_aggregation_download_note(fields) == ''


def test_shared_uid_no_evidence():
    fields = {}
    supplement_admob_preferences(fields, 'adb', '10360', runner=fake_runner(config(), shared=True))
    assert not fields.get('_admob_prefs_candidate')


@pytest.mark.parametrize('verdict', ['MAX聚合', 'TopOn聚合', 'TradPlus聚合'])
def test_other_explicit_platform_untouched(verdict):
    fields = {'最终判断': verdict}
    def fail(*args, **kwargs):
        raise AssertionError('should skip')
    supplement_admob_preferences(fields, 'adb', '10360', runner=fail)
    assert fields == {'最终判断': verdict}


def test_complete_explicit_admob_keeps_ids_and_submission_state():
    fields = {'最终判断':'AdMob聚合','插屏聚合id':'existing-inter','激励视频聚合id':'existing-reward'}
    supplement_admob_preferences(fields, 'adb', '10360', runner=fake_runner(config()))
    assert fields['插屏聚合id'] == 'existing-inter'
    assert not fields.get('_admob_prefs_pending_validation')
    assert fields['_admob_prefs_candidate']


def test_other_platform_hint_keeps_platform_empty_and_retains_separate_candidates():
    fields = {'最终判断':'未检测到主要聚合平台','_topon_config_candidate':True}
    supplement_admob_preferences(fields, 'adb', '10360', runner=fake_runner(config()))
    assert fields['最终判断'] == '未检测到主要聚合平台'
    assert not fields.get('插屏聚合id')
    assert fields['_admob_prefs_ad_units']['插屏聚合id'] == [INTER]
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'


@pytest.mark.parametrize('raw', ['<map/>', 'x', '<map><string name="app_settings_json">[]</string></map>', '<map><string name="app_settings_json">{}</string><string name="app_settings_json">{}</string></map>', 'x' * (1024*1024+1)])
def test_malformed_oversized_or_duplicate_xml_rejected(raw):
    with pytest.raises((ValueError, ET.ParseError)):
        parse_admob_preferences(raw)
