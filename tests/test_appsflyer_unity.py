import struct
import zipfile

import pytest

from appsflyer_unity import BUNDLE, METADATA, recover_unity_project_key


KEY = 'ExampleUnityDeveloperKey'


def unity_string(value):
    raw = value.encode('utf-8')
    return struct.pack('<I', len(raw)) + raw + bytes(-len(raw) % 4)


def metadata():
    strings, fields, types = bytearray(b'\0'), bytearray(), bytearray()

    def name(value):
        offset = len(strings)
        strings.extend(value.encode('utf-8') + b'\0')
        return offset

    schema = {
        'ProjectData': 'PrivacyPolicyUrl TermsOfServiceUrl MaxSdkKey InterstitialAdUnitId '
                       'InterstitialAd2UnitId InterstitialAd3UnitId RewardedAdUnitId RewardedAd2UnitId '
                       'rewardedJoinCompare admobDedup minreven maxreven demulti isMaxLog isAFEnable '
                       'devKey adskipCount isFirebaseEnable customVersionCode',
        'GameDataManager': 'levelProgressConfig developmentLevelProgressConfig gameConfig '
                           'developmentGameConfig projectdata countryGroups',
        'AppsFlyerManager': 'encrypyeData',
    }
    for kind, members in schema.items():
        members = members.split()
        row = bytearray(88)
        struct.pack_into('<I', row, 0, name(kind))
        struct.pack_into('<i', row, 32, len(fields) // 12)
        struct.pack_into('<H', row, 68, len(members))
        types.extend(row)
        for member in members:
            fields.extend(struct.pack('<III', name(member), 0, 0))
    data = bytearray(256)
    struct.pack_into('<II', data, 0, 0xFAB11BAF, 31)
    for section, content in ((2, strings), (11, fields), (19, types)):
        struct.pack_into('<II', data, 8 + section * 8, len(data), len(content))
        data.extend(content)
    return data


def scene(objects, kind, externals=()):
    header = bytearray(48)
    directory = bytearray(b'2022.3.62f2\0' + struct.pack('<IBIiBh', 13, 0, 1, kind, 0, -1))
    directory.extend(bytes(32 if kind == 114 else 16))
    directory.extend(struct.pack('<I', len(objects)))
    payload = bytearray()
    for path_id, raw in objects.items():
        directory.extend(bytes(-len(directory) % 4))
        directory.extend(struct.pack('<qQIi', path_id, len(payload), len(raw), 0))
        payload.extend(raw)
    directory.extend(struct.pack('<II', 0, len(externals)))
    for external in externals:
        directory.extend(bytes(21) + external.encode('utf-8') + b'\0')
    directory.extend(bytes(5))  # Reference type count and user information.
    struct.pack_into('>I', header, 8, 22)
    struct.pack_into('>IQQ', header, 20, len(directory), 48 + len(directory) + len(payload), 48 + len(directory))
    return bytes(header + directory + payload)


def bundle(enabled, linked_path):
    def script(name):
        return unity_string(name) + bytes(20) + unity_string(name) + unity_string('') + unity_string('Assembly-CSharp')

    def component(script_id):
        return bytes(12) + struct.pack('<Iiq', 1, 1, script_id) + unity_string('')

    manager = component(21) + bytes(48) + struct.pack('<iq', 2, linked_path) + bytes(16)
    project = (component(10) + unity_string('') * 8 + struct.pack('<II2dfII', 1, 0, 0.5, 2, 1, 0, enabled)
               + unity_string(KEY) + struct.pack('<II', 1, 0) + unity_string('1.0.0'))
    scripts = ('ProjectData', 'GameDataManager', 'AppsFlyerManager')
    files = {
        'globalgamemanagers.assets': scene(dict(zip((10, 21, 51), map(script, scripts))), 115),
        'level0': scene({17: manager, 32: component(51)}, 114, ('globalgamemanagers.assets', 'sharedassets0.assets')),
        'sharedassets0.assets': scene({26: project}, 114, ('globalgamemanagers.assets',)),
    }
    payload = b''.join(files.values())
    directory = bytearray(bytes(16) + struct.pack('>IIIHI', 1, len(payload), len(payload), 0, len(files)))
    start = 0
    for name, raw in files.items():
        directory.extend(struct.pack('>QQI', start, len(raw), 4) + name.encode('ascii') + b'\0')
        start += len(raw)
    header = bytearray(b'UnityFS\0' + struct.pack('>I', 8) + b'5.x.x\0' + b'2022.3.62f2\0')
    info = len(header)
    header.extend(bytes(20))
    header.extend(bytes(-len(header) % 16))
    struct.pack_into('>QIII', header, info, len(header) + len(directory) + len(payload), len(directory), len(directory), 0x40)
    return bytes(header + directory + payload)


@pytest.mark.parametrize('enabled,linked_path', [(1, 26), (0, 26), (1, 27)])
def test_projectdata_requires_enabled_config_and_scene_reference(tmp_path, enabled, linked_path):
    path = tmp_path / 'base.apk'
    with zipfile.ZipFile(path, 'w') as apk:
        apk.writestr(BUNDLE, bundle(enabled, linked_path))
        apk.writestr(METADATA, metadata())
    if linked_path != 26:
        with pytest.raises(ValueError, match='linked ProjectData'):
            recover_unity_project_key(path, max_seconds=3)
    elif not enabled:
        assert recover_unity_project_key(path, max_seconds=3) is None
    else:
        fact = recover_unity_project_key(path, max_seconds=3)
        assert (fact['value'], fact['source'], fact['field']) == (KEY, 'unity_android_config', 'ProjectData.devKey')
