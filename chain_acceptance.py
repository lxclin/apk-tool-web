"""Read-only consistency checks of saved outcomes and backend receipts.

Consistent saved records are not an independent verification of ad display.
Missing historical evidence stays unknown; this module never changes verdicts.
"""
from collections import Counter
from datetime import datetime, timedelta
import json
from pathlib import Path

from af_key_validation import value_check

SUCCESS = {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}
ORDINARY_FAILURE = {'AD_REPLAY_FAILED', 'REPLAY_TIMEOUT', 'REPLAY_NOT_TRIGGERED',
                    'REPLAY_UNVERIFIED', 'REPLAY_ID_CANDIDATES_EXHAUSTED'}
FORMATS = ('interstitial', 'rewarded')
RECEIPT_FIELDS = ('package_name', 'aggr_platform', 'attribution_platform',
                  'aggr_chaping_id', 'aggr_jilishipin_id', 'af_key',
                  'manual_applovin_sdk_key', 'activity_main_page',
                  'activity_guide_page', 'ps', 'block_ps')


def _dict(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return '' if value is None else str(value).strip()


def _time(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def read_local_receipt(path, *, root=None):
    """Only read bounded JSON files within this installation's receipt folder."""
    root = Path(root) if root is not None else Path(__file__).parent / 'backend_submission_history'
    try:
        candidate = Path(path).resolve()
        if not candidate.is_relative_to(root.resolve()) or candidate.suffix != '.json':
            return None
        if candidate.stat().st_size > 1024 * 1024:
            return None
        with candidate.open(encoding='utf-8') as handle:
            return _dict(json.load(handle)) or None
    except (OSError, ValueError, TypeError, UnicodeError, RuntimeError):
        return None


def _check(status, *issues):
    return {'status': status, 'issues': list(issues)}


def _replay_check(report, events):
    if report.get('status') == 'running':
        return _check('pending')
    attempts = [(i, _dict(_dict(e.get('data')).get('details')))
                for i, e in enumerate(events) if e.get('stage') == 'replay_attempt']
    code = report.get('result_code')
    claims_success = report.get('status') == 'success' and code in SUCCESS
    if not claims_success and code not in ORDINARY_FAILURE:
        return _check('not_applicable')
    if not attempts:
        return _check('unknown')
    last_index, last = attempts[-1]
    # A new unfinished replay cannot borrow a previous round's terminal result.
    if any(e.get('stage') == 'replay_started' for e in events[last_index + 1:]):
        return _check('unknown')
    rotations = [_dict(_dict(e.get('data')).get('details')) for e in events[last_index + 1:]
                 if e.get('stage') == 'replay_rotation_finished']
    terminal = rotations[-1].get('code') if rotations else last.get('code')
    if not terminal:
        return _check('unknown')
    if claims_success and terminal and terminal not in SUCCESS:
        return _check('issue', {'code': 'REPLAY_RESULT_CONTRADICTION'})
    if last.get('platform'):
        # A platform trial uses a fresh backend configuration and process.
        # The winner cannot borrow formats or displays from the earlier trial.
        attempts = [(index, row) for index, row in attempts if row.get('platform') == last['platform']]
    required, displayed, known = set(), set(), set()
    for _, attempt in attempts:
        for kind in FORMATS:
            state = _dict(attempt.get(kind))
            if state.get('required') is True:
                required.add(kind)
                if type(state.get('displayed')) is bool:
                    known.add(kind)
                if state.get('displayed') is True and attempt.get('code') in SUCCESS | ORDINARY_FAILURE:
                    displayed.add(kind)
    if not claims_success:
        if terminal in SUCCESS and displayed:
            return _check('issue', {'code': 'REPLAY_RESULT_CONTRADICTION'})
        return _check('consistent')
    if code == 'AGGREGATION_REPLAY_PARTIAL_SUCCESS' and displayed:
        return _check('consistent')
    if not required or required - known:
        return _check('unknown')
    if not displayed or (code == 'AGGREGATION_REPLAY_SUCCESS' and required - displayed):
        return _check('issue', {'code': 'REPLAY_SUCCESS_WITHOUT_DISPLAY_RECORD'})
    return _check('consistent')


def _receipt_check(report, event, receipt):
    package = report.get('package_name')
    submitted, after = _dict(receipt.get('submitted')), _dict(receipt.get('after'))
    identity_rows = (receipt, submitted, after)
    if any(row.get('package_name') and row['package_name'] != package for row in identity_rows):
        return _check('issue', {'code': 'BACKEND_RECEIPT_PACKAGE_MISMATCH'})
    if not package or any(not row.get('package_name') for row in identity_rows):
        return _check('unknown')
    start, created = _time(report.get('started_at')), _time(receipt.get('created_at'))
    end = _time(event.get('at')) or _time(report.get('finished_at'))
    if not all((start, created, end)):
        return _check('unknown')
    # Report event timestamps are truncated to seconds; journal timestamps retain
    # microseconds. Compare against the full represented second, not its start.
    if not start <= created < end + timedelta(seconds=1):
        return _check('issue', {'code': 'BACKEND_RECEIPT_OUTSIDE_ATTEMPT'})
    if receipt.get('verified') is not True:
        return _check('issue', {'code': 'BACKEND_RECEIPT_NOT_VERIFIED'})
    issues = []
    mismatches = [key for key in RECEIPT_FIELDS if key in submitted and key in after
                  and _text(submitted[key]) != _text(after[key])]
    if mismatches:
        issues.append({'code': 'BACKEND_READBACK_MISMATCH', 'fields': mismatches})
    key, reason = value_check(submitted.get('af_key'))
    if reason and reason != 'missing':
        issues.append({'code': 'BACKEND_AF_KEY_INVALID', 'fields': ['af_key']})
    diagnostic = _dict(_dict(event.get('data')).get('diagnostic'))
    assessment = _dict(diagnostic.get('af_key_check'))
    if key and assessment.get('status') in {'candidate', 'conflict', 'invalid', 'missing'}:
        issues.append({'code': 'BACKEND_AF_KEY_UNTRUSTED', 'fields': ['af_key']})
    # Multiple candidates intentionally submit only one ID. Check loss, not count equality.
    for count, field in (('interstitial_count', 'aggr_chaping_id'),
                         ('rewarded_count', 'aggr_jilishipin_id')):
        if isinstance(diagnostic.get(count), int) and diagnostic[count] > 0 and field in submitted and not _text(submitted[field]):
            issues.append({'code': 'BACKEND_AD_ID_MISSING', 'fields': [field]})
    if issues:
        return _check('issue', *issues)
    if key and assessment.get('status') != 'verified':
        return _check('unknown')
    if any(key not in submitted or key not in after for key in RECEIPT_FIELDS):
        return _check('unknown')
    return _check('consistent')


def audit_report(report, *, receipt_loader=read_local_receipt):
    """Return codes/counts only; never emit SDK keys, IDs, notes or raw receipts."""
    events = [e for e in report.get('events') or [] if isinstance(e, dict)]
    submissions = [e for e in events if e.get('stage') == 'backend_submitted'
                   and _dict(e.get('data')).get('status') == 'success']
    checks = []
    for event in submissions:
        path = _dict(_dict(event.get('data')).get('details')).get('snapshot_path')
        try:
            receipt = _dict(receipt_loader(path)) if path else {}
        except (OSError, ValueError, TypeError):
            receipt = {}
        checks.append(_receipt_check(report, event, receipt) if receipt else _check('unknown'))
    if report.get('status') == 'running':
        backend = _check('pending')
    elif checks:
        status = ('issue' if any(c['status'] == 'issue' for c in checks) else
                  'unknown' if any(c['status'] == 'unknown' for c in checks) else 'consistent')
        backend = _check(status, *(issue for c in checks for issue in c['issues']))
    else:
        backend = _check('unknown' if report.get('mode') == 'batch' and report.get('result_code') in SUCCESS
                         else 'not_applicable')
    return {'package_name': report.get('package_name', ''), 'report_path': report.get('_report_path', ''),
            'loaded_rules_version': report.get('loaded_rules_version') or 'unknown',
            'mode': report.get('mode') or 'unknown',
            'replay': _replay_check(report, events), 'backend': backend}


def summarize_chains(reports, *, receipt_loader=read_local_receipt):
    audits = [audit_report(r, receipt_loader=receipt_loader) for r in reports]
    counts = {name: dict(Counter(row[name]['status'] for row in audits)) for name in ('replay', 'backend')}
    versions = {}
    for row in audits:
        identity = (row['loaded_rules_version'], row['mode'])
        group = versions.setdefault(identity, {'attempts': 0, 'replay': Counter(), 'backend': Counter()})
        group['attempts'] += 1
        for name in ('replay', 'backend'):
            group[name][row[name]['status']] += 1
    grouped = [{'loaded_rules_version': v, 'mode': m, 'attempts': g['attempts'],
                **{name: dict(g[name]) for name in ('replay', 'backend')}}
               for (v, m), g in sorted(versions.items())]
    return {'counts': counts, 'reports': audits, 'versions': grouped,
            'note': '仅核对本次保存的展示记录与提交回执一致性；证据不足不当作失败，一致不等于独立实机复验通过。'}
