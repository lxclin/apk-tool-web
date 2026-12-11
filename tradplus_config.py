"""Bounded target-private TradPlus strategy reads; never use network placements.

Only the verified interstitial/2 cache format is promoted. Other SDK formats
stay excluded until their schema has independent evidence.
"""
import json
from device_file_read import file_read_failure
import re
import shlex
import sqlite3
import struct
from contextlib import closing
import subprocess
import tempfile
import time
from pathlib import Path

LIMIT = 4 * 1024 * 1024
EMPTY = {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}


def committed_wal(wal, database):
    """Validate the SQLite WAL checksum chain before using a local snapshot.

    Format: https://www.sqlite.org/fileformat2.html#walformat
    A stale tail from an earlier checkpoint has a different salt and is not
    live data. Malformed frames/checksums never silently fall back to main DB.
    """
    if not wal: return b''
    if len(wal) < 32 or len(wal) >= LIMIT: raise ValueError('TradPlus WAL大小无效')
    magic, version, page_size = struct.unpack('>III', wal[:12])
    expected_size = int.from_bytes(database[16:18], 'big')
    expected_size = 65536 if expected_size == 1 else expected_size
    if (magic not in (0x377f0682, 0x377f0683) or version != 3007000
            or page_size != expected_size or page_size < 512 or page_size > 65536
            or page_size & (page_size-1) or (len(wal)-32) % (24+page_size)):
        raise ValueError('TradPlus WAL格式无效或正在写入')
    order = '<' if magic == 0x377f0682 else '>'
    def checksum(data, state):
        a,b = state
        for x,y in struct.iter_unpack(order+'II', data):
            a = (a+x+b) & 0xffffffff
            b = (b+y+a) & 0xffffffff
        return a,b
    state = checksum(wal[:24], (0,0))
    if state != struct.unpack('>II',wal[24:32]): raise ValueError('TradPlus WAL头校验失败')
    last_commit = 0
    for off in range(32,len(wal),24+page_size):
        head = wal[off:off+24]
        if head[8:16] != wal[16:24]: break  # invalidated checkpoint tail
        page, size = struct.unpack('>II',head[:8])
        if not page: raise ValueError('TradPlus WAL页号无效')
        state = checksum(head[:8]+wal[off+24:off+24+page_size],state)
        if state != struct.unpack('>II',head[16:24]): raise ValueError('TradPlus WAL帧校验失败')
        if size: last_commit = off+24+page_size
    return wal[:last_commit] if last_commit else b''


def parse_tradplus_database(database, wal=b''):
    if not database.startswith(b'SQLite format 3\0') or len(database) >= LIMIT:
        raise ValueError('TradPlus数据库格式或大小无效')
    if wal and (len(wal) >= LIMIT or wal[:4] not in (b'7\x7f\x06\x82', b'7\x7f\x06\x83')):
        raise ValueError('TradPlus WAL格式或大小无效')
    wal = committed_wal(wal, database)
    with tempfile.TemporaryDirectory(prefix='tradplus-strategy-') as tmp:
        path = Path(tmp) / 'snapshot.db'; path.write_bytes(database)
        if wal: Path(str(path) + '-wal').write_bytes(wal)
        # Read a local copy, including committed WAL; no device DB is opened.
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute('SELECT id, bean FROM AdUnitConfig LIMIT 65').fetchall()
    if len(rows) > 64: raise ValueError('TradPlus广告位超过上限')
    units, all_types = [], {}
    for unit, raw in rows:
        if not isinstance(unit, str) or not re.fullmatch(r'[A-Fa-f0-9]{32}', unit): continue
        if not isinstance(raw, str) or len(raw) > 1024 * 1024: continue
        data = json.loads(raw)
        if not isinstance(data, dict): continue
        kind, number = data.get('adType'), str(data.get('adTypeNumber'))
        all_types.setdefault(unit.upper(), set()).add((str(kind), number))
        # Neither a cache key nor a source adapter name alone proves type.
        if kind != 'interstitial' or number != '2': continue
        if data.get('is_nothing') not in (None, 0, False) or data.get('code') not in (None, 0, '0'): continue
        if not any(isinstance(data.get(k), list) and data[k]
                   for k in ('biddingwaterfall', 'c2sbiddingwaterfall', 'waterfall', 'bottomwaterfall')): continue
        units.append(unit.upper())
    if any(len(types) != 1 for types in all_types.values()):
        raise ValueError('TradPlus同一广告位缓存类型冲突')
    return {'插屏聚合id': list(dict.fromkeys(units)),
            'excluded_ids': [u for u in all_types if u not in units]}


def should_probe(fields):
    verdict = str(fields.get('最终判断') or '').strip()
    return bool(str(fields.get('_runtime_code') or '') == ''
        and not fields.get('_aggregation_evidence_conflict')
        and fields.get('_autodetector_report_complete')
        and not fields.get('插屏聚合id')
        and (verdict.casefold().startswith('tradplus聚合') or verdict in EMPTY
             and (fields.get('_tradplus_config_candidate') or fields.get('_tradplus_sdk_candidate'))))


