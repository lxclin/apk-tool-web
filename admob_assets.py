"""Bounded, package-scoped APK asset candidates; never proof of a live ad."""
import copy
import json
import re
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from apk_read_session import static_apk_identity, read_apk_file_info

APP_ID = re.compile(r'ca-app-pub-(\d{16})~\d{10}')
UNIT_ID = re.compile(r'ca-app-pub-(\d{16})/\d{10}')
_CACHE = {}


def parse_admob_assets(raw, manifest_app_id):
    app = APP_ID.fullmatch(manifest_app_id)
    if not app or len(raw) > 1024 * 1024:
        raise ValueError('AdMob App ID 或配置大小无效')
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError('广告配置不是对象')
    config = body.get('configs', {})
    if not isinstance(config, dict) or config.get('enable') is not True or config.get('app_id') != manifest_app_id:
        raise ValueError('配置未启用或 App ID 不匹配')
    units = body.get('units')
    if not isinstance(units, dict) or len(units) > 128:
        raise ValueError('广告配置结构无效')
    result = {'插屏聚合id': [], '激励视频聚合id': []}
    types = {'inter': '插屏聚合id', 'interstitial': '插屏聚合id', 'rewarded': '激励视频聚合id'}
    formats = {}
    for entries in units.values():
        if not isinstance(entries, list) or len(entries) > 32:
            raise ValueError('广告配置条目无效')
        for row in entries:
            if not isinstance(row, dict) or row.get('enable') is not True or row.get('network') != 'admob':
                continue
            field = types.get(row.get('ads_type'))
            unit = row.get('unit_id', '')
            match = UNIT_ID.fullmatch(unit) if isinstance(unit, str) else None
            if not field or not match or match[1] != app[1] or app[1] == '3940256099942544':
                continue
            if unit in formats and formats[unit] != field:
                raise ValueError('同一广告位类型冲突')
            formats[unit] = field
            if unit not in result[field]:
                result[field].append(unit)
    if sum(map(len, result.values())) > 32:
        raise ValueError('广告位数量超过限制')
    return result


def supplement_admob_assets(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None):
    verdict = str(fields.get('最终判断') or '').casefold()
    unknown = not verdict or verdict in {'未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}
    app_id = fields.get('_admob_config_app_id', '')
    if (not str(uid or '').isdigit() or not APP_ID.fullmatch(app_id)
            or fields.get('_aggregation_evidence_conflict') or fields.get('_runtime_code')
            or fields.get('_topon_init_call_detected') or fields.get('_topon_config_candidate')
            or not ('admob' in verdict or unknown)
            or all(fields.get(k) for k in ('插屏聚合id', '激励视频聚合id'))):
        return fields
    started = time.monotonic()
    def remaining():
        seconds = 30 - (time.monotonic() - started)
        if seconds <= 0:
            raise ValueError('包内配置补查超时')
        return seconds
    def run(args, limit=3):
        r = runner([adb, *args], capture_output=True, text=True, timeout=min(limit, remaining()))
        if r.returncode:
            raise ValueError('包内配置读取命令失败')
        return r.stdout
    try:
        packages = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?\s*$', run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]), re.M)
        names = [p for p, actual in packages if not actual or actual == str(uid)]
        if len(names) != 1:
            raise ValueError('UID 未唯一对应包名')
        package = names[0]
        paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)\s*$', run(['shell', 'pm', 'path', '--user', str(int(uid)//100000), package]), re.M)
        if len(paths) != 1:
            raise ValueError('base.apk 路径未唯一确定')
        remote = paths[0]
        serial = run(['get-serialno']).strip()
        size, stamp = read_apk_file_info(run, remote, with_identity=session is not None)
        if not 0 < size <= 256 * 1024 * 1024:
            raise ValueError('安装包超过读取大小限制')
        key = (adb, serial, uid, remote, size, app_id)
        cached = _CACHE.get(key)
        if session is not None:
            identity = static_apk_identity(adb, serial, uid, package, remote, size,
                stamp)
            local, decoded = session.read(identity, size=size, package=package,
                pull=lambda local: run(['pull', remote, str(local)], limit=20),
                manifest_reader=manifest_reader, timeout_seconds=lambda: min(5, remaining()))
            text = decoded.get('text', '')
            blocks = re.findall(r'E: meta-data[^\n]*\n((?:(?!\s*E:)[^\n]*\n)*)', text+'\n')
            if not any('com.google.android.gms.ads.APPLICATION_ID' in b and app_id in b for b in blocks):
                raise ValueError('Manifest 与本轮日志 App ID 不匹配')
            with zipfile.ZipFile(local) as apk:
                if apk.namelist().count('assets/ads_config.json') != 1:
                    raise ValueError('广告配置路径缺失或重复')
                info = apk.getinfo('assets/ads_config.json')
                if info.file_size > 1024 * 1024:
                    raise ValueError('广告配置过大')
                ids = parse_admob_assets(apk.read(info), app_id)
        elif cached and time.monotonic() - cached[0] < 60:
            ids = copy.deepcopy(cached[1])
        else:
            with tempfile.TemporaryDirectory(prefix='apk-admob-assets-') as tmp:
                local = Path(tmp)/'base.apk'
                run(['pull', remote, str(local)], limit=20)
                if local.stat().st_size != size:
                    raise ValueError('安装包复制大小不一致')
                decoded = manifest_reader(str(local), timeout_seconds=min(5, remaining()))
                text = decoded.get('text', '')
                if not decoded.get('ok') or not re.search(r'\bpackage="'+re.escape(package)+r'"', text):
                    raise ValueError('Manifest 包名核验失败')
                # Require the App ID value within its own metadata element.
                blocks = re.findall(r'E: meta-data[^\n]*\n((?:(?!\s*E:)[^\n]*\n)*)', text+'\n')
                if not any('com.google.android.gms.ads.APPLICATION_ID' in b and app_id in b for b in blocks):
                    raise ValueError('Manifest 与本轮日志 App ID 不匹配')
                with zipfile.ZipFile(local) as apk:
                    if apk.namelist().count('assets/ads_config.json') != 1:
                        raise ValueError('广告配置路径缺失或重复')
                    info = apk.getinfo('assets/ads_config.json')
                    if info.file_size > 1024 * 1024:
                        raise ValueError('广告配置过大')
                    ids = parse_admob_assets(apk.read(info), app_id)
                if len(_CACHE) >= 8:
                    _CACHE.clear()
                _CACHE[key] = (time.monotonic(), copy.deepcopy(ids))
        applied = False
        for field, values in ids.items():
            if values and not fields.get(field):
                fields[field] = ', '.join(values)
                fields.setdefault('广告ID来源详情', {})[field] = {
                    'platform': 'admob', 'package': package, 'path': 'base.apk/assets/ads_config.json',
                    'source': 'Manifest + runtime App ID + enabled typed asset',
                    'confidence': '静态候选；需人工确认或真实加载与展示验证'}
                applied = True
        if applied:
            if unknown:
                fields.setdefault('_raw_aggregation_verdict', fields.get('最终判断', ''))
                fields['最终判断'] = 'AdMob聚合（包内配置候选，待验证）'
            fields['_admob_assets_pending_validation'] = True
            fields['广告ID识别来源'] = 'admob_apk_assets'
            fields['广告ID识别置信度'] = '中'
        fields['_admob_assets_read'] = '已提取包内候选，待验证' if applied else '没有缺失格式的有效候选'
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile, subprocess.SubprocessError):
        fields['_admob_assets_read'] = '包内配置补查未完成（配置缺失、不匹配、不可读或超时）'
    return fields
