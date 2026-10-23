"""Human-readable review notes; no business rejection or replay verdict."""
import re

REVIEW_NOTE_CODES = frozenset({
    'MANUAL_CHECK_REQUIRED', 'AGGREGATION_RESULT_INCOMPLETE', 'AGGREGATION_TYPE_EMPTY', 'AD_IDS_EMPTY',
    'REPLAY_NOT_TRIGGERED','REPLAY_UNVERIFIED','INFERRED_REPLAY_UNVERIFIED',
    'MAX_INFERRED_REPLAY_UNVERIFIED','REPLAY_ENVIRONMENT_REVIEW',
})


def format_manual_review_note(code, text):
    body=str(text or '').strip()
    if code not in REVIEW_NOTE_CODES:
        return body
    if code in {'AGGREGATION_TYPE_EMPTY', 'AD_IDS_EMPTY'} and re.search(r'暂不适配|跳过适配', body):
        return body
    first=next((l.strip() for l in body.splitlines() if l.strip() and not l.startswith('【')), '')
    if re.search(r'待人工(?:验证|检查|确认)',first):
        return body
    if code=='AGGREGATION_TYPE_EMPTY':
        phenomenon='聚合类型未识别'
        check='进入应用确认实际聚合平台，并检查广告ID'
    elif code=='AD_IDS_EMPTY':
        phenomenon='插屏及激励视频广告ID均未识别'
        check='触发广告后核对对应广告ID和广告类型'
    elif code=='AGGREGATION_RESULT_INCOMPLETE':
        if re.search(r'聚合(?:平台)?(?:证据|结果|判断)?冲突',first):
            phenomenon='聚合平台证据冲突'
            check='核对本轮实际初始化平台及广告位归属'
        elif re.search(r'检测判断[：:]\s*(?:未检测到主要聚合平台|未识别|为空)',body):
            phenomenon='聚合类型和广告ID未识别'
            check='进入应用确认广告入口，检查实际广告平台及广告ID'
        elif '广告位' in body or '广告 ID' in body:
            phenomenon='聚合参数不完整，广告位或广告类型未确认'
            check='核实广告位属于插屏、激励还是其他格式，再验证回放'
        else:
            phenomenon='聚合参数识别不完整'
            check='核对实际聚合类型与广告ID后重新验证'
    elif code=='REPLAY_NOT_TRIGGERED':
        phenomenon='未观察到目标广告请求'
        check='进入广告入口触发广告后检查加载和展示'
    elif code in {'INFERRED_REPLAY_UNVERIFIED','MAX_INFERRED_REPLAY_UNVERIFIED'}:
        phenomenon='聚合类型仍为推断结果，回放未验证通过'
        check='确认实际主聚合、广告ID及真实展示回调'
    elif code=='REPLAY_ENVIRONMENT_REVIEW':
        phenomenon='回放环境异常，尚未完成验证'
        check='核对具体错误及设备环境后重新验证'
    elif code=='REPLAY_UNVERIFIED':
        phenomenon='广告回放未确认真实展示'
        check='检查广告加载失败原因，并确认能否实际展示'
    else:
        phenomenon='检测结果尚未确认'
        check='根据以下现象检查应用和日志'
    return f'{phenomenon}，待人工验证\n人工检查：{check}。'+ ('\n\n原始现象与证据：\n'+body if body else '')
