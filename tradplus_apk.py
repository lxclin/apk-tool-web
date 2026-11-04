"""Bounded TradPlus placement recovery from the verified installed APK set.

Static type evidence is separate from runtime display. Unknown protection
layouts, ownership conflicts and strings without constructor use stay empty.
"""
import re
import struct
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

from apk_read_session import ApkReadSession, read_apk_file_info, static_apk_identity
from appsflyer_dex import Dex, Unsupported, width, invoke_regs, destination, signed
from automation_timing import operation_timeout
from tradplus_native import recover_protected_units

FIELDS = {'interstitial': '插屏聚合id', 'rewarded': '激励视频聚合id'}
_SELF = object()

SDK = {'Lcom/tradplus/ads/open/interstitial/TPInterstitial;': 'interstitial',
       'Lcom/tradplus/ads/open/reward/TPReward;': 'rewarded'}


def native_declarations(dex):
    result = []
    for i in range(dex.class_count):
        dex.check_time()
        off = dex.u32(dex.class_off + i * 32 + 24)
        if not off:
            continue
        counts = []
        for _ in range(4):
            n, off = dex.uleb(off); counts.append(n)
        for _ in range(counts[0] + counts[1]):
            _, off = dex.uleb(off); _, off = dex.uleb(off)
        for count in counts[2:]:
            index = 0
            for _ in range(count):
                delta, off = dex.uleb(off); index += delta
                access, off = dex.uleb(off); _, off = dex.uleb(off)
                if access & 0x100:
                    result.append(dex.method(index))
    return result


