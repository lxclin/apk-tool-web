"""Read AppsFlyer evidence from the Unity Android ProjectData configuration."""

import re
import struct
import time
import zipfile

from af_key_validation import value_check


BUNDLE = 'assets/bin/Data/data.unity3d'
METADATA = 'assets/bin/Data/Managed/Metadata/global-metadata.dat'
PROJECT_FIELDS = (
    'PrivacyPolicyUrl TermsOfServiceUrl MaxSdkKey InterstitialAdUnitId '
    'InterstitialAd2UnitId InterstitialAd3UnitId RewardedAdUnitId RewardedAd2UnitId '
    'rewardedJoinCompare admobDedup minreven maxreven demulti isMaxLog isAFEnable '
    'devKey adskipCount isFirebaseEnable customVersionCode'
).split()
SCRIPT_NAMES = {'ProjectData', 'GameDataManager', 'AppsFlyerManager'}
PROJECT_REFERENCES = 'levelProgressConfig developmentLevelProgressConfig gameConfig developmentGameConfig projectdata countryGroups'.split()


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, size):
        end = self.pos + size
        if size < 0 or end > len(self.data):
            raise ValueError('Unity data bounds')
        result = self.data[self.pos:end]
        self.pos = end
        return result

    def read(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))

    def count(self, fmt, limit):
        value, = self.read(fmt)
        if not 0 <= value <= limit:
            raise ValueError('Unity collection limit')
        return value

    def align(self, size=4):
        self.take(-self.pos % size)

    def cstring(self):
        end = self.data.index(0, self.pos, self.pos + 256)
        return self.take(end - self.pos + 1)[:-1].decode('utf-8')

    def string(self):
        result = self.take(self.count('<I', 2048)).decode('utf-8')
        self.align()
        return result


