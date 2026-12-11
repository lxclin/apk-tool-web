"""Batch scheduling and execution without importing Tk, ADB clients or the GUI.

The desktop adapter supplies task operations, checkpoint persistence and UI
callbacks through ``host``. External services and the clock are injected at
start, so queue policies can be tested without a phone or a desktop window.
This extraction preserves the checkpoint shape and existing business rules.
"""
from automation_errors import TOOL_ERROR_CODE, execution_error_message
from collections import deque
from dataclasses import dataclass, is_dataclass, replace
from typing import Any, Callable, Sequence

from batch_progress import BatchProgress, PARAMETER_RETRY_LIMIT, adaptation_outcome
from replay_reporting import FULL_REPLAY_LABEL, PARTIAL_REPLAY_LABEL


PARAMETER_HOLD_MESSAGE = '同一设备及包版本连续两次卡在相同检测阶段，本批保留待复检'


@dataclass(frozen=True)
class BatchQueuePlan:
    queue: Sequence[tuple[str, Any]]
    start_index: int
    resume_stage: str
    device_profile: dict
    checkpoint_indices: list[int] | None
    total_count: int
    initial_completed: int
    checkpoint_tasks: list[dict]
    operation: BatchProgress


@dataclass(frozen=True)
class BatchQueueServices:
    clock: Callable[[], float]
    retry_delay_seconds: Callable[[str], int]
    retry_due_at: Callable
    is_package_installed: Callable[[str], bool]
    requeued_error: type[Exception]
    vpn_error: type[Exception]
    g99_crash_code: str
    g99_crash_note: str
    installed_version_code: Callable[[str, str], str] = lambda _package, _serial: ''


class BatchSchedule:
    """FIFO entries with bounded deferred retries and checkpoint identities."""
    def __init__(self, entries):
        self._entries = deque(entries)

    @classmethod
    def from_plan(cls, plan):
        entries = []
        for offset, (item_id, task) in enumerate(plan.queue):
            index = (plan.checkpoint_indices[offset] if plan.checkpoint_indices is not None
                     else plan.start_index + offset)
            attempt = (int(plan.checkpoint_tasks[index].get('attempt') or 0)
                       if plan.checkpoint_indices is not None else 0)
            entries.append(dict(item_id=item_id, task=task, checkpoint_index=index,
                attempt=attempt, due_at=0.0,
                resume_stage=plan.resume_stage if offset == 0 else 'queued'))
        return cls(entries)

    def __bool__(self):
        return bool(self._entries)

    def append(self, entry):
        self._entries.append(entry)

    def next(self, now):
        """Take a ready entry, or rotate once and return the next wait deadline.

        A ready task elsewhere in the queue prevents waiting on a delayed task.
        Rotating one entry preserves the existing retry ordering, including
        equal deadlines; it does not declare a deferred task completed.
        """
        entry = self._entries.popleft()
        if float(entry.get('due_at') or 0.0) <= now:
            return entry, None
        self._entries.append(entry)
        due_times = [float(item.get('due_at') or 0.0) for item in self._entries]
        return None, min(due_times) if all(due > now for due in due_times) else None


