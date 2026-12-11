"""Bounded forwarding summaries ending at the exact AppsFlyer init argument."""
import struct

from af_key_validation import value_check
from appsflyer_dex import Unsupported, _Argument, caller_init_arguments, width


def recover_forwarded_keys(dexes, definitions, resources, *, signature, decode_strings=None):
    classes, methods, references = {}, [], set()
    roots = set()
    tick = dexes[0][1].check_time if dexes else lambda: None
    if sum(d.method_count for _, d in dexes) > 250000:
        raise Unsupported('forwarding method budget')
    for name, dex in dexes:
        for i in range(dex.class_count):
            dex.check_time()
            at = dex.class_off + i * 32
            owner = dex.type(dex.u32(at))
            parent = dex.u32(at + 8)
            interfaces = dex.u32(at + 12)
            parents = [] if parent == 0xffffffff else [dex.type(parent)]
            if interfaces:
                count = dex.u32(interfaces)
                if count > 256:raise Unsupported('interface budget')
                parents += [dex.type(dex.u16(interfaces + 4 + j * 2)) for j in range(count)]
            if owner in classes:raise Unsupported('duplicate class definition')
            classes[owner] = (dex.u32(at + 4), tuple(parents))
        for i in range(dex.method_count):
            dex.check_time()
            sig = signature(dex, i)
            if sig is None:continue
            references.add(sig)
            if sig[0:2] == ('Lcom/appsflyer/AppsFlyerLib;', 'init') and sig[2] and sig[2][0] == 'Ljava/lang/String;':
                roots.add(sig)
        for i in dex.code:
            dex.check_time()
            sig = signature(dex, i)
            if sig is None:continue
            try:
                u, n, ins, access = dex.instructions(i)
                calls = {}; pc = 0
                while pc < len(u):
                    dex.check_time()
                    op = u[pc] & 255; step = width(u, pc)
                    if pc + step > len(u):raise Unsupported('instruction bounds')
                    if 0x6e <= op <= 0x72 or 0x74 <= op <= 0x78:
                        callee = signature(dex, u[pc+1])
                        if callee is not None:calls[u[pc+1]] = callee
                    pc += step
                if calls:methods.append((name, dex, i, sig, u, n, ins, access, calls))
            except (Unsupported, IndexError, struct.error):
                continue
    if not roots:return []
    by_signature = {}
    for row in methods:by_signature.setdefault(row[3], []).append(row)
    # Native/abstract declarations and duplicate definitions cannot establish
    # forwarding. Inheritance is used only when every concrete dispatch agrees.
    declared = set()
    for _, dex in dexes:
        for i in range(dex.method_count):
            dex.check_time()
            sig = signature(dex, i)
            if sig is not None and i in dex.declared:declared.add(sig)
    subtype_cache = {}
    def subtype(child, ancestor, seen=()):
        tick()
        if child == ancestor:return True
        if child in seen or len(seen) >= 32:return False
        key = child, ancestor
        if key not in subtype_cache:
            subtype_cache[key] = any(subtype(p, ancestor, (*seen, child))
                                     for p in classes.get(child, (0, ()))[1])
        return subtype_cache[key]
    def implementation(owner, tail, seen=()):
        if owner in seen or len(seen) >= 32:return None
        sig = (owner, *tail)
        if sig in declared:return sig
        # Only the superclass supplies an inherited implementation. Interface
        # defaults / multiple interface dispatch remain unresolved.
        parents = classes.get(owner, (0, ()))[1]
        if not parents or classes.get(parents[0], (0x200, ()))[0] & 0x200:return None
        return implementation(parents[0], tail, (*seen, owner))
    dispatch_cache = {}
    def implementations(sig):
        if sig not in dispatch_cache:
            found = []
            for owner, (flags, _) in classes.items():
                tick()
                if flags & (0x200 | 0x400):continue
                if subtype(owner, sig[0]):found.append(implementation(owner, sig[1:]))
            dispatch_cache[sig] = found
        return dispatch_cache[sig]

    summaries = {sig: 0 for sig in roots}
    for _depth in range(4):
        for _, dex in dexes:dex.check_time()
        resolved = dict(summaries)
        tails = {sig[1:] for sig in summaries}
        for sig in references:
            if sig in roots or sig[1:] not in tails:continue
            impls = implementations(sig)
            positions = {summaries.get(s) for s in impls}
            if impls and len(positions) == 1 and None not in positions:
                resolved[sig] = positions.pop()
            else:
                # Do not accept a known base implementation when an override
                # may route its key elsewhere.
                resolved.pop(sig, None)
        added = {}
        for _, dex, index, sig, u, n, ins, access, calls in methods:
            if sig in summaries or len(u) > 256 or len(by_signature[sig]) != 1:continue
            targets = {i: resolved[s] for i, s in calls.items() if s in resolved}
            if not targets:continue
            initial = {}; register = n - ins + (0 if access & 8 else 1); word = 0
            string_positions = set()
            for arg in sig[2]:
                if arg == 'Ljava/lang/String;':
                    initial[register] = _Argument(word); string_positions.add(word)
                size = 2 if arg in {'J', 'D'} else 1
                register += size; word += size
            try:
                rows = caller_init_arguments(dex, index, u, targets, definitions,
                                             initial=initial, symbolic=True)
            except (Unsupported, IndexError, KeyError, ValueError, TypeError, struct.error):continue
            args = {v for _, v in rows}
            if len(args) == 1:
                value = args.pop()
                if isinstance(value, _Argument) and value.position in string_positions:
                    added[sig] = value.position
        if not added:break
        summaries.update(added)
    else:
        # Resolve interface aliases for the last newly proven forwarding layer.
        resolved = dict(summaries)
        for sig in references:
            if sig in roots:continue
            if sig[1:] not in {s[1:] for s in summaries}:continue
            impls = implementations(sig); positions = {summaries.get(s) for s in impls}
            if impls and len(positions) == 1 and None not in positions:resolved[sig] = positions.pop()
            else:resolved.pop(sig, None)
    facts = []
    for name, dex, index, sig, u, _, _, _, calls in methods:
        dex.check_time()
        targets = {i: resolved[s] for i, s in calls.items() if s in resolved}
        if not targets:continue
        try:
            rows = caller_init_arguments(dex, index, u, targets, definitions, resources=resources,
                                         decode_strings=decode_strings)
            for pc, value in rows:
                if value_check(value)[0]:
                    facts.append({'value':value, 'source':'apk_init_argument', 'dex':name,
                                  'caller':sig[0]+'.'+sig[1], 'instruction':pc,
                                  'method':'AppsFlyerLib.init first argument via proven forwarding',
                                  'forwarded_call':str(dex.method(u[pc+1])),
                                  'matching_resource_ids':[hex(r) for r, v in resources.items() if v == value]})
        except (Unsupported, IndexError, KeyError, ValueError, TypeError, struct.error):continue
    return facts
