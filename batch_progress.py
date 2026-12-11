"""Per-operation counters shared by precheck and successive adaptation queues."""
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import threading
import uuid

from automation_errors import PARAMETER_REVIEW_CODES, is_specific_review_status
from replay_reporting import FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL
from workflow_engine import precheck_task_status

OUTCOMES = ('succeeded', 'crashed', 'launch_failed', 'failed', 'needs_review', 'other')
PARAMETER_RETRY_LIMIT = 2


def batch_status_hint(state, list_statuses=None, *, running=False,
                      stop_requested=False, pause_requested=False):
    """Describe current batch rows, without scheduling or changing their status."""
    rows = state.get('rows') or {}
    statuses = list_statuses or {}
    pending = [(package, row) for package, row in rows.items() if not row.get('outcome')]
    completed = len(rows) - len(pending)
    reviews = [
        f"待人工检查：{package}（{row['stage']}）"
        for package, row in rows.items()
        if row.get('outcome') == 'needs_review' and is_specific_review_status(row.get('stage'))
    ]
    if not pending and (running or not reviews):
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
    if not running:
        if not pending:
            pieces.append(f'本批处理已结束：{completed}/{len(rows)}')
        pieces.extend(reviews)
    prefix = ('正在停止；' if running else '队列已停止；') if stop_requested else (
        '已请求暂停；' if pause_requested else '')
    return {'text': prefix + '；'.join(pieces),
            'color': '#1976d2' if running and not stop_requested and not pause_requested else '#ef6c00'}


class BatchProgress:
    def __init__(self, state=None):
        self.lock = threading.RLock()
        self.id = uuid.uuid4().hex
        self.rows = {}
        self.parameter_reviews = {}
        self.parameter_hold_reports = set()
        if isinstance(state, dict) and isinstance(state.get('rows'), dict):
            self.id = str(state.get('id') or self.id)
            self.rows = {str(k): {'gid': str(v.get('gid') or ''),
                                  'outcome': v.get('outcome', ''), 'stage': str(v.get('stage') or '')}
                         for k, v in state['rows'].items()
                         if isinstance(v, dict) and v.get('outcome', '') in ('', *OUTCOMES)}
            reviews = state.get('parameter_reviews')
            if isinstance(reviews, dict):
                self.parameter_reviews = {package: deepcopy(review) for package, review in reviews.items()
                    if package in self.rows and isinstance(review, dict) and type(review.get('attempts')) is int
                    and type(review.get('consecutive')) is int and isinstance(review.get('scope'), list)
                    and len(review['scope']) in {0, 4}}
            reports = state.get('parameter_hold_reports')
            if isinstance(reports, list):
                self.parameter_hold_reports = {tuple(scope) for scope in reports
                    if isinstance(scope, list) and len(scope) == 5
                    and all(isinstance(part, str) for part in scope) and scope[0] in self.rows}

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

    def queue(self, tasks):
        """Reopen exactly the admitted child queue before publishing its totals.

        A retry may reuse terminal rows from an earlier pass. Those outcomes
        cannot remain counted as completed while the same tasks await a rerun.
        Rows outside this child queue retain their results.
        """
        with self.lock:
            self.add(tasks)
            for _item, task in tasks:
                self.record(task, '', '适配等待开始')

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
        elif (is_specific_review_status(status) and status != '页面检查已取消') or status in {
                        '待人工', 'Google登录待人工确认', '登录入口待复检',
                        '注入网络异常待复检', '设备不支持', '地区不支持', '启动异常',
                        '第三方下载待确认', 'APKPure待确认', 'APKCombo待确认',
                        'google无包', '评论失败'}:
            outcome = 'needs_review'
        else:
            outcome = ''  # Downloading/installed/ready still await adaptation.
        # A delayed precheck update must not overwrite a later adaptation result.
        with self.lock:
            package = str(getattr(task, 'package_name', '') or '').strip()
            stage = (self.rows.get(package) or {}).get('stage', '')
            if stage.startswith('适配') or stage in {FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL}:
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
            state = {'id': self.id, 'rows': deepcopy(self.rows)}
            if self.parameter_reviews:
                state['parameter_reviews'] = deepcopy(self.parameter_reviews)
            if self.parameter_hold_reports:
                state['parameter_hold_reports'] = [list(scope) for scope in sorted(self.parameter_hold_reports)]
            return state

    def record_parameter_result(self, package, identity, code, fields):
        """Keep cumulative attempt counts and a consecutive same-phase streak."""
        with self.lock:
            previous = self.parameter_reviews.get(package)
            if code not in PARAMETER_REVIEW_CODES:
                if previous:
                    previous.update(scope=[], consecutive=0)
                return 0
            if code == 'DETECTION_REPORT_INCOMPLETE':
                stage = (fields.get('_detector_progress') or {}).get('phase')
            else:
                stage = (fields.get('_supplement_failure') or {}).get('stage') or 'final_supplement'
            scope = [*identity, code, stage] if identity and stage else []
            previous = previous or {}
            streak = (previous.get('consecutive', 0) + 1 if previous.get('scope') == scope else 1) if scope else 0
            self.parameter_reviews[package] = {
                'attempts': previous.get('attempts', 0) + 1, 'scope': scope, 'consecutive': streak,
                'observed_at': datetime.now(timezone.utc).isoformat(),
            }
            return streak

    def parameter_hold(self, package, identity):
        with self.lock:
            review = self.parameter_reviews.get(package) or {}
            scope = review.get('scope') or []
            if identity and scope[:2] == list(identity) and review.get('consecutive', 0) >= PARAMETER_RETRY_LIMIT:
                return scope[2]
            return ''

    def has_parameter_hold(self, package):
        with self.lock:
            return (self.parameter_reviews.get(package) or {}).get('consecutive', 0) >= PARAMETER_RETRY_LIMIT

    def claim_parameter_hold_report(self, task, identity, code):
        scope = (str(task.package_name), str(getattr(task, 'gid', '') or ''), *identity, code)
        with self.lock:
            if scope in self.parameter_hold_reports:
                return False
            self.parameter_hold_reports.add(scope)
            return True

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
        with self.lock:
            affected = sum(row['attempts'] > 0 for row in self.parameter_reviews.values())
            attempts = sum(row['attempts'] for row in self.parameter_reviews.values())
            replay_counts = Counter(row['stage'] for row in self.rows.values() if row['outcome'] == 'succeeded')
        summary = (f"本次批量累计：已完成 {c['completed']}/{c['total']}（{percent}%）｜成功 {c['succeeded']}，"
                f"包体闪退 {c['crashed']}，启动失败 {c['launch_failed']}，失败 {c['failed']}，"
                f"待人工检查 {c['needs_review']}，其他 {c['other']}｜待处理 {c['pending']}")
        if affected:
            summary += f'｜参数获取异常：{affected} 个包，{attempts} 次'
        if replay_counts[FULL_REPLAY_LABEL] or replay_counts[PARTIAL_REPLAY_LABEL]:
            summary += (f'｜聚合回放全部通过 {replay_counts[FULL_REPLAY_LABEL]}，'
                        f'部分通过 {replay_counts[PARTIAL_REPLAY_LABEL]}')
        return summary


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
