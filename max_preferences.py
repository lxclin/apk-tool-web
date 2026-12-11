"""Conservative MAX preferences candidates, independent of injected SDK code."""
import base64
import json
import re
import struct
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

from apk_read_session import read_apk_file_info

FORMATS = {'INTER':'插屏聚合id', 'INTERSTITIAL':'插屏聚合id', 'INTERSTITIAL_AD':'插屏聚合id',
           'REWARDED':'激励视频聚合id', 'REWARD':'激励视频聚合id', 'REWARDED_INTERSTITIAL':'激励视频聚合id'}
UNIT = re.compile(r'[a-fA-F0-9]{16}')
_KEY_CACHE = {}
_KEY_CHARS = re.compile(rb'[A-Za-z0-9_\-]{86}')


def max_device_read(run, args):
    """Use the existing shell privileges when the device has no su binary."""
    mode, *command = args
    response = run([mode, 'su', '0', *command])
    for stream in (response.stdout, getattr(response, 'stderr', '')):
        if isinstance(stream, bytes):
            stream = stream[:256].decode(errors='replace')
        if re.match(r'^(?:[^\r\n]*?sh: )?su: (?:inaccessible or )?not found\b', stream or ''):
            response = run(args)
            break
    if response.returncode:
        raise ValueError('configuration_file_unavailable')
    return response.stdout


def _explicit_max(fields):
    return bool(re.match(r'^(?:MAX|AppLovin(?:\s+MAX)?)\s*聚合(?:$|[（(\s])',
                         str(fields.get('最终判断') or '').strip(), re.I))


def overlapping_max_units(fields):
    if not _explicit_max(fields):
        return set()
    interstitial = set(re.split(r'[,，\s]+', fields.get('插屏聚合id') or ''))
    rewarded = set(re.split(r'[,，\s]+', fields.get('激励视频聚合id') or ''))
    return (interstitial & rewarded) - {''}


def parse_max_preferences(raw):
    if len(raw) > 1024*1024:
        raise ValueError('MAX 配置超过大小限制')
    root = ET.fromstring(raw)
    if root.tag != 'map':
        raise ValueError('MAX 配置不是 preferences map')
    ids = {'插屏聚合id':[], '激励视频聚合id':[]}
    formats = {}
    timestamp = 0
    mediation_signal = False
    non_max = False
    init_records = {}
    visited = 0
    def visit(value, depth=0):
        nonlocal non_max, mediation_signal, visited
        visited += 1
        if depth > 16 or visited > 10000:
            raise ValueError('MAX 配置嵌套或数量超过限制')
        if isinstance(value, list):
            for row in value: visit(row, depth+1)
        elif isinstance(value, dict):
            for key in ('mediation_provider', 'mediationProvider'):
                provider = value.get(key)
                if isinstance(provider, str) and provider.strip() and provider.strip().casefold() != 'max':
                    non_max = True
            for key in ('mediation_adapter_config', 'signal_providers', 'last_mediated'):
                if isinstance(value.get(key), (dict, list)) and value[key]:mediation_signal = True
            unit = value.get('ad_unit_id')
            kind = value.get('ad_format', value.get('ad_size', ''))
            field = FORMATS.get(str(kind).upper())
            if isinstance(unit, str) and UNIT.fullmatch(unit) and field:
                if unit in formats and formats[unit] != field:
                    raise ValueError('MAX 广告位类型冲突')
                formats[unit] = field
                if unit not in ids[field]:ids[field].append(unit)
            for key, child in value.items():
                # Network credentials and ad-source parameters are not MAX units.
                if key not in {'credentials','server_parameters','ad_networks','network_placement','waterfall'}:
                    visit(child, depth+1)
    for node in root:
        name = node.get('name','')
        text = node.text or node.get('value','')
        if name == 'com.applovin.sdk.last_launch_timestamp':
            try:timestamp = max(0,int(text))
            except (ValueError,TypeError):raise ValueError('MAX 启动时间格式无效')
        if name in {'mediation_provider','mediationProvider','com.applovin.sdk.mediation_provider'}:
            if text.strip() and text.strip().casefold() != 'max':non_max = True
        if node.tag == 'string' and text.lstrip().startswith(('{','[')):
            value = json.loads(text)
            if name in {'com.applovin.sdk.mediation.auto_init_adapters',
                        'com.applovin.sdk.mediation.signal_providers'} and isinstance(value, dict):
                if name in init_records:
                    raise ValueError('MAX 初始化配置重复')
                init_records[name] = value
            if ('mediation' in name and any(k in name for k in ('adapter','signal_providers','last_mediated'))
                    and isinstance(value,(dict,list)) and value):mediation_signal = True
            visit(value)
    if sum(map(len,ids.values())) > 32:
        raise ValueError('MAX 候选数量超过限制')
    parsed = {'timestamp':timestamp, 'mediation_signal':mediation_signal, 'non_max':non_max, 'ad_units':ids}
    init = init_records.get('com.applovin.sdk.mediation.auto_init_adapters', {})
    signals = init_records.get('com.applovin.sdk.mediation.signal_providers', {})
    mcode = signals.get('mcode')
    stamp = re.match(r'^2!v3!\d+\.(\d{13})!', mcode) if isinstance(mcode, str) else None
    def adapters(value):
        return {row['class'] for row in value if isinstance(row, dict)
                and row.get('is_testing') is not True
                and isinstance(row.get('class'), str)
                and re.fullmatch(r'com\.applovin\.mediation\.adapters\.[A-Za-z0-9_$]+', row['class'])} if isinstance(value, list) else set()
    initialized = adapters(init.get('auto_init_adapters'))
    bidding = adapters(signals.get('signal_providers'))
    paired = init.get('status') == 200 and init.get('mcode') == mcode and len(initialized & bidding) >= 2
    # New SDKs may remove auto_init_adapters after consuming it. A successful
    # multi-network MAX signal response tied to the canonical mediation server
    # still proves the SDK's aggregator configuration, not an ad display.
    urls = signals.get('serr_urls')
    canonical = isinstance(urls, list) and any(isinstance(url, str) and re.fullmatch(
        r'https://prod-mediate-events\.applovin\.com/1\.0/event/serr\?[^\s]+', url) for url in urls)
    if (not non_max and signals.get('status') == 200 and stamp
            and (paired or not init and canonical and len(bidding) >= 2)):
        # Do not export the opaque mcode/token. Only retain safe provenance.
        parsed['max_initialization'] = {'response_at_ms': int(stamp[1]),
            'adapter_classes': sorted(initialized & bidding if paired else bidding),
            'source': ('same-session MAX auto_init_adapters + signal_providers' if paired else
                       'MAX multi-network signal response + canonical mediation endpoint')}
    return parsed


