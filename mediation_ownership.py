"""Resolve a mediation parent from host callbacks, never SDK presence alone."""
import re

from host_admob_evidence import OWNER, UNIT
from recognition_rules import AUTODETECTOR_ROUND_START

PROVIDER = re.compile(
    r'^(?:INTERNAL:\s*)?(?:[\w.$]+:)?setMediationType\(mediationType:([\w.-]+)\)\s*$', re.I)
READY = re.compile(
    r'^ADMOB\s+Adapter\s+com\.google\.ads\.mediation\.ironsource\.IronSourceMediationAdapter\s+is Ready\s*$')
COMPLETE = re.compile(
    r'^GoogleMobileAds\.Android\.MobileAdsClient:onInitializationComplete\(AndroidJavaObject\)\s*$')
DEDICATED = re.compile(
    r'^API:.*\bLevelPlay(?:Interstitial|Rewarded)Ad(?:\.(?:loadAd|showAd)\s*\(|\s+<init>.*adUnitId\s*:)', re.I)
ALLOWED = {'admob', 'ironsource', 'levelplay'}
RECONCILABLE_CONFLICTS = {
    '同一轮检测输出了不同聚合平台，需复检确认',
    '最终判断为 IronSource，但存在 LevelPlay 专属运行接口证据',
    '发现 Demand Only 或外部聚合初始化关系，需确认 IronSource/LevelPlay 是否仅为广告源',
}


def reconcile_admob_parent(fields, lines, pid):
    """Require same-round/PID provider + host adapter + host init callbacks.

    Native provider text alone only blocks unsafe family auto-submission. A
    completed package footer and a bounded callback chain establish AdMob as
    parent. Dedicated LevelPlay unit APIs or other verdicts retain a conflict.
    Typed IDs must come from that process's latest complete detector report,
    with one consistent AdMob App ID/publisher. No device I/O or replay result.
    """
    verdict = str(fields.get('最终判断') or '')
    if not any(x in verdict.casefold() for x in ('levelplay', 'ironsource')):
        return fields
    if not pid or not fields.get('_autodetector_report_complete'):
        return fields
    start = next((i for i in range(len(lines)-1, -1, -1)
                  if AUTODETECTOR_ROUND_START.search(lines[i])), 0)
    lines = lines[start:]
    rows = [(r, line) for line in lines if (r := OWNER.match(str(line))) and r[5] == str(pid)]
    owners = {m[1] for r, _ in rows if (m := re.fullmatch(
        r'ZGSDK\.AutoDetector:\s*包名:\s*([\w]+(?:\.[\w]+)+)\s*', r[7]))}
    if len(owners) != 1 or fields.get('_detector_package') not in owners:
        return fields
    providers, ready, complete = [], [], []
    dedicated = []
    for row, line in rows:
        at = (int(row[1])*3600+int(row[2])*60+int(row[3])+int(row[4])/1000)
        tag = row[6].strip()
        if tag == 'LevelPlaySDK':
            match = PROVIDER.fullmatch(row[7])
            if match:
                providers.append((at, match[1].casefold(), line))
            if DEDICATED.match(row[7]):
                dedicated.append(line)
        # Unity host stack frames are distinct from injected SDK/quoted logs.
        if tag == 'Unity' and READY.fullmatch(row[7]):
            ready.append((at, line))
        if tag == 'Unity' and COMPLETE.fullmatch(row[7]):
            complete.append((at, line))
    admob = [p for p in providers if p[1].startswith('admob')]
    if not admob:
        return fields
    evidence = [p[2] for p in admob[-2:]]
    reason = 'LevelPlay 标记由 AdMob 接入，但应用初始化回调链未完整确认'
    history = set(fields.get('聚合判定历史') or [])
    chain = next(((p[2], r[1], c[1]) for p in reversed(admob)
                  for r in ready for c in complete
                  if 0 <= r[0]-p[0] <= 30 and 0 <= c[0]-p[0] <= 30), None)
    prior_conflict = fields.get('_aggregation_evidence_conflict')
    if (dedicated or history - ALLOWED or any(not p[1].startswith('admob') for p in providers)
            or prior_conflict and prior_conflict not in RECONCILABLE_CONFLICTS):
        reason = 'AdMob 广告源关系与其他主聚合/LevelPlay 专属广告位调用冲突，需核对'
    elif chain:
        evidence = list(dict.fromkeys(chain))
        # Read only the last report in the owning process. Do not re-use IDs
        # from a foreign PID, a previous verdict, or an SDK sibling section.
        reports = [i for i, (r, _) in enumerate(rows) if re.match(
            r'ZGSDK\.AutoDetector:\s*最终判断:', r[7])]
        section, ids, app_ids = '', {'rewarded': [], 'interstitial': []}, set()
        for row, _ in rows[(reports[-1] if reports else len(rows)):]:
            if not row[7].startswith('ZGSDK.AutoDetector:'):
                continue
            body = row[7].split(':', 1)[1].strip().replace('：', ':')
            sdk = re.fullmatch(r'([A-Za-z][A-Za-z0-9 ]*):', body)
            if sdk:
                section = sdk[1].casefold()
            app_ids.update(re.findall(r'AdMob应用ID=(ca-app-pub-\d{16}~\d{10})', body))
            for label, kind in (('插屏聚合id:', 'interstitial'), ('激励视频聚合id:', 'rewarded')):
                if section == 'admob' and body.startswith(label):
                    raw = body[len(label):].strip().strip('[]')
                    if raw not in ('', '未找到'):
                        ids[kind].extend(re.split(r'[,，\s]+', raw))
        values = ids['interstitial']+ids['rewarded']
        valid_ids = (len(app_ids) == 1 and all(re.fullmatch(UNIT, x) for x in values)
                     and all(x.split('/')[0] == next(iter(app_ids)).split('~')[0] for x in values)
                     and not set(ids['interstitial']) & set(ids['rewarded']))
        if values and not valid_ids:
            reason = 'AdMob 主聚合关系已发现，但广告位格式、类型或应用归属冲突，禁止混填'
        else:
            fields.setdefault('_raw_aggregation_verdict', verdict)
            fields.update(最终判断='AdMob聚合（应用初始化及广告源归属确认）',
                          _aggregation_platform_corrected='family_to_admob_parent',
                          插屏聚合id=', '.join(dict.fromkeys(ids['interstitial'])),
                          激励视频聚合id=', '.join(dict.fromkeys(ids['rewarded'])))
            fields.pop('_aggregation_evidence_conflict', None)
            fields['广告ID识别来源'] = 'admob_parent_owned_detector_report'
            fields['广告ID识别置信度'] = '类型与归属已核对；不代表回放成功'
            reason = ''
    fields['_mediation_parent_evidence'] = {
        'parent': 'admob', 'child': 'levelplay', 'pid': str(pid),
        'package': next(iter(owners)), 'confirmed': not reason,
        'evidence': evidence, 'reason': reason}
    if reason:
        fields['_aggregation_evidence_conflict'] = reason
    fields['完整日志'] = '\n'.join(dict.fromkeys([*str(fields.get('完整日志') or '').splitlines(), *evidence]))
    return fields
