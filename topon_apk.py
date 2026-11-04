"""Recover typed APK initialization candidates, never infer ad display.

Publisher event mappings are weaker than live SDK strategies: they require a
matching target-private App ID and remain candidates, forbidden to auto-submit.
No publisher package, placement ID or native code is hardcoded/executed.
"""
import re
import struct
import subprocess
import time
import zipfile
from appsflyer_dex import Dex, Unsupported, width, invoke_regs, signed, destination
from tradplus_apk import scan_call_constants, _SELF
from apk_read_session import ApkReadSession, read_apk_file_info, static_apk_identity

KINDS = {'INTERSTITIAL': '插屏聚合id', 'REWARD_VIDEO': '激励视频聚合id'}


def event_type_map(dex, index, parents):
    """Exact field-read -> equality -> if-false-skip -> enum-return shape."""
    u, _, _, _ = dex.instructions(index)
    pcs, pc = [], 0
    while pc < len(u):
        step = width(u, pc)
        if pc + step > len(u): raise Unsupported('mapping bounds')
        pcs.append(pc); pc += step
    result, source_register, source_move = [], None, None
    for offset, pc in enumerate(pcs):
        dex.check_time()
        op = u[pc] & 255
        if source_register is not None and pc != source_move and destination(u, pc) == source_register and op not in (7,):
            source_register = None
        if op in (0x1a, 0x1b):
            value = dex.string(u[pc+1] if op == 0x1a else u[pc+1] | u[pc+2] << 16)
            if value == 'tpAdUnitId' and offset + 2 < len(pcs):
                call, move = pcs[offset+1:offset+3]
                if (u[call] & 255 in (0x70, 0x76) and u[move] & 255 == 0x0c):
                    method = dex.method(u[call+1]); regs = invoke_regs(u, call)
                    if (method[2:] == (('Ljava/lang/Object;', 'Ljava/lang/String;'), 'Ljava/lang/String;')
                            and len(regs) == 3 and regs[-1] == u[pc] >> 8):
                        source_register = u[move] >> 8
                        source_move = move
                continue
            if source_register is None or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{5,127}', value): continue
            if offset + 5 >= len(pcs): continue
            call, move, branch, field, ret = pcs[offset+1:offset+6]
            if (u[call] & 255 != 0x71 or u[move] & 255 != 0x0a
                    or u[branch] & 255 != 0x38 or u[field] & 255 != 0x62 or u[ret] & 255 != 0x11): continue
            target = dex.method(u[call+1]); regs = invoke_regs(u, call)
            if target != ('Lkotlin/jvm/internal/Intrinsics;', 'areEqual', ('Ljava/lang/Object;', 'Ljava/lang/Object;'), 'Z'): continue
            if set(regs) != {source_register, u[pc] >> 8} or len(regs) != 2: continue
            if u[branch] >> 8 != u[move] >> 8 or branch + signed(u[branch+1], 16) != ret + 1: continue
            if u[ret] >> 8 != u[field] >> 8: continue
            fo = dex.u32(84) + u[field+1] * 8
            owner, typ, name = dex.type(dex.u16(fo)), dex.type(dex.u16(fo+2)), dex.string(dex.u32(fo+4))
            if owner != typ or parents.get(owner) != 'Ljava/lang/Enum;' or name not in KINDS: continue
            result.append(dict(value=value, field=KINDS[name], instruction=pc))
        # A later overwrite of the root source invalidates the simple pattern.
        elif source_register is not None and op in (0x0a, 0x0b, 0x0c) and u[pc] >> 8 == source_register and pc != source_move:
            source_register = None
    return result


def invoked_targets(dex, index):
    units = dex.instructions(index)[0]
    pc, targets = 0, set()
    while pc < len(units):
        dex.check_time()
        op = units[pc] & 255
        if 0x6e <= op <= 0x72 or 0x74 <= op <= 0x78:
            targets.add(units[pc+1])
        pc += width(units, pc)
    return targets