def run_batch_queue(host, plan: BatchQueuePlan, services: BatchQueueServices):
    device_profile = plan.device_profile
    total_count = plan.total_count
    initial_completed = plan.initial_completed
    operation = plan.operation
    succeeded = 0
    crashed = 0
    launch_failed = 0
    failed = 0
    needs_review = 0
    other_attribution = 0
    unsupported_aggregation = 0
    not_adapted = 0
    requeued = 0
    retried = 0
    completed_count = initial_completed
    crash_codes = {
        "APP_CRASHED",
        "APP_EXITED_DURING_AUTOMATION",
        services.g99_crash_code,
    }
    launch_failure_codes = {"APP_LAUNCH_NOT_CONFIRMED"}
    interrupted = False
    interruption = None
    if host._automation_checkpoint:
        host._automation_checkpoint.pop('interruption', None)
    pending = BatchSchedule.from_plan(plan)
    try:
        while pending:
            if host._automation_stop_event.is_set():
                interrupted = True
                break
            if not host._automation_wait_if_paused():
                interrupted = True
                break

            entry, next_due = pending.next(services.clock())
            if entry is None:
                if next_due is not None and not host._automation_wait_for_deferred_retry(next_due):
                    interrupted = True
                    break
                continue

            item_id = entry["item_id"]
            task = entry["task"]
            checkpoint_index = int(entry["checkpoint_index"])
            attempt = int(entry.get("attempt") or 0)
            position = checkpoint_index + 1
            package_name = str(getattr(task, "package_name", "") or "")
            checkpoint = host._automation_checkpoint or {}
            tasks = checkpoint.get("tasks") or []
            retry_record = tasks[checkpoint_index] if checkpoint_index < len(tasks) else {}
            selected_stage = retry_record.get("selected_retry_stage")
            is_resumed_current = bool(
                attempt == 0
                and entry.get("resume_stage") in {"fields_detected", "backend_verified"}
                and checkpoint.get("current_fields")
            )
            serial = str(device_profile.get("serial") or "")
            defer_report = bool(not selected_stage and not is_resumed_current and serial
                                and operation.has_parameter_hold(package_name))
            initial_stage = (
                f"延迟重试（第 {attempt}/1 次）"
                if attempt
                else "准备当前任务"
            )
            operation.record(task, '', '适配中')
            host._safe_after(
                0,
                lambda position=position,
                package_name=package_name,
                initial_stage=initial_stage: host._automation_update_batch_progress(
                    position=position,
                    package_name=package_name,
                    stage=initial_stage,
                ),
            )
            host._automation_switch_task_sync(item_id, task, defer_report=defer_report)
            host._automation_batch_attempt = attempt
            checkpoint = host._automation_checkpoint or {}
            checkpoint["current_index"] = checkpoint_index
            if is_resumed_current:
                host._automation_fields = dict(
                    checkpoint.get("current_fields") or {}
                )
                host._automation_replay_id_candidates = {
                    key: tuple(values or ())
                    for key, values in (
                        checkpoint.get("replay_id_candidates") or {}
                    ).items()
                }
                host._safe_after(
                    0,
                    host._automation_render_fields,
                    host._automation_fields,
                    host._automation_context_version,
                )
            else:
                host._automation_save_checkpoint("preparing")
            host._safe_after(
                0,
                host._automation_set_status,
                (
                    f"延迟重试 {position}/{total_count}"
                    if attempt
                    else f"批量自动适配 {position}/{total_count}"
                ),
                "#ef6c00",
            )
            host._safe_after(
                0,
                host._automation_log,
                (
                    f"========== [延迟重试 {attempt}/1] {package_name} =========="
                    if attempt
                    else f"========== [{position}/{total_count}] {package_name} =========="
                ),
            )
            live_tasks = (host._automation_checkpoint or {}).get("tasks") or []
            retry_record = live_tasks[checkpoint_index] if checkpoint_index < len(live_tasks) else {}
            task_succeeded = False
            task_started = False
            detection_ran = False
            detection_identity = ()
            try:
                if host._automation_task_blacklist_guard_sync(
                        item_id, task, recheck_delisted=bool(selected_stage), defer_report=defer_report):
                    # The latest Asana outcome takes priority over a retry hold
                    # restored from an earlier child queue.
                    if defer_report:
                        hold_code = ''
                        report_hold = True
                        try:
                            version = services.installed_version_code(package_name, serial)
                            identity = (serial, version)
                            hold_code = operation.parameter_hold(package_name, identity) if version else ''
                            if hold_code:
                                report_hold = operation.claim_parameter_hold_report(task, identity, hold_code)
                        finally:
                            if report_hold:
                                host._automation_begin_report('batch')
                        if hold_code:
                            if report_hold:
                                host._automation_finish_report('skipped', 'PARAMETER_RETRY_HELD', PARAMETER_HOLD_MESSAGE)
                            operation.record(task, 'needs_review', '待人工检查')
                            host._automation_finish_checkpoint_task(
                                checkpoint_index, success=False, outcome='needs_review',
                                message=PARAMETER_HOLD_MESSAGE, finish_report=False,
                            )
                            host._safe_after(0, host._set_precheck_task_status, item_id, '待人工检查')
                            completed_count += 1
                            host._safe_after(0, lambda count=completed_count:
                                             host._automation_update_batch_progress(completed=count))
                            continue
                    if selected_stage and not retry_record.get("retry_requested"):
                        host._automation_asana_client().stories.create_comment(task.gid,
                            "【APK Tool 自动化适配：RECHECK_REQUESTED】\n"
                            f"包名：{package_name}\n用户指定仅重试此任务，起点：{selected_stage}；保留历史记录。")
                        retry_record["retry_requested"] = True
                        if is_dataclass(task):
                            task = replace(task, workflow_terminal=False, workflow_status="待处理")
                    task_started = True
                    if not host._precheck_task_is_blacklisted(item_id, task):
                        host._automation_set_batch_stage("检查 Clash VPN")
                        host._automation_ensure_clash_vpn_sync()
                    host._automation_set_batch_stage("检查/安装当前包体")
                    if selected_stage:
                        host._safe_after(0, host._set_precheck_task_status, item_id, "待处理", True)
                    if selected_stage in {"submit", "replay"}:
                        if not services.is_package_installed(package_name):
                            raise RuntimeError("当前设备未安装此包，请选择页面预检与下载；未执行参数提交或回放")
                        prepared = True
                    else:
                        prepared = host._automation_prepare_g99_task_sync(item_id, task, device_profile)
                    if not prepared:
                        task_succeeded = False
                    elif selected_stage in {"submit", "replay"}:
                        host._automation_fields = dict(
                            (checkpoint.get("current_fields") if is_resumed_current else None)
                            or retry_record.get("retry_fields") or {})
                        host._automation_prepare_replay_id_candidates()
                        task_succeeded = (host._automation_execute_post_detection_sync()
                                          if selected_stage == "submit"
                                          else host._automation_replay_selected_only_sync())
                    elif is_resumed_current:
                        host._safe_after(
                            0,
                            host._automation_log,
                            "已恢复聚合参数，从 Asana 回填和后台幂等校验继续",
                        )
                        task_succeeded = (
                            host._automation_execute_post_detection_sync()
                        )
                    else:
                        host._automation_set_batch_stage("提取并校验聚合参数")
                        installed_version = services.installed_version_code(package_name, serial) if serial else ''
                        detection_identity = (serial, installed_version) if installed_version else ()
                        detection_ran = True
                        task_succeeded = (
                            host._automation_process_current_task_sync()
                        )
                elif host._automation_last_result_code == 'AGGREGATION_ALREADY_ADAPTED':
                    operation.record_parameter_result(package_name, (), '', {})
                    task_succeeded = True
            except services.requeued_error as exc:
                host._automation_requeue_missing_package(str(exc))
            except services.vpn_error as exc:
                interruption = {
                    'code': getattr(exc, 'code', None) or 'VPN_UNAVAILABLE',
                    'message': str(exc) or 'VPN 前置检查中断，具体原因未记录',
                    'phase': 'vpn_preparation',
                }
                interrupted = True
                break
            except Exception as exc:
                if not host._automation_handle_execution_exception(exc):
                    timeline = getattr(host, '_automation_stage_timeline', None)
                    message = execution_error_message(exc, getattr(timeline, 'phase', ''))
                    host._automation_comment_failure(TOOL_ERROR_CODE, message)
                    if host._automation_checkpoint:
                        host._automation_checkpoint["last_error"] = message
                elif str(host._automation_last_result_code or '').startswith(('ADB_', 'DEVICE_')):
                    interruption = {'code': host._automation_last_result_code,
                                    'message': host._automation_last_result_message,
                                    'phase': 'device_execution'}
                    if host._automation_checkpoint:
                        host._automation_checkpoint['last_error'] = host._automation_last_result_message
            finally:
                if task_started:
                    host._automation_cleanup_current_app_sync("当前包体已完成")

            if host._automation_stop_event.is_set():
                interrupted = True
                break

            deferred_failure = host._automation_deferred_failure
            if detection_ran:
                result_code = host._automation_last_result_code if not task_succeeded else ''
                streak = operation.record_parameter_result(package_name, detection_identity,
                                                            result_code, host._automation_fields or {})
                if not selected_stage and streak == 1 and attempt == 0 and not deferred_failure:
                    deferred_failure = {'code': result_code}
                elif not selected_stage and streak == PARAMETER_RETRY_LIMIT:
                    deferred_failure = host._automation_deferred_failure = None
                    host._automation_report_event('parameter_retry_held', message=PARAMETER_HOLD_MESSAGE,
                                                  details={'code': result_code})
                    host._safe_after(0, host._automation_log, f'{package_name}：{PARAMETER_HOLD_MESSAGE}')
                    host._safe_after(0, host._set_precheck_task_status, item_id, '待人工检查')
            if not task_succeeded and deferred_failure:
                retry_delay_seconds = services.retry_delay_seconds(
                    deferred_failure.get("code", "")
                )
                retry_entry = dict(entry)
                retry_entry["attempt"] = attempt + 1
                retry_entry["due_at"] = services.retry_due_at(
                    delay_seconds=retry_delay_seconds
                )
                retry_entry["resume_stage"] = "queued"
                operation.record(task, '', '适配等待延迟重试')
                checkpoint = host._automation_checkpoint
                if checkpoint:
                    checkpoint['operation_progress'] = operation.state()
                    checkpoint["tasks"][checkpoint_index]["attempt"] = (
                        attempt + 1
                    )
                    checkpoint["stage"] = "queued"
                    checkpoint["current_fields"] = {}
                    checkpoint["replay_id_candidates"] = {}
                    try:
                        host._automation_checkpoint = (
                            host._automation_checkpoint_store.save(checkpoint)
                        )
                    except OSError as exc:
                        host._safe_after(
                            0, host._automation_log,
                            f"延迟重试断点保存失败: {exc}",
                        )
                pending.append(retry_entry)
                host._automation_report_event(
                    "retry_queued", status="retrying",
                    details={
                        "code": str(deferred_failure.get("code") or "")[:80],
                        "attempt": attempt + 1,
                        "delay_seconds": retry_delay_seconds,
                    },
                )
                retried += 1
                wait_minutes = max(
                    1, (retry_delay_seconds + 59) // 60
                )
                host._safe_after(
                    0,
                    host._automation_log,
                    f"{package_name} 已加入延迟重试队列，约 {wait_minutes} 分钟后"
                    + ("从所选阶段继续" if selected_stage else "重跑完整流程"),
                )
                host._automation_deferred_failure = None
                host._safe_after(0, lambda: host._automation_update_batch_progress(stage='等待延迟重试'))
                continue

            if task_succeeded:
                succeeded += 1
            elif host._automation_task_outcome == "g99_crash_not_adapted":
                crashed += 1
            elif host._automation_task_outcome == "other_attribution":
                other_attribution += 1
            elif host._automation_task_outcome == "unsupported_aggregation":
                unsupported_aggregation += 1
            elif host._automation_task_outcome in {"not_adapted", "blacklisted"}:
                not_adapted += 1
            elif host._automation_task_outcome == "requeued":
                requeued += 1
            elif host._automation_task_outcome == "needs_review":
                needs_review += 1
            elif (
                str(host._automation_last_result_code or "").strip().upper()
                in crash_codes
            ):
                crashed += 1
            elif (
                str(host._automation_last_result_code or "").strip().upper()
                in launch_failure_codes
            ):
                launch_failed += 1
            else:
                failed += 1
            result_code = str(host._automation_last_result_code or '').strip().upper()
            replay_label = {
                'AGGREGATION_REPLAY_SUCCESS': FULL_REPLAY_LABEL,
                'AGGREGATION_REPLAY_PARTIAL_SUCCESS': PARTIAL_REPLAY_LABEL,
            }.get(result_code, '') if task_succeeded else ''
            operation.record(task, adaptation_outcome(task_succeeded,
                host._automation_task_outcome, result_code), replay_label or '适配已结束')
            completed_count += 1
            other_count = (
                other_attribution
                + unsupported_aggregation
                + not_adapted
                + requeued
            )
            result_stage = (
                "当前任务处理完成"
                if task_succeeded
                else "当前任务已结束，准备下一款"
            )
            host._safe_after(
                0,
                lambda completed_count=completed_count,
                succeeded=succeeded,
                crashed=crashed,
                launch_failed=launch_failed,
                failed=failed,
                needs_review=needs_review,
                other_count=other_count,
                result_stage=result_stage: host._automation_update_batch_progress(
                    completed=completed_count,
                    succeeded=succeeded,
                    crashed=crashed,
                    launch_failed=launch_failed,
                    failed=failed,
                    needs_review=needs_review,
                    other=other_count,
                    stage=result_stage,
                ),
            )
            if host._automation_stop_event.is_set():
                interrupted = True
                break
            host._automation_finish_checkpoint_task(
                checkpoint_index,
                success=task_succeeded,
                outcome=host._automation_task_outcome,
                finish_report=host._automation_last_result_code != 'AGGREGATION_ALREADY_ADAPTED',
                message=(
                    (replay_label or "聚合适配成功")
                    if task_succeeded
                    else (
                        "已加黑，跳过适配；后台同步失败不解除业务加黑"
                        if host._automation_task_outcome == "blacklisted"
                        else "其他归因，已回填并提交后台，跳过回放"
                        if host._automation_task_outcome == "other_attribution"
                        else services.g99_crash_note
                        if host._automation_task_outcome
                        == "g99_crash_not_adapted"
                        else "TradPlus聚合，未提交聚合参数，跳过回放"
                        if host._automation_task_outcome == "unsupported_aggregation"
                        else (
                            "全网无包，暂不适配"
                            if host._automation_last_result_code == "ALL_NETWORK_NO_PACKAGE"
                            else host._automation_last_result_message.splitlines()[0]
                            if host._automation_last_result_message
                            else "暂不适配，已记录原因并跳过回放"
                        )
                        if host._automation_task_outcome == "not_adapted"
                        else "应用未安装，已退回待处理"
                        if host._automation_task_outcome == "requeued"
                        else (
                            host._automation_last_result_message.splitlines()[0]
                            if host._automation_last_result_message
                            else "待人工验证"
                        )
                        if host._automation_task_outcome == "needs_review"
                        else (
                            "包体闪退，暂不适配"
                            if str(
                                host._automation_last_result_code or ""
                            ).strip().upper()
                            in crash_codes
                            else (
                                "启动失败，暂不适配"
                                if str(
                                    host._automation_last_result_code or ""
                                ).strip().upper()
                                in launch_failure_codes
                                else (host._automation_last_result_message or "工具执行异常：错误原因未记录，请查看本轮日志")
                            )
                        )
                    )
                ),
            )
        stopped = host._automation_stop_event.is_set()
        summary = (
            f"批量自动适配已停止：成功 {succeeded}，包体闪退 {crashed}，启动失败 {launch_failed}，处理异常 {failed}，待人工验证 {needs_review}，其他归因 {other_attribution}，TradPlus暂不适配 {unsupported_aggregation}，其他暂不适配 {not_adapted}，待重新安装 {requeued}，延迟重试 {retried} 次"
            if stopped or interrupted
            else f"批量自动适配完成：成功 {succeeded}，包体闪退 {crashed}，启动失败 {launch_failed}，处理异常 {failed}，待人工验证 {needs_review}，其他归因 {other_attribution}，TradPlus暂不适配 {unsupported_aggregation}，其他暂不适配 {not_adapted}，待重新安装 {requeued}，延迟重试 {retried} 次"
        )
        host._safe_after(0, host._automation_log, summary)
        summary = operation.summary() + ('｜本子队列已停止' if stopped or interrupted else '')
        host._safe_after(0, host._automation_log, summary)
        final_stage = "队列已停止" if stopped or interrupted else operation.end_stage()
        host._safe_after(
            0,
            lambda final_stage=final_stage: host._automation_update_batch_progress(
                stage=final_stage
            ),
        )
        host._safe_after(
            0,
            host._automation_set_status,
            summary,
            "#ef6c00"
            if (
                stopped
                or interrupted
                or crashed
                or launch_failed
                or failed
                or needs_review
                or requeued
            )
            else "#2e7d32",
        )
    finally:
        if interrupted and host._automation_checkpoint:
            if interruption is None:
                stopped = host._automation_stop_event.is_set()
                interruption = {
                    'code': 'AUTOMATION_STOPPED' if stopped else 'AUTOMATION_WAIT_INTERRUPTED',
                    'message': '已收到停止信号，队列中断' if stopped else '队列等待中断，具体原因未记录',
                    'phase': 'batch_queue',
                }
            host._automation_checkpoint['operation_progress'] = operation.state()
            host._automation_checkpoint['interruption'] = dict(interruption)
            host._automation_report_event('queue_interrupted',
                message=interruption['message'], details=dict(interruption))
            host._automation_finish_report(
                "interrupted",
                interruption['code'],
                interruption['message'],
            )
            try:
                host._automation_checkpoint = (
                    host._automation_checkpoint_store.mark_interrupted(
                        host._automation_checkpoint,
                        interruption['message'],
                    )
                )
            except OSError as exc:
                host._safe_after(
                    0, host._automation_log, f"断点记录保存失败: {exc}"
                )
        host._safe_after(0, host._automation_set_running, False)
        if not interrupted and not host._automation_stop_event.is_set():
            host._safe_after(0, host._batch_reconcile_pending, operation)


