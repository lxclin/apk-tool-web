"""Native SDK bytes must not discard an otherwise verified replay snapshot."""
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from ad_replay import ReplayExpectation
from manual_replay_review import replay_check_failure_message
from replay_reconciliation import check_current_device_replay, verified_current_display

NOW = datetime(2026, 11, 4, 18, 30, 33).timestamp()
UNIT = 'ca-app-pub-1234567890123456/1234567890'
INTER = 'ca-app-pub-1234567890123456/0987654321'


def event(status, unit=UNIT, kind='reward', sid='session-one', **extra):
    body = dict(status=status, platform='ADMOB', adUnitId=unit,
                adType=kind, session_id=sid, **extra)
    return ('11-04 18:29:41.100 123 123 D [ZG:D] : '
            'ZGSDK.mediationEvent: mediation_call_status extra = '
            + json.dumps(body))


def display_chain():
    return [event(s) for s in ('load_start', 'load_success', 'display_start', 'display_success')]


def reader(raw, commands, *, root=False, bad_config=False, pid_change=False):
    process_reads = 0
    def run(cmd, **kwargs):
        nonlocal process_reads
        commands.append((cmd, kwargs))
        args = cmd[3:] if '-s' in cmd else cmd[1:]
        if args == ['get-serialno']:
            data = b'serial-one'
        elif args[:2] == ['shell', 'cat']:
            data = json.dumps({'data': [{'packageName': 'com.demo', 'appId': 'app-one',
                                        'taskUUID': 'mediation_test_snow'}]}).encode()
            if bad_config:
                data = data.replace(b'com.demo', b'com.\xc0\x80demo')
        elif args[:4] == ['shell', 'pm', 'list', 'packages']:
            data = b'package:com.demo'
        elif args[:2] == ['shell', 'ps']:
            process_reads += 1
            data = ('PID NAME\n' + ('124' if pid_change and process_reads > 1 else '123')
                    + ' com.demo').encode()
        elif args[:2] == ['shell', 'date']:
            data = str(int(NOW)).encode()
        elif args[0] == 'logcat':
            data = b'' if root else raw
        elif args[:4] == ['exec-out', 'su', '0', 'logcat']:
            data = raw
        else:
            raise AssertionError(cmd)
        # Match subprocess text decoding, including its strict default.
        return SimpleNamespace(returncode=0, stdout=data.decode(
            kwargs.get('encoding', 'utf-8'), errors=kwargs.get('errors', 'strict')))
    return run


def check(raw, monkeypatch, **options):
    monkeypatch.setattr('replay_reconciliation.time.time', lambda: NOW)
    commands = []; diagnostic = {}
    result = check_current_device_replay('adb', 'com.demo', 'app-one', '10001',
        ReplayExpectation.from_values(INTER, UNIT, 'AdMob'),
        runner=reader(raw, commands, **options), diagnostics=diagnostic)
    assert not any(token in cmd for cmd, _ in commands
                   for token in ('start', 'force-stop', 'push', 'clear', '-c'))
    return result, diagnostic, commands


@pytest.mark.parametrize('root', [False, True])
def test_native_invalid_utf8_does_not_hide_rewarded_display_or_invent_interstitial(monkeypatch, root):
    noise = b'11-04 18:29:40.000 123 123 D MetadataUtil: Skipped unknown metadata entry: \xc0\x80\xc0\x80\x01'
    failure = event('load_failed', unit=INTER, kind='interstitial', sid='other',
                    errorCode=3, errorMessage='No fill.')
    raw = b'\n'.join([noise, failure.encode(), *(s.encode() for s in display_chain())])
    result, diagnostic, commands = check(raw, monkeypatch, root=root)
    assert diagnostic['code'] == 'VERIFIED'
    assert result['code'] == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'
    assert result['rewarded']['displayed'] and not result['interstitial']['displayed']
    assert result['interstitial']['last_failure_reason'] == 'No fill.'
    assert result['current_display_verification']['log_decode_replacements'] == 4
    for cmd, kwargs in commands:
        if 'logcat' in cmd:
            assert kwargs['encoding'] == 'utf-8' and kwargs['errors'] == 'replace'
        else:
            assert kwargs.get('errors', 'strict') == 'strict'


@pytest.mark.parametrize('case', ['load_only', 'wrong_id', 'split_session', 'wrong_pid'])
def test_decoding_tolerance_does_not_relax_display_evidence(monkeypatch, case):
    lines = display_chain()
    if case == 'load_only': lines = lines[:2]
    if case == 'wrong_id': lines = [s.replace(UNIT, 'other-unit') for s in lines]
    if case == 'split_session': lines[-1] = lines[-1].replace('session-one', 'other-session')
    if case == 'wrong_pid': lines = [s.replace('123 123', '124 124') for s in lines]
    result, _, _ = check(b'noise \xc0\x80\n' + '\n'.join(lines).encode(), monkeypatch)
    assert result is None


def test_corrupted_target_callback_is_not_repaired_into_success(monkeypatch):
    raw = '\n'.join(display_chain()).encode().replace(b'session-one', b'session-\xc0\x80one')
    result, diagnostic, _ = check(raw, monkeypatch)
    assert result is None and diagnostic['code'] == 'LOG_CALLBACK_UNREADABLE'
    assert '无法解码' in replay_check_failure_message(diagnostic)
    assert not verified_current_display(raw.decode('utf-8', 'replace').splitlines(),
        ReplayExpectation.from_values(INTER, UNIT, 'AdMob'), pid=123, now=NOW)


@pytest.mark.parametrize('options', [{'bad_config': True}, {'pid_change': True}])
def test_identity_queries_remain_strict_and_process_must_stay_current(monkeypatch, options):
    result, diagnostic, _ = check('\n'.join(display_chain()).encode(), monkeypatch, **options)
    assert result is None
    assert diagnostic['code'] == ('READ_FAILED' if options.get('bad_config') else 'IDENTITY_CHANGED')


def test_unreadable_callback_outside_verification_window_does_not_block_fresh_chain():
    old = event('display_success').replace('18:29:41', '18:10:00').replace('session-one', 'old-\ufffdsession')
    result = verified_current_display([old, *display_chain()],
        ReplayExpectation.from_values(INTER, UNIT, 'AdMob'), pid=123, now=NOW)
    assert result and result['rewarded']['displayed']