def _decompress(raw, size, flags):
    compression = flags & 0x3f
    if compression == 0 and len(raw) == size:
        return raw
    if compression not in (2, 3):
        raise ValueError('unsupported UnityFS compression')
    source = Reader(raw)
    output = bytearray()

    def length(nibble):
        if nibble == 15:
            extra = 255
            while extra == 255:
                extra, = source.read('B')
                nibble += extra
        return nibble

    while source.pos < len(raw):
        token, = source.read('B')
        literal_size = length(token >> 4)
        if len(output) + literal_size > size:
            raise ValueError('UnityFS LZ4 literal bounds')
        output.extend(source.take(literal_size))
        if source.pos == len(raw):
            break
        distance, = source.read('<H')
        match_size = length(token & 15) + 4
        if not 0 < distance <= len(output) or len(output) + match_size > size:
            raise ValueError('UnityFS LZ4 match bounds')
        pattern = output[-distance:][:match_size]
        output.extend((pattern * ((match_size + len(pattern) - 1) // len(pattern)))[:match_size])
    if len(output) != size:
        raise ValueError('UnityFS LZ4 output size mismatch')
    return bytes(output)


def _scene_files(data, check_time):
    header = Reader(data)
    if header.cstring() != 'UnityFS' or header.read('>I')[0] not in (7, 8):
        raise ValueError('unsupported UnityFS header')
    header.cstring()
    engine = header.cstring()
    if not re.fullmatch(r'2022\.3\.\d+f\d+(?:c\d+)?', engine):
        raise ValueError('unsupported Unity player version')
    file_size, compressed, expanded, flags = header.read('>QIII')
    header.align(16)
    if (file_size != len(data) or flags & ~0x2ff or not flags & 0x40
            or not 0 < compressed <= 512 * 1024 or not 0 < expanded <= 512 * 1024):
        raise ValueError('UnityFS directory bounds')
    end = len(data)
    if flags & 0x80:
        end -= compressed
        if end < header.pos:
            raise ValueError('UnityFS directory placement')
        directory_data = data[end:]
    else:
        directory_data = header.take(compressed)
    if flags & 0x200:
        header.align(16)

    directory = Reader(_decompress(directory_data, expanded, flags))
    directory.take(16)  # Uncompressed block hash
    blocks = [directory.read('>IIH') for _ in range(directory.count('>I', 4096))]
    if any(not 0 < size <= 2 * 1024 * 1024 or not 0 < packed <= 2 * 1024 * 1024
           for size, packed, _ in blocks):
        raise ValueError('UnityFS block size limit')
    total = sum(size for size, _, _ in blocks)
    if total > 192 * 1024 * 1024 or header.pos + sum(packed for _, packed, _ in blocks) != end:
        raise ValueError('UnityFS block bounds')
    required = {'globalgamemanagers.assets', 'sharedassets0.assets', 'level0'}
    entries = {}
    for _ in range(directory.count('>I', 1024)):
        start, size, kind = directory.read('>QQI')
        name = directory.cstring()
        if name not in required:
            continue
        if name in entries or kind != 4 or not 0 < size <= 4 * 1024 * 1024 or start + size > total:
            raise ValueError('UnityFS scene file bounds')
        entries[name] = (start, start + size)
    if entries.keys() != required or directory.pos != len(directory.data):
        raise ValueError('unsupported UnityFS scene files')

    files = {name: bytearray() for name in required}
    start = 0
    for size, packed, block_flags in blocks:
        check_time()
        stop = start + size
        intersections = [(name, max(a, start) - start, min(b, stop) - start)
                         for name, (a, b) in entries.items() if a < stop and start < b]
        if intersections:
            block = _decompress(data[header.pos:header.pos + packed], size, block_flags)
            for name, a, b in intersections:
                files[name].extend(block[a:b])
        header.pos += packed
        start = stop
    return {name: bytes(raw) for name, raw in files.items()}


def _scene_objects(data, check_time):
    _, _, version, _ = struct.unpack_from('>4I', data)
    metadata_size, file_size, start = struct.unpack_from('>IQQ', data, 20)
    if version != 22 or data[16] != 0 or file_size != len(data) or not 48 + metadata_size <= start <= file_size:
        raise ValueError('unsupported Unity serialized file')
    reader = Reader(data[:48 + metadata_size])
    reader.pos = 48
    reader.cstring()
    if reader.read('<IB') != (13, 0):
        raise ValueError('expected stripped Android Unity file')
    classes = []
    for _ in range(reader.count('<I', 1024)):
        class_id, _, _ = reader.read('<iBh')
        reader.take(32 if class_id == 114 else 16)
        classes.append(class_id)
    objects, paths = {}, set()
    for _ in range(reader.count('<I', 20000)):
        check_time()
        reader.align()
        path, offset, size, type_id = reader.read('<qQIi')
        if not 0 <= type_id < len(classes) or start + offset + size > file_size or path in paths:
            raise ValueError('Unity serialized object bounds')
        paths.add(path)
        class_id = classes[type_id]
        if class_id in (114, 115) and size <= 4096:
            objects[path] = (class_id, data[start + offset:start + offset + size])
    for _ in range(reader.count('<I', 1024)):
        reader.take(4)
        reader.align()
        reader.take(8)
    externals = []
    for _ in range(reader.count('<I', 128)):
        reader.cstring()
        reader.take(20)
        externals.append(reader.cstring().rsplit('/', 1)[-1])
    return objects, externals


def _confirm_schema(data, check_time):
    if struct.unpack_from('<II', data) != (0xFAB11BAF, 31):
        raise ValueError('unsupported ProjectData IL2CPP metadata')
    for section, stride in ((2, 1), (11, 12), (19, 88)):
        start, size = struct.unpack_from('<II', data, 8 + section * 8)
        if start < 256 or start + size > len(data) or size % stride:
            raise ValueError('ProjectData IL2CPP table bounds')
    strings, length = struct.unpack_from('<II', data, 24)
    fields, field_size = struct.unpack_from('<II', data, 96)
    types, type_size = struct.unpack_from('<II', data, 160)

    def name(index):
        if index >= length:
            raise ValueError('ProjectData IL2CPP string bounds')
        pos = strings + index
        return data[pos:data.index(0, pos, strings + length)]

    found = set()
    for row in range(types, types + type_size, 88):
        check_time()
        name_id, namespace = struct.unpack_from('<II', data, row)
        type_name = name(name_id).decode('utf-8')
        if type_name not in SCRIPT_NAMES or name(namespace):
            continue
        first, = struct.unpack_from('<i', data, row + 32)
        count, = struct.unpack_from('<H', data, row + 68)
        if type_name in found or first < 0 or first + count > field_size // 12:
            raise ValueError('ambiguous ProjectData IL2CPP fields')
        names = [name(struct.unpack_from('<I', data, fields + i * 12)[0]).decode('utf-8')
                 for i in range(first, first + count)]
        if ((type_name == 'ProjectData' and names != PROJECT_FIELDS)
                or (type_name == 'GameDataManager' and not any(
                    names[i:i + len(PROJECT_REFERENCES)] == PROJECT_REFERENCES
                    for i in range(len(names)) if names[i] == PROJECT_REFERENCES[0]))
                or (type_name == 'AppsFlyerManager' and names[:1] != ['encrypyeData'])):
            raise ValueError('unsupported ProjectData field schema')
        found.add(type_name)
    if found != SCRIPT_NAMES:
        raise ValueError('missing ProjectData IL2CPP types')


def _project_key(files, check_time):
    scripts_file, level_file, config_file = 'globalgamemanagers.assets', 'level0', 'sharedassets0.assets'
    objects, _ = _scene_objects(files[scripts_file], check_time)
    scripts = {}
    for path, (kind, raw) in objects.items():
        if kind != 115:
            continue
        reader = Reader(raw)
        script_name = reader.string()
        if script_name not in SCRIPT_NAMES:
            continue
        reader.take(20)  # Execution order and script properties hash
        if (reader.string(), reader.string(), reader.string()) == (script_name, '', 'Assembly-CSharp'):
            scripts[path] = script_name
    if len(scripts) != len(SCRIPT_NAMES) or set(scripts.values()) != SCRIPT_NAMES:
        raise ValueError('ambiguous ProjectData MonoScripts')

    def components(filename):
        rows, externals = _scene_objects(files[filename], check_time)
        for path, (kind, raw) in rows.items():
            if kind != 114:
                continue
            enabled, file_id, script_id = struct.unpack_from('<Iiq', raw, 12)
            if (enabled == 1 and 0 < file_id <= len(externals)
                    and externals[file_id - 1] == scripts_file and script_id in scripts):
                yield path, scripts[script_id], raw, externals

    managers = [item for item in components(level_file) if item[1] in ('GameDataManager', 'AppsFlyerManager')]
    if sorted(item[1] for item in managers) != ['AppsFlyerManager', 'GameDataManager']:
        raise ValueError('ambiguous or disabled Unity AppsFlyer managers')
    _, _, manager, externals = next(item for item in managers if item[1] == 'GameDataManager')
    # The scene stores projectdata after the four other configuration references.
    if len(manager) != 108 or struct.unpack_from('<I', manager, 28)[0] != 0:
        raise ValueError('unsupported GameDataManager layout')
    file_id, path_id = struct.unpack_from('<iq', manager, 80)
    if not 0 < file_id <= len(externals) or externals[file_id - 1] != config_file:
        raise ValueError('GameDataManager ProjectData reference mismatch')
    matches = [raw for path, name, raw, _ in components(config_file) if name == 'ProjectData' and path == path_id]
    if len(matches) != 1:
        raise ValueError('missing linked ProjectData object')
    reader = Reader(matches[0])
    reader.pos = 28
    reader.string()  # Object name
    for _ in PROJECT_FIELDS[:8]:
        reader.string()
    reward_compare, dedup, _, _, _, max_log, enabled = reader.read('<II2dfII')
    key = reader.string()
    _, firebase = reader.read('<II')
    reader.string()  # customVersionCode
    if (any(flag not in (0, 1) for flag in (reward_compare, dedup, max_log, enabled, firebase))
            or reader.pos != len(reader.data)):
        raise ValueError('ProjectData serialized field mismatch')
    if not enabled:
        return ''
    return value_check(key)[0]


def recover_unity_project_key(apk_path, *, max_seconds):
    """Return a key only from the enabled, linked Android ProjectData schema."""
    deadline = time.monotonic() + max_seconds

    def check_time():
        if time.monotonic() >= deadline:
            raise TimeoutError('Unity ProjectData time budget')

    if not zipfile.is_zipfile(apk_path):
        return None
    with zipfile.ZipFile(apk_path) as apk:
        entries = apk.namelist()
        if BUNDLE not in entries or METADATA not in entries:
            return None
        if entries.count(BUNDLE) != 1 or entries.count(METADATA) != 1:
            raise ValueError('ambiguous Unity APK assets')
        if apk.getinfo(METADATA).file_size > 24 * 1024 * 1024 or apk.getinfo(BUNDLE).file_size > 64 * 1024 * 1024:
            raise ValueError('Unity ProjectData APK size limit')
        metadata = apk.read(METADATA)
        if not all(name.encode('ascii') + b'\0' in metadata for name in SCRIPT_NAMES):
            return None
        _confirm_schema(metadata, check_time)
        key = _project_key(_scene_files(apk.read(BUNDLE), check_time), check_time)
    check_time()
    if key:
        return {'value': key, 'source': 'unity_android_config',
                'path': BUNDLE + '/sharedassets0.assets', 'field': 'ProjectData.devKey'}
    return None
