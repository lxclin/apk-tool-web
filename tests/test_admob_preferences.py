import copy
import json
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import pytest
from admob_preferences import (
    PB_NAME,
    parse_admob_pb,
    parse_admob_preferences,
    supplement_admob_preferences,
)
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


XML_PATH = '/data/user/0/com.demo/shared_prefs/admob.xml'
PB_PATH = f'/data/user/0/com.demo/{PB_NAME}'


def pb_bytes(body, cache_ttl=259200, fetched=1793672818864):
    payload = json.dumps(body).encode()

    def L(n):
        out = b''
        while True:
            b = n & 0x7f
            n >>= 7
            out += bytes([b | 0x80]) if n else bytes([b])
            if not n:
                return out

    out = b'\x0a' + L(len(payload)) + payload
    if fetched is not None:
        out += b'\x10' + L(fetched)
    if cache_ttl is not None:
        out += b'\x18' + L(cache_ttl)
    return out


def pb_config():
    return {'app_id': APP, 'ad_unit_id_settings': [
        {'ad_unit_id': INTER, 'format': 'interstitial', 'is_mediation': True,
         'adapter_settings': [{'adapter_class_name': 'com.example.Adapter', 'settings': {}}]},
        {'ad_unit_id': REWARD, 'format': 'rewarded', 'is_mediation': True,
         'adapter_settings': [{'adapter_class_name': 'com.example.Adapter'}]},
    ]}


def fake_runner_paths(responses):
    def run(args, capture_output=True, text=True, timeout=2, **kw):
        assert 0 < timeout <= 2
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360\n')
        item = responses.get(args[-1], 1)
        if isinstance(item, int):
            return SimpleNamespace(returncode=item, stdout=b'' if not text else '')
        return SimpleNamespace(returncode=0, stdout=item if not text else item.decode())
    return run


def test_pb_roundtrip_and_metadata():
    parsed = parse_admob_pb(pb_bytes(pb_config()), APP)
    assert parsed['ad_units'] == {'插屏聚合id': [INTER], '激励视频聚合id': [REWARD]}
    assert parsed['cache_ttl_sec'] == 259200
    assert parsed['fetched_at_ms'] == 1793672818864
    bare = parse_admob_pb(pb_bytes(pb_config(), cache_ttl=None, fetched=None))
    assert bare['ad_units'] == {'插屏聚合id': [INTER], '激励视频聚合id': [REWARD]}
    assert bare['cache_ttl_sec'] is None and bare['fetched_at_ms'] is None


@pytest.mark.parametrize('marker', [False, None, 'true', 1])
def test_pb_marker_must_be_boolean_true(marker):
    body = pb_config()
    for u in body['ad_unit_id_settings']:
        u['is_mediation'] = marker
    assert not any(parse_admob_pb(pb_bytes(body), APP)['ad_units'].values())


@pytest.mark.parametrize('adapters', [[], None, 'x', ['word']])
def test_pb_requires_nonempty_adapter_list(adapters):
    body = pb_config()
    for u in body['ad_unit_id_settings']:
        u['adapter_settings'] = adapters
    assert not any(parse_admob_pb(pb_bytes(body), APP)['ad_units'].values())


def test_pb_mediation_config_alone_is_not_evidence():
    # 其他聚合把 AdMob 当网络时 mediation_config 照常有内容，但没有 adapter_settings。
    body = pb_config()
    for u in body['ad_unit_id_settings']:
        del u['adapter_settings']
        u['mediation_config'] = {'ad_networks': [{'adapter_class_names': ['com.example.Adapter']}]}
    assert not any(parse_admob_pb(pb_bytes(body), APP)['ad_units'].values())


def test_pb_app_id_conflict_and_bad_wire_rejected():
    with pytest.raises(ValueError):
        parse_admob_pb(pb_bytes(pb_config()), APP[:-1] + '4')
    for raw in (pb_bytes(pb_config())[:-5], b'\x10\x01', b'\x0b', b'\x0a' * (1024 * 1024 + 1), pb_bytes(pb_config(), fetched=2**80)):
        with pytest.raises(ValueError):
            parse_admob_pb(raw)


def test_pb_fallback_when_xml_unreadable():
    fields = {'最终判断': '未检测到主要聚合平台', '初始Activity': 'com.demo.Main', '归因平台': 'Adjust', '_google_play_installs': 1000000}
    runner = fake_runner_paths({XML_PATH: 1, PB_PATH: pb_bytes(pb_config())})
    supplement_admob_preferences(fields, 'adb', '10360', runner=runner)
    assert fields['插屏聚合id'] == INTER
    assert fields['激励视频聚合id'] == REWARD
    assert fields['_admob_prefs_pending_validation']
    assert fields['_admob_prefs_read'].endswith('adapter_settings 非空')
    detail = fields['广告ID来源详情']['插屏聚合id']
    assert detail['path'] == PB_PATH
    assert 'google_mobile_ads_app_settings.pb' in detail['source']
    assert detail['cache_ttl_sec'] == 259200
    assert detection_field_issue(fields)[0] == 'AGGREGATION_RESULT_INCOMPLETE'
    assert build_aggregation_assessment(fields)['auto_submit'] is False


def test_readable_but_invalid_xml_fails_closed_without_pb():
    calls = []
    def run(args, **kw):
        calls.append(args[-1])
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360\n')
        if args[-1].endswith('admob.xml'):
            return SimpleNamespace(returncode=0, stdout='<map/>')
        raise AssertionError('可读但无效的 xml 不应切换到 pb 兜底')
    fields = {'最终判断': '未检测到主要聚合平台'}
    supplement_admob_preferences(fields, 'adb', '10360', runner=run)
    assert 'AdMob 配置补查未完成' in fields['_admob_prefs_read']
    assert not any(c.endswith('.pb') for c in calls)


def test_pb_su_fallback_after_runas_fails():
    data = pb_bytes(pb_config())
    def run(args, capture_output=True, text=True, timeout=2, **kw):
        assert 0 < timeout <= 2
        if '--uid' in args:
            return SimpleNamespace(returncode=0, stdout='package:com.demo uid:10360\n')
        if args[-1].endswith('admob.xml'):
            return SimpleNamespace(returncode=1, stdout='')
        if 'run-as' in args:
            return SimpleNamespace(returncode=1, stdout=b'')
        return SimpleNamespace(returncode=0, stdout=data if not text else data.decode())
    fields = {'最终判断': '未检测到主要聚合平台'}
    supplement_admob_preferences(fields, 'adb', '10360', runner=run)
    assert fields['插屏聚合id'] == INTER
    assert fields['广告ID来源详情']['激励视频聚合id']['path'] == PB_PATH


def test_pb_no_units_keeps_verdict_untouched():
    body = pb_config()
    for u in body['ad_unit_id_settings']:
        u['adapter_settings'] = []
    fields = {'最终判断': '未检测到主要聚合平台'}
    supplement_admob_preferences(fields, 'adb', '10360', runner=fake_runner_paths({XML_PATH: 1, PB_PATH: pb_bytes(body)}))
    assert fields['最终判断'] == '未检测到主要聚合平台'
    assert not fields.get('_admob_prefs_candidate')
    assert 'adapter_settings 非空' in fields['_admob_prefs_read']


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
