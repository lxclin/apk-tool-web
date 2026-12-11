"""Durable Asana delivery for an already verified, immutable replay result.

The sidecar is not an execution report. Retrying it never touches a device,
replays an ad, resubmits parameters or rewrites the finished business result.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from manual_replay_review import current_task_context

_LOCK = threading.RLock()
SUCCESS_CODES = {'AGGREGATION_REPLAY_SUCCESS', 'AGGREGATION_REPLAY_PARTIAL_SUCCESS'}


def replay_status_text(result, sync_status='pending'):
    labels = []
    for kind, label in (('interstitial', '插屏'), ('rewarded', '激励')):
        state = result.get(kind) or {}
        if state.get('displayed'):
            labels.append(label + '已展示')
        elif state.get('required'):
            labels.append(label + '未确认展示')
    delivery = {'pending': 'Asana待同步', 'synced': 'Asana已同步',
                'failed': 'Asana同步失败，可重试同步', 'no_task': '未关联Asana任务',
                'local_failed': '同步记录保存失败', 'stale': '任务已变化，本次未同步'}
    if sync_status == 'local_failed':
        return '、'.join(labels or ['回放已确认']) + '｜本地记录或同步记录保存未完成，请检查存储'
    return '、'.join(labels or ['回放已确认']) + '｜本地已保存｜' + delivery.get(sync_status, 'Asana待同步')


def replay_failure_text(result):
    reasons = {'SDK_INITIALIZATION_NOT_READY': 'LevelPlay初始化未完成（625）',
               'REPLAY_MEDIATION_UNAVAILABLE': '插件未创建聚合调用对象（adMediation=null）',
               'REPLAY_NOT_TRIGGERED': '未观察到目标广告请求',
               'REPLAY_CANCELLED': '回放已停止'}
    reason = reasons.get(result.get('code'))
    if not reason:
        states = [result.get(k) or {} for k in ('interstitial', 'rewarded')]
        no_fill = any(s.get('last_failure_reason') == 'No fill.' or
                      any('No Fill' in str(e) for e in s.get('errors', [])) for s in states)
        reason = '本次广告请求无填充（No fill）' if no_fill else str(result.get('message') or '未确认真实展示')[:240]
    return '回放未确认成功｜' + reason


def _fingerprint(report):
    body = {k: report.get(k) for k in ('report_id', 'package_name', 'task_gid', 'appid',
             'status', 'result_code', 'finished_at', 'fields')}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _write(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.replay-sync-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def queue_replay_sync(store, report_path, code, text, result):
    """Only a saved success and an actually displayed format can create a job."""
    report = store.load(report_path)
    if (not report or report.get('status') != 'success'
            or report.get('result_code') != code or code not in SUCCESS_CODES
            or not report.get('finished_at') or not result.get('ok')
            or not any((result.get(k) or {}).get('displayed') for k in ('interstitial', 'rewarded'))):
        raise ValueError('本地成功记录未确认，不能保存同步任务')
    job = {'report_path': str(report_path), 'package': report['package_name'],
           'appid': report['appid'], 'task_gid': report['task_gid'], 'code': code,
           'text': text, 'result': {kind: {key: (result.get(kind) or {}).get(key)
               for key in ('required', 'displayed', 'request_observed')}
               for kind in ('interstitial', 'rewarded')}, 'fingerprint': _fingerprint(report),
           'status': 'pending' if report.get('task_gid') else 'no_task', 'attempts': 0}
    if len(json.dumps(job).encode()) > 128*1024:
        raise ValueError('同步记录超过大小限制')
    with _LOCK:
        _write(str(report_path)+'.asana-sync', job)
    return job


def current_replay_sync(store, package, appid):
    """Do not revive an old success after a newer failure or business decision."""
    context = current_task_context(store, package, appid, delivery_only=True)
    if not context:
        return None
    try:
        path = Path(context['path']+'.asana-sync')
        if path.stat().st_size > 128*1024:
            return None
        job = json.loads(path.read_text())
        report = store.load(context['path'])
        if (not isinstance(job, dict) or not report or job.get('report_path') != context['path']
                or job.get('package') != package or job.get('appid') != appid
                or job.get('task_gid') != context['task_gid']
                or job.get('fingerprint') != _fingerprint(report)
                or report.get('status') != 'success' or job.get('code') not in SUCCESS_CODES
                or job.get('code') != report.get('result_code')
                or job.get('status') not in {'pending', 'failed', 'synced', 'no_task'}
                or not isinstance(job.get('text'), str)
                or not isinstance(job.get('attempts'), int) or isinstance(job.get('attempts'), bool)
                or not 0 <= job['attempts'] <= 10000
                or not isinstance(job.get('result'), dict)
                or not all(isinstance(job['result'].get(k), dict) for k in ('interstitial', 'rewarded'))
                or not any(job['result'][k].get('displayed') is True for k in ('interstitial', 'rewarded'))):
            return None
        return job
    except (OSError, ValueError, TypeError, KeyError):
        return None


def deliver_replay_sync(store, job, send):
    """One idempotent delivery attempt, with identity checked again before I/O."""
    with _LOCK:
        current = current_replay_sync(store, job['package'], job['appid'])
        if not current or current['fingerprint'] != job['fingerprint']:
            return dict(job, status='stale')
        if current['status'] in {'synced', 'no_task'}:
            return current
        current['attempts'] += 1
        try:
            send(current['task_gid'], current['code'], current['text'])
            current.update(status='synced', error='')
        except Exception as exc:
            current.update(status='failed', error=type(exc).__name__)
        # If this write fails after a successful HTTP call, leave the pending
        # job intact. The existing Asana comment marker deduplicates the retry.
        _write(current['report_path']+'.asana-sync', current)
        return current
