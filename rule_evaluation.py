"""Offline paired evaluation of frozen detector code against identical raw logs.

No device, backend, or Asana access. Unreviewed samples are coverage statistics,
not accuracy labels. Optional labels must be independently reviewed.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import statistics
import time

from recognition_rules import AUTODETECTOR_ROUND_START

ROOT = Path(__file__).resolve().parent
ID_FIELDS = ('插屏聚合id', '激励视频聚合id')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def platform(fields):
    verdict = str(fields.get('最终判断') or '').casefold()
    if any(token in verdict for token in ('未检测', '未发现', '未识别', '待确认')):
        return 'unknown'
    for name, tokens in [('levelplay', ('levelplay',)), ('ironsource', ('ironsource',)),
                         ('max', ('max', 'applovin')), ('admob', ('admob',)),
                         ('topon', ('topon', 'anythink')), ('tradplus', ('tradplus',)),
                         ('fyber', ('fyber', 'digitalturbine'))]:
        if any(token in verdict for token in tokens):
            return name
    return 'unknown'


def ids(fields):
    return {key: sorted({value.strip() for value in re.split(r'[,，;；\n]', str(fields.get(key) or ''))
                         if value.strip() and value.strip().casefold() not in
                         {'未找到', '暂未找到', '无', 'none', 'null', 'video', 'inter'}}) for key in ID_FIELDS}


def snapshot(fields, assess):
    assessment = assess.build_aggregation_assessment(dict(fields))
    return {'platform': platform(fields), 'ad_units': ids(fields),
            'candidate_only': any(fields.get(k) for k in (
                '_max_prefs_pending_validation', '_tradplus_explicit_pending_validation',
                '_admob_prefs_pending_validation', '_admob_assets_pending_validation',
                '_topon_presets_pending_validation')),
            'conflict': bool(fields.get('_aggregation_evidence_conflict')),
            'runtime_code': fields.get('_runtime_code', ''),
            'auto_submit': assessment['auto_submit']}


def sdk_anchors(lines):
    """Independent raw SDK checks, not detector verdicts or accuracy labels."""
    start = next((i for i in range(len(lines)-1, -1, -1)
                  if AUTODETECTOR_ROUND_START.search(lines[i])), None)
    if start is None:
        return {'max_provider': False, 'displayed_units': {}, 'line_numbers': []}
    pid = re.search(r'\s(\d+)\s+\d+\s+[VDIWEF]\s', lines[start])
    provider = False
    non_max = False
    displayed = {key: set() for key in ID_FIELDS}
    evidence = []
    for i, line in enumerate(lines[start:], start+1):
        current = re.search(r'\s(\d+)\s+\d+\s+[VDIWEF]\s', line)
        if not pid or not current or current[1] != pid[1]:
            continue
        if 'AppLovinSdk:' not in line or 'ZGSDK.' in line:
            continue
        match = re.search(r'(?:Mediation Provider:\s*|mediationProvider\s*=\s*)([\w-]+)', line, re.I)
        if match:
            if match[1].lower() == 'max':
                provider = True
                evidence.append(i)
            elif match[1].lower() not in {'none', 'null', 'unknown'}:
                non_max = True
        if re.search(r'non.max mediation detected|initializing sdk in non.max environment', line, re.I):
            non_max = True
        if not (re.search(r'\btype=DID_DISPLAY\b', line) or 'Reporting mediated_ad_displayed ' in line
                or 'onAdDisplayed' in line):
            continue
        unit = re.search(r'\b(?:max_ad_unit_id|ad_unit_id|adUnitId)\s*[=:]\s*[\'\"]?([a-fA-F0-9]{16})(?![A-Za-z0-9_])', line)
        kind = re.search(r'\bad_format=(REWARDED|INTER)\b', line)
        fmt = kind[1] if kind else ('REWARDED' if '[MaxRewardedAd]' in line else
                                   'INTER' if '[MaxInterstitialAd]' in line else '')
        if unit and fmt:
            displayed['激励视频聚合id' if fmt == 'REWARDED' else '插屏聚合id'].add(unit[1])
            evidence.append(i)
    return {'max_provider': provider and not non_max,
            'displayed_units': {key: sorted(values) for key, values in displayed.items()},
            'line_numbers': evidence[:30]}


def metrics(samples, side):
    return {
        'known_platform_runs': sum(s[side]['platform'] != 'unknown' for s in samples),
        'both_ad_formats_runs': sum(all(s[side]['ad_units'].values()) for s in samples),
        'typed_ad_units': sum(sum(map(len, s[side]['ad_units'].values())) for s in samples),
        'candidate_only_runs': sum(s[side]['candidate_only'] for s in samples),
        'conflict_runs': sum(s[side]['conflict'] for s in samples),
        'max_provider_supported_runs': sum(s[side]['platform'] == 'max' and s['sdk_anchors']['max_provider'] for s in samples),
        'sdk_display_confirmed_ids_found': sum(
            len(set(s[side]['ad_units'][key]) & set(s['sdk_anchors']['displayed_units'].get(key, [])))
            for s in samples for key in ID_FIELDS),
        'unverified_extra_ids': sum(
            len(set(s[side]['ad_units'][key]) - set(s['sdk_anchors']['displayed_units'].get(key, [])))
            for s in samples for key in ID_FIELDS),
    }


def reviewed_metrics(samples, labels, side):
    rows = [(sample, labels[sample['file']]) for sample in samples if sample['file'] in labels]
    for _, label in rows:
        if not label.get('reviewer') or not label.get('basis') or 'platform' not in label:
            raise ValueError('人工标签必须有 reviewer、basis 和 platform')
        if label['platform'] not in {'max', 'admob', 'topon', 'tradplus', 'ironsource', 'levelplay', 'fyber', 'none', 'unknown'}:
            raise ValueError('人工平台标签值不支持')
    for sample, label in rows:
        if label.get('sha256') != sample['sha256']:
            raise ValueError('人工标签的 SHA256 与本次输入不一致')
    known = [(s, label) for s, label in rows if label['platform'] not in {'unknown', 'none'}]
    scored = [(s, label) for s, label in rows if label['platform'] != 'unknown']
    correct = sum(s[side]['platform'] == ('unknown' if label['platform'] == 'none' else label['platform']) for s, label in scored)
    wrong = sum(s[side]['platform'] not in {'unknown', label['platform']} for s, label in known)
    missed = sum(s[side]['platform'] == 'unknown' for s, label in known)
    false_positive = sum(s[side]['platform'] != 'unknown' for s, label in rows if label['platform'] == 'none')
    expected = found = unsupported = 0
    for sample, label in rows:
        for key in ID_FIELDS:
            truth = set(label.get('ad_units', {}).get(key, []))
            detected = set(sample[side]['ad_units'][key])
            expected += len(truth)
            found += len(truth & detected)
            if label.get('complete_ad_units'):
                unsupported += len(detected-truth)
    return {'reviewed_runs': len(rows), 'known_truth_runs': len(known), 'correct': correct,
            'wrong_platform': wrong, 'missed_platform': missed,
            'indeterminate_reviewed_runs': len(rows)-len(scored),
            'confirmed_absence_false_positives': false_positive,
            'correct_rate': correct/len(scored) if scored else None,
            'reviewed_expected_ids': expected, 'reviewed_ids_found': found,
            'id_recall': found/expected if expected else None,
            'extra_ids_on_complete_labels': unsupported}


def evaluate(baseline, logs, output, labels=None, repeats=3):
    before = load_module(baseline/'adb_pusher.py', '_rule_before_detector')
    before_assess = load_module(baseline/'automation_adaptation.py', '_rule_before_assessment')
    import adb_pusher as after
    import automation_adaptation as after_assess
    paths = []
    for path in sorted(logs.glob('*/*.logcat.log')):
        report = logs.parent/'automation_reports'/path.parent.name/(path.name.removesuffix('.logcat.log')+'.json')
        if report.exists():
            data = json.loads(report.read_text())
            archives = [((e.get('data') or {}).get('details') or {})
                        for e in data.get('events', []) if e.get('stage') == 'raw_log_archive_finished']
            if data.get('status') == 'running' or any(a.get('had_interruptions') or a.get('status') in {
                    'size_limit_reached', 'stream_ended', 'write_failed', 'finalize_failed'} for a in archives):
                continue
        paths.append(path)
    received = []
    for path in sorted(logs.glob('*/*/logcat.log')):
        manifest = json.loads((path.parent/'manifest.json').read_text())
        if manifest.get('log_status') == 'complete':
            received.append(path)
    paths += received
    if not paths:
        raise ValueError('没有完整归档日志；不读取仍在录制的 .partial 文件')
    samples = []
    timings = {'before': [], 'after': []}
    for path in paths:
        if path.stat().st_size > 21*1024*1024:
            raise ValueError('单日志超过离线评估上限：' + path.name)
        lines = path.read_text(errors='replace').splitlines()
        package = re.sub(r'^\d{6}_(.*)_[a-f0-9]{12}\.logcat\.log$', r'\1', path.name)
        if path.name == 'logcat.log':
            package = json.loads((path.parent/'manifest.json').read_text())['package_name']
        row = {'file': str(path.relative_to(logs)), 'sha256': sha(path), 'bytes': path.stat().st_size,
               'package': package,
               'sdk_anchors': sdk_anchors(lines)}
        # Alternate order to reduce cache/warmup bias; timings exclude file IO.
        elapsed = {'before': [], 'after': []}
        for repeat in range(repeats):
            for side in (('before', 'after') if repeat % 2 == 0 else ('after', 'before')):
                parser = before if side == 'before' else after
                assess = before_assess if side == 'before' else after_assess
                start = time.perf_counter()
                fields = parser.parse_autodetector_fields(lines)
                elapsed[side].append((time.perf_counter()-start)*1000)
                row[side] = snapshot(fields, assess)
        for side in timings:
            timings[side].append(statistics.median(elapsed[side]))
        row['changed'] = row['before'] != row['after']
        samples.append(row)
    labels_data = json.loads(labels.read_text()).get('samples', {}) if labels else {}
    unknown_labels = set(labels_data) - {s['file'] for s in samples}
    if unknown_labels:
        raise ValueError('人工标签存在未纳入本次数据集的文件')
    result = {
        'baseline_description': '本次修改前冻结的工作区代码；不是 Git 发布版本',
        'baseline_sha256': {p.name: sha(p) for p in baseline.glob('*.py')},
        'current_sha256': {name: sha(ROOT/name) for name in ('adb_pusher.py', 'automation_adaptation.py',
                                                         'max_preferences.py', 'tradplus_fields.py', 'recognition_rules.py', 'rule_evaluation.py')},
        'dataset_runs': len(samples), 'dataset_bytes': sum(s['bytes'] for s in samples),
        'distinct_packages': len({s['package'] for s in samples}),
        'changed_runs': sum(s['changed'] for s in samples),
        'coverage': {side: metrics(samples, side) for side in timings},
        'reviewed_accuracy': {side: reviewed_metrics(samples, labels_data, side) for side in timings},
        'parser_median_ms_per_run': {side: statistics.median(v) for side, v in timings.items()},
        'sdk_confirmed_display_ids_total': sum(sum(map(len, s['sdk_anchors']['displayed_units'].values())) for s in samples),
        'scope': '仅离线原始日志解析；不含设备 preferences 补查、APK 补查、网络和完整适配耗时',
        'samples': samples,
    }
    output.mkdir(parents=True, exist_ok=True)
    (output/'results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    table = []
    names = {'known_platform_runs':'已有明确聚合结论的运行', 'both_ad_formats_runs':'双格式 ID 齐全的运行',
             'typed_ad_units':'已提取的带类型 ID（按运行计）', 'candidate_only_runs':'新增规则候选待验证运行',
             'conflict_runs':'证据冲突运行', 'sdk_display_confirmed_ids_found':'独立 SDK 展示证据支持的已提取 ID',
             'max_provider_supported_runs':'原始 SDK MAX provider 支持的 MAX 结论运行',
             'unverified_extra_ids':'未被本次 SDK 展示证据验证的 ID（不能视作错误）'}
    for key, title in names.items():
        old, new = result['coverage']['before'][key], result['coverage']['after'][key]
        table.append(f'| {title} | {old} | {new} | {new-old:+} |')
    report = f'''# 聚合规则同输入对照评估

输入：{len(samples)} 次完整日志归档、{result['distinct_packages']} 个不同包名，{result['dataset_bytes']/1024/1024:.2f} MiB。指标按运行统计，同包多次运行不视作独立包体。每个文件、修改前代码及修改后代码均记录 SHA256。基线为本轮修改前的工作区代码，不是发布版本。逐运行数据见 results.json。

| 指标 | 修改前 | 修改后 | 变化 |
| --- | ---: | ---: | ---: |
{chr(10).join(table)}

结果变化：{result['changed_runs']} 次。仅日志解析耗时中位数（每文件 {repeats} 次、交替顺序、排除读文件）：修改前 {result['parser_median_ms_per_run']['before']:.2f} ms，修改后 {result['parser_median_ms_per_run']['after']:.2f} ms。不是完整适配速度。

本次人工标注运行数：{result['reviewed_accuracy']['after']['reviewed_runs']}。没有人工核验标签时不输出总体准确率。原始 AppLovin SDK provider 与展示事件为独立交叉核验线索，不能代替全部平台的人工真值。未展示的 ID 不自动算错，未出现广告日志也不代表白包。

MAX preferences 规则不能由纯日志评估；本对照未读取设备或同期原始 preferences，不验证 MAX 配置补查效果。合成测试命中不计入真实提升率。后续需要记录同一次适配的配置快照及人工复核结果，再做相同输入对照。

新增 TradPlus 专属字段命中后仍需核验主聚合；新增 MAX 配置 ID 仍需确认本轮生效并回放。候选数量单列，禁止当作适配成功数。完整适配效果还需统计人工确认的漏识别率、误判数、回放成功率与每包耗时，按平台分别比较。
'''
    (output/'REPORT.md').write_text(report)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--logs', type=Path, default=ROOT/'automation_logs')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--labels', type=Path, help='独立人工标签 JSON；samples 按日志相对路径索引')
    parser.add_argument('--repeats', type=int, default=3, choices=range(1, 6))
    args = parser.parse_args()
    result = evaluate(args.baseline, args.logs, args.output, args.labels, args.repeats)
    print(json.dumps({key: result[key] for key in ('dataset_runs', 'changed_runs', 'coverage',
                                                 'reviewed_accuracy', 'parser_median_ms_per_run')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