def supplement_tradplus_config(fields, adb, uid, *, runner=subprocess.run):
    if not should_probe(fields) or not str(uid or '').isdigit(): return fields
    # Unknown ownership must not relabel another platform's working parameters.
    recovering = str(fields.get('最终判断') or '').strip() in EMPTY
    if recovering and any(str(fields.get(k) or '').strip().casefold() not in
            {'', '未找到', '暂未找到', '未提取到'} for k in
            ('插屏聚合id', '激励视频聚合id', 'AppLovin SDK Key', 'LevelPlay SDK Key', 'IronSource SDK Key')):
        return fields
    fields.pop("_tradplus_config_incomplete", None)
    started, mode = time.monotonic(), None
    def run(args, binary=False):
        remaining = 8 - (time.monotonic() - started)
        if remaining <= 0: raise subprocess.TimeoutExpired(args, 8)
        return runner([adb, *args], capture_output=True, text=not binary, timeout=min(2, remaining))
    try:
        response = run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)])
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$', response.stdout, re.M)
        packages = [p for p, u in rows if not u or u == str(uid)]
        if response.returncode or len(packages) != 1: raise ValueError('UID未唯一对应目标包')
        package = packages[0]
        if fields.get('_detector_package') not in (None, '', package): raise ValueError('检测包名冲突')
        path = f'/data/user/{int(uid)//100000}/{package}/databases/tradplus.db'
        def read(suffix='', allow_missing=False):
            nonlocal mode
            target = path + suffix
            for candidate in ([mode] if mode else ['direct', 'run-as', 'su-c', 'su-0']):
                args = ['head', '-c', str(LIMIT), target]
                if candidate == 'direct': args = ['exec-out', *args]
                elif candidate == 'run-as':
                    if int(uid) >= 100000: continue
                    args = ['exec-out', 'run-as', package, *args]
                elif candidate == 'su-c': args = ['exec-out', 'su', '-c', shlex.quote(shlex.join(args))]
                else: args = ['exec-out', 'su', '0', *args]
                r = run(args, True)
                failure = file_read_failure(r, target)
                if allow_missing and failure == 'missing':
                    mode = candidate
                    return None
                if not failure and (suffix or r.stdout.startswith(b'SQLite format 3\0')):
                    mode = candidate; return r.stdout
            raise ValueError('TradPlus数据库或WAL不可读')
        sdk_only = recovering and not fields.get('_tradplus_config_candidate')
        database = read(allow_missing=sdk_only)
        wal, journal = read('-wal', True), read('-journal', True)
        if database is None:
            if wal is not None or journal is not None or read(allow_missing=True) is not None:
                raise ValueError('TradPlus本地数据库状态不一致，稍后重查')
            fields['_tradplus_config_read'] = '已确认目标包无 TradPlus 本地数据库或旁路文件'
            return fields
        if journal and any(journal[:28]):
            raise ValueError('TradPlus回滚日志非空，稍后重查')
        # Concurrent writes invalidate this snapshot; an old main DB cannot
        # silently replace unreadable or changing committed WAL contents.
        if read() != database or read('-wal', True) != wal or read('-journal', True) != journal:
            raise ValueError('TradPlus配置正在写入，稍后重查')
        facts = parse_tradplus_database(database, wal or b'')
        ids = facts['插屏聚合id']
        opposite = {s.upper() for s in re.split(r'[,，\s]+', str(fields.get('激励视频聚合id') or ''))}
        opposite.update(str(s).upper() for s in fields.get('_tradplus_splash_ids', []))
        if opposite.intersection(ids): raise ValueError('TradPlus广告位与现有类型冲突')
        if ids:
            if recovering:
                fields['_raw_aggregation_verdict'] = fields.get('最终判断', '')
                fields['最终判断'] = 'TradPlus聚合（目标包广告位策略候选，主平台待验证）'
                fields['_tradplus_config_pending_validation'] = True
                fields['_aggregation_platform_corrected'] = 'unknown_to_tradplus_config'
            fields['插屏聚合id'] = ', '.join(ids)
            fields['广告ID识别来源'] = 'tradplus_config_strategy'
            fields['广告ID识别置信度'] = '缓存类型已确认，展示待回放验证'
            fields['_tradplus_config_evidence'] = dict(package=package, uid=str(uid), path=path,
                source='AdUnitConfig primary key + root adType/interstitial/2 + waterfall', ids=ids)
            fields.setdefault('广告ID来源详情', {})['插屏聚合id'] = fields['_tradplus_config_evidence']
            if not fields.get('_tradplus_explicit_candidates') and str(fields.get('_tradplus_explicit_evidence') or '').startswith('TradPlus 原生日志 unitId 候选'):
                fields.pop('_tradplus_explicit_pending_validation', None)
        fields['_tradplus_config_read'] = '已读取带类型广告位策略' if ids else '未取得可确认的插屏策略'
    except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error, subprocess.SubprocessError) as error:
        fields["_tradplus_config_incomplete"] = True
        fields['_tradplus_config_read'] = '配置补查未完成：' + (str(error) if isinstance(error, ValueError) else type(error).__name__)
    return fields
