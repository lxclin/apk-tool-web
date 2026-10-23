"""Strict top-level SDK event JSON, shared by replay and runtime ID parsing."""
import json
import re
from ad_unit_validation import normalize_ad_unit_id

EVENT_TAG = 'ZGSDK.mediationEvent:'


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate event key')
        result[key] = value
    return result


def parse_mediation_event(line):
    if EVENT_TAG not in line or any(tag in line for tag in ('ZGSDK.Auto', 'ZGSDK.mDetector')):
        return None
    # Require the real log tag, not a tag mentioned inside another JSON body.
    prefix, payload = line.split(EVENT_TAG, 1)
    if any(char in prefix for char in ('{', '"')):
        return None
    match = re.fullmatch(r'\s*(?:(?:[A-Za-z_]+\s*[:,]?\s+)?extra\s*=\s*)?(\{.*\})\s*', payload)
    if not match or len(match[1]) > 128*1024:
        return None
    try:
        event = json.loads(match[1], object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(event, dict):
        return None
    for key in ('status', 'platform', 'adType', 'adUnitId', 'session_id'):
        if key in event and not isinstance(event[key], str):
            return None
    if 'adUnitId' in event and event['adUnitId']:
        unit = normalize_ad_unit_id(event['adUnitId'])
        if not unit:
            return None
        event['adUnitId'] = unit
    return event
