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
UNITY_RUNTIME_INIT = 'unity_runtime_init'
SDK_RUNTIME_KEY = 'appsflyer_sdk_runtime_key'
RUNTIME_KEY_SOURCES = {UNITY_RUNTIME_INIT, SDK_RUNTIME_KEY}
TRUSTED = {'apk_init_argument', 'appsflyer_preferences', 'unity_android_config', *RUNTIME_KEY_SOURCES}
_UNITY_INIT = re.compile(
    r'^\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3}\s+(?P<pid>\d+)\s+\d+\s+[DI]\s+Unity\s*:\s*'
    r'(?:[^:\r\n]{1,80}:\s*)?AppsFlyer Service - Initialize devKey (?P<key>[A-Za-z0-9_-]{8,128})'
    r' - appId (?P<package>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)'
    r'(?: - userId \S+)? - isTester False\s*$'
)
_THREADTIME = r'^\s*\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3}\s+(?P<pid>\d+)\s+\d+\s+'
# Runtime paths verified against the published SDK bytecode. Each ends in
# the SDK's Dev Key field; app-owned conversion listeners are not included.
_SDK_KEY_PATHS = {
    ('6.12.2', '6.12.2.262'): 'com.appsflyer.internal.AFa1eSDK.onConversionDataFail.AFVersionDeclaration.afDebugLog.AFInAppEventParameterName',
    ('6.14.0', '6.14.0.288'): 'com.appsflyer.internal.AFb1vSDK.force.afInfoLog.d.AFLogger',
    ('6.14.2', '6.14.2.292'): 'com.appsflyer.internal.AFb1rSDK.force.afInfoLog.d.AFLogger',
    ('6.15.0', '6.15.0.295'): 'com.appsflyer.internal.AFb1tSDK.copydefault.AFInAppEventParameterName.component1',
    ('6.15.2', '6.15.2.331'): 'com.appsflyer.internal.AFb1rSDK.toString.afVerboseLog.AFAdRevenueData.component4',
    ('6.16.0', '6.16.0.334'): 'com.appsflyer.internal.AFb1tSDK.equals.afDebugLog.component4.component2',
    ('6.17.0', '6.17.0.348'): 'com.appsflyer.internal.AFa1tSDK.copy.AFInAppEventType.component4',
    ('6.17.3', '6.17.3.356'): 'com.appsflyer.internal.AFa1uSDK.hashCode.AFKeystoreWrapper.component1',
    ('6.17.4', '6.17.4.360'): 'com.appsflyer.internal.AFa1ySDK.copy.AFInAppEventParameterName.component2',
    ('6.17.5', '6.17.5.366'): 'com.appsflyer.internal.AFa1ySDK.copy.AFInAppEventType.component1',
    ('6.17.6', '6.17.6.372'): 'com.appsflyer.internal.AFa1ySDK.copy.AFInAppEventType.component1',
    ('6.18.0', '6.18.0.374'): 'com.appsflyer.internal.AFa1tSDK.copydefault.afWarnLog.getMonetizationNetwork.getCurrencyIso4217Code',
    ('6.18.1', '6.18.1.383'): 'com.appsflyer.internal.AFa1uSDK.copydefault.AFInAppEventParameterName.AFAdRevenueData',
}
_KNOWN_SDK_PATHS = frozenset(_SDK_KEY_PATHS.values())
_SDK_CLASS_PREFIX = 'com.appsflyer.internal.'
_SDK_INIT = re.compile(
    _THREADTIME + r'[DI]\s+AppsFlyer_(?P<tag>[\d.]+):\s*(?:\[General\]\s+)?'
    r'(?:Initializing AppsFlyer SDK|Starting AppsFlyer): '
    r'\(v(?P<version>[\d.]+)\)\s*$'
)
_SDK_KEY = re.compile(
    _THREADTIME + r'I\s+\[ZG:I\]\s*:\s*ZGSDK\.AutoMediaDetect: 找到AppsFlyer Dev Key: '
    r'(?P<key>[A-Za-z0-9_-]{8,128}) \(路径: (?P<path>[A-Za-z0-9_.$]+)\)\s*$'
)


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


def key_source_package_mismatch(fields, package_name):
    return any(fact.get('source') in TRUSTED and fact.get('package') != package_name
               and (fact.get('package') or fact.get('source') in RUNTIME_KEY_SOURCES)
               for fact in fields.get('_af_key_evidence') or [])


def usable_af_key(fields, *, package_name=''):
    if fields.get('_af_key_status') in {'candidate', 'conflict', 'invalid', 'missing'}:
        return ''
    if package_name and key_source_package_mismatch(fields, package_name):
        return ''
    valid_values = {value_check(v)[0] for v in raw_values(fields) if value_check(v)[0]}
    return next(iter(valid_values)) if len(valid_values) == 1 else ''


def key_display_note(fields):
    """Explain withheld values in the popup as well as backend navigation."""
    status = fields.get('_af_key_status')
    if status == 'candidate':
        return '已检测到候选值，但初始化或配置来源尚未验证，跳转后台不携带；不代表Key错误'
    if status == 'conflict':
        return 'Key来源存在冲突，跳转后台不携带；请核对初始化参数'
    if status == 'invalid':
        return '提取值未通过格式或内容检查，跳转后台不携带'
    return key_lookup_note(fields)