def scan_call_constants(dex, index, targets, *, allow_instance=False):
    """Recover block-local string constants at reachable, exact SDK calls."""
    if not targets:
        return []
    u, register_count, incoming, access = dex.instructions(index)
    pc, registers, calls = 0, {}, []
    initial = {register_count - incoming: _SELF} if not access & 8 and incoming == 1 else {}
    registers.update(initial)
    branch_targets, edges = set(), {}
    scan, has_target, unsupported_flow = 0, False, False
    while scan < len(u):
        dex.check_time()
        op = u[scan] & 255
        step = width(u, scan)
        if scan + step > len(u):
            raise Unsupported('DEX instruction bounds')
        if op in (0x2b, 0x2c) or op == 0 and u[scan]:
            unsupported_flow = True
        if (0x6e <= op <= 0x72 or 0x74 <= op <= 0x78) and u[scan + 1] in targets:
            has_target = True
        if op == 0x28:
            branch_targets.add(scan + signed(u[scan] >> 8, 8))
        elif op == 0x29 or 0x32 <= op <= 0x3d:
            branch_targets.add(scan + signed(u[scan + 1], 16))
        elif op == 0x2a:
            branch_targets.add(scan + signed(u[scan + 1] | u[scan + 2] << 16, 32))
        following = [] if op in (0x0e, 0x0f, 0x10, 0x11, 0x27) else [scan + step]
        if op == 0x28:
            following = [scan + signed(u[scan] >> 8, 8)]
        elif op == 0x29:
            following = [scan + signed(u[scan + 1], 16)]
        elif op == 0x2a:
            following = [scan + signed(u[scan + 1] | u[scan + 2] << 16, 32)]
        elif 0x32 <= op <= 0x3d:
            following.append(scan + signed(u[scan + 1], 16))
        edges[scan] = following
        scan += step
    if not has_target:
        return []
    if unsupported_flow:
        raise Unsupported('unsupported DEX control flow')
    if any(p not in edges for p in branch_targets):
        raise Unsupported('invalid DEX branch target')
    exception_edges = dex.exception_edges(index, len(u))
    for start, end, handler in exception_edges:
        if start not in edges or end not in {*edges, len(u)} or handler not in edges or end <= start:
            raise Unsupported('invalid DEX exception edge')
        # Exception handlers are distinct entry blocks. Values from the normal
        # path never flow into a handler or across its subsequent join.
        branch_targets.add(handler)
        for source in edges:
            if start <= source < end:
                edges[source].append(handler)
    reachable, todo = set(), [0]
    while todo:
        p = todo.pop()
        if p in reachable or p not in edges:
            continue
        reachable.add(p)
        todo.extend(edges[p])
    while pc < len(u):
        dex.check_time()
        word = u[pc]; op = word & 255; step = width(u, pc)
        if pc + step > len(u):
            raise Unsupported('DEX instruction bounds')
        if pc not in reachable:
            registers.clear()
            pc += step
            continue
        if pc in branch_targets:
            registers.clear()
            # A helper call must still prove its receiver is this method's
            # unchanged incoming object; no type/name guess at join points.

        # Constants are local to one basic block: never merge branch values.
        if op in (0x27, 0x28, 0x29, 0x2a) or 0x32 <= op <= 0x3d or 0x0e <= op <= 0x11:
            registers.clear()
        if op in (0x1a, 0x1b):
            registers[word >> 8] = dex.string(u[pc + 1] if op == 0x1a else u[pc + 1] | u[pc + 2] << 16)
        elif op in (1, 7):
            registers[word >> 8 & 15] = registers.get(word >> 12)
        elif op in (2, 8):
            registers[word >> 8] = registers.get(u[pc + 1])
        elif op in (3, 9):
            registers[u[pc + 1]] = registers.get(u[pc + 2])
        elif 0x6e <= op <= 0x72 or 0x74 <= op <= 0x78:
            if u[pc + 1] in targets:
                rr = invoke_regs(u, pc)
                target = dex.method(u[pc + 1])
                if ((target[1] == '<init>' and op in (0x70, 0x76))
                        or target[1] != '<init>' and op in (0x71, 0x77)
                        or allow_instance and target[1] != '<init>' and target[2:] == ((), 'V')
                        and op in (0x6e, 0x6f, 0x70, 0x74, 0x75, 0x76)
                        and len(rr) == 1 and registers.get(rr[0]) is _SELF):
                    calls.append((pc, target, [registers.get(r) for r in rr]))
        elif op == 0x1f:
            pass
        else:
            dest = destination(u, pc)
            if dest is not None:
                registers.pop(dest, None)
                if (op in (4, 5, 6, 0x0b, 0x16, 0x17, 0x18, 0x19, 0x45, 0x53, 0x61,
                           0x7d, 0x7e, 0x80, 0x81, 0x83, 0x86, 0x88, 0x89, 0x8b)
                        or 0x9b <= op <= 0xa5 or 0xab <= op <= 0xaf
                        or 0xbb <= op <= 0xc5 or 0xcb <= op <= 0xcf):
                    registers.pop(dest + 1, None)
        pc += step
    return calls



def startup_helper_methods(dexes, startup_owners, *, max_depth=3, max_methods=32, diagnostics=None):
    """Follow helpers from Application owners ordered child-to-parent."""
    definitions = {}
    for name, dex in dexes:
        for index in dex.code:
            dex.check_time()
            try:
                method = dex.method(index)
            except Unsupported as exc:
                if str(exc) == 'too many parameters':
                    continue
                raise
            if method[0] in startup_owners and method[2:] == ((), 'V'):
                definitions.setdefault(method, []).append((name, dex, index))
    # Owners are ordered from the Manifest class to its ancestors. Only the
    # first implemented onCreate is the Android entry; a parent must be called
    # explicitly, otherwise its old configuration is not startup evidence.
    root = next(((owner, 'onCreate', (), 'V') for owner in startup_owners
                 if (owner, 'onCreate', (), 'V') in definitions), None)
    queue = [(root, 0)] if root else []
    visited, paths = set(), {}
    while queue:
        method, depth = queue.pop(0)
        if method in visited:
            continue
        if len(visited) >= max_methods or depth > max_depth:
            raise Unsupported('startup helper traversal budget')
        visited.add(method)
        locations = definitions.get(method, [])
        if len(locations) != 1:
            raise Unsupported('startup helper definition ambiguous')
        _, dex, index = locations[0]
        targets = set()
        for target_index in range(dex.method_count):
            dex.check_time()
            try:
                target = dex.method(target_index)
            except Unsupported as exc:
                if str(exc) == 'too many parameters':
                    continue
                raise
            if target in definitions:
                targets.add(target_index)
        try:
            calls = scan_call_constants(dex, index, targets, allow_instance=True)
        except (ValueError, IndexError, struct.error) as exc:
            dex.check_time()
            if diagnostics is not None and len(diagnostics) < 16:
                diagnostics.append({'stage': 'startup_helpers', 'reason': str(exc) if isinstance(exc, Unsupported)
                                    else 'invalid startup helper data'})
            continue
        units = dex.instructions(index)[0] if calls else ()
        for pc, target, values in calls:
            op = units[pc] & 255
            if op in (0x6e, 0x74) and sum(sig[1:] == target[1:] for sig in definitions) > 1:
                # The exact receiver is known but overridden virtual methods
                # need dispatch resolution. Never select a parent's stale IDs.
                if diagnostics is not None and len(diagnostics) < 16:
                    diagnostics.append({'stage': 'startup_helpers', 'reason': 'overridden virtual helper unresolved'})
                continue
            if target in definitions and target not in visited:
                paths.setdefault(target, [*paths.get(method, []),
                                         {'caller': method[0] + '.' + method[1], 'instruction': pc}])
                queue.append((target, depth + 1))
    return visited, paths