def apply_max_preferences(fields, files, package):
    if (not _explicit_max(fields) or fields.get('_runtime_code')
            or fields.get('_aggregation_evidence_conflict') or fields.get('_max_non_max_evidence') or not files):return fields
    log = str(fields.get('完整日志') or '')
    if re.search(r'non.max mediation detected|initializing sdk in non.max environment',log,re.I):return fields
    parsed = []
    for name, item in files.items():
        if not re.fullmatch(r'com\.applovin\.sdk\.preferences[A-Za-z0-9_.-]*\.xml',name):
            raise ValueError('MAX preferences 文件名无效')
        data = parse_max_preferences(item['xml'])
        parsed.append((data['timestamp'], item.get('mtime',0), name, data))
    # Never fall back to an older file merely because the newest has no units.
    use_launch = all(row[0] > 0 for row in parsed)
    def rank(row):
        launch = row[0] / 1000 if row[0] > 100000000000 else row[0]
        return (launch, row[1]) if use_launch else (row[1], 0)
    chosen = max(parsed, key=rank)
    if sum(rank(row) == rank(chosen) for row in parsed) != 1:
        raise ValueError('最新 MAX 配置不能唯一确定')
    data = chosen[3]
    if data['non_max'] or not data['mediation_signal']:
        fields['_max_prefs_read'] = '最新配置缺少聚合策略证据或明确为 non-MAX'
        return fields
    applied = False
    for field, values in data['ad_units'].items():
        if values and not fields.get(field):
            fields[field] = ', '.join(values)
            fields.setdefault('广告ID来源详情',{})[field] = {
                'platform':'max','package':package,'path':'shared_prefs/'+chosen[2],
                'source':'MAX typed ad record + mediation config; latest launch/mtime',
                'confidence':'配置候选，需确认当前生效策略及回放'}
            applied = True
    fields['_max_prefs_read'] = '最新目标包配置已核对，缺失格式已补充候选' if applied else '最新配置没有可补充的缺失格式'
    if applied:
        fields['_max_prefs_pending_validation'] = True
        fields['广告ID识别来源'] = 'max_preferences'
        fields['广告ID识别置信度'] = '中'
    return fields