def key_lookup_note(fields):
    lookup = fields.get('_af_key_lookup') or {}
    if (lookup.get('status') == 'timed_out' or lookup.get('status') == 'unresolved'
            and lookup.get('reason') == 'Unsupported: APK time budget'):
        return 'AppsFlyer Key 补查超时，待复检'
    if lookup.get('status') == 'unsupported_init':
        if lookup.get('reason') == 'forwarding method budget':
            return 'APK 中发现 AppsFlyer 初始化调用，封装参数追踪超过 DEX 方法引用上限，待复检'
        return 'APK 中发现 AppsFlyer 初始化调用，当前解析器未能还原其 Key 参数'
    return ''


def sanitize_detector_key(fields, *, device_serial=''):
    result = copy.deepcopy(fields)
    prior = result.get('_af_key_candidates') or []
    candidates = [item for item in prior if not device_serial or item.get('value') != device_serial]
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


def apply_unity_runtime_init(fields, lines, *, device_serial=''):
    """Use the app's production initialization log from a complete detector round."""
    package = fields.get('_detector_package')
    pid = fields.get('_detector_pid')
    if (not package or not pid or not fields.get('ok') or not fields.get('_autodetector_report_complete')
            or fields.get('_runtime_code') or fields.get('_detection_environment_review')):
        return fields
    attribution = str(fields.get('归因平台') or '').replace(' ', '').casefold()
    if 'appsflyer' not in attribution:
        return fields
    keys = set()
    for line in lines:
        if 'AppsFlyer Service - Initialize devKey ' not in line:
            continue
        match = _UNITY_INIT.fullmatch(line)
        if match and match['pid'] == str(pid) and match['package'] == package:
            value, _ = value_check(match['key'], device_serial=device_serial)
            if value:
                keys.add(value)
    if not keys:
        return fields
    facts = [{'value': key, 'source': UNITY_RUNTIME_INIT, 'package': package, 'pid': str(pid),
              'field': 'AppsFlyer Service - Initialize devKey'} for key in sorted(keys)]
    return apply_verified_key(fields, [*(fields.get('_af_key_evidence') or []), *facts])


def apply_sdk_runtime_key(fields, lines, *, device_serial=''):
    """Verify the reported candidate against the known SDK slot in this round."""
    package = fields.get('_detector_package')
    pid = str(fields.get('_detector_pid') or '')
    if (not package or not pid or not fields.get('ok') or not fields.get('_autodetector_report_complete')
            or fields.get('_runtime_code') or fields.get('_detection_environment_review')
            or fields.get('_af_key_status') != 'candidate'
            or 'appsflyer' not in str(fields.get('归因平台') or '').replace(' ', '').casefold()):
        return fields
    sdk_build = None
    slots = set()
    for line in lines:
        if 'Initializing AppsFlyer SDK:' in line or 'Starting AppsFlyer:' in line:
            init = _SDK_INIT.fullmatch(line)
            if init and init['pid'] == pid:
                detected_build = (init['tag'], init['version'])
                if sdk_build != detected_build:
                    slots.clear()
                sdk_build = detected_build
        if '找到AppsFlyer Dev Key:' in line:
            match = _SDK_KEY.fullmatch(line)
            if match and match['pid'] == pid and match['path'] in _KNOWN_SDK_PATHS:
                key, _ = value_check(match['key'], device_serial=device_serial)
                if key:
                    slots.add((match['path'], key))
    reported = {value_check(v, device_serial=device_serial)[0] for v in raw_values(fields)} - {''}
    if len(reported) != 1:
        return fields
    if sdk_build is None:
        if any(key in reported for _, key in slots):
            return dict(fields, _af_key_runtime_slots=[
                {'field': path, 'value': key, 'package': package, 'pid': pid}
                for path, key in sorted(slots)
            ])
        return fields
    matching = {key for path, key in slots if path == _SDK_KEY_PATHS.get(sdk_build)}
    if not matching.intersection(reported):
        return fields
    facts = [{'value': key, 'source': SDK_RUNTIME_KEY, 'package': package, 'pid': pid,
              'field': _SDK_KEY_PATHS[sdk_build], 'sdk_version': sdk_build[1]} for key in sorted(matching)]
    return apply_verified_key(fields, [*(fields.get('_af_key_evidence') or []), *facts])


def sdk_build_candidates(fields, package):
    """Request only known SDK classes and builds referenced by this round."""
    paths = {slot['field'] for slot in fields.get('_af_key_runtime_slots', [])
             if slot.get('package') == package and slot.get('pid') == fields.get('_detector_pid')}
    return {
        (_SDK_CLASS_PREFIX + path.removeprefix(_SDK_CLASS_PREFIX).split('.', 1)[0], build.rsplit('.', 1)[1]):
            (build, path)
        for (_tag, build), path in _SDK_KEY_PATHS.items() if path in paths
    }


def sdk_apk_key_facts(fields, package, installed_builds):
    candidates = sdk_build_candidates(fields, package)
    matches = installed_builds.intersection(candidates)
    if len(matches) != 1:
        return []
    build, path = candidates[matches.pop()]
    slots = [slot for slot in fields['_af_key_runtime_slots'] if slot['package'] == package
             and slot['pid'] == fields.get('_detector_pid') and slot['field'] == path]
    if not set(raw_values(fields)).intersection(slot['value'] for slot in slots):
        return []
    return [{**slot, 'source': SDK_RUNTIME_KEY, 'sdk_version': build,
             'sdk_build_source': 'installed_apk'} for slot in slots]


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
