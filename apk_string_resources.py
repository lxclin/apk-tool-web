"""Bounded Android string resources; ambiguous variants never become constants."""
import struct
import time


class ResourceError(ValueError):
    pass


def string_resources(raw, *, deadline=None):
    if len(raw) > 32 * 1024 * 1024:
        raise ResourceError('resource size budget')

    def check():
        if deadline is not None and time.monotonic() > deadline:
            raise ResourceError('resource time budget')

    def number(offset, fmt, end):
        size = struct.calcsize(fmt)
        if offset < 0 or offset + size > end:
            raise ResourceError('resource bounds')
        return struct.unpack_from(fmt, raw, offset)[0]

    def chunk(offset, end):
        check()
        kind = number(offset, '<H', end)
        header = number(offset + 2, '<H', end)
        size = number(offset + 4, '<I', end)
        if header < 8 or size < header or offset + size > end:
            raise ResourceError('resource chunk')
        return kind, header, offset + size

    def pool(start, header, end):
        if header < 28:
            raise ResourceError('string pool header')
        count = number(start + 8, '<I', end)
        flags = number(start + 16, '<I', end)
        strings = start + number(start + 20, '<I', end)
        if count > 250000 or start + header + count * 4 > strings or strings > end:
            raise ResourceError('string pool budget/bounds')
        cache = {}

        def get(index):
            check()
            if not 0 <= index < count:
                raise ResourceError('string pool index')
            if index in cache:
                return cache[index]
            pos = strings + number(start + header + index * 4, '<I', end)

            def length(at, utf8):
                fmt, high, mask, width = ('<B', 0x80, 0x7f, 1) if utf8 else ('<H', 0x8000, 0x7fff, 2)
                value = number(at, fmt, end)
                if value & high:
                    return ((value & mask) << (8 if utf8 else 16)) | number(at + width, fmt, end), at + width * 2
                return value, at + width

            utf8 = bool(flags & 0x100)
            chars, pos = length(pos, utf8)
            size, pos = length(pos, True) if utf8 else (chars * 2, pos)
            terminator = 1 if utf8 else 2
            if chars > 4096 or size > 16384 or pos + size + terminator > end:
                raise ResourceError('resource string budget')
            if any(raw[pos + size:pos + size + terminator]):
                raise ResourceError('resource string terminator')
            # Android pools may encode surrogate code units separately. Keys
            # still pass the ASCII value_check at the init sink.
            value = raw[pos:pos + size].decode('utf-8' if utf8 else 'utf-16le', errors='surrogatepass')
            cache[index] = value
            return value
        return get

    kind, header, end = chunk(0, len(raw))
    if kind != 2 or header < 12 or end != len(raw):
        raise ResourceError('resource table')
    global_strings = None
    packages = []
    pos = header
    while pos < end:
        kind, size, following = chunk(pos, end)
        if kind == 1:
            if global_strings is not None:
                raise ResourceError('duplicate global string pool')
            global_strings = pool(pos, size, following)
        elif kind == 0x200:
            packages.append((pos, size, following))
        pos = following
    if global_strings is None or len(packages) > 32:
        raise ResourceError('resource package budget')
    values = {}
    observations = 0
    for start, package_header, package_end in packages:
        if package_header < 284:
            raise ResourceError('package header')
        package_id = number(start + 8, '<I', package_end)
        type_offset = number(start + 284, '<I', package_end) if package_header >= 288 else 0
        type_start = start + number(start + 268, '<I', package_end)
        kind, ph, pe = chunk(type_start, package_end)
        if kind != 1 or not 0 < package_id < 256:
            raise ResourceError('package identity')
        type_names = pool(type_start, ph, pe)
        pos = start + package_header
        while pos < package_end:
            kind, th, te = chunk(pos, package_end)
            if kind == 0x201:
                if th < 24:
                    raise ResourceError('type header')
                type_id = number(pos + 8, '<B', te)
                flags = number(pos + 9, '<B', te)
                count = number(pos + 12, '<I', te)
                entries = pos + number(pos + 16, '<I', te)
                if count > 65536 or not pos + th <= entries <= te or not 0 < type_id + type_offset < 256:
                    raise ResourceError('resource entry budget')
                if type_names(type_id - 1) == 'string':
                    if flags & ~3 or flags == 3:
                        raise ResourceError('unsupported resource offset flags')
                    width = 2 if flags & 2 else 4
                    if pos + th + count * width > entries:
                        raise ResourceError('resource offsets')
                    for i in range(count):
                        check()
                        observations += 1
                        if observations > 500000:
                            raise ResourceError('resource observation budget')
                        offset = number(pos + th + i * width, '<H' if width == 2 else '<I', entries)
                        if flags & 1:
                            entry_id, offset = offset & 0xffff, (offset >> 16) * 4
                        else:
                            if offset == (0xffff if width == 2 else 0xffffffff):
                                continue
                            entry_id = i
                            if width == 2:
                                offset *= 4
                        rid = package_id << 24 | (type_id + type_offset) << 16 | entry_id
                        at = entries + offset
                        entry_size = number(at, '<H', te)
                        entry_flags = number(at + 2, '<H', te)
                        value = None
                        if entry_size >= 8 and not entry_flags & (1 | 8):
                            value_at = at + entry_size
                            if (number(value_at, '<H', te) == 8
                                    and number(value_at + 3, '<B', te) == 3):
                                value = global_strings(number(value_at + 4, '<I', te))
                        values.setdefault(rid, set()).add(value)
            pos = te
    return {rid: next(iter(variants)) for rid, variants in values.items()
            if len(variants) == 1 and None not in variants}
