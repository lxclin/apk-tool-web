"""Conservative AppsFlyer value checks and independently recorded provenance.

The length/character envelope is a screening rule, not an AppsFlyer account
verification API. Pure-letter values are allowed; actual init/config evidence
is required to promote a newly parsed detector candidate.
"""
import copy
import re

MISSING = {'', '未找到', '暂未找到', '未提取到', '未提取', '未检测到', 'null', 'none', 'unknown', 'n/a'}
PARAMETERS = {'currentlangcode', 'currentlanguage', 'languagecode', 'currentlocale',
              'devkey', 'afkey', 'af_key', 'appsflyerkey', 'appsflyerdevkey',
              'yourdevkey', 'your_dev_key', 'sdkversion', 'packagename', 'androidid',
              'deviceid', 'gaid', 'appsflyerid', 'currentcountrycode'}
TRUSTED = {'apk_init_argument', 'appsflyer_preferences'}


def value_check(value, *, device_serial=''):
    value = str(value or '').strip().strip('[]')
    if value.casefold() in MISSING:
        return '', 'missing'
    if value.casefold() in PARAMETERS:
        return '', 'parameter_name'
    if device_serial and value == str(device_serial).strip():
        return '', 'device_serial'
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,128}', value):
        return '', 'format'
    if value.isdigit() or re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', value):
        return '', 'identifier_or_timestamp'
    return value, ''


def raw_values(fields):
    values = []
    if fields.get('af_key'):
        values.append(str(fields['af_key']))
    for sdk in fields.get('SDK列表', []) or []:
        if str(sdk.get('名称', '')).replace(' ', '').casefold() == 'appsflyer' and sdk.get('key'):
            values.append(str(sdk['key']))
    return list(dict.fromkeys(values))


def usable_af_key(fields):
    if fields.get('_af_key_status') in {'candidate', 'conflict', 'invalid', 'missing'}:
        return ''
    valid_values = {value_check(v)[0] for v in raw_values(fields) if value_check(v)[0]}
    return next(iter(valid_values)) if len(valid_values) == 1 else ''


def sanitize_detector_key(fields, *, device_serial=''):
    result = copy.deepcopy(fields)
    prior = result.get('_af_key_candidates') or []
    candidates = list(prior)
    for value in raw_values(result):
        valid, reason = value_check(value, device_serial=device_serial)
        if reason == 'missing':
            continue
        item = {'value': value, 'source': 'detector_label', 'reason': reason or 'source_unverified'}
        if item not in candidates:
            candidates.append(item)
    if candidates:
        result['_af_key_candidates'] = candidates[:16]
    valid = next((value_check(v, device_serial=device_serial)[0] for v in raw_values(result)
                  if value_check(v, device_serial=device_serial)[0]), '')
    result['af_key'] = valid
    for sdk in result.get('SDK列表', []) or []:
        if str(sdk.get('名称', '')).replace(' ', '').casefold() == 'appsflyer':
            sdk['key'] = valid
    result['_af_key_status'] = 'candidate' if valid else 'invalid' if candidates else 'missing'
    return result


def apply_verified_key(fields, facts):
    result = copy.deepcopy(fields)
    accepted = [f for f in facts if f.get('source') in TRUSTED and value_check(f.get('value'))[0]]
    values = {f['value'] for f in accepted}
    if len(values) > 1:
        result['_af_key_status'] = 'conflict'
        result['_af_key_evidence'] = accepted
        result['af_key'] = ''
        for sdk in result.get('SDK列表', []) or []:
            if str(sdk.get('名称', '')).replace(' ', '').casefold() == 'appsflyer':sdk['key']=''
    elif values:
        value = values.pop()
        result['af_key'] = value
        result['_af_key_status'] = 'verified'
        result['_af_key_evidence'] = accepted
        sdk = next((s for s in result.get('SDK列表', []) if str(s.get('名称','')).replace(' ','').casefold()=='appsflyer'), None)
        if sdk is None:
            result.setdefault('SDK列表', []).append({'名称':'Appsflyer','key':value})
        else:sdk['key']=value
    return result


def submission_error(fields, *, allow_empty=False):
    # Raw callers receive the same format guard as parsed detector reports.
    invalid = [reason for v in raw_values(fields) for _, reason in [value_check(v)] if reason and reason!='missing']
    if invalid:
        return 'af_key格式或内容无效，禁止回填；需补查真实初始化参数'
    if fields.get('_af_key_status') == 'conflict' or len({value_check(v)[0] for v in raw_values(fields) if value_check(v)[0]}) > 1:
        return 'af_key初始化或配置证据冲突，禁止自动回填'
    if fields.get('_af_key_status') == 'candidate' and not allow_empty:
        return 'af_key仅为候选，来源尚未确认，禁止自动回填'
    return ''


def key_assessment(fields):
    value=usable_af_key(fields)
    status=fields.get('_af_key_status') or ('format_only' if value else 'missing')
    return {'status':status, 'format_valid':bool(value or status=='candidate'),
            'source_verified':status=='verified',
            'sources':sorted({f.get('source','') for f in fields.get('_af_key_evidence',[])})}
