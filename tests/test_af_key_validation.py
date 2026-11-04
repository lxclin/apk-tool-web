from copy import deepcopy
from urllib.parse import parse_qs, urlparse
import pytest
from af_key_validation import (value_check, sanitize_detector_key, apply_verified_key,
                               usable_af_key, submission_error, key_assessment)

KEY='AbCdEfGhijkLmNopQrStUv'

def fields(value=KEY):
    return {'ok':True, '最终判断':'AdMob聚合（自动化检测确认）',
            '初始Activity':'com.example.MainActivity','归因平台':'AppsFlyer',
            '插屏聚合id':'ca-app-pub-1234567890123456/1234567890',
            'SDK列表':[{'名称':'Appsflyer','key':value}], 'af_key':value}

@pytest.mark.parametrize('value', ['currentLangCode','currentLanguage','devKey','af_key',
    '未找到','暂未找到','none','null','12345678901234567890','a b c d',
    'https://example.com/key','<YOUR_DEV_KEY>','a@b.com','abc',
    '12345678-abcd-abcd-abcd-1234567890ab'])
def test_bad_values_never_become_backend_parameters(value):
    from adb_pusher import build_backend_url
    from automation_adaptation import build_backend_submission_payload
    source=fields(value)
    assert not value_check(value)[0]
    assert not build_backend_submission_payload(source,'com.example.app')['af_key']
    assert 'af_key' not in parse_qs(urlparse(build_backend_url(source,'com.example.app')).fragment.split('?',1)[1])

@pytest.mark.parametrize('value',[KEY,'LettersOnlyValidKey','Mixed123KeyValue_abc-def','AbcdefgHijklmnopqrstuVw'])
def test_format_envelope_does_not_require_22_chars_or_digits(value):
    assert value_check(value)==(value,'')
    assert usable_af_key(fields(value))==value


def test_device_serial_is_not_a_key():
    f=sanitize_detector_key(fields('W4EEPZLVYL7PRK5H'),device_serial='W4EEPZLVYL7PRK5H')
    assert not usable_af_key(f) and f['_af_key_status']=='invalid'
    assert f['_af_key_candidates'][0]['reason']=='device_serial'


def test_parse_and_backend_boundary_do_not_trust_detector_key_label():
    from adb_pusher import parse_autodetector_fields
    from automation_adaptation import validate_backend_fields,build_backend_submission_payload
    for value in ('currentLangCode',KEY):
        parsed=parse_autodetector_fields([
            '10-27 12:00:00 I ZGSDK.AutoDetector: 最终判断: AdMob聚合（自动化检测确认）',
            '10-27 12:00:00 I ZGSDK.AutoDetector: Appsflyer:',
            '10-27 12:00:00 I ZGSDK.AutoDetector:   SDK Key: '+value,
            '10-27 12:00:00 I ZGSDK.AutoDetector: 归因平台: AppsFlyer'])
        assert not usable_af_key(parsed)
        assert not build_backend_submission_payload(parsed,'com.example.app')['af_key']
    candidate=sanitize_detector_key(fields())
    assert any('候选' in e for e in validate_backend_fields(candidate,'com.example.app'))
    # Preserve the authorized empty-key trial: it must send null, not candidate text.
    assert validate_backend_fields(candidate,'com.example.app',allow_missing_af_key=True)==[]
    assert build_backend_submission_payload(candidate,'com.example.app')['af_key'] is None
    assert submission_error(fields('currentLangCode'),allow_empty=True)


def test_verified_init_parameter_replaces_bad_candidate_without_mutation():
    source=sanitize_detector_key(fields('currentLangCode'));before=deepcopy(source)
    result=apply_verified_key(source,[{'value':KEY,'source':'apk_init_argument','caller':'Example.init'}])
    assert source==before
    assert usable_af_key(result)==KEY
    assert not submission_error(result)
    assert key_assessment(result)['source_verified']
    assert result['_af_key_candidates'][0]['value']=='currentLangCode'


def test_unknown_source_cannot_promote_key_and_conflicts_block_even_empty_trial():
    source=sanitize_detector_key(fields())
    assert not usable_af_key(apply_verified_key(source,[{'value':KEY,'source':'random_string'}]))
    result=apply_verified_key(source,[{'value':KEY,'source':'apk_init_argument'},
         {'value':'OtherValidDeveloperKey','source':'appsflyer_preferences'}])
    assert result['_af_key_status']=='conflict' and not usable_af_key(result)
    assert submission_error(result,allow_empty=True)
    assert not usable_af_key({**fields(), 'af_key':'OtherValidDeveloperKey'})


def test_aggregation_confidence_does_not_verify_af_key():
    from automation_adaptation import build_aggregation_assessment,format_aggregation_fields
    f=sanitize_detector_key(fields())
    assert not build_aggregation_assessment(f)['field_checks']['af_key']['source_verified']
    assert 'af_key校验:仅候选' in format_aggregation_fields(f)


def test_diagnostics_do_not_count_unverified_candidate_as_available_key():
    from automation_diagnostics import field_snapshot
    snapshot=field_snapshot(sanitize_detector_key(fields()))
    assert not snapshot['af_key_present']
    assert snapshot['af_key_check']['status']=='candidate'
    assert KEY not in str(snapshot)