def _dex_string_table(data):
    if len(data) < 0x40:
        raise ValueError('DEX 头不完整')
    count, offset = struct.unpack_from('<II', data, 0x38)
    if not 0 < count <= 5000000 or not 0 < offset < len(data):
        raise ValueError('DEX 字符串表异常')
    out = []
    for i in range(count):
        pos = offset + 4 * i
        if pos + 4 > len(data):
            raise ValueError('DEX 字符串表越界')
        doff = struct.unpack_from('<I', data, pos)[0]
        if not 0 < doff < len(data):
            raise ValueError('DEX 字符串偏移越界')
        j, shift, length = doff, 0, 0
        while True:
            if j >= len(data) or shift > 28:
                raise ValueError('DEX 字符串长度编码异常')
            b = data[j]; j += 1
            length |= (b & 0x7f) << shift
            if not b & 0x80:
                break
            shift += 7
        end = data.find(b'\x00', j)
        if end < 0:
            raise ValueError('DEX 字符串未终止')
        out.append(data[j:end])
    return out


def _applovin_key_like(raw):
    """AppLovin SDK Key 指纹：86 字符 base64url、解码恰 64 字节、无结构化长游程。"""
    if len(raw) != 86 or not _KEY_CHARS.fullmatch(raw):
        return False
    if not (re.search(rb'[a-z]', raw) and re.search(rb'[0-9]', raw)):
        return False
    if re.search(rb'[a-z]{10,}', raw) or re.search(rb'[A-Z]{10,}', raw) or re.search(rb'[0-9]{6,}', raw):
        return False
    if raw.count(b'_') > 4:
        return False
    try:
        return len(base64.urlsafe_b64decode(raw + b'==')) == 64
    except (ValueError, TypeError):
        return False


class StaticKeyUnavailable(ValueError):
    """A completely read APK has no uniquely supported SDK Key."""


def extract_applovin_key_from_apk(apk_path):
    """唯一命中才返回 key；缺失、多个候选或 dex 异常一律 fail closed。"""
    with zipfile.ZipFile(apk_path) as apk:
        candidates, dexes = set(), 0
        for info in apk.infolist():
            if not re.fullmatch(r'classes\d*\.dex', info.filename):
                continue
            if info.file_size > 32 * 1024 * 1024:
                raise ValueError('DEX 超过大小限制')
            data = apk.read(info)
            if b'AppLovin' not in data:
                continue
            dexes += 1
            for raw in _dex_string_table(data):
                if _applovin_key_like(raw):
                    candidates.add(raw.decode('ascii'))
        if not dexes:
            raise StaticKeyUnavailable('APK 内没有引用 AppLovin 的 dex')
        if not candidates:
            raise StaticKeyUnavailable('APK 内没有 SDK Key 候选（如 Unity IL2CPP 字面量不在 dex）')
        if len(candidates) > 1:
            raise StaticKeyUnavailable('SDK Key 候选不唯一')
        return candidates.pop()


def _existing_applovin_key(fields):
    for name in ('AppLovin SDK Key', 'AppLovin SDK key', 'applovin_sdk_key'):
        value = str(fields.get(name) or '').strip()
        if value:
            return value
    for sdk in fields.get('SDK列表') or []:
        if not isinstance(sdk, dict):
            continue
        name = str(sdk.get('名称') or '').strip().casefold().replace(' ', '')
        value = str(sdk.get('key') or '').strip()
        if name in {'applovin', 'applovinmax', 'max'} and value and value != '未找到':
            return value
    return ''


