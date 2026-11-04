"""Type/ownership regressions; no device, backend, APK or native code execution."""
import copy
import json
import struct
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from appsflyer_dex import Unsupported
from tradplus_apk import (scan_call_constants, apply_tradplus_apk_units,
                         supplement_tradplus_apk, inspect_tradplus_apks, startup_helper_methods)
from tradplus_native import ProtectedElf
from automation_adaptation import detection_field_issue, build_aggregation_assessment

I, R = 'A' * 30 + '12', 'B' * 30 + '12'


def fields(**extra):
    return {'最终判断': 'TradPlus聚合（日志与配置综合分析确认）',
            '_autodetector_report_complete': True, '初始Activity': 'com.demo.Main',
            '归因平台': 'Adjust', **extra}


def facts():
    return [dict(value=I, type='interstitial', source='apk_protected_constructor_load', app_id='publisher-app'),
            dict(value=R, type='rewarded', source='apk_protected_constructor_load', app_id='publisher-app')]


def test_static_typed_units_reach_replay_without_claiming_display():
    f = fields(**{'TradPlus APP ID': 'publisher-app'})
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert f['插屏聚合id'] == I and f['激励视频聚合id'] == R
    assert detection_field_issue(f) is None
    assert build_aggregation_assessment(f)['auto_submit']
    assert any('TradPlus包体初始化与广告类型调用关联' in evidence
               for evidence in build_aggregation_assessment(f)['evidence'])
    assert '静态' in f['广告ID识别置信度'] and '待回放' in f['广告ID识别置信度']
    assert not any('SUCCESS' in str(v) for v in f.values())


@pytest.mark.parametrize('mutation', ['same-two-types', 'splash', 'wrong-app', 'multiple-apps', 'old-opposite'])
def test_conflicts_never_fill(mutation):
    f, rows = fields(), facts()
    if mutation == 'same-two-types': rows[1]['value'] = I
    elif mutation == 'splash': f['_tradplus_splash_ids'] = [I]
    elif mutation == 'wrong-app': f['TradPlus APP ID'] = 'other'
    elif mutation == 'multiple-apps': rows[1]['app_id'] = 'other'
    else: f['激励视频聚合id'] = I
    apply_tradplus_apk_units(f, rows, 'com.demo')
    assert f.get('_aggregation_evidence_conflict')
    assert not f.get('插屏聚合id')


def test_existing_id_preserved_and_only_missing_type_filled():
    f = fields(**{'插屏聚合id': 'C' * 32})
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert f['插屏聚合id'] == 'C' * 32 and f['激励视频聚合id'] == R


@pytest.mark.parametrize('kind', ['splash', 'native', 'banner', 'app_id'])
def test_non_target_formats_ignored(kind):
    f = fields()
    apply_tradplus_apk_units(f, [dict(value=I, type=kind)], 'com.demo')
    assert not f.get('插屏聚合id') and not f.get('激励视频聚合id')


@pytest.mark.parametrize('change', [{'最终判断': 'AdMob聚合'}, {'最终判断': ''}, {'_runtime_code': 'DETECTION_STAGE_TIMEOUT'},
                                   {'_aggregation_evidence_conflict': 'conflict'}])
def test_other_platform_and_runtime_guard(change):
    f = fields(**change)
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert not f.get('_tradplus_apk_evidence')


def test_only_untyped_candidate_flag_can_be_resolved_by_typed_fact():
    f = fields(_tradplus_explicit_pending_validation=True,
               _tradplus_explicit_evidence='TradPlus 原生日志 unitId 候选；尚未确认插屏或激励类型，不自动回填')
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert not f.get('_tradplus_explicit_pending_validation')
    f = fields(_tradplus_explicit_pending_validation=True, _tradplus_explicit_evidence='真实展示类型冲突')
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert f['_tradplus_explicit_pending_validation']


@pytest.mark.parametrize('change', [{'最终判断': 'AdMob聚合'}, {'最终判断': 'TradPlus聚合（待验证）'},
                                   {'_autodetector_report_complete': False}, {'_runtime_code': 'X'},
                                   {'_aggregation_evidence_conflict': 'X'},
                                   {'插屏聚合id': I, '激励视频聚合id': R}])