def inspect_tradplus_apks(base, native_apks, manifest, package, *, max_seconds=12, diagnostics=None):
    deadline = time.monotonic() + max_seconds
    if max_seconds <= 0 or not re.search(r'\bpackage="' + re.escape(package) + r'"', manifest):
        raise Unsupported('APK ownership or time budget')
    # aapt's application block ends at its first child element.
    application = re.search(r'E: application[^\n]*\n((?:(?!\s*E:)[^\n]*\n)*)', manifest + '\n')
    app_name = re.search(r'android:name(?:\([^)]*\))?="([\w.$]+)"', application[1]) if application else None
    app = app_name[1] if app_name else ''
    if app.startswith('.'):
        app = package + app
    elif app and '.' not in app:
        app = package + '.' + app
    app_owner = 'L' + app.replace('.', '/') + ';' if app else 'Landroid/app/Application;'
    dexes, declarations, parents = [], [], {}
    with zipfile.ZipFile(base) as apk:
        infos = [i for i in apk.infolist() if re.fullmatch(r'classes\d*\.dex', i.filename)]
        if len(infos) > 20 or len({i.filename for i in infos}) != len(infos) or sum(i.file_size for i in infos) > 128 * 1024 * 1024:
            raise Unsupported('APK DEX budget')
        for info in infos:
            if info.file_size > 32 * 1024 * 1024:
                raise Unsupported('DEX size budget')
            raw = apk.read(info)
            dex = Dex(raw, deadline)
            dexes.append((info.filename, dex))
            declarations.extend(native_declarations(dex))
            for ci in range(dex.class_count):
                dex.check_time()
                co = dex.class_off + ci * 32
                parent = dex.u32(co + 8)
                child = dex.type(dex.u32(co))
                if child in parents:
                    raise Unsupported('duplicate class definition')
                parents[child] = dex.type(parent) if parent != 0xffffffff else ''
    # Protection may replace the Manifest Application with a subclass. Follow
    # its actual DEX superclass chain, rather than searching every onCreate.
    startup_owners = []
    parent = app_owner
    for _ in range(8):
        if parent == 'Landroid/app/Application;':
            break
        if not parent or parent in startup_owners:
            raise Unsupported('Application hierarchy unavailable')
        startup_owners.append(parent)
        parent = parents.get(parent)
    else:
        raise Unsupported('Application hierarchy budget')
    declarations = set(declarations)
    diagnostic_rows = diagnostics if diagnostics is not None else []
    reachable, helper_paths = startup_helper_methods(dexes, startup_owners, diagnostics=diagnostic_rows)
    facts, protected_calls = [], []
    for name, dex in dexes:
        targets = set()
        for mi in range(dex.method_count):
            dex.check_time()
            try:
                m = dex.method(mi)
            except Unsupported as exc:
                if str(exc) == 'too many parameters':
                    continue
                raise
            if (m[0] in SDK and m[1:] == ('<init>', ('Landroid/content/Context;', 'Ljava/lang/String;'), 'V')
                    or m in declarations and m[2] and m[2][0] == 'Landroid/app/Application;' and m[3] == 'V'):
                targets.add(mi)
        if not targets:
            continue
        for mi in dex.code:
            dex.check_time()
            try:
                caller = dex.method(mi)
                # Native arguments must come from the verified Application's
                # startup or a bounded, receiver-proven helper call path.
                is_start = caller in reachable
                owned = caller[0].startswith('L' + package.replace('.', '/') + '/')
                if not (is_start or owned):
                    continue
                for pc, m, values in scan_call_constants(dex, mi, targets):
                    if m[0] in SDK:
                        value = values[2] if len(values) == 3 else None
                        if isinstance(value, str) and re.fullmatch(r'[A-Fa-f0-9]{32}', value):
                            facts.append(dict(value=value, type=SDK[m[0]], source='apk_sdk_constructor',
                                              dex=name, caller=caller[0] + '.' + caller[1], instruction=pc))
                    elif is_start and len(values) == len(m[2]):
                        protected_calls.append(dict(target=m, values=values, dex=name,
                                                    caller=caller[0] + '.' + caller[1], instruction=pc,
                                                    helper_path=helper_paths.get(caller, [])))
            except (ValueError, IndexError, struct.error) as exc:
                dex.check_time()
                if len(diagnostic_rows) < 16:
                    diagnostic_rows.append({'stage': 'dex_calls', 'reason': str(exc) if isinstance(exc, Unsupported) else 'invalid DEX call data'})
                continue
    if protected_calls:
        count, total = 0, 0
        for path in dict.fromkeys([base, *native_apks]):
            with zipfile.ZipFile(path) as apk:
                infos = [i for i in apk.infolist() if re.fullmatch(r'lib/arm64-v8a/[\w.+-]+\.so', i.filename)]
                if len({i.filename for i in infos}) != len(infos):
                    raise Unsupported('duplicate native member')
                for info in infos:
                    if time.monotonic() > deadline:
                        raise Unsupported('APK time budget')
                    count += 1; total += info.file_size
                    if count > 64 or total > 128 * 1024 * 1024 or info.file_size > 16 * 1024 * 1024:
                        raise Unsupported('native size budget')
                    data = apk.read(info)
                    if b'vmInterpret\0' not in data or b'com/tradplus/ads/open/' not in data:
                        continue
                    try:
                        rows = recover_protected_units(data, protected_calls, declarations, deadline)
                        facts.extend(dict(row, native=info.filename) for row in rows)
                    except (ValueError, IndexError, struct.error) as exc:
                        if time.monotonic() > deadline:
                            raise Unsupported('APK time budget')
                        if len(diagnostic_rows) < 16:
                            diagnostic_rows.append({'stage': 'protected_native', 'reason': str(exc) if isinstance(exc, Unsupported) else 'invalid protected native data', 'native': info.filename})
    if time.monotonic() > deadline:
        raise Unsupported('APK time budget')
    return list({(r['value'], r['type'], r['source'], r['caller']): r for r in facts}.values())


