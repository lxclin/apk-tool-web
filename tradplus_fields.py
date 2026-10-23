"""Explicit publisher fields, distinct from ad-source IDs and frequency hashes."""
import re


def supplement_tradplus_untyped(fields, lines):
    """Native TradPlus lifecycle IDs have no trustworthy format by themselves."""
    ids = []
    for line in lines:
        match = re.search(r'\b[VDIWEF]\s+TradPlusLog\s*:\s*(?:AutoLoad close\. unitId ==\s*|IsReady Action\.\s*|Load Start\.)([A-Fa-f0-9]{32})(?![\w])', line)
        if match and match[1] not in ids:
            ids.append(match[1])
        if len(ids) > 32:
            return fields
    if not ids:
        return fields
    fields['_tradplus_untyped_candidates'] = ids
    verdict = str(fields.get('最终判断') or '').strip()
    unknown = verdict in {'', '未检测到主要聚合平台', '未检测到聚合平台', '未发现主要聚合平台', '未识别出聚合类型'}
    if unknown or ('tradplus' in verdict.casefold() and not any(fields.get(k) for k in ('插屏聚合id', '激励视频聚合id'))):
        fields['_tradplus_explicit_pending_validation'] = True
        fields['_tradplus_explicit_evidence'] = 'TradPlus 原生日志 unitId 候选；尚未确认插屏或激励类型，不自动回填'
    return fields


def _supplement_tradplus_explicit_fields(fields, lines):
    if fields.get('_runtime_code') or fields.get('_aggregation_evidence_conflict'):return fields
    fields = supplement_tradplus_untyped(fields, lines)
    candidates={'插屏聚合id':[], '激励视频聚合id':[]}
    proofs=[]
    for line in lines:
        if any(s in line for s in ('ZGSDK.AutoMediaDetect','ZGSDK.mDetector')):continue
        for key,field in (('tpBountySlotId','激励视频聚合id'),('tpInterludeSlotId','插屏聚合id')):
            if key not in line:continue
            matches=re.findall(r'\b'+key+r'"?\s*[:=]\s*"?([a-fA-F0-9]{32})(?![A-Za-z0-9_])',line)
            for unit in matches:
                if unit not in candidates[field]:candidates[field].append(unit)
                if len(candidates[field]) > 32:return fields
                if key not in proofs:proofs.append(key)
    if not any(candidates.values()):return fields
    if any(len(v)>32 for v in candidates.values()):return fields
    if set(candidates['插屏聚合id']) & set(candidates['激励视频聚合id']):
        fields['_aggregation_evidence_conflict']='TradPlus 明确字段中同一广告位类型冲突'
        return fields
    fields['_tradplus_explicit_candidates']=candidates
    verdict=str(fields.get('最终判断') or '').strip()
    unknown=verdict in {'','未检测到主要聚合平台','未检测到聚合平台','未发现主要聚合平台','未识别出聚合类型'}
    if not unknown and 'tradplus' not in verdict.casefold():return fields
    if not unknown and all(fields.get(k) for k in candidates):return fields
    fields['_tradplus_explicit_pending_validation']=True
    fields['_tradplus_explicit_evidence']='、'.join(proofs)+'；广告位专属字段候选，主聚合及实际生效状态待验证'
    if not unknown:
        for field,ids in candidates.items():
            if ids and not fields.get(field):
                fields[field]=', '.join(ids)
                fields.setdefault('广告ID来源详情',{})[field]={'platform':'tradplus','source':'explicit tp slot field','confidence':'字段候选，待回放验证'}
        fields['广告ID识别来源']='tradplus_explicit_fields'
        fields['广告ID识别置信度']='中'
    return fields


def supplement_tradplus_fields(fields, lines):
    from tradplus_runtime import supplement_tradplus_native_types
    fields = _supplement_tradplus_explicit_fields(fields, lines)
    return supplement_tradplus_native_types(fields, lines)