def supplement_applovin_sdk_key_static(fields, adb, uid, *, runner=subprocess.run):
    """MAX+Adjust 闸门缺 key 时的只读兑底：从已安装 base.apk dex 提取唯一 key 常量。"""
    verdict = str(fields.get('最终判断') or '').strip()
    if (not str(uid or '').isdigit() or not _explicit_max(fields)
            or any(word in verdict for word in ('推断', '候选', '待验证', '待确认'))
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or fields.get('_max_non_max_evidence') or _existing_applovin_key(fields)):
        return fields
    deadline = time.monotonic() + 45
    def run(args, limit=3):
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise ValueError('MAX SDK Key 静态兜底超时')
        r = runner([adb, *args], capture_output=True, text=True, timeout=min(limit, budget))
        if r.returncode:
            raise ValueError('MAX SDK Key 静态兜底命令失败')
        return r.stdout
    try:
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', run(['shell','pm','list','packages','--uid',str(uid)]), re.M)
        packages = [p for p, u in rows if not u or u == str(uid)]
        if len(packages) != 1:
            raise ValueError('UID 未唯一对应包名')
        package = packages[0]
        paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)[ \t]*$', run(['shell','pm','path','--user',str(int(uid)//100000),package]), re.M)
        if len(paths) != 1:
            raise ValueError('安装路径不唯一')
        path = paths[0]
        size, stamp = read_apk_file_info(run, path, with_identity=True)
        if not 0 < size <= 256 * 1024 * 1024:
            raise ValueError('APK 大小超过限制')
        serial = run(['get-serialno']).strip()
        if not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown', 'offline'}:
            raise ValueError('设备身份未确认')
        cache_key = (adb, serial, uid, package, path, size, stamp)
        cached = _KEY_CACHE.get(cache_key) if stamp else None
        if cached and time.monotonic() - cached[0] < 60:
            key, reason = cached[1:]
            if reason:
                fields['_applovin_key_static_read'] = 'MAX SDK Key 静态兜底未完成：' + reason + '（同一安装包分析缓存）'
                return fields
        else:
            reason = ''
            with tempfile.TemporaryDirectory(prefix='applovin-key-probe-') as tmp:
                local = Path(tmp) / 'base.apk'
                run(['pull', path, str(local)], limit=25)
                if local.stat().st_size != size:
                    raise ValueError('APK 复制大小不一致')
                try:
                    key = extract_applovin_key_from_apk(str(local))
                except StaticKeyUnavailable as exc:
                    key, reason = '', str(exc)
            if read_apk_file_info(run, path, with_identity=True) != (size, stamp):
                raise ValueError('安装包在分析期间发生变化')
            if len(_KEY_CACHE) >= 8:
                _KEY_CACHE.clear()
            if stamp:
                _KEY_CACHE[cache_key] = (time.monotonic(), key, reason)
            if reason:
                fields['_applovin_key_static_read'] = 'MAX SDK Key 静态兜底未完成：' + reason
                return fields
        fields['AppLovin SDK Key'] = key
        fields['_applovin_key_static_read'] = '已从安装包 dex 提取唯一 SDK Key 常量（86字符 base64url 解码 64 字节）'
        fields.setdefault('广告ID来源详情', {})['AppLovin SDK Key'] = {
            'platform': 'max', 'package': package, 'path': path,
            'source': 'classes*.dex 字符串表唯一 base64url(64B) 常量',
            'confidence': '静态候选，需回放验证'}
    except (ValueError, TypeError, OSError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        fields['_applovin_key_static_read'] = 'MAX SDK Key 静态兜底未完成：' + reason[:160]
    return fields


def supplement_max_preferences(fields, adb, uid, *, runner=subprocess.run):
    if (not str(uid or '').isdigit() or not _explicit_max(fields)
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict') or fields.get('_max_non_max_evidence')
            or all(fields.get(k) for k in ('插屏聚合id','激励视频聚合id'))):return fields
    deadline = time.monotonic()+8
    def invoke(args):
        budget = deadline-time.monotonic()
        if budget<=0:raise ValueError('MAX 补查超时')
        return runner([adb,*args],capture_output=True,text=True,timeout=min(2,budget))
    def run(args):
        r=invoke(args)
        if r.returncode:raise ValueError('MAX 配置不可读')
        return r.stdout
    try:
        rows=re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$',run(['shell','pm','list','packages','--uid',str(uid)]),re.M)
        packages=[p for p,u in rows if not u or u==str(uid)]
        if len(packages)!=1:raise ValueError('UID 未唯一对应包名')
        package=packages[0];folder=f'/data/user/{int(uid)//100000}/{package}/shared_prefs'
        if fields.get('_detector_package') not in (None, '', package):
            raise ValueError('MAX 配置包名与检测报告不一致')
        names=[s for s in max_device_read(invoke, ['shell','ls','-1',folder]).splitlines() if re.fullmatch(r'com\.applovin\.sdk\.preferences[A-Za-z0-9_.-]*\.xml',s)]
        if not names or len(names)>4:raise ValueError('配置缺失或超过扫描上限')
        files={}
        for name in names:
            files[name]={'xml':max_device_read(invoke, ['exec-out','head','-c','1048577',folder+'/'+name]),
                         'mtime':int(max_device_read(invoke, ['shell','stat','-c','%Y',folder+'/'+name]).strip())}
        return apply_max_preferences(fields,files,package)
    except (ValueError,TypeError,OSError,ET.ParseError,subprocess.SubprocessError):
        fields['_max_prefs_read']='MAX 配置补查未完成（不可读、格式不支持、归属不唯一或超时）'
        return fields
