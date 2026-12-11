"""UID-scoped AppsFlyer config and APK-init fallback, with bounded APK reuse."""
from contextlib import nullcontext
import copy
import json
import re
import struct
import subprocess
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from af_key_validation import (RUNTIME_KEY_SOURCES, SDK_RUNTIME_KEY, apply_verified_key,
                               key_source_package_mismatch, sdk_apk_key_facts,
                               sdk_build_candidates, usable_af_key, value_check)
from apk_read_session import ApkReadSession, static_apk_identity, read_apk_file_info
from appsflyer_dex import read_sdk_builds, recover_init_keys, Unsupported
from appsflyer_unity import recover_unity_project_key
from automation_timing import operation_budget, operation_timeout

_NAMES={'appsflyerkey','appsflyerdevkey','af_key','afdevkey','devkey','dev_key'}


def has_appsflyer_lookup_evidence(fields):
    return bool('appsflyer' in str(fields.get('归因平台', '')).replace(' ', '').casefold()
                or any(str(s.get('名称', '')).replace(' ', '').casefold() == 'appsflyer'
                       for s in fields.get('SDK列表') or [])
                or fields.get('_af_key_candidates') or fields.get('_af_key_runtime_slots'))


def preference_facts(raw):
    root=ET.fromstring(raw)
    result=[]
    for node in root:
        name=node.get('name','')
        if name.casefold() in _NAMES and value_check(node.text)[0]:
            result.append({'value':node.text.strip(),'source':'appsflyer_preferences','field':name})
        elif name=='savedProperties':
            try:props=json.loads(node.text or '{}')
            except ValueError:continue
            if not isinstance(props,dict):continue
            for key,value in props.items():
                if str(key).casefold() in _NAMES and isinstance(value,str) and value_check(value)[0]:
                    result.append({'value':value.strip(),'source':'appsflyer_preferences','field':'savedProperties.'+key})
    return result


