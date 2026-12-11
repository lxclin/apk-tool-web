"""Process-wide device choice shared by GUI workers and legacy ADB commands."""
import os
import re

_selected_serial = ''


def selected_serial():
    return _selected_serial


def select_serial(serial):
    global _selected_serial
    if serial and (not re.fullmatch(r'[A-Za-z0-9_.:-]+', serial) or serial in {'unknown', 'offline'}):
        raise ValueError('设备序列号无效')
    _selected_serial = serial
    if serial:
        os.environ['ANDROID_SERIAL'] = serial
    else:
        os.environ.pop('ANDROID_SERIAL', None)


def parse_devices(output):
    devices = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] == 'List' or parts[0].startswith('*'):
            continue
        if parts[1] not in {'device', 'offline', 'unauthorized', 'recovery', 'sideload'}:
            continue
        properties = dict(item.split(':', 1) for item in parts[2:] if ':' in item)
        serial = parts[0]
        model = properties.get('model', serial).replace('_', ' ')
        state = {'device': '在线', 'offline': '离线', 'unauthorized': '未授权'}.get(parts[1], parts[1])
        kind = '模拟器' if serial.startswith('emulator-') else '设备'
        devices.append(dict(serial=serial, state=parts[1], model=model,
                            label=f'{model} · {serial} · {kind} · {state}'))
    return devices


def default_serial(devices, current=''):
    # An explicitly chosen disconnected device stays selected until the user changes it.
    if current:
        return current
    online = [row for row in devices if row['state'] == 'device']
    pixels = [row for row in online if row['model'].casefold() == 'pixel 5']
    if len(pixels) == 1:
        return pixels[0]['serial']
    return online[0]['serial'] if len(online) == 1 else ''


def bind_command(command, serial):
    command = list(command)
    # Device selectors are ADB global options, before the subcommand. Flags
    # belonging to logcat (-d/-t) or shell commands must not suppress binding.
    index = 1
    while index < len(command) and str(command[index]).startswith('-'):
        option = command[index]
        if option in ('-s', '-t', '-d', '-e'):
            return command
        index += 2 if option in ('-H', '-P', '-L', '--one-device') else 1
    if (serial and command and os.path.basename(str(command[0])) == 'adb'
            and command[1:2] not in (['devices'], ['start-server'], ['kill-server'], ['version'])):
        command[1:1] = ['-s', serial]
    return command
