"""Per-operation counters shared by precheck and successive adaptation queues."""
from collections import Counter
from copy import deepcopy
import threading
import uuid

from workflow_engine import precheck_task_status

OUTCOMES = ('succeeded', 'crashed', 'launch_failed', 'failed', 'needs_review', 'other')


def batch_status_hint(state, list_statuses=None, *, running=False,
                      stop_requested=False, pause_requested=False):
    """Describe current batch rows, without scheduling or changing their status."""
    rows = state.get('rows') or {}
    statuses = list_statuses or {}
    pending = [(package, row) for package, row in rows.items() if not row.get('outcome')]
    completed = len(rows) - len(pending)
    if not pending:
        return {'text': f'本批处理已结束：{completed}/{len(rows)}', 'color': '#616161'}
    pieces = []
    for package, row in pending:
        stage = str(row.get('stage') or '')
        if running and not stop_requested and stage == '适配中':
            pieces.append('适配中：' + package)
        elif stage.endswith('等待延迟重试'):
            pieces.append('等待重试：' + package)
        else:
            label = '等待适配' if running and not stop_requested else '本批未完成'
            status = statuses.get(package) or stage
            pieces.append(label + '：' + package + (f'（{status}）' if status else ''))
    prefix = ('正在停止；' if running else '队列已停止；') if stop_requested else (
        '已请求暂停；' if pause_requested else '')
    return {'text': prefix + '；'.join(pieces),
            'color': '#1976d2' if running and not stop_requested and not pause_requested else '#ef6c00'}


class BatchProgress:
    def __init__(self, state=None):
        self.lock = threading.RLock()
        self.id = uuid.uuid4().hex
        self.rows = {}
        if isinstance(state, dict) and isinstance(state.get('rows'), dict):
            self.id = str(state.get('id') or self.id)
            self.rows = {str(k): {'gid': str(v.get('gid') or ''),
                                  'outcome': v.get('outcome', ''), 'stage': str(v.get('stage') or '')}
                         for k, v in state['rows'].items()
                         if isinstance(v, dict) and v.get('outcome', '') in ('', *OUTCOMES)}

    def add(self, queue):
        with self.lock:
            for _item, task in queue:
                package = str(getattr(task, 'package_name', '') or '').strip()
                if package:
                    self.rows.setdefault(package, {'gid': str(getattr(task, 'gid', '') or ''),
                                                   'outcome': '', 'stage': '待预检/适配'})

    def contains(self, task):
        with self.lock:
            return str(getattr(task, 'package_name', '') or '').strip() in self.rows

    def record(self, task, outcome='', stage=''):
        package = str(getattr(task, 'package_name', '') or '').strip()
        with self.lock:
            if package not in self.rows or outcome not in ('', *OUTCOMES):
                return
            self.rows[package].update(outcome=outcome, stage=stage)

    def precheck(self, task, result):
        status = precheck_task_status(result)
        if status == '包体闪退' or result.get('code') in {'APP_CRASHED', 'G99_APP_CRASHED'}:
            outcome = 'crashed'
        elif status == '启动失败':
            outcome = 'launch_failed'
        elif status.startswith(('已加黑', '全网无包')):
            outcome = 'other'
        elif status in {'安装失败', '失败', '未执行'}:
            outcome = 'failed'
        elif status in {'待人工', 'Google登录待人工确认', '登录入口待复检',
                        '注入网络异常待复检', '设备不支持', '地区不支持', '启动异常',
                        '第三方下载待确认', 'APKPure待确认', 'APKCombo待确认',
                        'google无包', '评论失败'}:
            outcome = 'needs_review'
        else:
            outcome = ''  # Downloading/installed/ready still await adaptation.
        # A delayed precheck update must not overwrite a later adaptation result.
        with self.lock:
            package = str(getattr(task, 'package_name', '') or '').strip()
            if (self.rows.get(package) or {}).get('stage', '').startswith('适配'):
                return
            self.record(task, outcome, status)

    def comment_failed(self, task):
        # Delivery failure cannot erase a crash / blacklist / no-package fact.
        with self.lock:
            package = str(getattr(task, 'package_name', '') or '').strip()
            if not (self.rows.get(package) or {}).get('outcome'):
                self.record(task, 'needs_review', '预检评论失败')

    def state(self):
        with self.lock:
            return {'id': self.id, 'rows': deepcopy(self.rows)}

    def counts(self):
        with self.lock:
            counts = Counter(row['outcome'] for row in self.rows.values())
            return {**{key: counts[key] for key in OUTCOMES}, 'total': len(self.rows),
                    'completed': sum(counts[k] for k in OUTCOMES), 'pending': counts['']}

    def pending_rows(self):
        with self.lock:
            return [{'package_name': package, **deepcopy(row)}
                    for package, row in self.rows.items() if not row['outcome']]

    def end_stage(self):
        pending = self.counts()['pending']
        return f'当前子队列已结束，仍有{pending}项未完成' if pending else '全部处理完成'

    def summary(self):
        c = self.counts()
        percent = int(c['completed'] * 100 / c['total']) if c['total'] else 0
        return (f"本次批量累计：已完成 {c['completed']}/{c['total']}（{percent}%）｜成功 {c['succeeded']}，"
                f"包体闪退 {c['crashed']}，启动失败 {c['launch_failed']}，失败 {c['failed']}，"
                f"待人工检查 {c['needs_review']}，其他 {c['other']}｜待处理 {c['pending']}")


def adaptation_outcome(success, outcome, code):
    if success:
        return 'succeeded'
    if outcome == 'g99_crash_not_adapted' or code in {'APP_CRASHED', 'G99_APP_CRASHED'}:
        return 'crashed'
    if outcome in {'other_attribution', 'unsupported_aggregation', 'not_adapted', 'blacklisted', 'requeued'}:
        return 'other'
    if outcome == 'needs_review':
        return 'needs_review'
    if code == 'APP_LAUNCH_NOT_CONFIRMED':
        return 'launch_failed'
    return 'failed'
