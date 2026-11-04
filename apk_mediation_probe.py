"""Read-only APK SDK aliases and TopOn preset candidates, scoped to installed UID."""
import base64
import copy
import json
import re
import subprocess
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from apk_read_session import static_apk_identity, read_apk_file_info

_CACHE = {}
EMPTY = {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}


def parse_topon_presets(resources):
    """Only root pl_id/pl_data.format owns the unit, never waterfall unit_id."""
    if len(resources) > 32:
        raise ValueError('TopOn 预置策略数量超过限制')
    apps = [n.rsplit('/', 1)[-1][:-5] for n in resources
            if re.fullmatch(r'assets/localTt/h[A-Za-z0-9]{5,127}\.json', n)]
    if len(apps) != 1:
        raise ValueError('TopOn 预置 App ID 不唯一')
    app = json.loads(base64.b64decode(resources[f'assets/localTt/{apps[0]}.json'], validate=True))
    if not isinstance(app, dict) or not isinstance(app.get('a_c'), dict):
        raise ValueError('TopOn 预置 App 配置无效')
    result = {'插屏聚合id': [], '激励视频聚合id': []}
    for name, raw in resources.items():
        if len(raw) > 1024 * 1024:
            raise ValueError('TopOn 预置策略过大')
        m = re.fullmatch(r'assets/localTt/(n[A-Za-z0-9]{5,127})\.json', name)
        if not m:
            continue
        data = json.loads(base64.b64decode(raw, validate=True))
        if not isinstance(data, dict) or data.get('pl_id') != m[1]:
            raise ValueError('TopOn 预置广告位归属不匹配')
        strategy = data.get('pl_data')
        if not isinstance(strategy, dict):
            raise ValueError('TopOn 预置广告位格式无效')
        field = {'1': '激励视频聚合id', '3': '插屏聚合id'}.get(str(strategy.get('format')))
        if field and any(isinstance(strategy.get(k), list) and strategy[k]
                         for k in ('ug_list', 'hb_list', 's2shb_list', 'adx_list')):
            result[field].append(m[1])
    return {'app_id': apps[0], 'ad_units': result}


def inspect_apk(apk_path, manifest, package):
    if not re.search(r'\bpackage="'+re.escape(package)+r'"', manifest):
        raise ValueError('Manifest 包名不匹配')
    result = {'topon_new': False, 'thinkup': False, 'tradplus': False, 'presets': None}
    with zipfile.ZipFile(apk_path) as apk:
        # Manifest provider + actual SDK descriptor, rather than a free keyword.
        has_topon = 'com.secmtp.sdk.core.api.ATInitializationProvider' in manifest
        has_thinkup = 'com.thinkup.core.api.TUInitializationProvider' in manifest
        has_tradplus = 'com.tradplus.ads.mgr.' in manifest
        for info in apk.infolist():
            if not re.fullmatch(r'classes\d*\.dex', info.filename):
                continue
            if info.file_size > 32 * 1024 * 1024:
                raise ValueError('DEX 超过大小限制')
            data = apk.read(info)
            if has_topon and b'Lcom/secmtp/sdk/core/api/ATSDK;' in data:
                result['topon_new'] = True
            if has_thinkup and b'Lcom/thinkup/core/api/TUSDK;' in data:
                result['thinkup'] = True
            if has_tradplus and b'Lcom/tradplus/ads/' in data:
                result['tradplus'] = True
        names = [i for i in apk.infolist() if re.fullmatch(r'assets/localTt/[hn][A-Za-z0-9]{5,127}\.json', i.filename)]
        if result['topon_new'] and names:
            if len(names) > 32 or any(i.file_size > 1024*1024 for i in names) or len({i.filename for i in names}) != len(names):
                raise ValueError('预置策略重复或过大')
            result['presets'] = parse_topon_presets({i.filename: apk.read(i) for i in names})
    return result


