"""Conservative MAX preferences candidates, independent of injected SDK code."""
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET

FORMATS = {'INTER':'插屏聚合id', 'INTERSTITIAL':'插屏聚合id', 'INTERSTITIAL_AD':'插屏聚合id',
           'REWARDED':'激励视频聚合id', 'REWARD':'激励视频聚合id', 'REWARDED_INTERSTITIAL':'激励视频聚合id'}
UNIT = re.compile(r'[a-fA-F0-9]{16}')


def _explicit_max(fields):
    return bool(re.match(r'^(?:MAX|AppLovin(?:\s+MAX)?)\s*聚合(?:$|[（(\s])',
                         str(fields.get('最终判断') or '').strip(), re.I))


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
            if ('mediation' in name and any(k in name for k in ('adapter','signal_providers','last_mediated'))
                    and isinstance(value,(dict,list)) and value):mediation_signal = True
            visit(value)
    if sum(map(len,ids.values())) > 32:
        raise ValueError('MAX 候选数量超过限制')
    return {'timestamp':timestamp, 'mediation_signal':mediation_signal, 'non_max':non_max, 'ad_units':ids}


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


def supplement_max_preferences(fields, adb, uid, *, runner=subprocess.run):
    if (not str(uid or '').isdigit() or not _explicit_max(fields)
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict') or fields.get('_max_non_max_evidence')
            or all(fields.get(k) for k in ('插屏聚合id','激励视频聚合id'))):return fields
    deadline = time.monotonic()+8
    def run(args):
        budget = deadline-time.monotonic()
        if budget<=0:raise ValueError('MAX 补查超时')
        r=runner([adb,*args],capture_output=True,text=True,timeout=min(2,budget))
        if r.returncode:raise ValueError('MAX 配置不可读')
        return r.stdout
    try:
        rows=re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$',run(['shell','pm','list','packages','--uid',str(uid)]),re.M)
        packages=[p for p,u in rows if not u or u==str(uid)]
        if len(packages)!=1:raise ValueError('UID 未唯一对应包名')
        package=packages[0];folder=f'/data/user/{int(uid)//100000}/{package}/shared_prefs'
        names=[s for s in run(['shell','su','0','ls','-1',folder]).splitlines() if re.fullmatch(r'com\.applovin\.sdk\.preferences[A-Za-z0-9_.-]*\.xml',s)]
        if not names or len(names)>4:raise ValueError('配置缺失或超过扫描上限')
        files={}
        for name in names:
            files[name]={'xml':run(['exec-out','su','0','head','-c','1048577',folder+'/'+name]),
                         'mtime':int(run(['shell','su','0','stat','-c','%Y',folder+'/'+name]).strip())}
        return apply_max_preferences(fields,files,package)
    except (ValueError,TypeError,OSError,ET.ParseError,subprocess.SubprocessError):
        fields['_max_prefs_read']='MAX 配置补查未完成（不可读、格式不支持、归属不唯一或超时）'
        return fields