def supplement_af_key(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None, expected_package=""):
    evidence = fields.get('_af_key_evidence') or []
    sources = {fact.get('source') for fact in evidence}
    runtime_only = bool(sources) and sources <= RUNTIME_KEY_SOURCES
    verified_sdk_key = SDK_RUNTIME_KEY in sources and bool(usable_af_key(fields))
    if (not fields.get('ok') or not str(uid or '').isdigit() or not adb
            or fields.get('_af_key_status')=='verified' and usable_af_key(fields) and not runtime_only):
        return fields
    if not has_appsflyer_lookup_evidence(fields):
        return fields
    from adb_pusher import _bound_device_serial
    from foreground_state import command_text
    result=copy.deepcopy(fields);facts=[];started=time.monotonic();serial=_bound_device_serial.get()
    lookup={'status':'unresolved','methods':[]}
    failure = ''
    result['_af_key_lookup']=lookup
    def run(args,timeout=5,binary=False,unbound=False):
        prefix=[adb] if unbound else [adb,'-s',serial]
        r=runner(prefix+args,capture_output=True,text=not binary,timeout=operation_timeout(timeout))
        if r.returncode:raise ValueError('device_read_failed')
        return r.stdout if binary else command_text(r.stdout)
    def identity():
        rows=run(['shell','pm','list','packages','--user',str(int(uid)//100000),'--uid',str(uid)])
        matches=re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?\s*$',rows,re.M)
        if len(matches)!=1 or matches[0][1] not in {'',str(uid)}:raise ValueError('uid_not_unique')
        return matches[0][0]
    try:
        with operation_budget(25):
            serial=serial or run(['get-serialno'],unbound=True).strip()
            if not re.fullmatch(r'[A-Za-z0-9_.:-]+',serial) or serial in {'unknown','offline'}:raise ValueError('device_unconfirmed')
            package=identity()
            if (expected_package and package != expected_package
                    or fields.get('_detector_package') not in (None, '', package)):
                raise ValueError('target_package_mismatch')
            if key_source_package_mismatch(fields, package):
                raise ValueError('key_source_package_mismatch')
            # A detector may have reflected the device serial itself.
            if any(c.get('value')==serial for c in result.get('_af_key_candidates',[])):
                for c in result['_af_key_candidates']:
                    if c.get('value')==serial:c['reason']='device_serial'
                if result.get('af_key')==serial:
                    result['af_key']='';result['_af_key_status']='invalid'
                    for sdk in result.get('SDK列表',[]):
                        if str(sdk.get('名称','')).replace(' ','').casefold()=='appsflyer':sdk['key']=''
            prefs=f'/data/user/{int(uid)//100000}/{package}/shared_prefs/appsflyer-data.xml'
            lookup['methods'].append('appsflyer_preferences')
            try:
                raw=run(['exec-out','su','0','head','-c','131072',prefs],binary=True)
                facts=preference_facts(raw)
            except (ValueError,ET.ParseError,OSError,subprocess.SubprocessError):pass
            if not facts and not verified_sdk_key:
                paths=re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$',run(['shell','pm','path','--user',str(int(uid)//100000),package]),re.M)
                if len(paths)!=1:raise ValueError('apk_path_not_unique')
                remote=paths[0]
                size,stamp=read_apk_file_info(run,remote,with_identity=session is not None)
                if not 0<size<=256*1024*1024:raise ValueError('apk_size_limit')
                def inspect_init(local):
                    diagnostics = []
                    matches = recover_init_keys(local, max_seconds=operation_timeout(12), diagnostics=diagnostics)
                    failures = {item['stage']: item['error'] for item in reversed(diagnostics)
                                if item.get('stage') in {'apk_init_argument', 'forwarding'} and item.get('error')}
                    if not matches and 'APK time budget' in failures.values():
                        lookup['apk_init_diagnostics'] = failures
                        raise Unsupported('APK time budget')  # A longer follow-up must scan again.
                    return matches, failures
                key = static_apk_identity(adb, serial, uid, package, remote, size, stamp)
                with nullcontext(session) if session is not None else ApkReadSession() as apk_read:
                    local, _ = apk_read.read(key, size=size, package=package,
                        pull=lambda local: run(['pull', remote, str(local)], timeout=15),
                        manifest_reader=manifest_reader, timeout_seconds=lambda: operation_timeout(5))
                    if builds := sdk_build_candidates(result, package):
                        lookup['methods'].append('apk_sdk_build')
                        try:
                            installed = apk_read.static_result(('appsflyer_sdk_builds', tuple(sorted(builds))),
                                lambda: read_sdk_builds(local, builds, max_seconds=operation_timeout(3)))
                            facts = sdk_apk_key_facts(result, package, installed)
                        except Unsupported as exc:
                            lookup['sdk_build_error'] = str(exc)
                    if not facts:
                        try:
                            fact = apk_read.static_result('appsflyer_unity_project', lambda: recover_unity_project_key(
                                local, max_seconds=operation_timeout(3)))
                            if fact:
                                lookup['methods'].append('unity_project_config')
                                facts.append(fact)
                        except (ValueError, OSError, struct.error, zipfile.BadZipFile) as exc:
                            lookup['methods'].append('unity_project_config')
                            lookup['unity_project_config_error'] = str(exc)[:140]
                    if not facts:
                        lookup['methods'].append('apk_init_argument')
                        facts, failures = apk_read.static_result('appsflyer_init_arguments', lambda: inspect_init(local))
                        failure = failures.get('forwarding') or failures.get('apk_init_argument', '')
                        if failures:
                            lookup['apk_init_diagnostics'] = failures
            if identity()!=package:raise ValueError('uid_identity_changed')
            facts=[{**f,'package':package,'uid':str(uid),'device_serial':serial} for f in facts if value_check(f.get('value'),device_serial=serial)[0]]
            result=apply_verified_key(result,[*evidence,*facts])
            lookup['status']=result.get('_af_key_status','unresolved')
            if not facts and failure and lookup['status'] != 'verified':
                lookup.update(status='unsupported_init', reason=failure)
    except (ValueError,OSError,subprocess.SubprocessError,ET.ParseError,Unsupported,zipfile.BadZipFile) as exc:
        lookup['reason']=type(exc).__name__+': '+str(exc)[:140]
        if isinstance(exc, subprocess.TimeoutExpired) or isinstance(exc, Unsupported) and str(exc) == 'APK time budget':
            lookup['status'] = 'timed_out'
    lookup['elapsed_seconds']=round(time.monotonic()-started,3)
    result['_af_key_lookup']=lookup
    return result


def complete_af_key_lookup(detection, adb, uid, *, manifest_reader, runner=subprocess.run,
                           session=None, expected_package=''):
    """One bounded follow-up after a footer or independently revalidated MAX restart."""
    fields=detection.get('fields') or {}
    lookup = fields.get('_af_key_lookup') or {}
    retry_after_timeout = (fields.get('_af_key_status') in {'candidate', 'missing', 'invalid'}
                           and lookup.get('status') == 'timed_out'
                           and not lookup.get('retried_after_timeout'))
    native = fields.get('_max_restart_revalidated') or {}
    checked = fields.get('_prewrite_detection_recovered') or {}
    native_checked = bool(native.get('source') == checked.get('source') == 'current_max_native_revalidated'
                          and native.get('pid') and native['pid'] == checked.get('pid'))
    if (detection.get('code')!='AF_KEY_EMPTY' or not uid
            or not (fields.get('_autodetector_report_complete') or native_checked)
            or (lookup and not retry_after_timeout) or fields.get('_runtime_code')
            or fields.get('_detection_environment_review')):
        return detection
    with operation_budget(12) if retry_after_timeout else nullcontext():
        fields = supplement_af_key(fields, adb, uid, manifest_reader=manifest_reader,
            runner=runner, session=session, expected_package=expected_package)
    if retry_after_timeout:
        fields = dict(fields, _af_key_lookup={**fields.get('_af_key_lookup', {}), 'retried_after_timeout': True})
    from automation_adaptation import detection_field_issue
    issue=detection_field_issue(fields)
    return dict(detection,fields=fields,ok=issue is None,
        code=issue[0] if issue else 'AF_KEY_SOURCE_RECOVERED',
        message=issue[1] if issue else '已从应用配置或APK初始化实参补齐af_key')
