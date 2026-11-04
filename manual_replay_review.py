"""Resolve a manual ADB replay against its latest recorded task, never by name alone."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import re
import time

from ad_replay import ReplayExpectation
from automation_adaptation import (is_inferred_aggregation_result,
    is_inferred_max_aggregation_result, applovin_key_gate_issue)


def current_task_context(store, package, appid, *, now=None):
    """A newer non-replay outcome or changed AppID invalidates the old target."""
    if (not re.fullmatch(r'[\w]+(?:\.[\w]+)+', package) or not appid):
        return None
    now = time.time() if now is None else now
    day = datetime.fromtimestamp(now)
    rows = []
    for offset in (0, 1):
        folder = Path(store.directory) / (day - timedelta(days=offset)).strftime('%Y-%m-%d')
        paths = sorted(folder.glob(f'*_{package}_*.json'), reverse=True)
        for path in paths[:128]:
            try:
                if path.stat().st_size > 8 * 1024 * 1024:
                    return None
                report = store.load(str(path))
                if not report or report.get('package_name') != package:
                    continue
                # An optional snapshot miss is diagnostic, not a new business
                # failure. It must not prevent retrying the original task.
                if (report.get('mode') == 'manual_replay_check'
                        and report.get('result_code') == 'CURRENT_REPLAY_NOT_VERIFIED'):
                    continue
                stamp = datetime.fromisoformat(report['updated_at']).timestamp()
                rows.append((stamp, str(path), report))
            except (OSError, KeyError, TypeError, ValueError):
                return None
    if not rows:
        return None
    stamp, path, report = max(rows, key=lambda row: (row[0], row[1]))
    # Second-resolution report timestamps can tie. Never choose an arbitrary
    # older success over a newer blacklist/task change in the same second.
    identity = lambda r: (r.get('appid'), r.get('task_gid'), r.get('status'),
                          r.get('result_code'), r.get('fields'))
    if any(at == stamp and identity(other) != identity(report) for at, _, other in rows):
        return None
    if (not now-48*3600 <= stamp <= now+5 or report.get('appid') != appid
            or report.get('status') not in {'success', 'failed', 'needs_review', 'deferred_retry'}
            or not report.get('finished_at')
            or not str(report.get('result_code', '')).startswith(
                ('REPLAY_', 'AD_REPLAY_', 'AGGREGATION_REPLAY_', 'SDK_'))):
        return None
    fields = deepcopy(report.get('fields') or {})
    if (not isinstance(fields, dict) or fields.get('_runtime_code')
            or fields.get('_aggregation_evidence_conflict')
            or is_inferred_aggregation_result(fields) or is_inferred_max_aggregation_result(fields)
            or applovin_key_gate_issue(fields)):
        return None
    verdict = str(fields.get('最终判断') or '')
    if (not re.match(r'^(?:max|applovin|topon|anythink|tradplus|admob|levelplay|ironsource|fyber)\s*聚合', verdict, re.I)
            or any(word in verdict for word in ('候选', '推断', '待确认', '待验证'))):
        return None
    expectation = ReplayExpectation.from_values(fields.get('插屏聚合id'),
        fields.get('激励视频聚合id'), fields.get('最终判断'))
    if not expectation.required_types or not expectation.platform_log_token:
        return None
    try:
        lower = datetime.fromisoformat(report['finished_at']).timestamp()
    except (TypeError, ValueError):
        return None
    return {'path': path, 'package': package, 'appid': appid,
        'task_gid': str(report.get('task_gid') or ''), 'fields': fields,
        'not_before': lower, 'updated_at': report['updated_at'],
        'expectation': expectation}


def display_check_message(result):
    if not result or not result.get('ok'):
        return '本次未确认近期真实展示；原任务结果未更改'
    formats = [label for kind, label in (('interstitial', '插屏'), ('rewarded', '激励'))
               if (result.get(kind) or {}).get('displayed')]
    return '当前日志已确认' + '、'.join(formats) + '展示成功；点击“核验并同步回放结果”更新任务'