def apply_tradplus_apk_units(fields, facts, package):
    if fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict'):
        return fields
    if not re.match(r'^TradPlus\s*聚合', str(fields.get('最终判断') or ''), re.I):
        return fields
    if len(facts) > 32:
        fields['_tradplus_apk_incomplete'] = True
        fields['_tradplus_apk_probe'] = '包体广告位超过数量上限，未采用'
        return fields
    app_ids = {str(r.get('app_id')) for r in facts if r.get('app_id')}
    actual_app = str(fields.get('TradPlus APP ID') or '').strip()
    if actual_app in {'未找到', '未提取到', '暂未找到'}:
        actual_app = ''
    if len(app_ids) > 1 or actual_app and app_ids and actual_app not in app_ids:
        fields['_aggregation_evidence_conflict'] = 'TradPlus包体初始化APP ID与当前日志归属冲突，需人工检查'
        return fields
    formats = {}
    for kind, field in FIELDS.items():
        for value in re.split(r'[,，\s]+', str(fields.get(field) or '')):
            if value:
                formats.setdefault(value.upper(), set()).add(kind)
    for value, kinds in fields.get('_tradplus_runtime_types', {}).items():
        formats.setdefault(value.upper(), set()).update(kinds)
    for value in fields.get('_tradplus_splash_ids', []):
        formats.setdefault(value.upper(), set()).add('splash')
    for fact in facts:
        if fact.get('type') not in FIELDS or not re.fullmatch(r'[A-Fa-f0-9]{32}', str(fact.get('value', ''))):
            continue
        formats.setdefault(fact['value'].upper(), set()).add(fact['type'])
        rejected = fields.get('_tradplus_rejected_types', {})
        if any(value.upper() == fact['value'].upper() and fact['type'] in kinds
               for value, kinds in rejected.items()):
            fields['_aggregation_evidence_conflict'] = 'TradPlus包体广告类型已被运行时拒绝，需人工检查'
            return fields
    if any(len(kinds) > 1 for kinds in formats.values()):
        fields['_aggregation_evidence_conflict'] = 'TradPlus APK中同一广告位类型冲突，需人工检查'
        return fields
    applied = False
    for kind, field in FIELDS.items():
        rows = [r for r in facts if r.get('type') == kind and str(r.get('value', '')).upper() in formats]
        if rows and not fields.get(field):
            fields[field] = ', '.join(dict.fromkeys(r['value'] for r in rows))
            fields.setdefault('广告ID来源详情', {})[field] = dict(
                platform='tradplus', package=package, source='APK初始化/构造调用类型确认',
                confidence='静态类型已确认，实际展示待回放验证', evidence=rows[:16])
            applied = True
    if applied:
        fields['广告ID识别来源'] = 'tradplus_apk_typed_calls'
        fields['广告ID识别置信度'] = '静态类型已确认，待回放验证'
        fields['_tradplus_apk_evidence'] = facts[:32]
        # A log's untyped unit candidate must not hide the independently typed IDs.
        # Other explicit/runtime conflicts remain protected by their original flags.
        if (not fields.get('_tradplus_explicit_candidates')
                and str(fields.get('_tradplus_explicit_evidence') or '').startswith((
                    'TradPlus 原生日志 unitId 候选', 'TradPlus广告位仅有请求类型或无类型记录'))):
            fields.pop('_tradplus_explicit_pending_validation', None)
    return fields


