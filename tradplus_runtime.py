"""Bounded TradPlus native show evidence, independent of requested ad formats.

Callers must supply the current detector's target-PID/launch-scoped lines.
A request/load_start or a publisher analytics label cannot establish format.
"""
from collections import defaultdict
from datetime import datetime
import re

from mediation_events import parse_mediation_event

UNIT = r'[A-Fa-f0-9]{32}'
ROW = re.compile(r'^(?P<time>(?:\d{4}-)?\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+'
                 r'(?P<pid>\d+)\s+(?P<tid>\d+)\s+[VDIWEF]\s+(?P<tag>\S+)\s*:\s*(?P<message>.*)$')
SHOW = re.compile(r'Show Ad Success\.\S+\s+(' + UNIT + r')(?!\w)(?:\s+\d+)?')
TYPE_TAGS = {
    'AdmobInterstitial': 'interstitial',
    'AdmobRewarded': 'rewarded',
    'AdmobRewardVideo': 'rewarded',
    'AdmobSplash': 'splash',
    'AdmobAppOpen': 'splash',
}
FIELDS = {'interstitial': '插屏聚合id', 'rewarded': '激励视频聚合id'}


def parse_tradplus_native_types(lines):
    """Pair unique native callbacks and shows within 1s on the same PID/TID.

    Ambiguous adjacent shows are deliberately left untyped. A fresh, complete
    replay session is only corroboration, never sufficient without the native
    SDK show and format callback. Numeric Load Start suffixes stay unclassified.
    """
    rows = []
    for line in lines:
        if len(line) > 128 * 1024:
            continue
        m = ROW.fullmatch(line.strip())
        if not m:
            continue
        r = m.groupdict()
        try:
            stamp = r['time']
            r['at'] = datetime.strptime(stamp if len(stamp) > 18 else '2000-' + stamp,
                                        '%Y-%m-%d %H:%M:%S.%f').timestamp()
        except ValueError:
            continue
        r['line'] = line
        rows.append(r)
        if len(rows) > 4096:
            return {'types': {}, 'rejected': {}, 'evidence': [], 'overflow': True}
    # The production caller scopes to one target PID. Refuse mixed ownership
    # rather than infer a platform/type from another process's native callback.
    if len({r['pid'] for r in rows}) != 1:
        return {'types': {}, 'rejected': {}, 'evidence': []}
    shows, callbacks = [], []
    rejected = defaultdict(set)
    proof = []
    sessions = {}
    requested = defaultdict(set)
    for r in rows:
        body, tag = r['message'], r['tag']
        if tag == 'TradPlusLog':
            m = SHOW.fullmatch(body.strip())
            if m:
                shows.append((r, m[1]))
            m = re.fullmatch(r'Show Action\.\s*(' + UNIT + r')\s+cache is not (interstitial|rewarded|reward video)', body.strip(), re.I)
            if m:
                rejected[m[1]].add('interstitial' if m[2].lower() == 'interstitial' else 'rewarded')
                proof.append(r['line'])
        kind = TYPE_TAGS.get(tag)
        if kind and re.fullmatch(r'onAdShowedFullScreenContent\s*:\s*', body):
            callbacks.append((r, kind))
        if tag == 'BaseAd' and re.fullmatch(r'adType:tradplus---OpenAd_onAdDisplayed\s*', body):
            callbacks.append((r, 'splash'))
        event = parse_mediation_event(r['line'])
        if not event or str(event.get('platform', '')).lower() != 'tradplus':
            continue
        unit, status = event.get('adUnitId', ''), event.get('status', '')
        if not re.fullmatch(UNIT, unit):
            continue
        message = str(event.get('errorMessage') or '').lower()
        if status == 'display_failed' and 'cache is not ' in message:
            if 'cache is not interstitial' in message:
                rejected[unit].add('interstitial')
            elif 'cache is not reward' in message:
                rejected[unit].add('rewarded')
            proof.append(r['line'])
        # Session IDs are required; different attempts/types cannot corroborate
        # each other. Preserve arrival order and reject duplicate start markers.
        sid = event.get('session_id', '')
        kind = {'interstitial': 'interstitial', 'reward': 'rewarded', 'rewarded': 'rewarded'}.get(event.get('adType'))
        if kind and status in {'load_start', 'display_start', 'display_success'}:
            requested[unit].add(kind)
        if not sid or not kind:
            continue
        key = (unit, kind, sid)
        if status == 'load_start':
            sessions[key] = [status]
        elif key in sessions:
            seq = sessions[key]
            expected = {'load_start': 'load_success', 'load_success': 'display_start', 'display_start': 'display_success'}
            if status == expected.get(seq[-1]):
                seq.append(status)
            elif status.endswith('failed'):
                sessions.pop(key, None)
    if len(shows) > 64 or len(callbacks) > 128:
        return {'types': {}, 'rejected': {}, 'evidence': [], 'overflow': True}
    types = defaultdict(set)
    for show, unit in shows:
        nearby = [(cb, kind) for cb, kind in callbacks
                  if cb['pid'] == show['pid'] and cb['tid'] == show['tid']
                  and abs(cb['at'] - show['at']) <= 1]
        kinds = {kind for _, kind in nearby}
        if len(kinds) != 1:
            continue
        # One format-only callback near two IDs is insufficient ownership.
        if any(len({u for other, u in shows if other['pid'] == cb['pid']
                    and other['tid'] == cb['tid'] and abs(other['at'] - cb['at']) <= 1}) != 1
               for cb, _ in nearby):
            continue
        kind = next(iter(kinds))
        types[unit].add(kind)
        proof.extend([show['line'], nearby[0][0]['line']])
    return {'types': dict(types), 'rejected': dict(rejected), 'requested': dict(requested),
            'verified_sessions': [(u, kind, sid) for (u, kind, sid), seq in sessions.items()
                                  if seq == ['load_start', 'load_success', 'display_start', 'display_success']],
            'evidence': list(dict.fromkeys(proof))[-16:]}


