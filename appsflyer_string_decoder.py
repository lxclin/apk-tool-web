"""Interpret bounded DEX operations needed by pure AppsFlyer string decoders."""

from dataclasses import dataclass, field
import operator

from appsflyer_dex import Unsupported, branch_condition, invoke_regs, java_hash, signed, switch_targets, width


@dataclass
class Object:
    owner: str
    fields: dict = field(default_factory=dict)
    text: str | None = None


@dataclass
class Array:
    kind: str
    items: list


INTEGER_OPERATIONS = {
    0x90: operator.add, 0x92: operator.mul, 0x95: operator.and_,
    0x96: operator.or_, 0x97: operator.xor, 0x98: operator.lshift,
    0x99: operator.rshift, 0x9a: operator.rshift,
}


def word32(units, offset):
    return signed(units[offset] | units[offset + 1] << 16, 32)


def arithmetic(op, left, right):
    if type(left) is not int or type(right) is not int:
        raise Unsupported('decoder integer operand')
    if op in (0x98, 0x99, 0x9a):
        right &= 31
    if op == 0x9a:
        left &= 0xffffffff
    if op == 0x93:
        if right == 0:
            raise Unsupported('decoder division by zero')
        quotient = abs(left) // abs(right)
        result = -quotient if (left < 0) != (right < 0) else quotient
        return signed(result & 0xffffffff, 32)
    if op not in INTEGER_OPERATIONS:
        raise Unsupported('decoder integer opcode')
    return signed(INTEGER_OPERATIONS[op](left, right) & 0xffffffff, 32)