def test_device_reads_only_for_confirmed_incomplete_tradplus(change):
    runner = Mock(side_effect=AssertionError('unnecessary device read'))
    supplement_tradplus_apk(fields(**change), 'adb', '10001', manifest_reader=Mock(), runner=runner)
    runner.assert_not_called()


def test_shared_uid_and_detector_package_mismatch_stop_before_apk_pull():
    for output, f in [('package:com.demo uid:10001\npackage:com.other uid:10001\n', fields()),
                      ('package:com.demo uid:10001\n', fields(_detector_package='com.other'))]:
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=output))
        result = supplement_tradplus_apk(f, 'adb', '10001', manifest_reader=Mock(), runner=run)
        assert not result.get('插屏聚合id') and '未完成' in result['_tradplus_apk_probe']
        assert run.call_count == 1


class FakeDex:
    def __init__(self, units): self.units = units
    def instructions(self, _): return self.units, 8, 0, 8
    def check_time(self): pass
    def exception_edges(self, *_): return []
    def string(self, i): return {1: I, 2: R}[i]
    def method(self, _):
        return ('Lcom/tradplus/ads/open/interstitial/TPInterstitial;', '<init>',
                ('Landroid/content/Context;', 'Ljava/lang/String;'), 'V')


def test_exact_constructor_argument_and_overwritten_or_wrong_call_rejected():
    # v2 is ID, v0 receiver, v1 Context.
    good = [0x021a, 1, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(FakeDex(good), 0, {5})[0][2][2] == I
    overwritten = [0x021a, 1, 0x0212, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(FakeDex(overwritten), 0, {5})[0][2][2] is None
    assert not scan_call_constants(FakeDex([0x021a, 1, 0x3071, 5, 0x210, 0x0e]), 0, {5})


def test_branch_merge_does_not_reuse_a_previous_path_constant():
    units = [0x021a, 1, 0x0038, 4, 0x021a, 2, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(FakeDex(units), 0, {5})[0][2][2] is None
    # A fresh constant after merge is safe.
    units = [0x0038, 4, 0, 0, 0x021a, 1, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(FakeDex(units), 0, {5})[0][2][2] == I


def test_unreachable_constructor_after_return_is_ignored():
    assert not scan_call_constants(FakeDex([0x0e, 0x021a, 1, 0x3070, 5, 0x210, 0x0e]), 0, {5})


@pytest.mark.parametrize('raw', [b'', b'\x7fELF\x01\x01' + bytes(128), b'\x7fELF\x02\x01' + bytes(128)])
def test_unknown_native_formats_fail_closed(raw):
    with pytest.raises((ValueError, struct.error)):
        ProtectedElf(raw, time.monotonic() + 1)


def loader_fixture(profile=0x9a, kind='interstitial', roles=None):
    # Synthetic indices and randomized owner; only the recognized data layout.
    get, new, invoke, virtual, ret = roles or {0x9a: (0x50, 0x8b, 0x5b, 0xff, 0xb0),
                                             0x44: (0xa7, 3, 6, 0xab, 0xd2)}[profile]
    u = [0] * 44
    u[0], u[1], u[13], u[14], u[15], u[16] = get, 7, new, 20, get | 0x100, 7
    u[17:22] = [invoke | 0x3000, 31, 0x130, profile, 9]
    u[24], u[30], u[31], u[32] = invoke | 0x3000, get | 0x300, 9, virtual | 0x1000
    u[-6:] = [get | 0x300, 9, virtual | 0x1000, 32, 3, ret]
    elf = object.__new__(ProtectedElf)
    elf.profile = profile
    elf.body = lambda fn: (123, tuple(u), [])
    owner = 'com/tradplus/ads/open/' + ('interstitial/TPInterstitial' if kind == 'interstitial' else 'reward/TPReward')
    elf.method = lambda i: (owner, '<init>', '(Landroid/content/Context;Ljava/lang/String;)V') if i == 31 else (owner, 'loadAd', '()V')
    elf.tables = {'types': 0}
    elf.indexed = lambda *_: 'L' + owner + ';'
    elf.field = lambda i: ('Lrandom/Owner;', 'slot', 'Ljava/lang/String;' if i == 7 else 'L' + owner + ';')
    return elf, u


@pytest.mark.parametrize('profile', [0x9a, 0x44])
@pytest.mark.parametrize('kind', ['interstitial', 'rewarded'])
def test_protected_types_are_from_sdk_ctor_and_linked_load(profile, kind):
    elf, _ = loader_fixture(profile, kind)
    assert elf.typed_load_field(1)[2] == kind


@pytest.mark.parametrize('mutate', ['field-register', 'ctor-register', 'store', 'reload', 'load-register', 'new-type', 'appopen', 'unknown-profile'])
def test_loose_native_words_or_incompatible_registers_never_confirm_type(mutate):
    elf, u = loader_fixture()
    if mutate == 'field-register': u[15] = 0x250
    elif mutate == 'ctor-register': u[19] = 0x120
    elif mutate == 'store': u[20] = 0
    elif mutate == 'reload': u[-5] = 10
    elif mutate == 'load-register': u[-2] = 2
    elif mutate == 'new-type': elf.indexed = lambda *_: 'Ldifferent/SDK;'
    elif mutate == 'appopen': elf.method = lambda _: ('com/tradplus/ads/open/splash/TPSplash', '<init>', '(Landroid/content/Context;Ljava/lang/String;)V')
    else: elf.profile = 255
    with pytest.raises(ValueError): elf.typed_load_field(1)


def test_apk_ownership_and_expired_budget_checked_before_any_parsing(tmp_path):
    for manifest, seconds in [('package="com.other"', 12), ('package="com.demo"', 0)]:
        with pytest.raises(ValueError): inspect_tradplus_apks(tmp_path/'missing.apk', [], manifest, 'com.demo', max_seconds=seconds)


@pytest.mark.parametrize('outcome', ['typed', 'empty', 'unsupported'])
def test_installed_probe_uses_split_and_rechecks_identity(tmp_path, monkeypatch, outcome):
    base = tmp_path/'source.apk'; base.write_bytes(b'APK')
    split = tmp_path/'split.apk'; split.write_bytes(b'SPLIT')
    manifest = 'package="com.demo"'
    calls, reads = [], []
    def run(args, **kwargs):
        calls.append(args)
        if 'packages' in args: out = 'package:com.demo uid:10001\n'
        elif 'path' in args: out = 'package:/data/app/install/base.apk\npackage:/data/app/install/split_config.arm64_v8a.apk\n'
        elif 'stat' in args: out = '5:100:2' if 'split_' in args[-1] else '3:100:1'
        elif 'get-serialno' in args: out = 'serial'
        elif 'pull' in args:
            Path(args[-1]).write_bytes(split.read_bytes() if 'split_' in args[-2] else base.read_bytes()); out = ''
        else: raise AssertionError(args)
        return SimpleNamespace(returncode=0, stdout=out)
    def inspect(local, splits, text, package, **kwargs):
        reads.append(1)
        assert local.read_bytes() == b'APK' and splits[0].read_bytes() == b'SPLIT'
        assert package == 'com.demo' and text == manifest
        if outcome == 'unsupported':
            kwargs['diagnostics'].append({'stage': 'protected_native', 'reason': 'unsupported protected ad loader'})
        return facts() if outcome == 'typed' else []
    monkeypatch.setattr('tradplus_apk.inspect_tradplus_apks', inspect)
    from apk_read_session import ApkReadSession
    with ApkReadSession() as session:
        for _ in range(2):
            f = supplement_tradplus_apk(fields(), 'adb', '10001', runner=run,
                manifest_reader=lambda *a, **kw: {'ok': True, 'text': manifest}, session=session)
            if outcome == 'typed':
                assert f['插屏聚合id'] == I
            else:
                assert not f.get('插屏聚合id')
                assert bool(f.get('_tradplus_apk_incomplete')) is (outcome == 'unsupported')
                expected = 'AGGREGATION_RESULT_INCOMPLETE' if outcome == 'unsupported' else 'TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED'
                assert detection_field_issue(f)[0] == expected
                assert build_aggregation_assessment(f)['auto_submit'] is (outcome == 'empty')
    assert len(reads) == 1
    assert len([c for c in calls if 'pull' in c]) == 2
    assert all(not any(op in c for op in ('start', 'force-stop', 'settings', 'logcat')) for c in calls)


def test_device_failure_does_not_erase_existing_parameters():
    f = fields(**{'插屏聚合id': I})
    supplement_tradplus_apk(f, 'adb', '10001', manifest_reader=Mock(), runner=Mock(side_effect=OSError()))
    assert f['插屏聚合id'] == I and '未完成' in f['_tradplus_apk_probe']


@pytest.mark.parametrize('extra', [
    {'_tradplus_runtime_types': {I: ['rewarded']}},
    {'_tradplus_rejected_types': {I: ['interstitial']}},
])
def test_apk_does_not_override_native_format_or_rejection(extra):
    f = fields(**extra)
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert f['_aggregation_evidence_conflict'] and not f.get('插屏聚合id')


def test_types_pending_from_request_only_can_be_resolved_without_claiming_display():
    f = fields(_tradplus_explicit_pending_validation=True,
               _tradplus_explicit_evidence='TradPlus广告位仅有请求类型或无类型记录，尚无可关联的原生格式展示证据')
    apply_tradplus_apk_units(f, facts(), 'com.demo')
    assert not f.get('_tradplus_explicit_pending_validation')
    assert '待回放' in f['广告ID识别置信度']


def test_source_copy_explains_static_type_and_does_not_copy_raw_source_label():
    from automation_adaptation import format_aggregation_fields
    f = apply_tradplus_apk_units(fields(), facts(), 'com.demo')
    text = format_aggregation_fields(f)
    assert 'TradPlus包体初始化与广告类型调用关联' in text
    assert '待回放' in text


@pytest.mark.parametrize('change', ['serial', 'path', 'base_stamp', 'split_stamp'])
def test_changed_installation_or_device_never_adopts_result(tmp_path, monkeypatch, change):
    base = tmp_path / 'source.apk'; base.write_bytes(b'APK')
    changed = [False]
    def run(args, **kwargs):
        if 'packages' in args: out = 'package:com.demo uid:10001\n'
        elif 'get-serialno' in args: out = 'other' if changed[0] and change == 'serial' else 'serial'
        elif 'path' in args:
            directory = 'different' if changed[0] and change == 'path' else 'install'
            out = f'package:/data/app/{directory}/base.apk\npackage:/data/app/{directory}/split_config.arm64_v8a.apk\n'
        elif 'stat' in args:
            is_split = 'split_' in args[-1]
            stamp = 101 if changed[0] and change == ('split_stamp' if is_split else 'base_stamp') else 100
            out = f'3:{stamp}:1'
        elif 'pull' in args:
            Path(args[-1]).write_bytes(b'APK'); out = ''
        else: raise AssertionError(args)
        return SimpleNamespace(returncode=0, stdout=out)
    def inspect(*args, **kwargs):
        changed[0] = True
        return facts()
    monkeypatch.setattr('tradplus_apk.inspect_tradplus_apks', inspect)
    f = supplement_tradplus_apk(fields(), 'adb', '10001', runner=run,
        manifest_reader=lambda *a, **kw: {'ok': True, 'text': 'package="com.demo"'})
    assert not f.get('插屏聚合id') and '未完成' in f['_tradplus_apk_probe']


@pytest.mark.parametrize('deep, complete, expected', [(True, False, True), (False, False, False), (True, True, False)])
def test_common_extraction_pipeline_routes_missing_tradplus_to_apk_probe(monkeypatch, deep, complete, expected):
    import adb_pusher
    f = fields(**({'插屏聚合id': I, '激励视频聚合id': R} if complete else {}))
    monkeypatch.setattr(adb_pusher, 'get_adb_path', lambda: 'adb')
    monkeypatch.setattr(adb_pusher, 'parse_autodetector_fields', lambda _: f)
    monkeypatch.setattr(adb_pusher.subprocess, 'run', Mock(return_value=SimpleNamespace(returncode=0, stdout='', stderr='')))
    for name in ('probe_installed_apk', 'supplement_admob_preferences', 'supplement_family_config',
                 'supplement_max_preferences', 'apply_topon_preset_candidates', 'supplement_admob_assets',
                 'supplement_firebase_ad_config', 'supplement_af_key', 'supplement_initial_activity'):
        monkeypatch.setattr(adb_pusher, name, lambda value, *args, **kw: value)
    def probe(value, adb, uid, **kw):
        assert uid == '10001' and adb == 'adb'
        return apply_tradplus_apk_units(value, facts(), 'com.demo')
    probe = Mock(side_effect=probe)
    monkeypatch.setattr(adb_pusher, 'supplement_tradplus_apk', probe)
    result = adb_pusher.extract_logcat_fields(uid='10001', attempts=1, include_device_supplements=deep)
    assert probe.called is expected
    if expected:
        assert result['插屏聚合id'] == I and result['激励视频聚合id'] == R
        assert any(stage['stage'] == 'tradplus_apk' for stage in result['_device_supplement_timings'])


@pytest.mark.parametrize('overwrite', [False, True])
def test_jni_slot_assignment_requires_unclobbered_argument_register(overwrite):
    elf = object.__new__(ProtectedElf)
    # mov x19,x2; mov x20,x3; mov w0,#2; calloc; stp x19,x20,[x0]
    words = [0xaa0203f3, 0xaa0303f4, 0x52800040, 0x94000000, 0xa9005013]
    if overwrite:
        # An unknown register overwrites slot0; the earlier argument is stale.
        words.append(0xa9005015)  # stp x21,x20,[x0]
    elf.call_name = lambda pc, word: 'calloc' if word == 0x94000000 else None
    result = elf.parameter_registers(0, words, 2)
    assert result == ({1: 1} if overwrite else {0: 0, 1: 1})


@pytest.mark.parametrize('seed', [2, 11, 23, 101])
@pytest.mark.parametrize('kind', ['interstitial', 'rewarded'])
def test_opcode_permutation_keeps_sdk_and_register_type_proof(seed, kind):
    import random
    store, *roles = random.Random(seed).sample(range(1, 256), 6)
    elf, _ = loader_fixture(store, kind, roles)
    assert elf.typed_load_field(1)[2] == kind


@pytest.mark.parametrize('mutation', ['role-collision', 'field-source', 'stored-sdk-type', 'listener-invoke', 'same-object'])
def test_permuted_layout_without_full_object_linkage_is_rejected(mutation):
    elf, units = loader_fixture(0x67, roles=(17, 23, 29, 31, 37))
    if mutation == 'role-collision': units[-1] = 17
    elif mutation == 'field-source': units[1] = 8
    elif mutation == 'stored-sdk-type': elf.field = lambda _: ('Lrandom/Owner;', 'slot', 'Ljava/lang/String;')
    elif mutation == 'listener-invoke': units[24] = 0
    else: units[31] = 10
    with pytest.raises(Unsupported): elf.typed_load_field(1)


class TryDex(FakeDex):
    def __init__(self, units, edges):
        super().__init__(units)
        self.edges = edges
    def exception_edges(self, *_): return self.edges


def test_try_before_initializer_does_not_discard_later_fresh_arguments():
    # An earlier try/handler joins at pc3; the ad constant is written AFTER it.
    dex = TryDex([0, 0x0228, 0x000d, 0x021a, 1, 0x3070, 5, 0x210, 0x0e], [(0, 1, 2)])
    assert scan_call_constants(dex, 0, {5})[0][2][2] == I


def test_handler_does_not_reuse_constant_from_the_throwing_path():
    # Normal execution returns; handler enters a different block at pc3.
    units = [0x021a, 1, 0x0e, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(TryDex(units, [(0, 2, 3)]), 0, {5})[0][2][2] is None
    fresh = [0x021a, 1, 0x0e, 0x021a, 2, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(TryDex(fresh, [(0, 2, 3)]), 0, {5})[0][2][2] == R


@pytest.mark.parametrize('edges', [[(0, 1, 3)], [(0, 2, 4)], [(2, 0, 5)]])
def test_invalid_exception_edges_are_reported_instead_of_no_ids(edges):
    with pytest.raises(Unsupported):
        scan_call_constants(TryDex([0x021a, 1, 0x3070, 5, 0x210, 0x0e], edges), 0, {5})


class HelperDex(FakeDex):
    owner = 'Lcom/demo/Application;'
    def __init__(self, methods):
        self.methods = methods
        self.code = {i: i for i in range(len(methods))}
        self.method_count = len(methods)
    def instructions(self, index): return self.methods[index][1], 8, 1, 0
    def method(self, index): return (self.owner, self.methods[index][0], (), 'V')


def test_startup_helper_must_be_called_on_unchanged_application_receiver():
    good = HelperDex([('onCreate', [0x106e, 1, 7, 0x0e]), ('configureAds', [0x0e]), ('unused', [0x0e])])
    reachable, paths = startup_helper_methods([('classes.dex', good)], {good.owner})
    assert {m[1] for m in reachable} == {'onCreate', 'configureAds'}
    assert paths[good.method(1)][0]['instruction'] == 0
    # A new/unknown receiver is insufficient, even when the method name matches.
    bad = HelperDex([('onCreate', [0x0712, 0x106e, 1, 7, 0x0e]), ('configureAds', [0x0e])])
    reachable, _ = startup_helper_methods([('classes.dex', bad)], {bad.owner})
    assert {m[1] for m in reachable} == {'onCreate'}


def test_helper_cycle_is_bounded_and_nested_budget_is_explicit():
    dex = HelperDex([('onCreate', [0x106e, 1, 7, 0x0e]), ('helper', [0x106e, 0, 7, 0x0e])])
    reachable, _ = startup_helper_methods([('classes.dex', dex)], {dex.owner})
    assert len(reachable) == 2
    with pytest.raises(Unsupported, match='budget'):
        startup_helper_methods([('classes.dex', dex)], {dex.owner}, max_depth=0)


def test_duplicate_helper_definition_is_not_guessed():
    dex = HelperDex([('onCreate', [0x0e])])
    with pytest.raises(Unsupported, match='ambiguous'):
        startup_helper_methods([('classes.dex', dex), ('classes2.dex', dex)], {dex.owner})


def test_unrelated_switch_does_not_claim_ad_parsing_failed():
    # No relevant invoke: no need to interpret the control flow.
    dex = FakeDex([0x002b, 0, 0, 0x0e])
    assert scan_call_constants(dex, 0, {5}) == []
    with pytest.raises(Unsupported, match='control flow'):
        scan_call_constants(FakeDex([0x002b, 0, 0, 0x3070, 5, 0x210, 0x0e]), 0, {5})


def test_incomplete_apk_does_not_hide_usable_id_or_supported_business_priority():
    f = fields(_tradplus_apk_incomplete=True, **{'插屏聚合id': I})
    assert detection_field_issue(f) is None
    f = fields(_tradplus_apk_incomplete=True, **{'归因平台': 'Tenjin'})
    assert detection_field_issue(f)[0] == 'UNSUPPORTED_ATTRIBUTION'
    f = fields(_tradplus_apk_incomplete=True, _tradplus_explicit_pending_validation=True,
               _autodetector_final_verdict=fields()['最终判断'], _tradplus_untyped_candidates=[I],
               _tradplus_explicit_evidence='TradPlus 原生日志 unitId 候选')
    assert detection_field_issue(f)[0] == 'AGGREGATION_RESULT_INCOMPLETE'


@pytest.mark.parametrize('op', [0x45, 0x53, 0x61, 0x9b])
def test_wide_write_also_invalidates_neighboring_string_register(op):
    units = [0x021a, 1, 0x0100 | op, 0, 0x3070, 5, 0x210, 0x0e]
    assert scan_call_constants(FakeDex(units), 0, {5})[0][2][2] is None


def test_incomplete_apk_is_not_rewritten_as_empty_id_for_native_apps():
    from automation_adaptation import non_game_empty_backend_note
    f = fields(_tradplus_apk_incomplete=True, **{'应用类型': 'Native'})
    assert non_game_empty_backend_note(f) == ''


def test_overridden_parent_oncreate_is_not_an_independent_startup_entry():
    child = HelperDex([('onCreate', [0x0e])])
    parent = HelperDex([('onCreate', [0x106e, 1, 7, 0x0e]), ('oldConfiguration', [0x0e])])
    parent.owner = 'Lcom/demo/ParentApplication;'
    reachable, _ = startup_helper_methods([('classes.dex', child), ('classes2.dex', parent)],
                                         [child.owner, parent.owner])
    assert reachable == {child.method(0)}


def test_overridden_virtual_helper_is_preserved_as_unresolved():
    child = HelperDex([('onCreate', [0x106e, 1, 7, 0x0e]), ('configure', [0x0e])])
    parent = HelperDex([('configure', [0x0e])])
    parent.owner = 'Lcom/demo/ParentApplication;'
    diagnostics = []
    reachable, _ = startup_helper_methods([('classes.dex', child), ('classes2.dex', parent)],
                                         [child.owner, parent.owner], diagnostics=diagnostics)
    assert reachable == {child.method(0)}
    assert diagnostics[0]['reason'] == 'overridden virtual helper unresolved'