def application_startup(dexes, owners):
    # Resolve only methods actually owned/called by the Application hierarchy.
    # SDK method prototypes can be large/malformed; no whole-SDK call scan.
    definitions = {}
    for name, dex in dexes:
        for index in dex.code:
            dex.check_time()
            owner = dex.type(dex.u16(dex.method_off + index*8))
            if owner not in owners: continue
            method = dex.method(index)
            if method[2:] == ((), 'V'):
                definitions.setdefault(method, []).append((dex, index))
    root = next(((o, 'onCreate', (), 'V') for o in owners
                 if (o, 'onCreate', (), 'V') in definitions), None)
    todo, reached = [(root, 0)] if root else [], set()
    while todo:
        method, depth = todo.pop(0)
        if method in reached: continue
        if len(reached) >= 32 or depth > 3 or len(definitions[method]) != 1:
            raise Unsupported('startup helper ambiguity or budget')
        reached.add(method)
        dex, index = definitions[method][0]
        targets = {i for i in invoked_targets(dex, index) if dex.method(i) in definitions}
        for pc, target, values in scan_call_constants(dex, index, targets, allow_instance=True):
            op = dex.instructions(index)[0][pc] & 255
            if op in (0x6e, 0x74) and sum(m[1:] == target[1:] for m in definitions) > 1:
                continue
            todo.append((target, depth+1))
    return reached


def mapping_methods(dex):
    # Use a cheap byte prefilter only to select methods; event_type_map still
    # decodes and validates actual aligned instructions and their branch shape.
    token = b'tpAdUnitId\0'
    if token not in dex.data: return set()
    positions = {m.start()-1 for m in re.finditer(re.escape(token), dex.data)}
    indices = [i for i in range(dex.str_count) if dex.u32(dex.str_off+i*4) in positions]
    patterns = [re.compile(b'\x1a.'+re.escape(struct.pack('<H', i)), re.S) for i in indices if i < 65536]
    patterns += [re.compile(b'\x1b.'+re.escape(struct.pack('<I', i)), re.S) for i in indices]
    selected = set()
    for index, (off, _) in dex.code.items():
        dex.check_time()
        raw = dex.slice(off+16, dex.u32(off+12)*2)
        if any(any(m.start()%2 == 0 for m in pat.finditer(raw)) for pat in patterns):
            selected.add(index)
    return selected


def inspect_topon_initializers(apk_path, manifest, package, app_id, *, max_seconds=10):
    if not re.search(r'\bpackage="' + re.escape(package) + r'"', manifest): raise Unsupported('APK ownership')
    deadline = time.monotonic() + max_seconds
    application = re.search(r'E: application[^\n]*\n((?:(?!\s*E:)[^\n]*\n)*)', manifest+'\n')
    match = re.search(r'android:name(?:\([^)]*\))?="([\w.$]+)"', application[1]) if application else None
    if not match: return []
    name = match[1]; name = package + name if name.startswith('.') else package+'.'+name if '.' not in name else name
    dexes, parents = [], {}
    with zipfile.ZipFile(apk_path) as apk:
        infos = [i for i in apk.infolist() if re.fullmatch(r'classes\d*\.dex', i.filename)]
        if len(infos) > 20 or sum(i.file_size for i in infos) > 128*1024*1024: raise Unsupported('APK budget')
        if len({i.filename for i in infos}) != len(infos): raise Unsupported('duplicate DEX')
        for info in infos:
            d = Dex(apk.read(info), deadline); dexes.append((info.filename, d))
            for ci in range(d.class_count):
                d.check_time(); off = d.class_off+ci*32; parent = d.u32(off+8); child = d.type(d.u32(off))
                if child in parents: raise Unsupported('duplicate class')
                parents[child] = d.type(parent) if parent != 0xffffffff else ''
    owners, owner = [], 'L'+name.replace('.', '/')+';'
    for _ in range(8):
        if owner == 'Landroid/app/Application;': break
        if not owner or owner in owners: raise Unsupported('Application hierarchy')
        owners.append(owner); owner = parents.get(owner)
    else: raise Unsupported('Application hierarchy budget')
    reachable = application_startup(dexes, owners)
    init_calls, maps = [], []
    for dex_name, d in dexes:
        candidates = mapping_methods(d)
        for mi in d.code:
            d.check_time()
            owner = d.type(d.u16(d.method_off + mi*8))
            is_startup_owner = owner in owners
            if mi not in candidates and not is_startup_owner: continue
            try:
                m = d.method(mi)
                if m in reachable:
                    targets = set()
                    for i in invoked_targets(d, mi):
                        target = d.method(i)
                        if (target[2] and target[2][0] == 'Landroid/app/Application;' and target[3] == 'V'
                                and sum(x == 'Ljava/lang/String;' for x in target[2]) >= 3): targets.add(i)
                    for pc, target, values in scan_call_constants(d, mi, targets):
                        if values and values[0] is _SELF and app_id in values:
                            init_calls.append(dict(values=values, caller=m[0]+'.'+m[1], instruction=pc, dex=dex_name))
                if mi in candidates:
                    maps.extend(dict(row, mapping=m[0]+'.'+m[1], dex=dex_name) for row in event_type_map(d, mi, parents))
            except (Unsupported, IndexError, struct.error): continue
    facts = []
    for row in maps:
        for call in init_calls:
            if row['value'] in call['values']:
                facts.append(dict(row, app_id=app_id, initializer=call['caller'], init_instruction=call['instruction']))
    if len(facts) > 32: raise Unsupported('candidate count budget')
    formats = {}
    for row in facts: formats.setdefault(row['value'], set()).add(row['field'])
    if any(len(kinds) > 1 for kinds in formats.values()): raise Unsupported('APK type conflict')
    return list({(r['value'], r['field']): r for r in facts}.values())