class StringDecoder:
    """Evaluate local methods and whitelisted Java primitives on private data."""

    def __init__(self, dexes, signature):
        self.methods = {}
        self.classes = {}
        for _, dex in dexes:
            for i in range(dex.class_count):
                dex.check_time()
                offset = dex.class_off + i * 32
                owner = dex.type(dex.u32(offset))
                self.classes.setdefault(owner, []).append((dex, offset))
            for index in dex.code:
                dex.check_time()
                sig = signature(dex, index)
                if sig is not None:
                    self.methods.setdefault(sig, []).append((dex, index))

    def _constructor_owner(self, receiver, owner):
        current = receiver.owner
        for _ in range(12):
            if current == owner:
                return True
            classes = self.classes.get(current, ())
            if len(classes) != 1:
                return False
            dex, offset = classes[0]
            current = dex.type(dex.u32(offset + 8))
        return False

    def decode(self, signature, args):
        if any(len(s) > 512 or not s.isascii() for s in args):
            raise Unsupported('decoder string input')
        state = {'steps': 6000, 'static': {}, 'initialized': set(), 'active': set()}
        result = self._call(signature, args, state, 0, static=True)
        if not isinstance(result, str):
            raise Unsupported('decoder string return')
        return result

    def _call(self, sig, args, state, depth, *, static=False, direct=False, initializing=False):
        owner, name, parameters, _ = sig
        if depth > 12:
            raise Unsupported('decoder call depth')
        if static and not initializing and owner == 'Ljava/lang/System;' and sig[1:] == (
            'arraycopy', ('Ljava/lang/Object;', 'I', 'Ljava/lang/Object;', 'I', 'I'), 'V'
        ):
            src, start, dest, end, count = args
            if (not isinstance(src, Array) or not isinstance(dest, Array) or src.kind != dest.kind
                    or min(start, end, count) < 0 or start + count > len(src.items)
                    or end + count > len(dest.items)):
                raise Unsupported('decoder arraycopy bounds')
            dest.items[end:end + count] = src.items[start:start + count]
            return None
        if not static and owner == 'Ljava/lang/String;':
            receiver = args[0]
            if sig[1:] == ('getBytes', (), '[B') and isinstance(receiver, str) and receiver.isascii():
                return Array('[B', list(receiver.encode('ascii')))
            if sig[1:] == ('hashCode', (), 'I') and isinstance(receiver, str):
                return java_hash(receiver)
            if sig[1:] == ('<init>', ('[B', 'Ljava/nio/charset/Charset;'), 'V') and direct:
                if (not isinstance(receiver, Object) or receiver.owner != owner
                        or not isinstance(args[1], Array) or args[1].kind != '[B' or args[2] != 'UTF_8'):
                    raise Unsupported('decoder string construction')
                receiver.text = bytes(value & 255 for value in args[1].items).decode('utf-8')
                return None
        if (direct and sig == ('Ljava/lang/Object;', '<init>', (), 'V') and isinstance(args[0], Object)
                and self._constructor_owner(args[0], owner)):
            return None

        choices = self.methods.get(sig, ())
        if len(choices) != 1 or len(self.classes.get(owner, ())) != 1 or sig in state['active']:
            raise Unsupported('decoder call target')
        dex, index = choices[0]
        units, registers, inputs, access = dex.instructions(index)
        if (bool(access & 8) != static or inputs != len(args) or registers > 64 or len(units) > 2048
                or any(p in ('J', 'D', 'F') for p in parameters) or dex.exception_edges(index, len(units))):
            raise Unsupported('decoder method shape')
        if not static:
            receiver = args[0]
            if not isinstance(receiver, Object) or (receiver.owner != owner and not (
                    direct and name == '<init>' and self._constructor_owner(receiver, owner))):
                raise Unsupported('decoder receiver')
        if not initializing:
            self._initialize(owner, state, depth)
        state['active'].add(sig)
        try:
            regs = dict(zip(range(registers - inputs, registers), args))
            return self._run(dex, owner, units, regs, state, depth, initializing)
        finally:
            state['active'].remove(sig)

    def _initialize(self, owner, state, depth):
        if owner == 'Ljava/lang/Object;' or owner in state['initialized']:
            return
        classes = self.classes.get(owner, ())
        if depth > 12 or len(classes) != 1:
            raise Unsupported('decoder class initialization')
        dex, offset = classes[0]
        if dex.u32(offset + 12) or dex.u32(offset + 28):
            raise Unsupported('decoder class initializer shape')
        state['initialized'].add(owner)
        self._initialize(dex.type(dex.u32(offset + 8)), state, depth + 1)
        init = (owner, '<clinit>', (), 'V')
        if init in self.methods:
            self._call(init, (), state, depth + 1, static=True, initializing=True)

    def _run(self, dex, owner, u, regs, state, depth, initializing):
        static = state['static']
        pc = 0
        starts = set()
        while pc < len(u):
            step = width(u, pc)
            if pc + step > len(u):
                raise Unsupported('decoder instruction bounds')
            if not (u[pc] & 255 == 0 and u[pc]):
                starts.add(pc)
            pc += step

        pc = 0
        pending = None
        while pc in starts:
            dex.check_time()
            state['steps'] -= 1
            if state['steps'] < 0:
                raise Unsupported('decoder step budget')
            word = u[pc]
            op = word & 255
            aa = word >> 8
            a, b = aa & 15, aa >> 4
            if op not in (0x0a, 0x0c):
                pending = None
            step = width(u, pc)
            if op in (0x01, 0x07):
                regs[a] = regs[b]
            elif op in (0x02, 0x08):
                regs[aa] = regs[u[pc+1]]
            elif op in (0x0a, 0x0c):
                regs[aa], pending = pending, None
            elif op == 0x0e:
                return None
            elif op in (0x0f, 0x11):
                result = regs[aa]
                return result.text if isinstance(result, Object) and result.owner == 'Ljava/lang/String;' else result
            elif op == 0x12:
                regs[a] = signed(b, 4)
            elif op == 0x13:
                regs[aa] = signed(u[pc+1], 16)
            elif op == 0x14:
                regs[aa] = word32(u, pc+1)
            elif op in (0x1a, 0x1b):
                regs[aa] = dex.string(u[pc+1] if op == 0x1a else u[pc+1] | u[pc+2] << 16)
            elif op == 0x21:
                regs[a] = len(regs[b].items)
            elif op == 0x22:
                regs[aa] = Object(dex.type(u[pc+1]))
            elif op == 0x23:
                count, kind = regs[b], dex.type(u[pc+1])
                if not 0 <= count <= 512 or kind not in ('[B', '[I'):
                    raise Unsupported('decoder array size')
                regs[a] = Array(kind, [0] * count)
            elif op == 0x26:
                array = regs[aa]
                payload = pc + word32(u, pc+1)
                size = 1 if array.kind == '[B' else 4
                if (payload < 0 or payload + 4 > len(u) or u[payload:payload+2] != (0x300, size)
                        or word32(u, payload+2) != len(array.items)):
                    raise Unsupported('decoder array payload')
                data = payload + 4
                if size == 4:
                    array.items[:] = [word32(u, data + 2*i) for i in range(len(array.items))]
                else:
                    array.items[:] = [(u[data+i//2] >> (8*(i%2))) & 255 for i in range(len(array.items))]
            elif op == 0x28:
                step = signed(aa, 8)
            elif op == 0x29:
                step = signed(u[pc+1], 16)
            elif op == 0x2a:
                step = word32(u, pc+1)
            elif op in (0x2b, 0x2c):
                table = switch_targets(u, pc)
                if not set(table.values()) <= starts or type(regs[aa]) is not int:
                    raise Unsupported('decoder switch targets')
                step = table.get(regs[aa], pc + step) - pc
            elif 0x32 <= op <= 0x3d:
                operands = (regs[aa], 0) if op >= 0x38 else (regs[a], regs[b])
                branch = branch_condition(op, *operands)
                if branch is None:
                    raise Unsupported('decoder condition')
                if branch:
                    step = signed(u[pc+1], 16)
            elif op in (0x44, 0x48, 0x4f):
                array, index = regs[u[pc+1] & 255], regs[u[pc+1] >> 8]
                if not 0 <= index < len(array.items):
                    raise Unsupported('decoder array index')
                if op == 0x4f:
                    array.items[index] = regs[aa] & 255
                else:
                    value = array.items[index]
                    regs[aa] = signed(value & 255, 8) if op == 0x48 else value
            elif op in (0x52, 0x54, 0x59, 0x5b, 0x62, 0x69):
                member = dex.field(u[pc+1])
                if op in (0x52, 0x54):
                    regs[a] = regs[b].fields[member]
                elif op in (0x59, 0x5b):
                    regs[b].fields[member] = regs[a]
                elif op == 0x69:
                    if not initializing or owner != member[0] or u[pc+1] not in dex.final_static_fields:
                        raise Unsupported('decoder static write')
                    static[member] = regs[aa]
                elif member == ('Ljava/nio/charset/StandardCharsets;', 'UTF_8', 'Ljava/nio/charset/Charset;'):
                    regs[aa] = 'UTF_8'
                else:
                    self._initialize(member[0], state, depth)
                    regs[aa] = static[member]
            elif op in (0x6e, 0x70, 0x71):
                sig = dex.method(u[pc+1])
                args = tuple(regs[r] for r in invoke_regs(u, pc))
                pending = self._call(sig, args, state, depth+1, static=op == 0x71, direct=op == 0x70)
            elif op == 0x8d:
                regs[a] = signed(regs[b] & 255, 8)
            elif 0x90 <= op <= 0x9a:
                regs[aa] = arithmetic(op, regs[u[pc+1] & 255], regs[u[pc+1] >> 8])
            elif 0xb0 <= op <= 0xba:
                regs[a] = arithmetic(op - 0x20, regs[a], regs[b])
            elif 0xd0 <= op <= 0xd7:
                regs[a] = arithmetic(op - 0x40, regs[b], signed(u[pc+1], 16))
            elif 0xd8 <= op <= 0xe2:
                regs[aa] = arithmetic(op - 0x48, regs[u[pc+1] & 255], signed(u[pc+1] >> 8, 8))
            elif word != 0:
                raise Unsupported('decoder opcode')
            pc += step
        raise Unsupported('decoder control flow')
