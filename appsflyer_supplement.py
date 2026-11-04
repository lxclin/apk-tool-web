"""UID-scoped AppsFlyer config and APK-init fallback, with bounded APK reuse."""
import copy
import json
import re
import subprocess
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from af_key_validation import apply_verified_key, value_check, usable_af_key
from apk_read_session import static_apk_identity, read_apk_file_info
from appsflyer_dex import recover_init_keys, Unsupported
from automation_timing import operation_budget, operation_timeout

_NAMES={'appsflyerkey','appsflyerdevkey','af_key','afdevkey','devkey','dev_key'}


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
    if (not fields.get('ok') or not str(uid or '').isdigit() or not adb
            or fields.get('_af_key_status')=='verified' and usable_af_key(fields)):
        return fields
    text=str(fields.get('归因平台','')).replace(' ','').casefold()
    has_sdk=any(str(s.get('名称','')).replace(' ','').casefold()=='appsflyer' for s in fields.get('SDK列表',[]))
    if 'appsflyer' not in text and not has_sdk and not fields.get('_af_key_candidates'):
        return fields
    from adb_pusher import _bound_device_serial
    from foreground_state import command_text
    result=copy.deepcopy(fields);facts=[];started=time.monotonic();serial=_bound_device_serial.get()
    lookup={'status':'unresolved','methods':[]}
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
            if expected_package and package!=expected_package:raise ValueError('target_package_mismatch')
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
            if not facts:
                lookup['methods'].append('apk_init_argument')
                paths=re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$',run(['shell','pm','path','--user',str(int(uid)//100000),package]),re.M)
                if len(paths)!=1:raise ValueError('apk_path_not_unique')
                remote=paths[0]
                size,stamp=read_apk_file_info(run,remote,with_identity=session is not None)
                if not 0<size<=256*1024*1024:raise ValueError('apk_size_limit')
                def inspect(local,manifest):
                    if not re.search(r'\bpackage="'+re.escape(package)+r'"',manifest):raise ValueError('manifest_package_mismatch')
                    return recover_init_keys(local,max_seconds=operation_timeout(12))
                if session is not None:
                    key=static_apk_identity(adb,serial,uid,package,remote,size,stamp)
                    local,decoded=session.read(key,size=size,package=package,
                        pull=lambda local:run(['pull',remote,str(local)],timeout=15),
                        manifest_reader=manifest_reader,timeout_seconds=lambda:operation_timeout(5))
                    facts=session.static_result('appsflyer_init_arguments',lambda:inspect(local,decoded.get('text','')))
                else:
                    with tempfile.TemporaryDirectory(prefix='af-key-apk-') as tmp:
                        local=Path(tmp)/'base.apk';run(['pull',remote,str(local)],timeout=15)
                        if local.stat().st_size!=size:raise ValueError('apk_size_mismatch')
                        decoded=manifest_reader(str(local),timeout_seconds=operation_timeout(5))
                        if not decoded.get('ok'):raise ValueError('manifest_unreadable')
                        facts=inspect(local,decoded.get('text',''))
            if identity()!=package:raise ValueError('uid_identity_changed')
            facts=[{**f,'package':package,'uid':str(uid),'device_serial':serial} for f in facts if value_check(f.get('value'),device_serial=serial)[0]]
            result=apply_verified_key(result,facts)
            lookup['status']=result.get('_af_key_status','unresolved')
    except (ValueError,OSError,subprocess.SubprocessError,ET.ParseError,Unsupported,zipfile.BadZipFile) as exc:
        lookup['reason']=type(exc).__name__+': '+str(exc)[:140]
    lookup['elapsed_seconds']=round(time.monotonic()-started,3)
    result['_af_key_lookup']=lookup
    return result


def complete_af_key_lookup(detection, adb, uid, *, manifest_reader, runner=subprocess.run,
                           session=None, expected_package=''):
    """One bounded follow-up after a footer or independently revalidated MAX restart."""
    fields=detection.get('fields') or {}
    native = fields.get('_max_restart_revalidated') or {}
    checked = fields.get('_prewrite_detection_recovered') or {}
    native_checked = bool(native.get('source') == checked.get('source') == 'current_max_native_revalidated'
                          and native.get('pid') and native['pid'] == checked.get('pid'))
    if (detection.get('code')!='AF_KEY_EMPTY' or not uid
            or not (fields.get('_autodetector_report_complete') or native_checked)
            or fields.get('_af_key_lookup') or fields.get('_runtime_code')
            or fields.get('_detection_environment_review')):
        return detection
    fields=supplement_af_key(fields,adb,uid,manifest_reader=manifest_reader,
        runner=runner,session=session,expected_package=expected_package)
    from automation_adaptation import detection_field_issue
    issue=detection_field_issue(fields)
    return dict(detection,fields=fields,ok=issue is None,
        code=issue[0] if issue else 'AF_KEY_SOURCE_RECOVERED',
        message=issue[1] if issue else '已从应用配置或APK初始化实参补齐af_key')