def supplement_topon_apk(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None):
    scope = fields.get('_topon_config_scope') or {}
    if (fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or not fields.get('_autodetector_report_complete') or not fields.get('_topon_sdk_candidate')
            or not str(uid or '').isdigit() or scope.get('uid') != str(uid)
            or not scope.get('app_id') or all(fields.get(k) for k in KINDS.values())): return fields
    verdict = str(fields.get('最终判断') or '').strip()
    if verdict and verdict not in {'未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'} and not any(n in verdict.casefold() for n in ('topon','anythink')): return fields
    started = time.monotonic(); reader = session or ApkReadSession()
    def run(args, limit=3):
        remaining = 20-(time.monotonic()-started)
        if remaining <= 0: raise Unsupported('APK supplement time budget')
        cp = runner([adb,*args],capture_output=True,text=True,timeout=min(limit,remaining))
        if cp.returncode: raise Unsupported('APK read failed')
        return cp.stdout
    try:
        package = scope.get('package'); output = run(['shell','pm','list','packages','--uid',str(uid)])
        rows = re.findall(r'^package:([\w.]+)(?: uid:(\d+))?[ \t]*$',output,re.M)
        if [p for p,u in rows if not u or u == str(uid)] != [package]: raise Unsupported('UID ownership changed')
        if fields.get('_detector_package') not in (None,'',package): raise Unsupported('detector ownership conflict')
        remote = run(['shell','pm','path','--user',str(int(uid)//100000),package])
        paths = re.findall(r'^package:(/[^\r\n]+/base\.apk)[ \t]*$',remote,re.M)
        if len(paths) != 1: raise Unsupported('APK path')
        path = paths[0]; size,stamp = read_apk_file_info(run,path,with_identity=True); serial = run(['get-serialno']).strip()
        identity = static_apk_identity(adb,serial,uid,package,path,size,stamp)
        local, manifest = reader.read(identity,size=size,package=package,pull=lambda p:run(['pull',path,str(p)],12),manifest_reader=manifest_reader,timeout_seconds=lambda:min(5,max(0.01,20-(time.monotonic()-started))))
        facts = reader.static_result('topon_initializer:'+scope['app_id'],lambda:inspect_topon_initializers(local,manifest['text'],package,scope['app_id'],max_seconds=min(10,max(0,20-(time.monotonic()-started)))))
        if run(['get-serialno']).strip() != serial or read_apk_file_info(run,path,with_identity=True) != (size,stamp): raise Unsupported('installation changed')
        for row in facts:
            other = '激励视频聚合id' if row['field']=='插屏聚合id' else '插屏聚合id'
            if row['value'] in re.split(r'[,，\s]+',str(fields.get(other) or '')): raise Unsupported('existing type conflict')
        applied = False
        for field in KINDS.values():
            values = list(dict.fromkeys(r['value'] for r in facts if r['field'] == field))
            if values and not fields.get(field):
                fields[field] = ', '.join(values); applied = True
                fields.setdefault('广告ID来源详情', {})[field] = dict(package=package, platform='topon',
                    source='APK Application初始化实参与明确类型映射；候选，非展示证明', evidence=[r for r in facts if r['field']==field])
        if applied:
            fields['最终判断'] = 'TopOn聚合（APK初始化与广告类型映射候选，待验证）'
            fields['_topon_apk_pending_validation'] = True
            fields['_topon_apk_evidence'] = facts
            fields['广告ID识别来源'] = 'topon_apk_initializers'
            fields['广告ID识别置信度'] = '静态映射候选，禁止自动提交，待真实回放验证'
        fields['_topon_apk_probe'] = '初始化及类型映射已补查' if facts else '未取得可确认类型的初始化候选'
    except (OSError, ValueError, IndexError, KeyError, TypeError, struct.error, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        fields['_topon_apk_probe'] = '包体补查未完成：'+str(error)[:180]
    finally:
        if session is None: reader.close()
    return fields
