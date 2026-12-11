"""Same-run display handoff eligibility; no I/O and no relaxed replay rules."""
import hashlib
import json
import re
import time
from datetime import datetime

from automation_adaptation import (build_backend_submission_payload, detection_field_issue,
    is_inferred_aggregation_result, is_inferred_max_aggregation_result, validate_backend_fields)
from chain_acceptance import RECEIPT_FIELDS, read_local_receipt

_ROW = re.compile(r'^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+\s+(\d+)\s+\d+\s+([VDIWEF])\s+(\S+)\s*:\s*(.*)$')


def current_process_crashed(lines, package, pid):
    """Cheap refusal guard; full crash classification stays in runtime checks.

    Never rescan an entire SDK JSON/stack with the historical rule engine just
    to decide whether it is safe to reuse a display. Tombstone ownership must
    include both the exact target package and the target PID.
    """
    tombstone_target = False
    tombstone_pid = False
    for line in lines:
        if len(line) > 128 * 1024:
            continue
        row = _ROW.match(line)
        if not row:
            continue
        actual, level, tag, body = row.groups()
        if actual == str(pid):
            if tag == 'AndroidRuntime' and body.startswith('FATAL EXCEPTION'):
                return True
            if tag in {'libc', 'CRASH'} and re.match(r'(?:Fatal signal|signal (?:6|11)\b)', body):
                return True
            if level == 'F' and 'JNI DETECTED ERROR' in body:
                return True
        if tag == 'DEBUG':
            if body.startswith('Cmdline:'):
                tombstone_target = body.partition(':')[2].strip() == package
                tombstone_pid = False
            elif '>>>' in body:
                tombstone_target = '>>> '+package+' <<<' in body
                tombstone_pid = bool(re.match(r'pid:\s*'+re.escape(str(pid))+r'\b', body))
            elif tombstone_target and tombstone_pid and re.match(r'signal (?:6|11)\b', body):
                return True
    return False


def handoff_identity(fields, package):
    """Only resolved parameters or the existing AF-empty trial may qualify."""
    issue = detection_field_issue(fields)
    if (not fields.get('ok', True) or not fields.get('_autodetector_report_complete')
            or fields.get('_device_supplements_deferred')
            or fields.get('_runtime_code') or fields.get('_detection_environment_review')
            or fields.get('_foreground_review_required') or fields.get('_network_blocking_dialog')
            or fields.get('_detector_package') != package or not fields.get('_detector_pid')
            or is_inferred_aggregation_result(fields) or is_inferred_max_aggregation_result(fields)
            or issue and issue[0] != 'AF_KEY_EMPTY'
            or validate_backend_fields(fields, package, allow_missing_af_key=bool(issue))):
        return None
    # Use exactly the backend field mapping, rather than storing Keys in a
    # diagnostic receipt or trusting a high-confidence platform label.
    payload = build_backend_submission_payload(dict(fields), package)
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


def unchanged_backend_receipt(path, *, fields, package, endpoint, not_before):
    """Confirm that this run's verified write kept the persisted configuration."""
    if not path:
        return False
    receipt = read_local_receipt(path) or {}
    if (receipt.get('verified') is not True or receipt.get('package_name') != package
            or receipt.get('endpoint') != endpoint):
        return False
    try:
        created = datetime.fromisoformat(receipt.get('created_at'))
        if created.utcoffset() is None or not not_before <= created.timestamp() <= time.time():
            return False
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    rows = [receipt.get(key) for key in ('before', 'submitted', 'after')]
    if any(not isinstance(row, dict) or row.get('package_name') != package
           or any(key not in row for key in RECEIPT_FIELDS) for row in rows):
        return False

    def value(row, key):
        return '' if row[key] is None else str(row[key]).strip()

    before, submitted, after = rows
    if any(value(before, key) != value(submitted, key) or value(submitted, key) != value(after, key)
           for key in RECEIPT_FIELDS):
        return False
    expected = build_backend_submission_payload(dict(fields), package)
    return all(value(submitted, key) == value(expected, key) for key in RECEIPT_FIELDS
               if key not in {'ps', 'block_ps', 'activity_guide_page'})