def supplement_tradplus_native_types(fields, lines):
    if fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict'):
        return fields
    verdict = str(fields.get('最终判断') or '').strip()
    confirmed = bool(re.match(r'^TradPlus(?:聚合|$)', verdict, re.I)) and not any(
        token in verdict for token in ('待确认', '待验证', '候选', '疑似', '推断'))
    if verdict and not confirmed and verdict not in {'未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}:
        return fields
    parsed = parse_tradplus_native_types(lines)
    if parsed.get('overflow'):
        fields['_tradplus_explicit_pending_validation'] = True
        fields['_tradplus_explicit_evidence'] = 'TradPlus原生类型证据超过有界解析上限，未自动确认，需复检'
        return fields
    kinds, rejected = parsed['types'], parsed['rejected']
    requested = parsed.get('requested', {})
    if not kinds and not rejected and not requested:
        return fields
    fields['_tradplus_runtime_verified_sessions'] = parsed.get('verified_sessions', [])
    fields['_tradplus_runtime_types'] = {u: sorted(v) for u, v in kinds.items()}
    fields['_tradplus_rejected_types'] = {u: sorted(v) for u, v in rejected.items()}
    splash = {u for u, v in kinds.items() if v == {'splash'}}
    fields['_tradplus_splash_ids'] = sorted(splash)
    conflicts = {u for u, v in kinds.items() if len(v) > 1 or v & rejected.get(u, set())}
    explicit = fields.get('_tradplus_explicit_candidates') or {}
    conflicts.update(u for kind, field in FIELDS.items() for u in explicit.get(field, [])
                     if u in kinds and kinds[u] != {kind})
    if conflicts:
        fields['_aggregation_evidence_conflict'] = 'TradPlus同一广告位的原生展示类型冲突，需人工核验'
    # An incorrectly configured format must not survive as a confirmed result.
    for kind, field in FIELDS.items():
        ids = re.split(r'[,，\s]+', str(fields.get(field) or '').strip())
        ids = [u for u in ids if u and u not in splash and u not in conflicts
               and kind not in rejected.get(u, set())
               and not (u in kinds and kinds[u] != {kind})
               and not (kind in requested.get(u, set()) and kinds.get(u) != {kind})]
        if field in fields:
            fields[field] = ', '.join(ids)
    unknown_ids = list(dict.fromkeys([u for u in fields.get('_tradplus_untyped_candidates', [])
                                     if u not in kinds] + [u for u in requested if u not in kinds]))
    if unknown_ids:
        fields['_tradplus_untyped_candidates'] = unknown_ids[:32]
    else:
        fields.pop('_tradplus_untyped_candidates', None)
    if not confirmed and kinds:
        fields['_tradplus_explicit_pending_validation'] = True
        fields['_tradplus_explicit_evidence'] = 'TradPlus原生格式与展示记录存在；主聚合尚未确认，保留候选'
    elif unknown_ids and not any(fields.get(f) for f in FIELDS.values()):
        fields['_tradplus_explicit_pending_validation'] = True
        fields['_tradplus_explicit_evidence'] = 'TradPlus广告位仅有请求类型或无类型记录，尚无可关联的原生格式展示证据'
    elif confirmed and splash and not unknown_ids and not explicit and not conflicts:
        fields.pop('_tradplus_explicit_pending_validation', None)
        fields['_tradplus_explicit_evidence'] = '已确认TradPlus开屏展示；不作为插屏或激励视频ID回填'
    if confirmed and not conflicts:
        for kind, field in FIELDS.items():
            ids = [u for u, types in kinds.items() if types == {kind} and kind not in rejected.get(u, set())]
            if ids:
                existing = [u for u in re.split(r'[,，\s]+', str(fields.get(field) or '').strip()) if u]
                fields[field] = ', '.join(dict.fromkeys(existing + ids))
                fields.setdefault('广告ID来源详情', {})[field] = {
                    'platform': 'tradplus', 'source': 'native format callback + unique same-process/thread show success',
                    'confidence': '原生展示已确认；工具当前回放另行验证'}
                fields['广告ID识别来源'] = 'tradplus_native_show'
                fields['广告ID识别置信度'] = '高'
        if any(fields.get(f) for f in FIELDS.values()):
            explicit = fields.get('_tradplus_explicit_candidates') or {}
            unresolved = any(u not in kinds or kinds[u] != {kind}
                             for kind, field in FIELDS.items() for u in explicit.get(field, []))
            if not unresolved:
                fields.pop('_tradplus_explicit_pending_validation', None)
                fields['_tradplus_explicit_evidence'] = 'TradPlus原生广告格式回调与同进程、同线程、唯一广告位展示成功记录已关联'
    evidence = parsed['evidence']
    fields['_tradplus_native_evidence'] = evidence
    if evidence:
        fields['完整日志'] = str(fields.get('完整日志') or '') + '\n' + '\n'.join(evidence)
    return fields