def probe_installed_apk(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None):
    verdict = str(fields.get('最终判断') or '').strip()
    supported = verdict in EMPTY or any(s in verdict.casefold() for s in ('topon', 'anythink'))
    if (not supported or not str(uid or '').isdigit()
            or all(fields.get(k) for k in ('插屏聚合id', '激励视频聚合id'))
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')):
        return fields
    started = time.monotonic()
    def run(args, limit=3, binary=False):
        budget = 30 - (time.monotonic()-started)
        if budget <= 0:
            raise ValueError('APK 补查超时')
        r = runner([adb, *args], capture_output=True, text=not binary, timeout=min(limit, budget))
        if r.returncode:
            raise ValueError('APK 补查命令失败')
        return r.stdout
    try:
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', run(['shell','pm','list','packages','--uid',str(uid)]), re.M)
        packages = [p for p,u in rows if not u or u == str(uid)]
        if len(packages) != 1:
            raise ValueError('UID 未唯一对应包名')
        package = packages[0]
        paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)[ \t]*$',run(['shell','pm','path','--user',str(int(uid)//100000),package]),re.M)
        if len(paths) != 1:
            raise ValueError('安装路径不唯一')
        path=paths[0]
        size,stamp=read_apk_file_info(run,path,with_identity=session is not None)
        if not 0<size<=256*1024*1024:
            raise ValueError('APK 大小超过限制')
        serial=run(['get-serialno']).strip()
        key=(adb,serial,uid,package,path,size)
        cached=_CACHE.get(key)
        if session is not None:
            identity=static_apk_identity(adb,serial,uid,package,path,size,
                stamp)
            local,decoded=session.read(identity,size=size,package=package,
                pull=lambda local:run(['pull',path,str(local)],20),
                manifest_reader=manifest_reader,
                timeout_seconds=lambda:min(5,max(0.01,30-(time.monotonic()-started))))
            evidence=session.static_result('mediation_features',
                lambda:inspect_apk(local,decoded.get('text',''),package))
        elif cached and time.monotonic()-cached[0]<60:
            evidence=copy.deepcopy(cached[1])
        else:
            with tempfile.TemporaryDirectory(prefix='apk-mediation-probe-') as tmp:
                local=Path(tmp)/'base.apk';run(['pull',path,str(local)],20)
                if local.stat().st_size!=size:
                    raise ValueError('APK 复制大小不一致')
                remaining=30-(time.monotonic()-started)
                if remaining<=0:raise ValueError('APK 补查超时')
                decoded=manifest_reader(str(local),timeout_seconds=min(5,remaining))
                if not decoded.get('ok'):raise ValueError('Manifest 不可读')
                evidence=inspect_apk(local,decoded.get('text',''),package)
            if len(_CACHE)>=8:_CACHE.clear()
            _CACHE[key]=(time.monotonic(),copy.deepcopy(evidence))
        if evidence['topon_new'] or evidence.get('thinkup'):
            fields['_topon_sdk_candidate']=True
            fields['_apk_probe_without_detection'] = not fields.get('_autodetector_result_seen', False)
            fields['_apk_mediation_package']=package
            if bool(evidence['topon_new']) != bool(evidence.get('thinkup')):
                fields['_topon_sdk_family'] = 'secmtp' if evidence['topon_new'] else 'thinkup'
            else:
                fields.pop('_topon_sdk_family', None)
            if evidence['presets']:
                fields['_topon_preset_candidates']=evidence['presets']
        if evidence['tradplus']:
            fields['_tradplus_sdk_candidate']=True
            try:
                raw=run(['exec-out','su','0','head','-c','1048576',f'/data/user/{int(uid)//100000}/{package}/shared_prefs/tradplus_sdk.xml'],binary=True)
                xml=ET.fromstring(raw)
                if any(n.get('name','').startswith('AdSourceFrenquency_') for n in xml):
                    fields['_tradplus_config_candidate']=True
            except (ValueError,OSError,subprocess.SubprocessError,ET.ParseError):
                pass
        fields['_apk_mediation_probe']='已核对目标 APK；SDK/预置配置仅为待验证线索'
    except (OSError,ValueError,KeyError,TypeError,zipfile.BadZipFile,subprocess.SubprocessError):
        fields['_apk_mediation_probe']='APK 特征补查未完成（不可读、格式不支持或超时）'
    return fields


def apply_topon_preset_candidates(fields):
    presets=fields.get('_topon_preset_candidates')
    if not presets or fields.get('_aggregation_evidence_conflict') or fields.get('_runtime_code'):
        return fields
    verdict=str(fields.get('最终判断') or '')
    if (verdict not in EMPTY and not any(s in verdict.casefold() for s in ('topon', 'anythink'))
            or fields.get('插屏聚合id') or fields.get('激励视频聚合id')):
        return fields
    applied=False
    for field,ids in presets['ad_units'].items():
        if ids:
            fields[field]=', '.join(ids);applied=True
            fields.setdefault('广告ID来源详情',{})[field]={
                'platform':'topon','package':fields.get('_apk_mediation_package',''),
                'path':'base.apk/assets/localTt/','source':'Base64 preset + root pl_id + pl_data.format',
                'confidence':'预置候选，需与实际策略或回放验证'}
    if applied:
        fields.setdefault('_raw_aggregation_verdict',verdict)
        fields['最终判断']='TopOn聚合（APK预置策略候选，待验证）'
        fields['_topon_presets_pending_validation']=True
        fields['广告ID识别来源']='topon_apk_presets'
        fields['广告ID识别置信度']='中'
    return fields