def wait_for_deferred_retry(host, due_at: float, *, clock) -> bool:
    """Wait for a deferred retry while remaining responsive to stop/pause."""
    last_logged_minute = None
    while True:
        if host._automation_stop_event.is_set():
            return False
        if not host._automation_wait_if_paused():
            return False
        remaining = max(0, int(round(float(due_at) - clock())))
        if remaining <= 0:
            return True
        remaining_minutes = (remaining + 59) // 60
        if remaining_minutes != last_logged_minute:
            last_logged_minute = remaining_minutes
            host._automation_set_batch_stage(
                f"等待延迟重试（约 {remaining_minutes} 分钟）"
            )
            host._safe_after(
                0,
                host._automation_set_status,
                f"其他包体已处理完，等待延迟重试（约 {remaining_minutes} 分钟）",
                "#ef6c00",
            )
            host._safe_after(
                0,
                host._automation_log,
                f"等待延迟重试，剩余约 {remaining_minutes} 分钟",
            )
        host._automation_stop_event.wait(min(1.0, remaining))


def wait_if_paused(host, *, sleep) -> bool:
    """Pause the batch at a safe boundary; return False when stopped."""
    logged = False
    timeline = getattr(host, '_automation_stage_timeline', None)
    while host._automation_pause_event.is_set():
        if host._automation_stop_event.is_set():
            if timeline and logged:
                timeline.resume()
                host._automation_report_event('queue_resumed', details={'reason': 'stopped'})
            return False
        if not logged:
            if timeline:
                timeline.pause()
                host._automation_report_event('queue_paused')
            host._safe_after(0, host._automation_log, "批量队列已暂停，等待继续")
            host._safe_after(0, lambda: host._automation_update_batch_progress(stage='队列已暂停'))
            notify = getattr(host, '_automation_notify_queue_paused', None)
            if notify is not None:
                host._safe_after(0, notify, getattr(host, '_automation_pause_notice_generation', 0))
            logged = True
        sleep(0.2)
    if logged and timeline:
        timeline.resume()
        host._automation_report_event('queue_resumed')
    return not host._automation_stop_event.is_set()
