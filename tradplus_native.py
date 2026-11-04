"""Read-only recovery for a recognized AArch64 protected-JNI layout.

Addresses, library names and publishers are discovered from ELF references.
Unknown instruction layouts are rejected; this is not a general VM emulator.
No native library or APK code is loaded or executed.
"""
import re
import struct
import time

from appsflyer_dex import Unsupported, signed


class ProtectedElf:
    def __init__(self, data, deadline):
        self.data, self.deadline = data, deadline
        if (len(data) < 64 or len(data) > 16 * 1024 * 1024
                or data[:6] != b'\x7fELF\x02\x01' or self.unpack('<H', 18)[0] != 183):
            raise Unsupported('unsupported native architecture')
        off = self.unpack('<Q', 40)[0]
        size, count, _ = self.unpack('<HHH', 58)
        if size != 64 or not 0 < count <= 128:
            raise Unsupported('ELF section budget')
        self.sections = [self.unpack('<IIQQQQIIQQ', off + i * size) for i in range(count)]
        self.refs = []
        self.rel = {}
        self.imports = {}
        for s in self.sections:
            self.check()
            if s[1] != 8:
                self.part(s[4], s[5])
            if s[2] & 4 and s[1] == 1:
                for pos in range(s[4], s[4] + s[5] - 3, 4):
                    if (pos - s[4]) % 4096 == 0:
                        self.check()
                    w = self.unpack('<I', pos)[0]
                    if w & 0x9f000000 == 0x10000000:
                        pc = s[3] + pos - s[4]
                        target = pc + signed(((w >> 5) & 0x7ffff) << 2 | (w >> 29 & 3), 21)
                        self.refs.append((pc, target, w & 31))
            if s[1] == 4:
                if s[9] != 24 or s[5] // 24 > 50000:
                    raise Unsupported('ELF relocation budget')
                for p in range(s[4], s[4] + s[5], 24):
                    addr, kind, value = self.unpack('<QQq', p)
                    if kind & 0xffffffff == 1027:
                        self.rel[addr] = value
                    elif kind & 0xffffffff == 1026:
                        sym = self.sections[s[6]]
                        entry = self.unpack('<IBBHQQ', sym[4] + (kind >> 32) * 24)
                        strings = self.sections[sym[6]]
                        self.imports[addr] = self.cstring_at(strings[4] + entry[0])
        self.refs.sort()
        self.tables = self.find_tables()
        self._entries = {}
        self.profile = None

    def check(self):
        if time.monotonic() > self.deadline:
            raise Unsupported('native time budget')

    def part(self, off, count):
        if off < 0 or count < 0 or off + count > len(self.data):
            raise Unsupported('ELF bounds')
        return self.data[off:off + count]

    def unpack(self, fmt, off):
        return struct.unpack(fmt, self.part(off, struct.calcsize(fmt)))

    def offset(self, address, count=1, executable=None):
        for s in self.sections:
            if (s[1] != 8 and s[3] <= address and address + count <= s[3] + s[5]
                    and (executable is None or bool(s[2] & 4) == executable)):
                return s[4] + address - s[3]
        raise Unsupported('ELF address')

    def words(self, address, count):
        return self.unpack('<' + 'I' * count, self.offset(address, count * 4))

    def cstring_at(self, offset):
        end = self.data.find(b'\0', offset, min(len(self.data), offset + 4096))
        if end < offset or offset < 0:
            raise Unsupported('ELF string')
        return self.data[offset:end].decode('utf-8')

    def string(self, index, tables=None):
        if not 0 <= index < 20000:
            raise Unsupported('native string index')
        t = tables or self.tables
        delta = self.words(t['strings'] + index * 4, 1)[0]
        return self.cstring_at(self.offset(t['pool'] + delta))

    def indexed(self, base, index):
        if not 0 <= index < 10000:
            raise Unsupported('native table index')
        return self.string(self.words(base + index * 4, 1)[0])

    def find_tables(self):
        """Recognize the actual JNI field/method resolver address references."""
        field_sets, method_sets = [], []
        for i, (pc, target, reg) in enumerate(self.refs):
            self.check()
            following = [r[1] for r in self.refs[i + 1:i + 7] if r[0] - pc <= 112]
            try:
                # Field resolver: 12-byte records, class/string/pool/type arrays.
                if (reg == 10 and self.words(pc - 8, 1)[0] == 0x52800189
                        and self.words(pc + 4, 1)[0] == 0x9ba92908 and len(following) >= 4):
                    classes, strings, pool, types = following[:4]
                    t = dict(fields=target, classes=classes, strings=strings, pool=pool, types=types)
                    if self.words(strings, 2) != (0, 1):
                        continue
                    for j in range(8):
                        owner, pad, name, kind, pad2 = self.unpack('<HHIHH', self.offset(target + 12 * j, 12))
                        if pad or pad2 or not re.fullmatch(r'[\w$]+', self.string(name, t)):
                            raise Unsupported('native field resolver')
                    field_sets.append(t)
                # Method resolver: 16-byte records and a separate prototype array.
                if reg == 9 and self.words(pc + 4, 1)[0] == 0x8b081128 and len(following) >= 5:
                    classes, strings, pool, repeat, protos = following[:5]
                    if pool != repeat:
                        continue
                    t = dict(methods=target, classes=classes, strings=strings, pool=pool, protos=protos)
                    if self.words(strings, 2) != (0, 1):
                        continue
                    for j in range(8):
                        _, pad, name, shorty, _ = self.unpack('<HHIII', self.offset(target + 16 * j, 16))
                        if pad or not re.fullmatch(r'[\w$<>]+', self.string(name, t)) or not re.fullmatch(r'[VZBSCIJFDL]+', self.string(shorty, t)):
                            raise Unsupported('native method resolver')
                    method_sets.append(t)
            except (ValueError, IndexError, UnicodeError, struct.error):
                continue
        pairs = [dict(f, **{k: m[k] for k in ('methods', 'protos')})
                 for f in field_sets for m in method_sets
                 if all(f[k] == m[k] for k in ('classes', 'strings', 'pool'))]
        unique = {tuple(sorted(p.items())) for p in pairs}
        if len(unique) != 1:
            raise Unsupported('native resolver missing or ambiguous')
        return dict(unique.pop())

    def field(self, index):
        if not 0 <= index < 10000:
            raise Unsupported('native field index')
        cl, pad, name, kind, pad2 = self.unpack('<HHIHH', self.offset(self.tables['fields'] + index * 12, 12))
        if pad or pad2:
            raise Unsupported('native field padding')
        return (self.indexed(self.tables['types'], cl), self.string(name), self.indexed(self.tables['types'], kind))

    def method(self, index):
        if not 0 <= index < 10000:
            raise Unsupported('native method index')
        cl, pad, name, _, proto = self.unpack('<HHIII', self.offset(self.tables['methods'] + index * 16, 16))
        if pad:
            raise Unsupported('native method padding')
        return self.indexed(self.tables['classes'], cl), self.string(name), self.indexed(self.tables['protos'], proto)

    def entries(self, name, signature):
        key = (name, signature)
        if key in self._entries:
            return self._entries[key]
        rows = []
        for i, (address, target) in enumerate(self.rel.items()):
            if i % 128 == 0:
                self.check()
            try:
                self.offset(target, 4, executable=True)
                ni, si = self.unpack('<II', self.offset(address - 8, 8))
                if self.string(ni) == name and self.string(si) == signature:
                    rows.append(target)
            except (ValueError, UnicodeError, struct.error):
                pass
        self._entries[key] = list(set(rows))
        return self._entries[key]

    def call_name(self, pc, word):
        if word & 0xfc000000 != 0x94000000:
            return None
        target = pc + signed(word & 0x3ffffff, 26) * 4
        try:
            a, l, _, _ = self.words(target, 4)
            if a & 0x9f00001f != 0x90000010 or l & 0xffc003ff != 0xf9400211:
                return None
            page = (target & ~4095) + signed(((a >> 5) & 0x7ffff) << 2 | (a >> 29 & 3), 21) * 4096
            return self.imports.get(page + ((l >> 10) & 4095) * 8)
        except ValueError:
            return None

    def body(self, fn):
        """Bound the wrapper at its first RET; resolve bytecode ADR + length."""
        words = []
        for delta in range(0, 512, 4):
            self.check()
            w = self.words(fn + delta, 1)[0]
            words.append(w)
            if w == 0xd65f03c0:
                break
        else:
            raise Unsupported('native wrapper budget')
        if not any(self.call_name(fn + i * 4, w) == 'vmInterpret' for i, w in enumerate(words)):
            raise Unsupported('unknown native interpreter')
        bodies = []
        for pc, target, reg in self.refs:
            if not fn <= pc < fn + len(words) * 4 or reg != 8:
                continue
            i = (pc - fn) // 4
            for w in words[i + 1:i + 14]:
                if w & 0xffe0001f == 0x52800008:
                    count = w >> 5 & 65535
                    if 16 <= count <= 128:
                        raw = self.part(self.offset(target, count * 2, executable=False), count * 2)
                        bodies.append((target, struct.unpack('<' + 'H' * count, raw), words))
                    break
        if len(bodies) != 1:
            raise Unsupported('native bytecode missing or ambiguous')
        return bodies[0]

    def parameter_registers(self, fn, words, count):
        """Prove JNI x2..x7 were stored in VM slots; never guess slot order."""
        registers = {i + 2: ('arg', i) for i in range(6)}
        result, calloc_count = {}, None
        for i, w in enumerate(words):
            name = self.call_name(fn + i * 4, w)
            if name == 'vmInterpret':
                break
            if name == 'calloc':
                if calloc_count != count:
                    raise Unsupported('native register allocation')
                registers = {r: v for r, v in registers.items() if r >= 19}
                registers[0] = ('heap', 0)
            elif w & 0xfc000000 == 0x94000000:
                registers = {r: v for r, v in registers.items() if r >= 19}
            elif w & 0xffe0ffe0 == 0xaa0003e0:
                registers[w & 31] = registers.get(w >> 16 & 31)
            elif w & 0xffe0001f == 0x52800000:
                calloc_count = w >> 5 & 65535
            elif w & 0xffc00000 == 0xa9000000:
                rn, rt, rt2 = w >> 5 & 31, w & 31, w >> 10 & 31
                off = signed(w >> 15 & 127, 7) * 8
                if registers.get(rn) == ('heap', 0) and off >= 0:
                    for r, pos in ((rt, off), (rt2, off + 8)):
                        value = registers.get(r)
                        result.pop(pos // 8, None)
                        if value and value[0] == 'arg':
                            result[pos // 8] = value[1]
            else:
                # Invalidate scalar destinations, including unknown producers.
                # Store operands and SIMD registers are not scalar destinations.
                memory = w & 0x0a000000 == 0x08000000
                if not memory or w & (1 << 22) and not w & (1 << 26):
                    registers.pop(w & 31, None)
                    if w & 0x3a000000 == 0x28000000:
                        registers.pop(w >> 10 & 31, None)
        return result

    def typed_load_field(self, fn):
        """Recognized protected ctor/store/read/load chain, not loose words."""
        _, u, _ = self.body(fn)
        # Validate the complete known loader structure, while deriving its
        # permuted opcodes from correlated field/constructor/load instructions.
        # SDK owners and signatures, register linkage and field types remain
        # mandatory; no opcode number, publisher or library name establishes type.
        if len(u) not in (44, 48):
            raise Unsupported('unsupported protected ad loader')
        get, new, invoke, virtual, ret = (u[0], u[13], u[17] & 255, u[-4] & 255, u[-1])
        roles = (self.profile, get, new, invoke, virtual, ret)
        if (any(not isinstance(v, int) or not 0 <= v <= 255 for v in roles)
                or len(set(roles)) != len(roles)
                or u[1] != u[16] or u[15] != (0x100 | get)
                or u[17] != (0x3000 | invoke) or u[19] != 0x0130
                or u[20] != self.profile
                or u[24] != (0x3000 | invoke)
                or u[30] != (0x300 | get) or u[31] != u[21]
                or u[32] != (0x1000 | virtual)):
            raise Unsupported('unsupported protected ad loader')
        ctor = self.method(u[18])
        formats = {
            'com/tradplus/ads/open/interstitial/TPInterstitial': 'interstitial',
            'com/tradplus/ads/open/reward/TPReward': 'rewarded',
        }
        kind = formats.get(ctor[0])
        if (self.indexed(self.tables['types'], u[14]) != 'L' + ctor[0] + ';'
                or not kind or ctor[1:] != ('<init>', '(Landroid/content/Context;Ljava/lang/String;)V')):
            raise Unsupported('not a TradPlus typed constructor')
        # The constructor's third register is the string read at pc15.
        # Its receiver is then stored and re-read for this same SDK's loadAd.
        if (u[-6:-4] != (0x300 | get, u[21]) or u[-4] != (0x1000 | virtual) or u[-2] != 3
                or self.method(u[-3]) != (ctor[0], 'loadAd', '()V')):
            raise Unsupported('unlinked TradPlus load')
        field = self.field(u[16])
        if (field[2] != 'Ljava/lang/String;'
                or self.field(u[21])[2] != 'L' + ctor[0] + ';'):
            raise Unsupported('ad unit is not string')
        return u[16], field, kind


def recover_protected_units(data, calls, declarations, deadline):
    elf = ProtectedElf(data, deadline)
    facts = []
    for call in calls:
        elf.check()
        owner, name, args, returns = call['target']
        signature = '(' + ''.join(args) + ')' + returns
        entries = elf.entries(name, signature)
        if len(entries) != 1:
            continue
        fn = entries[0]
        _, units, words = elf.body(fn)
        mapping = elf.parameter_registers(fn, words, len(args))
        assigned = {}
        profile = units[0] & 255
        # The first nine writes must be distinct named publisher fields of
        # this exact initializer owner, with matching argument-slot encoding.
        if not 0 <= profile <= 255 or len(units) < 18:
            raise Unsupported('unsupported native initializer')
        initial_fields = [elf.field(units[pc + 1]) for pc in range(0, 18, 2)]
        names = {f[1] for f in initial_fields}
        if (any(units[pc] != (((pc // 2 + 1) << 8) | profile) for pc in range(0, 18, 2))
                or len(names) != 9 or not {'tp_app_id', 'tp_app_key', 'tp_Insert_id', 'tp_reward_id'} <= names
                or any(f[0] != owner or f[2] != 'Ljava/lang/String;' for f in initial_fields)):
            raise Unsupported('unsupported native initializer fields')
        elf.profile = profile
        app_ids = set()
        for pc in range(0, min(len(units) - 1, 32), 2):
            if units[pc] & 255 != profile:
                break
            slot = units[pc] >> 8
            param = mapping.get(slot)
            if param is not None and param < len(call['values']):
                field_index = units[pc + 1]
                field = elf.field(field_index)
                if field[0] == owner and field[2] == 'Ljava/lang/String;':
                    assigned[field_index] = call['values'][param]
                    if field[1] == 'tp_app_id' and assigned[field_index]:
                        app_ids.add(assigned[field_index])
        before_count = len(facts)
        for declaration in sorted(declarations):
            if declaration[2] != ('Landroid/content/Context;',) or declaration[3] != 'V':
                continue
            native = elf.entries(declaration[1], '(Landroid/content/Context;)V')
            if len(native) != 1:
                continue
            try:
                index, field, kind = elf.typed_load_field(native[0])
                _, loader_units, _ = elf.body(native[0])
                if loader_units[-1] != units[-1]:
                    raise Unsupported('inconsistent protected return instruction')
            except ValueError:
                continue
            value = assigned.get(index)
            if field[0] == owner and isinstance(value, str) and re.fullmatch(r'[A-Fa-f0-9]{32}', value):
                facts.append(dict(value=value, type=kind, field=field[1], owner=owner,
                                  app_id=next(iter(app_ids)) if len(app_ids) == 1 else '',
                                  source='apk_protected_constructor_load', dex=call['dex'],
                                  caller=call['caller'], instruction=call['instruction'],
                                  helper_path=call.get('helper_path', []),
                                  native_initializer=hex(fn), native_loader=hex(native[0])))
        if len(facts) == before_count and app_ids and any(
                isinstance(v, str) and re.fullmatch(r'[A-Fa-f0-9]{32}', v) for v in assigned.values()):
            raise Unsupported('protected typed loader unsupported')
    return facts