def supplement_tradplus_apk(fields, adb, uid, *, manifest_reader, runner=subprocess.run, session=None):
    verdict = str(fields.get('最终判断') or '')
    if (not re.match(r'^TradPlus\s*聚合', verdict, re.I) or any(s in verdict for s in ('待确认', '待验证', '候选', '疑似', '推断'))
            or not fields.get('_autodetector_report_complete') or not str(uid or '').isdigit()
            or fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict')
            or all(fields.get(k) for k in FIELDS.values())):
        return fields
    started = time.monotonic()
    reader = session or ApkReadSession()
    def remaining():
        return operation_timeout(max(0, 30 - (time.monotonic() - started)))
    def run(args, limit=3):
        budget = remaining()
        if budget <= 0:
            raise Unsupported('APK supplement timeout')
        r = runner([adb, *args], capture_output=True, text=True, timeout=min(limit, budget))
        if r.returncode:
            raise Unsupported('APK read failed')
        return r.stdout
    try:
        rows = re.findall(r'^package:([\w]+(?:\.[\w]+)+)(?: uid:(\d+))?[ \t]*$',
                          run(['shell', 'pm', 'list', 'packages', '--uid', str(uid)]), re.M)
        packages = [p for p, u in rows if not u or u == str(uid)]
        if len(packages) != 1:
            raise Unsupported('shared or missing UID')
        package = packages[0]
        if fields.get('_detector_package') not in (None, '', package):
            raise Unsupported('detector package conflict')
        user = str(int(uid) // 100000)
        output = run(['shell', 'pm', 'path', '--user', user, package])
        paths = re.findall(r'^package:(/[^\r\n]+\.apk)[ \t]*$', output, re.M)
        bases = [p for p in paths if p.endswith('/base.apk')]
        if len(bases) != 1 or len(paths) > 32 or len(set(paths)) != len(paths):
            raise Unsupported('APK path ambiguity')
        remote = bases[0]
        size, stamp = read_apk_file_info(run, remote, with_identity=True)
        serial = run(['get-serialno']).strip()
        if not serial or serial in {'unknown', '????????????'}:
            raise Unsupported('device identity unavailable')
        identity = static_apk_identity(adb, serial, uid, package, remote, size, stamp)
        local, decoded = reader.read(identity, size=size, package=package,
            pull=lambda p: run(['pull', remote, str(p)], 20), manifest_reader=manifest_reader,
            timeout_seconds=lambda: min(5, remaining()))
        # Cache only for this verified whole installation, including split stamps.
        native_paths = [p for p in paths if p.endswith('/split_config.arm64_v8a.apk')]
        metadata = [(p, *read_apk_file_info(run, p, with_identity=True)) for p in native_paths]
        if any(s <= 0 for _, s, _ in metadata) or sum(s for _, s, _ in metadata) > 64 * 1024 * 1024:
            raise Unsupported('native split size budget')
        def inspect():
            with tempfile.TemporaryDirectory(prefix='tradplus-apk-') as tmp:
                splits = []
                for i, (remote_split, split_size, _) in enumerate(metadata):
                    path = Path(tmp) / (str(i) + '.apk')
                    run(['pull', remote_split, str(path)], 10)
                    if path.stat().st_size != split_size:
                        raise Unsupported('native split copy size')
                    splits.append(path)
                diagnostics = []
                facts = inspect_tradplus_apks(local, splits, decoded['text'], package,
                                              max_seconds=min(12, remaining()), diagnostics=diagnostics)
                return {'facts': facts, 'diagnostics': diagnostics}
        # Missing file stamps disable reuse, rather than caching uncertain bytes.
        if identity is not None and all(st for _, _, st in metadata):
            key = 'tradplus:v63:' + repr((identity, metadata))
            result = reader.static_result(key, inspect)
        else:
            result = inspect()
        # Verify installation did not change while copying/scanning.
        if (run(['get-serialno']).strip() != serial
                or run(['shell', 'pm', 'path', '--user', user, package]) != output
                or read_apk_file_info(run, remote, with_identity=True) != (size, stamp)
                or any(read_apk_file_info(run, p, with_identity=True) != (s, st) for p, s, st in metadata)):
            raise Unsupported('installation changed')
        facts, diagnostics = result['facts'], result['diagnostics']
        if len(facts) > 32:
            diagnostics = [*diagnostics[:15], {'stage': 'typed_units', 'reason': 'ad unit count budget'}]
            facts = []
        fields.pop('_tradplus_apk_incomplete', None)
        fields.pop('_tradplus_apk_diagnostics', None)
        if diagnostics:
            fields['_tradplus_apk_diagnostics'] = diagnostics[:16]
            fields['_tradplus_apk_incomplete'] = True
        fields = apply_tradplus_apk_units(fields, facts, package)
        fields['_tradplus_apk_probe'] = ('包体类型调用链已补查；实际展示以回放为准' if facts
            else '包体解析未完成：部分保护结构或调用尚不支持，需人工检查' if diagnostics
            else '包体补查完成，未取得可确认类型的广告位')
    except (OSError, ValueError, IndexError, KeyError, TypeError, UnicodeError, struct.error,
            zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        fields['_tradplus_apk_incomplete'] = True
        fields['_tradplus_apk_diagnostics'] = [{'stage': 'installed_apk', 'reason': str(exc) if isinstance(exc, Unsupported)
                                               else type(exc).__name__}]
        fields['_tradplus_apk_probe'] = '包体补查未完成（不可读、保护格式不支持或超时）'
    finally:
        if session is None:
            reader.close()
    return fields
