import pytest
from unittest.mock import call, patch, MagicMock
import tkinter as tk
import json
import time


@pytest.fixture(autouse=True)
def isolate_gui_settings(monkeypatch, tmp_path):
    """GUI tests must not touch the operator's real settings/checkpoint files."""
    import gui

    # The production default is intentionally empty after removing the
    # historical credential from source.  GUI tests use an explicit dummy
    # credential so batch workflows can exercise their validation path.
    monkeypatch.setattr(gui, "DEFAULT_ASANA_PAT", "test-pat")

    # Routine GUI scenarios must not call live Asana or start ADB monitors.
    # Dedicated blacklist and process-watch suites verify those components.
    client = MagicMock()
    client.stories.get_stories_for_task.return_value = []
    monkeypatch.setattr(gui, "build_asana_client", MagicMock(return_value=client))
    monkeypatch.setattr(gui, "ProcessWatch", MagicMock())
    monkeypatch.setattr(gui, "force_stop_app", lambda _package: (True, '测试进程清理已确认'))

    original_load = gui.load_gui_settings
    original_save = gui.save_gui_settings

    def load_settings(settings_path=gui.SETTINGS_PATH):
        return {} if settings_path == gui.SETTINGS_PATH else original_load(settings_path)

    def save_settings(settings, settings_path=gui.SETTINGS_PATH):
        if settings_path != gui.SETTINGS_PATH:
            original_save(settings, settings_path)

    monkeypatch.setattr(gui, "load_gui_settings", load_settings)
    monkeypatch.setattr(gui, "save_gui_settings", save_settings)
    monkeypatch.setattr(
        gui,
        "AUTOMATION_CHECKPOINT_PATH",
        str(tmp_path / "automation_checkpoint.json"),
    )
    monkeypatch.setattr(
        gui,
        "AUTOMATION_REPORT_DIR",
        str(tmp_path / "automation_reports"),
    )
    # Keep existing GUI tests on the ordinary Google Play route. Dedicated
    # tests below cover the G99/no-GMS branch explicitly.
    monkeypatch.setattr(gui, "get_connected_device_profile", lambda: {})
    # Ordinary GUI flow tests must not inspect/tap the operator's real screen.
    # The notification→guest integration test supplies explicit UI snapshots.
    monkeypatch.setattr(gui, "dismiss_safe_interrupting_dialog", lambda: {
        "dismissed": False, "code": "NO_SAFE_FIRST_RUN_DIALOG",
    })
    monkeypatch.setattr(gui, "get_app_bitness", lambda *args, **kwargs: (True, "64位"))
    # Foreground diagnostics have dedicated mocked-runner tests; unrelated GUI
    # workflows must not query the operator's connected phone.
    monkeypatch.setattr(gui, "probe_foreground_state", lambda *args, **kwargs: {
        "confirmed": True, "status": "target_foreground", "samples": [],
    })
    monkeypatch.setattr(gui, "collect_launch_failure_diagnostics", lambda *args, **kwargs: {
        'status': 'collected', 'device_state': 'device', 'reason_code': 'UNKNOWN',
        'reason': '测试启动诊断', 'system_events': [], 'time_verified': False,
    })
    monkeypatch.setattr(gui, "ensure_clash_vpn_connected", lambda **kwargs: {
        "ok": True, "code": "CLASH_VPN_READY", "message": "测试 VPN 已连接",
    })


def wait_until(predicate, root=None, timeout=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if root is not None:
            try:
                root.update()
            except tk.TclError:
                pass
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class ImmediateThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}
        self.daemon = daemon

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        return None


class TestAPKPureNormalBatchRouting:
    @pytest.mark.parametrize("saved,expected", [("apkpure", "apkpure"), ("apkcombo", "apkcombo"), ("aptoide", "aptoide"), ("fallback", "fallback"), ("invalid", "fallback")])
    def test_download_mode_is_restored_and_saved(self, saved, expected):
        from gui import APKToolApp
        root = tk.Tk()
        try:
            with patch.object(root, "mainloop"), \
                 patch("gui.load_gui_settings", return_value={"third_party_download_mode": saved}):
                app = APKToolApp(root)
            assert app.third_party_download_mode_var.get() == expected
            with patch("gui.save_gui_settings") as save:
                app.third_party_download_mode_var.set("fallback")
            assert app._third_party_download_mode == "fallback"
            assert save.call_args.args[0]["third_party_download_mode"] == "fallback"
        finally:
            root.destroy()

    @pytest.mark.parametrize("mode", ["fallback", "apkcombo", "apkpure", "aptoide"])
    @pytest.mark.parametrize("status", ["APKCombo待确认", "APKCombo有包", "APKPure待确认"])
    def test_normal_combined_batch_uses_selected_policy_for_historical_failures(self, status, mode):
        from gui import APKToolApp
        from auto_asana.main import AsanaPrecheckTask

        root = tk.Tk()
        try:
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
            app._safe_after = lambda delay, callback, *args: callback(*args)
            app.third_party_download_mode_var.set(mode)
            app.project_gid_var.set("project")
            app.asana_pat_var.set("test-pat")
            task = AsanaPrecheckTask(
                gid="old-task", name="old-task", package_name="com.example.game",
                up2_appid="", gp_link="", workflow_status=status, workflow_terminal=False,
            )
            row = app.precheck_task_tree.insert("", tk.END, values=(1, task.package_name, "", status))
            app._precheck_tasks[row] = task
            app._precheck_new_task_gids = set()
            app._refresh_completed_background_downloads = MagicMock()
            app._launch_check_after_install = lambda result, seconds: {
                **result, "launch_result": {"ok": True, "code": "LAUNCH_OK"},
            }
            app._start_automation_after_precheck = MagicMock()
            with patch("gui.threading.Thread", ImmediateThread), \
                 patch("gui.build_asana_client"), patch("gui.add_precheck_comment_once"), \
                 patch("gui.download_and_install_aptoide", return_value={"ok": False, "message": "not found"}) as aptoide, \
                 patch("gui.download_and_install_apkpure", return_value={"ok": True, "code": "APKPURE_INSTALLED"}) as pure, \
                 patch("gui.download_and_install_apkcombo", return_value={"ok": False, "message": "HTTP 403"}) as combo, \
                 patch.object(app, "_run_precheck_with_unknown_retry") as play:
                app._on_start_batch_precheck(start_automation_after=True, ignore_selection=True)
            assert aptoide.call_count == (1 if mode in {"fallback", "aptoide"} else 0)
            assert pure.call_count == (1 if mode in {"fallback", "apkpure"} else 0)
            assert combo.call_count == (1 if mode == "apkcombo" else 0)
            play.assert_not_called()
            assert app.precheck_task_tree.item(row, "values")[3] == (
                "第三方下载待确认" if mode in {"apkcombo", "aptoide"} else "启动正常"
            )
            app._start_automation_after_precheck.assert_called_once()
        finally:
            root.destroy()


class TestResetAutomationFailuresButton:
    @staticmethod
    def _app():
        from gui import APKToolApp
        from auto_asana.main import AsanaPrecheckTask
        from types import SimpleNamespace
        from datetime import datetime
        app = object.__new__(APKToolApp)
        app._precheck_running = False
        app._automation_running = False
        today = datetime.now().date()
        app._precheck_loaded_section_name = f"{today.month}.{today.day}执行"
        app._precheck_asana_status = MagicMock()
        for name in ("_precheck_reset_failed_btn", "_precheck_load_asana_btn", "_precheck_batch_btn", "_precheck_auto_adapt_btn"):
            setattr(app, name, MagicMock())
        app.project_gid_var = SimpleNamespace(get=lambda: "project")
        app.asana_pat_var = SimpleNamespace(get=lambda: "dummy-pat")
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._render_today_asana_tasks = MagicMock()
        task = AsanaPrecheckTask(
            gid="failed", name="com.failed", package_name="com.failed", up2_appid="", gp_link="",
            workflow_status="自动化失败", workflow_terminal=True,
        )
        app._precheck_tasks = {"row": task}
        app.precheck_task_tree = MagicMock()
        app.precheck_task_tree.selection.return_value = ("row",)
        app.precheck_task_tree.get_children.return_value = ["row"]
        app.precheck_task_tree.item.return_value = (1, "com.failed", "", "自动化失败")
        return app

    def test_vpn_failure_blocks_submission_without_asana_failure_comment(self):
        import threading
        from gui import APKToolApp, AutomationVPNUnavailable
        app = object.__new__(APKToolApp)
        app._automation_stop_event = threading.Event()
        app._automation_log = MagicMock()
        app._automation_set_status = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_fill_asana_sync = MagicMock()
        app._automation_submit_backend_sync = MagicMock()
        app._automation_comment_failure = MagicMock()
        with patch("gui.ensure_clash_vpn_connected", return_value={
            "ok": False, "code": "CLASH_VPN_TIMEOUT", "message": "VPN 未连接",
        }), pytest.raises(AutomationVPNUnavailable, match="VPN 未连接"):
            app._automation_execute_post_detection_sync()
        assert app._automation_stop_event.is_set()
        app._automation_fill_asana_sync.assert_not_called()
        app._automation_submit_backend_sync.assert_not_called()
        app._automation_comment_failure.assert_not_called()

    @pytest.mark.parametrize("reset_status", ["准备下载", "下载中", "后台下载中", "补下载中", "待补下载", "下载已暂停", "自动化失败", "待人工检查", "待处理", "第三方下载待确认"])
    def test_confirmed_reset_calls_service_without_starting_automation(self, reset_status):
        app = self._app()
        app.precheck_task_tree.item.return_value = (1, "com.failed", "", reset_status)
        result = {"reset_gids": {"failed"}, "reset_errors": [], "reset_skipped": 0}
        with patch("gui.private_feature_enabled", return_value=True), \
             patch("gui.messagebox.askyesno", return_value=True), \
             patch("gui.build_asana_client") as client, \
             patch("gui.reset_automation_failed_tasks_for_date", return_value=result) as reset, \
             patch("gui.threading.Thread", ImmediateThread):
            assert app._on_reset_automation_failed_tasks() is True
        assert reset.call_args.args == (client.return_value, "project", {"failed"})
        app._render_today_asana_tasks.assert_called_once_with(result)
        assert app._precheck_running is False
        app._precheck_reset_failed_btn.configure.assert_called_with(state=tk.NORMAL)
        assert "重置成功 1 个" in app._precheck_asana_status.config.call_args.kwargs["text"]
        assert app._automation_running is False

    @pytest.mark.parametrize("block", ["cancel", "busy", "permission", "old_day", "no_failed"])
    def test_blocked_reset_never_writes(self, block):
        app = self._app()
        if block == "busy":
            app._automation_running = True
        if block == "old_day":
            app._precheck_loaded_section_name = "旧日期执行"
        if block == "no_failed":
            app.precheck_task_tree.item.return_value = (1, "com.failed", "", "其他归因")
        with patch("gui.private_feature_enabled", return_value=block != "permission"), \
             patch("gui.messagebox.askyesno", return_value=False), \
             patch("gui.reset_automation_failed_tasks_for_date") as reset:
            assert app._on_reset_automation_failed_tasks() is False
        reset.assert_not_called()

    @pytest.mark.parametrize("selection", [("row",), ()])
    def test_reset_targets_all_retryable_rows_regardless_of_selection(self, selection):
        from dataclasses import replace
        app = self._app()
        app._precheck_tasks["other"] = replace(app._precheck_tasks["row"], gid="other", package_name="com.other")
        app.precheck_task_tree.selection.return_value = selection
        app.precheck_task_tree.get_children.return_value = ["row", "other"]
        app.precheck_task_tree.item.side_effect = lambda item, *args: (1, "com."+item, "", "自动化失败")
        result = {"reset_gids": {"failed"}, "reset_errors": [], "reset_skipped": 0}
        with patch("gui.private_feature_enabled", return_value=True), \
             patch("gui.messagebox.askyesno", return_value=True) as confirm, \
             patch("gui.build_asana_client"), \
             patch("gui.reset_automation_failed_tasks_for_date", return_value=result) as reset, \
             patch("gui.threading.Thread", ImmediateThread):
            assert app._on_reset_automation_failed_tasks()
        assert reset.call_args.args[2] == {"failed", "other"}
        assert "全部 2 个可重试任务" in confirm.call_args.args[1]
        app.precheck_task_tree.selection.assert_not_called()

    def test_bulk_reset_excludes_completed_and_nonretryable_rows(self):
        from dataclasses import replace
        app = self._app()
        app.precheck_task_tree.selection.return_value = ()
        for row, status, completed in [
            ("completed", "待人工检查", True),
            ("success", "聚合适配成功", False),
            ("blocked", "已加黑", False),
            ("unsupported", "暂不适配", False),
        ]:
            app._precheck_tasks[row] = replace(
                app._precheck_tasks["row"], gid=row,
                workflow_status=status, completed=completed,
            )
        app.precheck_task_tree.get_children.return_value = list(app._precheck_tasks)
        app.precheck_task_tree.item.side_effect = lambda row, *args: (
            1, "com." + row, "", app._precheck_tasks[row].workflow_status,
        )
        result = {"reset_gids": {"failed"}, "reset_errors": [], "reset_skipped": 0}
        with patch("gui.private_feature_enabled", return_value=True), \
             patch("gui.messagebox.askyesno", return_value=True), \
             patch("gui.build_asana_client"), \
             patch("gui.reset_automation_failed_tasks_for_date", return_value=result) as reset, \
             patch("gui.threading.Thread", ImmediateThread):
            assert app._on_reset_automation_failed_tasks() is True
        assert reset.call_args.args[2] == {"failed"}

    def test_service_error_restores_buttons_and_does_not_change_rows(self):
        app = self._app()
        with patch("gui.private_feature_enabled", return_value=True), \
             patch("gui.messagebox.askyesno", return_value=True), \
             patch("gui.build_asana_client"), \
             patch("gui.reset_automation_failed_tasks_for_date", side_effect=RuntimeError("网络异常")), \
             patch("gui.threading.Thread", ImmediateThread):
            app._on_reset_automation_failed_tasks()
        app._render_today_asana_tasks.assert_not_called()
        assert app._precheck_running is False
        app._precheck_reset_failed_btn.configure.assert_called_with(state=tk.NORMAL)
        assert "网络异常" in app._precheck_asana_status.config.call_args.kwargs["text"]

    @pytest.mark.parametrize("original_status", ["准备下载", "下载中", "后台下载中", "补下载中", "待补下载", "下载已暂停", "自动化失败", "第三方下载待确认"])
    def test_reset_rows_survive_refresh_and_reenter_pending_queue(self, original_status):
        from gui import APKToolApp
        from auto_asana.main import AsanaPrecheckTask, reset_automation_failed_tasks_for_date
        from datetime import datetime
        root = tk.Tk()
        try:
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
            task = AsanaPrecheckTask(
                gid="reset", name="com.reset", package_name="com.reset", up2_appid="", gp_link="",
                workflow_status=original_status, workflow_terminal=False,
            )
            today = datetime.now().date()
            snapshot = {"section_name": f"{today.month}.{today.day}执行", "tasks": [task]}
            with patch("auto_asana.main.get_asana_tasks_for_date", return_value=snapshot):
                restored = reset_automation_failed_tasks_for_date(MagicMock(), "project", {"reset"}, today=today)
            assert restored["reset_gids"] == {"reset"}
            assert restored["tasks"][0].workflow_status == "待处理"
            app._render_today_asana_tasks(restored)
            app._render_today_asana_tasks(restored)
            queue, _start = app._precheck_batch_queue_from_selection()
            assert [t.gid for _row, t in queue] == ["reset"]
            assert "reset" in app._precheck_new_task_gids
            assert [t.gid for _row, t in app._automation_eligible_precheck_tasks({"is_g99": False})] == ["reset"]
            assert app._precheck_reset_failed_btn.cget("text") == "全部重置为待处理"
        finally:
            root.destroy()


class TestCpCandidateAutoSync:
    @staticmethod
    def _app(sync_running=False):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._sync_running = sync_running
        app._cp_candidate_sync_pending = False
        app._sync_log = MagicMock()
        app._on_start_prefill_and_sync = MagicMock()
        app._sync_btn = MagicMock()
        app._prefill_sync_btn = MagicMock()
        return app

    def test_successful_assignment_starts_full_sync(self):
        app = self._app()

        started = app._request_prefill_and_sync_after_cp_assignment(3)

        assert started is True
        app._on_start_prefill_and_sync.assert_called_once_with()
        assert app._cp_candidate_sync_pending is False

    def test_zero_success_does_not_start_sync(self):
        app = self._app()

        started = app._request_prefill_and_sync_after_cp_assignment(0)

        assert started is False
        app._on_start_prefill_and_sync.assert_not_called()

    def test_assignment_queues_full_sync_while_another_sync_is_running(self):
        app = self._app(sync_running=True)

        started = app._request_prefill_and_sync_after_cp_assignment(2)

        assert started is False
        assert app._cp_candidate_sync_pending is True
        app._on_start_prefill_and_sync.assert_not_called()

    def test_sync_completion_starts_queued_full_sync(self):
        app = self._app(sync_running=True)
        app._cp_candidate_sync_pending = True

        app._finish_sync_operation()

        assert app._sync_running is False
        assert app._cp_candidate_sync_pending is False
        app._on_start_prefill_and_sync.assert_called_once_with()


class TestPrivateBatchAutomation:
    def test_permission_guard_blocks_combined_precheck_entry(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._precheck_status = MagicMock()
        app._automation_status = MagicMock()
        app._load_today_asana_tasks_async = MagicMock()

        with patch("gui.private_feature_enabled", return_value=False):
            started = app._on_start_precheck_then_automation()

        assert started is False
        app._load_today_asana_tasks_async.assert_not_called()
        app._precheck_status.config.assert_called_once_with(
            text="当前设备未启用批量自动化适配权限",
            foreground="#e53935",
        )

    def test_permission_guard_blocks_batch_queue_service_entry(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._precheck_status = MagicMock()
        app._automation_status = MagicMock()

        with patch("gui.private_feature_enabled", return_value=False), patch(
            "gui.get_connected_device_profile"
        ) as get_profile:
            started = app._automation_start_batch_queue(
                [], start_index=0, resume_stage="queued"
            )

        assert started is False
        get_profile.assert_not_called()


class TestPrivateWriteBoundaries:
    def test_asana_comment_wrapper_is_read_only_without_permission(self):
        import gui

        with patch("gui.private_feature_enabled", return_value=False), patch(
            "gui._add_precheck_comment_once_impl"
        ) as implementation:
            created = gui.add_precheck_comment_once(object(), "task", "comment")

        assert created is False
        implementation.assert_not_called()

    def test_backend_submission_is_rejected_before_reading_form_state(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        with patch("gui.private_feature_enabled", return_value=False):
            result = app._automation_submit_backend_sync()

        assert result["ok"] is False
        assert result["code"] == "PERMISSION_DENIED"

    def test_asana_fill_is_rejected_before_reading_task_state(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        with patch("gui.private_feature_enabled", return_value=False), pytest.raises(
            PermissionError, match="Asana 自动写入"
        ):
            app._automation_fill_asana_sync()

    def test_bulk_cleanup_is_rejected_before_device_mutation(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app.status_label = MagicMock()
        with patch("gui.private_feature_enabled", return_value=False), patch(
            "gui.uninstall_third_party_package"
        ) as uninstall:
            started = app._run_cleanup_uninstall(["com.example.app"], 1)

        assert started is False
        uninstall.assert_not_called()


class TestDeferredAutomationFailure:
    def _app(self, attempt):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_batch_active = True
        app._automation_batch_attempt = attempt
        app._automation_last_result_code = ""
        app._automation_last_result_message = ""
        app._automation_deferred_failure = None
        app._automation_precheck_item_id = ""
        app._automation_finish_report = MagicMock()
        app._automation_log = MagicMock()
        app._automation_set_status = MagicMock()
        app._automation_current_task_gid = MagicMock(return_value="task-1")
        app._automation_asana_client = MagicMock(return_value=object())
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        return app

    def test_first_retryable_failure_is_not_written_to_asana(self):
        app = self._app(attempt=0)
        with patch("gui.add_automation_comment_once") as add_comment:
            app._automation_comment_failure("AF_KEY_EMPTY", "af_key 为空")

        add_comment.assert_not_called()
        assert app._automation_deferred_failure == {
            "code": "AF_KEY_EMPTY",
            "message": "af_key 为空",
        }
        app._automation_finish_report.assert_called_once_with(
            "deferred_retry", "AF_KEY_EMPTY", "af_key 为空"
        )

    def test_second_retryable_failure_becomes_terminal_asana_comment(self):
        app = self._app(attempt=1)
        with patch("gui.add_automation_comment_once") as add_comment:
            app._automation_comment_failure("AF_KEY_EMPTY", "af_key 仍为空")

        add_comment.assert_called_once()
        assert app._automation_deferred_failure is None
        app._automation_finish_report.assert_called_once_with(
            "failed", "AF_KEY_EMPTY", "af_key 仍为空"
        )

    def test_af_key_empty_uses_specific_list_status(self):
        app = self._app(attempt=1)
        app._automation_precheck_item_id = "item-1"
        app._set_precheck_task_status = MagicMock()

        app._automation_mark_failed("af_key为空", code="AF_KEY_EMPTY")

        app._automation_set_status.assert_called_once_with(
            "af_key为空", "#e53935"
        )
        app._set_precheck_task_status.assert_called_once_with(
            "item-1", "af_key为空"
        )

    def test_ad_id_failure_uses_parameter_review_status(self):
        app = self._app(attempt=1)

        app._automation_mark_failed("广告 ID 为空", code="AD_IDS_EMPTY")

        app._automation_set_status.assert_called_once_with(
            "参数待确认", "#e53935"
        )

    def test_missing_package_is_requeued_without_failure_status(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_task_outcome = ""
        app._automation_last_result_code = ""
        app._automation_last_result_message = ""
        app._automation_deferred_failure = {"code": "OLD"}
        app._automation_precheck_item_id = "item-1"
        app._automation_current_package_name = MagicMock(
            return_value="com.example.missing"
        )
        app._automation_set_status = MagicMock()
        app._automation_log = MagicMock()
        app._set_precheck_task_status = MagicMock()
        app._automation_finish_report = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)

        app._automation_requeue_missing_package(
            "未安装: com.example.missing"
        )

        assert app._automation_task_outcome == "requeued"
        assert app._automation_last_result_code == "TARGET_APP_NOT_INSTALLED"
        assert app._automation_deferred_failure is None
        app._automation_set_status.assert_called_once_with(
            "应用未安装，已退回待处理", "#ef6c00"
        )
        app._set_precheck_task_status.assert_called_once_with(
            "item-1", "待处理"
        )
        app._automation_finish_report.assert_called_once_with(
            "requeued",
            "TARGET_APP_NOT_INSTALLED",
            "未安装: com.example.missing；已退回待处理，等待重新下载安装",
        )

    def test_batch_requeues_recoverable_failure_after_other_work(self):
        from types import SimpleNamespace
        from gui import APKToolApp

        root = tk.Tk()
        try:
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                task = SimpleNamespace(
                    gid="task-1",
                    package_name="com.retry.game",
                    up2_appid="appid-1",
                    notes="",
                )
                attempts = []

                def process():
                    attempts.append(app._automation_batch_attempt)
                    if app._automation_batch_attempt == 0:
                        app._automation_comment_failure(
                            "AF_KEY_EMPTY", "首次 af_key 为空"
                        )
                        return False
                    return True

                with patch("gui.threading.Thread", ImmediateThread), patch(
                    "gui.deferred_retry_delay_seconds", return_value=0
                ), patch.object(
                    app, "_automation_prepare_g99_task_sync", return_value=True
                ), patch.object(
                    app, "_automation_process_current_task_sync", side_effect=process
                ), patch.object(
                    app, "_automation_cleanup_current_app_sync"
                ), patch.object(
                    app, "_automation_finish_checkpoint_task"
                ) as finish_checkpoint, patch(
                    "gui.add_automation_comment_once"
                ) as add_comment:
                    app._automation_start_batch_queue(
                        [("item-1", task)],
                        start_index=0,
                        resume_stage="queued",
                    )

                assert attempts == [0, 1]
                add_comment.assert_not_called()
                finish_checkpoint.assert_called_once()
                assert finish_checkpoint.call_args.kwargs["success"] is True
        finally:
            root.destroy()


class TestAppInit:
    def test_default_config_paths_are_portable(self):
        from pathlib import Path
        from gui import CONFIG_DEFAULT, WORK_DIR_DEFAULT

        assert CONFIG_DEFAULT == str(Path.home() / "APK Tool" / "config.json")
        assert WORK_DIR_DEFAULT == str(Path.home() / "APK Tool")

    def test_creates_main_window_with_title(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert "APK" in root.title()
        finally:
            root.destroy()

    def test_private_cp_candidate_button_is_hidden_by_default(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch("gui.private_feature_enabled", return_value=False), \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert app._cp_candidate_btn is None
                assert app._precheck_auto_adapt_btn.winfo_manager() == ""
                tab_labels = [
                    app._main_notebook.tab(tab_id, "text")
                    for tab_id in app._main_notebook.tabs()
                ]
                assert "自动化适配" not in tab_labels
        finally:
            root.destroy()

    def test_private_cp_candidate_button_is_available_when_enabled(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch("gui.private_feature_enabled", return_value=True), \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert app._cp_candidate_btn is not None
                assert app._precheck_auto_adapt_btn.winfo_manager() == "pack"
                tab_labels = [
                    app._main_notebook.tab(tab_id, "text")
                    for tab_id in app._main_notebook.tabs()
                ]
                assert "自动化适配" in tab_labels
        finally:
            root.destroy()

    def test_cp_candidate_dialog_filters_priority_and_preserves_selection(self):
        root = tk.Tk()
        try:
            from tkinter import ttk
            from gui import APKToolApp

            candidates = [
                {
                    "package_name": "com.high.game",
                    "priority": "高",
                    "selection_group": "高概率",
                    "score": 75,
                    "default_selected": True,
                    "has_iap": True,
                    "has_ads": True,
                    "category": "游戏/益智",
                    "reason": "高优先级",
                },
                {
                    "package_name": "com.low.game",
                    "priority": "低",
                    "selection_group": "普通候选",
                    "score": 40,
                    "default_selected": False,
                    "has_iap": False,
                    "has_ads": True,
                    "category": "普通包名",
                    "reason": "低优先级",
                },
            ]

            def descendants(widget):
                result = []
                for child in widget.winfo_children():
                    result.append(child)
                    result.extend(descendants(child))
                return result

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._show_cp_candidate_dialog(
                    {
                        "candidates": candidates,
                        "unassigned_count": 2,
                        "high_priority_count": 1,
                        "recommended_count": 1,
                        "quick_black_count": 0,
                        "default_selected_count": 1,
                    },
                    api_url="http://example.test/cp_adapt/list",
                    x_token="x",
                    token="fixed",
                )
                dialog = next(
                    child for child in root.winfo_children() if isinstance(child, tk.Toplevel)
                )
                widgets = descendants(dialog)
                count_label = next(
                    widget
                    for widget in widgets
                    if isinstance(widget, ttk.Label)
                    and "当前已勾选" in str(widget.cget("text"))
                )
                assert count_label.cget("text") == "当前已勾选 1 / 2 个 CP"

                tree = next(widget for widget in widgets if isinstance(widget, ttk.Treeview))
                priority_filter = next(
                    widget for widget in widgets if isinstance(widget, ttk.Combobox)
                )

                def filter_by(priority):
                    priority_filter.set(priority)
                    priority_filter.event_generate("<<ComboboxSelected>>")

                root.update()
                assert priority_filter.get() == "全部"
                assert tree.get_children() == ("0", "1")
                filter_by("低")
                assert tree.get_children() == ("1",)
                assert count_label.cget("text") == "当前已勾选 1 / 2 个 CP（1 个在当前筛选中隐藏）"
                filter_by("中")
                assert tree.get_children() == ()
                assert any(
                    isinstance(widget, ttk.Label)
                    and widget.cget("text") == "当前优先级无候选包体"
                    for widget in widgets
                )

                clear_button = next(
                    widget
                    for widget in widgets
                    if isinstance(widget, ttk.Button)
                    and widget.cget("text") == "清空选择"
                )
                clear_button.invoke()
                assert count_label.cget("text") == "当前已勾选 0 / 2 个 CP"
                filter_by("高")
                assert tree.get_children() == ("0",)
                assert tree.set("0", "selected") == "☐"
                root.update_idletasks()
                x, y, _, _ = tree.bbox("0", "selected")
                tree.event_generate("<ButtonRelease-1>", x=x + 2, y=y + 2)
                assert tree.set("0", "selected") == "☑"

                filter_by("全部")
                assert tree.get_children() == ("0", "1")
                assert tree.set("0", "selected") == "☑"
                assert tree.set("1", "selected") == "☐"

                filter_by("低")
                restore_button = next(
                    widget for widget in widgets
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "恢复默认勾选"
                )
                clear_button.invoke()
                restore_button.invoke()
                submit_button = next(
                    widget for widget in widgets
                    if isinstance(widget, ttk.Button)
                    and widget.cget("text") == "将勾选的 1 个 CP 分配为 rain"
                )
                with patch("gui.messagebox.askyesno", return_value=True), \
                     patch("gui.threading.Thread", ImmediateThread), \
                     patch.object(app, "_safe_after"), \
                     patch("gui.assign_cp_candidates", return_value={}) as assign:
                    submit_button.invoke()
                assign.assert_called_once_with(
                    ["com.high.game"], api_url="http://example.test/cp_adapt/list",
                    x_token="x", token="fixed", assignee="rain", user_name="rain",
                )
        finally:
            root.destroy()

    def test_loads_remembered_config_and_work_dir(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.load_gui_settings", return_value={
                "config_path": "/tmp/remembered/config.json",
                "work_dir": "/tmp/remembered",
            }), patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert app.config_path_var.get() == "/tmp/remembered/config.json"
                assert app.work_dir_var.get() == "/tmp/remembered"
        finally:
            root.destroy()

    def test_loads_remembered_sync_settings(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            settings = {
                "sync_sheet_id": "saved-sheet",
                "sync_sheet_name": "26年7-8月",
                "sync_project_gid": "saved-project",
                "sync_asana_pat": "saved-pat",
                "sync_sa_file": "/tmp/saved-sa.json",
                "sync_proxy_url": "http://127.0.0.1:9999",
                "sync_parent_task_gid": "saved-parent",
                "sync_use_configured_parent": True,
                "sync_cp_adapt_api_url": "http://example.test/list",
                "sync_cp_adapt_x_token": "saved-x-token",
                "sync_cp_adapt_token": "saved-token",
                "sync_cp_adapt_assign": "rain",
            }
            with patch("gui.load_gui_settings", return_value=settings), \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)

                assert app.sheet_id_var.get() == "saved-sheet"
                assert app.sheet_name_var.get() == "26年7-8月"
                assert app.project_gid_var.get() == "saved-project"
                assert app.asana_pat_var.get() == "saved-pat"
                assert app.sa_file_var.get() == "/tmp/saved-sa.json"
                assert app.proxy_url_var.get() == "http://127.0.0.1:9999"
                assert app.parent_task_gid_var.get() == "saved-parent"
                assert app.use_configured_parent_var.get() is True
                assert app.cp_adapt_api_url_var.get() == "http://example.test/list"
                assert app.cp_adapt_x_token_var.get() == "saved-x-token"
                assert app.cp_adapt_token_var.get() == "saved-token"
                assert app.cp_adapt_assign_var.get() == "rain"
        finally:
            root.destroy()

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (
                "https://app.asana.com/1/1000000000000003/inbox/1215092689545020/"
                "item/1217521692661986/story/1217521755962741",
                "1217521692661986",
            ),
            (
                "https://app.asana.com/1/1000000000000003/project/1000000000000002/"
                "task/1216098488026009",
                "1216098488026009",
            ),
            (
                "https://app.asana.com/0/1000000000000002/1216098488026009",
                "1216098488026009",
            ),
            ("1217521692661986", "1217521692661986"),
        ],
    )
    def test_extract_asana_task_gid(self, value, expected):
        from gui import extract_asana_task_gid

        assert extract_asana_task_gid(value) == expected

    def test_extract_asana_task_gid_rejects_non_task_url(self):
        from gui import extract_asana_task_gid

        with pytest.raises(ValueError):
            extract_asana_task_gid("https://app.asana.com/1/workspace/inbox")

    def test_parent_task_url_button_fills_and_saves_gid(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"), patch("gui.save_gui_settings") as save:
                app = APKToolApp(root)
                app.parent_task_url_var.set(
                    "https://app.asana.com/1/1000000000000003/inbox/1215092689545020/"
                    "item/1217521692661986/story/1217521755962741"
                )

                app._on_fill_parent_task_gid_from_url()

                assert app.parent_task_gid_var.get() == "1217521692661986"
                assert app._settings["sync_parent_task_gid"] == "1217521692661986"
                assert app.use_configured_parent_var.get() is True
                assert app._settings["sync_use_configured_parent"] is True
                assert "已填充并保存" in app.parent_task_url_status_label.cget("text")
                save.assert_called()
        finally:
            root.destroy()

    def test_has_url_entry_widget(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert app.url_entry is not None
                assert isinstance(app.url_entry, tk.Entry)
        finally:
            root.destroy()

    def test_has_qr_button(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                # 按钮已改为内联创建，验证生成二维码方法存在
                assert hasattr(app, "_on_generate_qr")
        finally:
            root.destroy()

    def test_has_push_button(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert hasattr(app, "_on_push_apk")
        finally:
            root.destroy()

    def test_has_adb_tab_widgets(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert hasattr(app, "pkg_entry")
                assert hasattr(app, "appid_entry")
                assert hasattr(app, "task_uuid_var")
                assert hasattr(app, "output_text")
                assert hasattr(app, "uid_var")
                assert hasattr(app, "app_bitness_var")
                assert hasattr(app, "_on_get_app_bitness")
                assert hasattr(app, "_on_fix_zygotehole_permissions")
                assert hasattr(app, "_stop_command_btn")
                assert hasattr(app, "cleanup_preview_text")
        finally:
            root.destroy()

    def test_has_google_play_precheck_tab_widgets(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert hasattr(app, "precheck_task_tree")
                assert hasattr(app, "precheck_input")
                assert hasattr(app, "precheck_output")
                assert tuple(app.precheck_task_tree.cget("displaycolumns")) == (
                    "order",
                    "package",
                    "status",
                )
                assert hasattr(app, "_on_load_today_asana_tasks")
                assert hasattr(app, "_on_start_precheck")
                assert hasattr(app, "_on_start_batch_precheck")
                assert app._precheck_batch_btn.cget("text") == "批量预检今日待处理"
                assert (
                    app._precheck_auto_adapt_btn.cget("text")
                    == "批量预检并自动适配"
                )
                assert app.precheck_auto_install_var.get() is True
                assert app.precheck_download_limit_var.get() == "6"
                assert (
                    app._automation_batch_btn.cget("text")
                    == "批量自动适配（含待处理/待人工）"
                )
        finally:
            root.destroy()

    def test_adb_action_button_order(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                labels = [button.cget("text") for button in app._op_buttons]
                assert labels == [
                    "预览清理",
                    "一键清理第三方包",
                    "推送 Config",
                    "执行 zygote_build",
                    "获取应用 UID",
                    "检测应用位数",
                    "清除应用数据并停止",
                    "强制停止",
                    "打开应用",
                    "清除 Play Store 数据",
                    "修复 zygotehole 权限",
                    "取消当前游戏注入",
                ]
        finally:
            root.destroy()

    def test_clear_cache_keeps_buttons_enabled(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            expected_cmd = ["adb", "shell", "pm", "clear", "com.example.app"]
            with patch("gui.check_device", return_value=True), \
                 patch("gui.build_clear_cache_cmd", return_value=expected_cmd) as mock_build, \
                 patch.object(APKToolApp, "_run_command") as mock_run, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.pkg_entry.delete(0, tk.END)
                app.pkg_entry.insert(0, "com.example.app")

                app._on_clear_cache()

                mock_build.assert_called_once_with("com.example.app")
                mock_run.assert_called_once_with(
                    expected_cmd, timeout=8, disable_buttons=False
                )
        finally:
            root.destroy()

    def test_get_uid_outputs_only_uid_summary(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.pkg_entry.delete(0, tk.END)
                app.pkg_entry.insert(0, "com.example.app")

                with patch("gui.check_device", return_value=True), \
                     patch("gui.get_app_uid", return_value=(True, "10323")) as mock_get_uid, \
                    patch("gui.threading.Thread", ImmediateThread):
                    app._on_get_uid()

                mock_get_uid.assert_called_once_with("com.example.app")
                assert app.uid_var.get() == "10323"
                output = app.output_text.get("1.0", tk.END)
                assert "[UID] com.example.app: 10323" in output
                assert "ContentProvider" not in output
        finally:
            root.destroy()

    def test_stop_current_command_terminates_proc_and_restores_buttons(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                proc = MagicMock()
                proc.poll.return_value = None
                app._current_command_proc = proc
                app._set_buttons_state(False)

                app._on_stop_current_command()

                proc.terminate.assert_called_once_with()
                proc.wait.assert_called_once_with(timeout=1)
                assert app._current_command_proc is None
                assert str(app._stop_command_btn.cget("state")) == tk.DISABLED
        finally:
            root.destroy()

    def test_has_status_label(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert app.status_label is not None
        finally:
            root.destroy()

    def test_tab_order(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                notebook = next(
                    child for child in root.winfo_children()
                    if isinstance(child, tk.ttk.Notebook)
                )
                assert [notebook.tab(tab_id, "text") for tab_id in notebook.tabs()] == [
                    "APK 工具",
                    "页面预检",
                    "ADB 指令",
                    "自动化脚本",
                    "自动化适配",
                    "当日总结",
                    "数据同步",
                ]
                assert app.automation_replay_timeout_var.get() == "300"
        finally:
            root.destroy()

    def test_daily_summary_panda_button_shows_and_copies_report(self):
        from datetime import date, datetime
        from types import SimpleNamespace
        from gui import APKToolApp, SHANGHAI_TZ

        root = tk.Tk()
        try:
            app = APKToolApp(root)
            app._main_notebook.select(app._daily_summary_tab)
            root.update()
            assert app.daily_summary_date_var.get() == datetime.now(SHANGHAI_TZ).date().isoformat()
            app.daily_summary_date_var.set("2026-12-01")
            app.project_gid_var.set("99")
            app.asana_pat_var.set("test-pat")
            report = "12.1 rain com.demo聚合/动作适配com.demo 聚合回放失败\n\nhttps://app.asana.com/0/99/34/55/f"
            with patch("gui.threading.Thread", ImmediateThread), \
                 patch("gui.generate_daily_asana_panda_issues", return_value={
                     "section_name": "12.1执行", "task_count": 1, "issue_count": 1, "text": report,
                 }) as generate:
                app._daily_panda_issues_btn.invoke()
            assert generate.call_args.args[1:] == ("99", date(2026, 12, 1))
            assert "1 条 @panda 问题" in app._daily_summary_status.cget("text")
            assert app.daily_summary_text.get("1.0", "end-1c") == report
            assert str(app._daily_panda_issues_btn.cget("state")) == tk.NORMAL
            assert app._daily_summary_result_frame.cget("text") == "输出预览 · 2026-12-01"
            url = report.splitlines()[-1]
            assert tuple(map(str, app.daily_summary_text.tag_ranges("asana_link"))) == ("3.0", f"3.{len(url)}")
            root.update_idletasks()
            x, y, _, _ = app.daily_summary_text.bbox("3.1")
            with patch("webbrowser.open") as open_url:
                app._open_daily_summary_link(SimpleNamespace(x=x + 1, y=y + 1))
            open_url.assert_called_once_with(url)

            buttons = {widget.cget("text"): widget
                       for widget in app._daily_panda_issues_btn.master.winfo_children()
                       if isinstance(widget, tk.ttk.Button)}
            assert list(buttons) == ["生成总结", "生成 @panda 问题", "一键复制"]
            copy_button = buttons["一键复制"]
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copy:
                copy_button.invoke()
            copy.assert_called_once_with(report)
            assert "1 条 @panda 问题" in app._daily_summary_status.cget("text")

            partial = {"task_count": 2, "read_count": 1, "issue_count": 1,
                       "failed_tasks": [{"gid": "35"}], "text": report}
            complete = {**partial, "read_count": 2, "failed_tasks": []}
            with patch("gui.threading.Thread", ImmediateThread), \
                 patch("gui.generate_daily_asana_panda_issues", side_effect=[
                     partial, complete, RuntimeError("连接失败"),
                 ]) as generate:
                app._daily_panda_issues_btn.invoke()
                assert "1 个任务读取失败" in app._daily_summary_status.cget("text")
                app._daily_panda_issues_btn.invoke()
                assert generate.call_args.kwargs == {}
                assert "已读取 2/2 个任务" in app._daily_summary_status.cget("text")
                app._daily_panda_issues_btn.invoke()
            assert "生成失败" in app._daily_summary_status.cget("text")
            assert app.daily_summary_text.get("1.0", "end-1c") == ""
            assert str(copy_button.cget("state")) == tk.DISABLED
        finally:
            root.destroy()


class TestGooglePlayPrecheckActions:
    @pytest.mark.parametrize("entry", ["single", "batch", "open_page"])
    def test_vpn_failure_blocks_precheck_and_result_writes(self, entry):
        from gui import APKToolApp
        from auto_asana.main import AsanaPrecheckTask
        root = tk.Tk()
        try:
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
            app._safe_after = lambda _delay, callback, *args: callback(*args)
            app.precheck_input.set("com.upfsaw.jivrashiftpuz.zawgamelogix")
            app.project_gid_var.set("project")
            app.asana_pat_var.set("dummy-pat")
            task = AsanaPrecheckTask(
                gid="task", name="test", package_name=app.precheck_input.get(),
                up2_appid="", gp_link="",
            )
            app._precheck_batch_queue_from_selection = MagicMock(
                return_value=([("row", task)], 1)
            )
            app._refresh_completed_background_downloads = MagicMock()
            app._selected_precheck_task = MagicMock(return_value=("row", task))
            app._run_precheck_with_unknown_retry = MagicMock()
            app._install_after_precheck = MagicMock()
            app._submit_precheck_blacklist = MagicMock()
            app._start_automation_after_precheck = MagicMock()
            with patch("gui.ensure_clash_vpn_connected", return_value={
                "ok": False, "message": "Clash VPN 启动超时",
            }), patch("gui.threading.Thread", ImmediateThread), \
                 patch("gui.build_asana_client"), \
                 patch("gui.open_google_play_page") as open_page, \
                 patch("gui.add_precheck_comment_once") as comment:
                if entry == "single":
                    app._on_start_precheck()
                elif entry == "batch":
                    app._on_start_batch_precheck(start_automation_after=True)
                else:
                    app._on_precheck_open_page()
            open_page.assert_not_called()
            comment.assert_not_called()
            app._run_precheck_with_unknown_retry.assert_not_called()
            app._install_after_precheck.assert_not_called()
            app._submit_precheck_blacklist.assert_not_called()
            app._start_automation_after_precheck.assert_not_called()
            assert "Clash VPN 启动超时" in app._precheck_status.cget("text")
            assert not app._precheck_running
        finally:
            root.destroy()

    def test_g99_combo_only_routes_precheck_to_apkcombo(self):
        from gui import APKToolApp

        expected = {"code": "APKCOMBO_AVAILABLE", "package_name": "com.g99.game"}
        profile = {
            "connected": True,
            "model": "G99",
            "use_apkcombo_only": True,
        }
        with patch(
            "gui.run_apkcombo_only_precheck", return_value=expected
        ) as apkcombo_precheck, patch("gui.run_google_play_precheck") as play_precheck:
            app = APKToolApp.__new__(APKToolApp)
            app._third_party_download_mode = "apkcombo"
            result = app._run_precheck_for_connected_device(
                "com.g99.game",
                device_profile=profile,
            )

        assert result == {**expected, 'play_download_unavailable': True}
        apkcombo_precheck.assert_called_once_with(
            "com.g99.game", device_profile=profile
        )
        play_precheck.assert_not_called()

    def test_unknown_precheck_reopens_once_and_uses_recovered_result(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        first = {
            "code": "UNKNOWN",
            "detail": "没有取得足够的 Play Store 页面信息。",
            "package_name": "com.example.game",
        }
        recovered = {
            "code": "HAS_ADS",
            "detail": "页面明确标注包含广告。",
            "package_name": "com.example.game",
            "evidence": ["发现包含广告标识"],
        }
        progress = MagicMock()
        with patch.object(
            app,
            "_run_precheck_for_connected_device",
            side_effect=[first, recovered],
        ) as precheck, patch("gui.time.sleep") as sleep:
            result = app._run_precheck_with_unknown_retry(
                "com.example.game",
                on_retry=progress,
            )

        assert result["code"] == "HAS_ADS"
        assert result["precheck_retry"] == {
            "performed": True,
            "first_code": "UNKNOWN",
            "retry_code": "HAS_ADS",
        }
        assert any(
            "自动重新打开页面后复检成功" in item
            for item in result["evidence"]
        )
        assert precheck.call_count == 2
        sleep.assert_called_once_with(3)
        progress.assert_called_once()

    def test_conclusive_precheck_is_not_retried(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        conclusive = {
            "code": "IAP_ONLY",
            "detail": "仅检测到应用内购。",
        }
        with patch.object(
            app,
            "_run_precheck_for_connected_device",
            return_value=conclusive,
        ) as precheck, patch("gui.time.sleep") as sleep:
            result = app._run_precheck_with_unknown_retry("com.example.game")

        assert result == conclusive
        precheck.assert_called_once()
        sleep.assert_not_called()

    def test_unknown_retry_still_unknown_records_explicit_reason(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        unknown = {
            "code": "UNKNOWN",
            "detail": "没有取得足够的 Play Store 页面信息。",
            "evidence": [],
        }
        with patch.object(
            app,
            "_run_precheck_for_connected_device",
            side_effect=[dict(unknown), dict(unknown)],
        ), patch("gui.time.sleep"):
            result = app._run_precheck_with_unknown_retry("com.example.game")

        assert result["code"] == "UNKNOWN"
        assert "已自动重新打开同一页面复检一次" in result["detail"]
        assert any(
            "首次检查与自动复检均未取得足够" in item
            for item in result["evidence"]
        )

    def test_selected_asana_task_keeps_only_package_as_internal_action_value(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                result = {
                    "section_name": "7.30执行",
                    "tasks": [
                        AsanaPrecheckTask(
                            gid="task-1",
                            name="聚合/动作适配com.example.game",
                            package_name="com.example.game",
                            up2_appid="up2",
                            gp_link="https://play.google.com/store/apps/details?id=com.example.game",
                        )
                    ],
                }

                app._render_today_asana_tasks(result)

                assert app.precheck_input.get() == "com.example.game"
                assert "1 个任务" in app._precheck_asana_status.cget("text")
        finally:
            root.destroy()

    def test_package_search_immediately_selects_and_reveals_matching_row(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=package_name,
                    up2_appid=f"appid-{index}",
                    gp_link=(
                        "https://play.google.com/store/apps/details?id="
                        + package_name
                    ),
                )
                for index, package_name in enumerate(
                    [
                        "com.first.game",
                        "com.target.puzzle",
                        "com.last.game",
                    ],
                    start=1,
                )
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "9.2执行", "tasks": tasks}
                )

                app.precheck_search_var.set("com.target.puzzle")

                item_id, selected_task = app._selected_precheck_task()
                assert selected_task.gid == "task-2"
                assert app.precheck_task_tree.focus() == item_id
                assert app.precheck_input.get() == "com.target.puzzle"
                assert app.precheck_search_var.get() == "com.target.puzzle"
                assert app._precheck_search_status.cget("text") == "已定位 1/1"
                assert app._precheck_manual_selection is True
        finally:
            root.destroy()

    def test_selecting_package_row_syncs_visible_search_field(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid="selected-task",
                    name="selected-task",
                    package_name="com.selected.package",
                    up2_appid="appid",
                    gp_link="",
                )
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "9.2执行", "tasks": tasks}
                )

                assert app.precheck_search_var.get() == "com.selected.package"
                assert app._selected_precheck_task()[1].package_name == (
                    "com.selected.package"
                )
        finally:
            root.destroy()

    def test_partial_package_search_enter_cycles_matches(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"match-{index}",
                    name=f"match-{index}",
                    package_name=package_name,
                    up2_appid="appid",
                    gp_link="",
                )
                for index, package_name in enumerate(
                    ["com.alpha.puzzle", "com.beta.puzzle", "com.other.game"],
                    start=1,
                )
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "9.2执行", "tasks": tasks}
                )

                app.precheck_search_var.set("puzzle")
                assert app._selected_precheck_task()[1].gid == "match-1"
                app._on_precheck_search_next()

                assert app._selected_precheck_task()[1].gid == "match-2"
                assert app._precheck_search_status.cget("text") == "已定位 2/2"
        finally:
            root.destroy()


class TestAutomationBatchActions:

    def test_partial_replay_success_comment_preserves_unverified_format(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_current_task_gid = lambda: "task-1"
        app._automation_current_package_name = lambda: "com.demo"
        app._automation_asana_client = lambda: object()
        app._automation_finish_report = MagicMock()
        app._automation_write_sheet_outcome_sync = MagicMock()
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        result = {
            "ok": True,
            "partial_success": True,
            "message": "聚合适配通过：插屏广告回放成功；激励视频未观察到请求",
            "interstitial": {"required": True, "displayed": True},
            "rewarded": {
                "required": True, "displayed": False,
                "request_observed": False,
            },
        }
        with patch("gui.add_automation_comment_once", return_value=True) as add_comment:
            app._automation_comment_success(result)

        assert app._automation_last_result_code == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
        app._automation_finish_report.assert_called_once_with(
            "success", "AGGREGATION_REPLAY_PARTIAL_SUCCESS", result["message"]
        )
        comment = add_comment.call_args.args[3]
        assert "插屏广告：回放成功" in comment
        assert "激励视频：未观察到目标广告请求，未验证" in comment
        assert "激励视频：回放成功" not in comment

    def test_partial_replay_policy_finishes_without_retrying_other_format(self):
        import threading
        from gui import APKToolApp, INTERSTITIAL, REWARDED

        app = object.__new__(APKToolApp)
        app._automation_stop_event = threading.Event()
        app._automation_fields = {
            "插屏聚合id": "inter-1",
            "激励视频聚合id": "reward-1",
        }
        app._automation_replay_id_candidates = {
            INTERSTITIAL: ("inter-1",),
            REWARDED: ("reward-1",),
        }
        app._automation_report_event = MagicMock()
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_replay_sync = MagicMock(return_value={
            "ok": False,
            "code": "REPLAY_NOT_TRIGGERED",
            "interstitial": {
                "required": True, "displayed": True, "request_observed": True,
            },
            "rewarded": {
                "required": True, "displayed": False, "request_observed": False,
            },
        })

        result = app._automation_replay_with_id_rotation_sync()

        assert result["ok"] is True
        assert result["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
        app._automation_replay_sync.assert_called_once_with()
        assert result["rewarded"]["displayed"] is False
    def test_single_extract_requeues_missing_package_and_finishes_report(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp, AutomationTaskRequeued

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.missing")
                with patch("gui.threading.Thread", ImmediateThread), patch.object(
                    app,
                    "_automation_prepare_detection_sync",
                    side_effect=AutomationTaskRequeued(
                        "未安装: com.example.missing"
                    ),
                ), patch.object(
                    app, "_automation_cleanup_current_app_sync"
                ), patch.object(
                    app, "_automation_mark_failed"
                ) as mark_failed, patch.object(
                    app, "_automation_finish_report"
                ) as finish_report:
                    app._automation_extract_fields()

                mark_failed.assert_not_called()
                finish_report.assert_called_once_with(
                    "requeued",
                    "TARGET_APP_NOT_INSTALLED",
                    "未安装: com.example.missing；已退回待处理，等待重新下载安装",
                )
                assert app._automation_status.cget("text") == "应用未安装，已退回待处理"
        finally:
            root.destroy()

    def test_single_extract_unexpected_preparation_error_finishes_report(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.broken")
                with patch("gui.threading.Thread", ImmediateThread), patch.object(
                    app,
                    "_automation_prepare_detection_sync",
                    side_effect=RuntimeError("构建脚本执行失败"),
                ), patch.object(
                    app, "_automation_cleanup_current_app_sync"
                ), patch.object(
                    app, "_automation_finish_report"
                ) as finish_report:
                    app._automation_extract_fields()

                finish_report.assert_called_once_with(
                    "failed",
                    "AUTOMATION_PREPARE_FAILED",
                    "聚合参数提取失败: 构建脚本执行失败",
                )
                assert app._automation_status.cget("text") == "参数提取异常"
        finally:
            root.destroy()

    def test_selected_precheck_task_is_written_to_shared_adb_config(self, tmp_path):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            config_path = tmp_path / "config.json"
            config_path.write_text(
                json.dumps({"data": [{"preserved": "value"}]}),
                encoding="utf-8",
            )
            task = AsanaPrecheckTask(
                gid="task-selected",
                name="selected",
                package_name="com.selected.game",
                up2_appid="selected-appid",
                gp_link="",
            )

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.config_path_var.set(str(config_path))
                app._safe_after = lambda _delay, callback, *args: callback(*args)

                def start_monitor(pattern, **kwargs):
                    app._logcat_proc = MagicMock()

                with patch("gui.threading.Thread", ImmediateThread), patch(
                    "gui.check_device", return_value=True
                ), patch(
                    "gui.build_push_config_cmd", return_value=["adb", "push", "config"]
                ) as build_push, patch(
                    "gui.get_app_uid", return_value=(True, "10456")
                ) as get_uid, patch.object(
                    app, "_automation_run_command_sync"
                ) as run_command, patch.object(
                    app, "_start_logcat_stream", side_effect=start_monitor
                ) as start_logcat, patch.object(
                    app,
                    "_selected_precheck_task",
                    return_value=("item-selected", task),
                ):
                    app._automation_use_selected_precheck_task()

            saved = json.loads(config_path.read_text(encoding="utf-8"))
            assert saved["data"][0]["packageName"] == "com.selected.game"
            assert saved["data"][0]["appId"] == "selected-appid"
            assert saved["data"][0]["taskUUID"] == "mediation_test_snow"
            assert saved["data"][0]["preserved"] == "value"
            assert app.pkg_entry.get() == "com.selected.game"
            assert app.appid_entry.get() == "selected-appid"
            assert app.task_uuid_var.get() == "mediation_test_snow"
            build_push.assert_called_once_with(str(config_path))
            run_command.assert_called_once_with(
                ["adb", "push", "config"],
                timeout=30,
                respect_control=False,
            )
            get_uid.assert_called_once_with("com.selected.game")
            assert app.uid_var.get() == "10456"
            start_logcat.assert_called_once_with(
                "ZGSDK.AutoDetector", require_uid=True
            )
            assert "正在监控" in app._automation_status.cget("text")
        finally:
            root.destroy()

    def test_selected_task_push_failure_does_not_reuse_uid_or_start_monitor(
        self, tmp_path
    ):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            config_path = tmp_path / "config.json"
            config_path.write_text('{"data": [{}]}', encoding="utf-8")
            task = AsanaPrecheckTask(
                gid="task-failed-push",
                name="failed-push",
                package_name="com.failed.push",
                up2_appid="failed-push-appid",
                gp_link="",
            )

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.config_path_var.set(str(config_path))
                app._cached_uid = "10001"
                app.uid_var.set("10001")
                app._safe_after = lambda _delay, callback, *args: callback(*args)
                with patch("gui.threading.Thread", ImmediateThread), patch(
                    "gui.check_device", return_value=True
                ), patch.object(
                    app,
                    "_automation_run_command_sync",
                    side_effect=RuntimeError("设备拒绝推送"),
                ), patch(
                    "gui.get_app_uid"
                ) as get_uid, patch.object(
                    app, "_start_logcat_stream"
                ) as start_logcat, patch.object(
                    app,
                    "_selected_precheck_task",
                    return_value=("item-failed", task),
                ):
                    app._automation_use_selected_precheck_task()

                assert app._cached_uid is None
                assert app.uid_var.get() == ""
                get_uid.assert_not_called()
                start_logcat.assert_not_called()
                assert "推送/UID 获取失败" in app._automation_status.cget("text")
        finally:
            root.destroy()

    def test_switching_task_stops_old_listener_before_uid_reset(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                old_proc = MagicMock()
                app._logcat_proc = old_proc
                app._active_pattern = "ZGSDK.AutoDetector"
                app._cached_uid = "011"
                app.uid_var.set("011")
                app._automation_fields = {
                    "ok": True,
                    "最终判断": "MAX聚合",
                    "插屏聚合id": "old-inter-id",
                }
                app._automation_render_fields(app._automation_fields)
                old_context_version = app._automation_context_version
                task = AsanaPrecheckTask(
                    gid="task-b",
                    name="task-b",
                    package_name="com.package.b",
                    up2_appid="appid-b",
                    gp_link="",
                )

                with patch("gui.stop_logcat_stream") as stop_stream:
                    app._automation_switch_task_sync("item-b", task)

                stop_stream.assert_called_once_with(old_proc)
                assert app._logcat_proc is None
                assert app._cached_uid is None
                assert app.uid_var.get() == ""
                assert app.automation_package_var.get() == "com.package.b"
                assert app._automation_fields == {}
                assert app.automation_fields_text.get("1.0", tk.END).strip() == ""
                assert app._automation_field_status.cget("text") == "尚未提取"
                assert app._automation_context_version == old_context_version + 1
        finally:
            root.destroy()

    def test_delayed_old_task_fields_cannot_repopulate_new_task(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                old_context_version = app._automation_context_version
                app._automation_clear_detected_fields()

                app._automation_render_fields(
                    {
                        "ok": True,
                        "最终判断": "MAX聚合",
                        "插屏聚合id": "old-inter-id",
                    },
                    old_context_version,
                )

                assert app.automation_fields_text.get("1.0", tk.END).strip() == ""
                assert app._automation_field_status.cget("text") == "尚未提取"
        finally:
            root.destroy()

    def test_batch_pause_button_toggles_pause_and_resume(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._automation_batch_active = True
                app._automation_set_running(True)

                app._automation_toggle_pause()
                assert app._automation_pause_event.is_set()
                assert app._automation_pause_btn.cget("text") == "继续队列"

                app._automation_toggle_pause()
                assert not app._automation_pause_event.is_set()
                assert app._automation_pause_btn.cget("text") == "暂停队列"
        finally:
            root.destroy()

    def test_automation_comments_use_immutable_active_task_target(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_task_gid_var.set("task-a")
                app.automation_package_var.set("com.example.a")
                app.automation_appid_var.set("appid-a")
                with patch.object(app._automation_report_store, "begin_task", return_value=""):
                    app._automation_begin_report("batch")

                # Simulate a delayed UI callback already painting task B while
                # task A's worker is still writing its terminal comment.
                app.automation_task_gid_var.set("task-b")
                app.automation_package_var.set("com.example.b")

                client = MagicMock()
                with patch.object(app, "_automation_asana_client", return_value=client), patch(
                    "gui.add_automation_comment_once"
                ) as add_comment:
                    app._automation_comment_failure("AUTOMATION_FAILED", "failed")

                assert add_comment.call_args.args[1] == "task-a"
        finally:
            root.destroy()

    def test_backend_submit_and_cleanup_use_immutable_active_package(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_task_gid_var.set("task-a")
                app.automation_package_var.set("com.example.a")
                app.automation_appid_var.set("appid-a")
                app._automation_fields = {
                    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                    "ok": True,
                    "最终判断": "MAX聚合",
                    "归因平台": "Adjust",
                    "插屏聚合id": "inter-a",
                }
                with patch.object(app._automation_report_store, "begin_task", return_value=""):
                    app._automation_begin_report("batch")

                # A delayed UI render has already changed the visible row to
                # B, while the worker is still submitting and cleaning up A.
                app.automation_package_var.set("com.example.b")
                app.automation_appid_var.set("appid-b")

                with patch(
                    "gui.submit_backend_via_api",
                    return_value={"ok": True, "code": "OK", "message": "ok"},
                ) as submit, patch.object(
                    app, "_automation_run_command_sync", return_value="Success"
                ) as run_command, patch.object(
                    app, "_automation_package_processes_sync", return_value=[]
                ):
                    result = app._automation_submit_backend_sync()
                    cleaned = app._automation_cleanup_current_app_sync("done")

                assert result["ok"] is True
                assert cleaned is True
                assert submit.call_args.args[1] == "com.example.a"
                assert "com.example.a" in run_command.call_args.args[0]
                assert "com.example.b" not in run_command.call_args.args[0]
        finally:
            root.destroy()

    def test_infrastructure_logcat_failure_stops_queue_without_asana_comment(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.game")
                failure = {
                    "ok": False,
                    "code": "LOGCAT_READ_TIMEOUT",
                    "message": "设备在线，但 Logcat 读取超时",
                    "fields": {
                        "ok": False,
                        "_runtime_code": "LOGCAT_READ_TIMEOUT",
                        "_transient": True,
                    },
                }

                with patch.object(
                    app, "_automation_prepare_detection_sync", return_value={}
                ), patch(
                    "gui.detect_aggregation_with_one_retry", return_value=failure
                ), patch.object(
                    app, "_automation_comment_failure"
                ) as comment, patch.object(
                    app, "_automation_mark_failed"
                ) as mark_failed:
                    result = app._automation_process_current_task_sync()

                assert result is False
                assert app._automation_stop_event.is_set()
                comment.assert_not_called()
                mark_failed.assert_not_called()
                assert "不写入 Asana" in app.automation_log_text.get("1.0", tk.END)
        finally:
            root.destroy()

    @pytest.mark.parametrize("login_code", ["GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW"])
    def test_google_login_is_manual_review_without_backend_submission(self, login_code):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                source = {
                    "package_name": "com.google.login.game",
                    "install_result": {"ok": True, "code": "INSTALLED"},
                }
                login_result = {
                    "ok": False,
                    "code": login_code,
                    "message": "应用只能通过 Google 登录进入，未发现免登录入口",
                }
                backend = {"ok": True, "code": "PRECHECK_BLACKLIST_SUBMITTED"}
                with patch(
                    "gui.run_app_launch_precheck", return_value=login_result
                ) as launch, patch.object(
                    app,
                    "_submit_precheck_blacklist",
                    side_effect=lambda result: {
                        **result,
                        "backend_blacklist": backend,
                    },
                ) as submit:
                    result = app._launch_check_after_install(source, 20)

                launch.assert_called_once()
                submit.assert_not_called()
                assert result["code"] == "GOOGLE_LOGIN_REVIEW"
                assert result["continue_adaptation"] is False
                assert "backend_blacklist" not in result
                assert APKToolApp._precheck_task_status_for_result(result) == "Google登录待人工确认"
        finally:
            root.destroy()

    def test_unresolved_login_entry_does_not_submit_blacklist(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            app = APKToolApp(root)
            source = {"package_name": "com.meta.inno.sticker", "install_result": {"ok": True}}
            review = {"ok": False, "code": "LOGIN_ENTRY_REVIEW", "message": "游客入口暂不可点击"}
            with patch("gui.run_app_launch_precheck", return_value=review), \
                 patch.object(app, "_submit_precheck_blacklist") as submit:
                result = app._launch_check_after_install(source, 20)
            submit.assert_not_called()
            assert result["code"] == "LOGIN_ENTRY_REVIEW"
            assert result["continue_adaptation"] is False
            assert app._precheck_task_status_for_result(result) == "登录入口待复检"
        finally:
            root.destroy()

    def test_stop_during_backend_step_never_enters_replay_or_writes_failure(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.game")
                app._automation_fields = {
                    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                    "ok": True,
                    "最终判断": "MAX聚合",
                    "归因平台": "Adjust",
                    "插屏聚合id": "inter-1",
                }

                def submit_then_stop():
                    app._automation_stop_event.set()
                    return {
                        "ok": False,
                        "code": "BACKEND_SUBMIT_FAILED",
                        "message": "未找到提交按钮",
                    }

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch.object(app, "_automation_fill_asana_sync"), \
                     patch.object(
                         app,
                         "_automation_submit_backend_sync",
                         side_effect=submit_then_stop,
                     ), \
                     patch.object(app, "_automation_replay_sync") as replay, \
                     patch.object(app, "_automation_comment_failure") as comment:
                    app._automation_run_post_detection()

                replay.assert_not_called()
                comment.assert_not_called()
                assert "不再进入聚合回放" in app.automation_log_text.get(
                    "1.0", tk.END
                )
        finally:
            root.destroy()

    def test_stop_after_detection_never_fills_asana_or_submits_backend(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.game")
                app._automation_fields = {}

                def detection_then_stop(*args, **kwargs):
                    app._automation_stop_event.set()
                    return {
                        "ok": True,
                        "fields": {
                            "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                            "最终判断": "MAX聚合",
                            "归因平台": "Adjust",
                            "初始Activity": "MainActivity",
                            "插屏聚合id": "inter-1",
                        },
                    }

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.detection_field_issue", return_value=("EMPTY", "empty")), \
                     patch("gui.detect_aggregation_with_one_retry", side_effect=detection_then_stop), \
                     patch.object(app, "_automation_prepare_detection_sync", return_value={}), \
                     patch.object(app, "_automation_fill_asana_sync") as fill_asana, \
                     patch.object(app, "_automation_submit_backend_sync") as submit:
                    app._automation_run_post_detection()

                fill_asana.assert_not_called()
                submit.assert_not_called()
                assert "不再回填 Asana" in app.automation_log_text.get("1.0", tk.END)
        finally:
            root.destroy()

    def test_unsupported_attribution_is_filled_submitted_and_skips_replay(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.solar.game")
                fields = {
                    "ok": True,
                    "最终判断": "MAX聚合",
                    "初始Activity": "MainActivity",
                    "归因平台": "SolarEngine",
                    "插屏聚合id": "inter-1",
                }
                detection = {
                    "ok": False,
                    "code": "UNSUPPORTED_ATTRIBUTION",
                    "message": "SolarEngine归因，暂不适配",
                    "fields": fields,
                }

                with patch.object(
                    app, "_automation_prepare_detection_sync", return_value=fields
                ), patch(
                    "gui.detect_aggregation_with_one_retry", return_value=detection
                ), patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app,
                    "_automation_clear_inferred_backend_sync",
                    return_value={"ok": True, "message": "后台已生效"},
                ) as submit, patch.object(
                    app, "_automation_replay_sync"
                ) as replay, patch.object(
                    app, "_automation_comment_business_outcome"
                ) as comment:
                    result = app._automation_process_current_task_sync()

                assert result is False
                fill_asana.assert_called_once_with(
                    allow_unsupported_attribution=True
                )
                submit.assert_called_once_with(note="归因为SolarEngine，暂不适配")
                replay.assert_not_called()
                comment.assert_called_once_with(
                    "UNSUPPORTED_ATTRIBUTION",
                    "SolarEngine归因，暂不适配\n包名：com.solar.game",
                )
                assert "跳过聚合回放" in app.automation_log_text.get(
                    "1.0", tk.END
                )
                assert app._automation_task_outcome == "other_attribution"
                assert app._automation_status.cget("text") == "其他归因"
        finally:
            root.destroy()

    @pytest.mark.parametrize("attribution", ["Tenjin", "Singular"])
    def test_empty_aggregation_other_attribution_persists_asana_and_backend_note(self, attribution):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_fields = {
            "最终判断": "未检测到主要聚合平台",
            "归因平台": attribution,
            "初始Activity": "com.unity3d.player.UnityPlayerActivity",
            "应用类型": "Unity",
        }
        package = "com.infinityfun.yatzychoochoo"
        note = f"{attribution}归因，且聚合类型识别为空，暂不适配"
        client = MagicMock()
        app._automation_current_package_name = lambda: package
        app._automation_current_task_gid = lambda: "task-1"
        app._automation_asana_client = lambda: client
        app._automation_task_notes = f"包名：{package}"
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = ""
        app._automation_log = MagicMock()
        app._automation_set_status = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_comment_business_outcome = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "后台备注已生效"}
        )
        app._automation_write_sheet_outcome_sync = MagicMock()
        app._automation_replay_sync = MagicMock()
        app._automation_submit_backend_sync = MagicMock()

        with patch("gui.private_feature_enabled", return_value=True):
            result = app._automation_complete_unsupported_attribution_sync(note)

        assert result is False
        assert app._automation_task_outcome == "other_attribution"
        client.tasks.update_task.assert_called_once()
        saved_notes = client.tasks.update_task.call_args.args[1]["notes"]
        assert f"归因平台:{attribution}" in saved_notes
        assert f"适配结论:{note}" in saved_notes
        app._automation_clear_inferred_backend_sync.assert_called_once_with(note=note)
        app._automation_comment_business_outcome.assert_called_once_with(
            "UNSUPPORTED_ATTRIBUTION", f"{note}\n包名：{package}"
        )
        app._automation_write_sheet_outcome_sync.assert_called_once_with("not_adapted", note)
        app._automation_replay_sync.assert_not_called()
        app._automation_submit_backend_sync.assert_not_called()

    def test_tradplus_uses_common_fill_submit_and_replay_tail(self):
        import threading
        from gui import APKToolApp
        app = object.__new__(APKToolApp)
        app._automation_fields = {
            "最终判断": "TradPlus聚合（日志与配置综合分析确认）",
            "初始Activity": "com.demo.MainActivity", "归因平台": "Adjust",
            "插屏聚合id": "tp-inter", "TradPlus APP ID": "tp-app",
        }
        app._automation_stop_event = threading.Event()
        app._automation_ensure_clash_vpn_sync = MagicMock()
        app._automation_prepare_replay_id_candidates = MagicMock()
        app._automation_save_checkpoint = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_log = MagicMock()
        app._automation_complete_unsupported_aggregation_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock()
        app._automation_confirm_cleanup_after_replay_sync = MagicMock(return_value=True)
        app._automation_comment_success = MagicMock()
        app._automation_handle_replay_result = MagicMock()
        calls = []
        app._automation_fill_asana_sync = lambda: calls.append("fill")
        def submit():
            calls.append("submit")
            return {"ok": True, "backend_readback_verified": True}
        app._automation_submit_backend_sync = submit
        def replay():
            calls.append("replay")
            return {"ok": True, "code": "AGGREGATION_REPLAY_SUCCESS"}
        app._automation_replay_with_id_rotation_sync = replay
        assert app._automation_execute_post_detection_sync() is True
        assert calls == ["fill", "submit", "replay"]
        app._automation_complete_unsupported_aggregation_sync.assert_not_called()
        app._automation_clear_inferred_backend_sync.assert_not_called()
        app._automation_comment_success.assert_called_once()

    def test_g99_confirmed_crash_submits_terminal_note_and_asana_evidence(self):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_batch_active = True
        app._automation_batch_device_profile = {"is_g99": True, "model": "G99"}
        app._automation_fields = {"最终判断": "", "应用类型": "Unity"}
        app._automation_current_package_name = lambda: "com.demo.crashed"
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = "item-1"
        app._automation_log = MagicMock()
        app._automation_set_status = MagicMock()
        app._set_precheck_task_status = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "后台备注已生效"}
        )
        app._automation_mark_failed = MagicMock()
        app._automation_comment_failure = MagicMock()
        app._automation_write_sheet_outcome_sync = MagicMock()
        detection = {
            "ok": False,
            "code": "APP_CRASHED",
            "message": "包体在自动化检测过程中闪退，暂不适配",
            "fields": app._automation_fields,
            "runtime": {
                "reason": "线程资源不足",
                "rule_id": "THREAD_RESOURCE_EXHAUSTED",
                "evidence_fingerprint": "fp-123",
                "summary": "pthread_create failed: Resource temporarily unavailable",
            },
        }

        assert app._automation_is_g99_confirmed_crash(detection) is True
        result = app._automation_complete_g99_crash_sync(detection)

        assert result is False
        fill_call = app._automation_fill_asana_sync.call_args
        assert fill_call.kwargs["allow_unsupported_attribution"] is True
        assert fill_call.kwargs["allow_missing_aggregation"] is True
        asana_detail = fill_call.kwargs["terminal_note"]
        assert "闪退，g99也闪退，暂不适配" in asana_detail
        assert "崩溃原因：线程资源不足" in asana_detail
        assert "规则编号：THREAD_RESOURCE_EXHAUSTED" in asana_detail
        assert "pthread_create failed" in asana_detail
        app._automation_comment_business_outcome.assert_called_once_with(
            "G99_APP_CRASHED", asana_detail
        )
        app._automation_clear_inferred_backend_sync.assert_called_once_with(
            note="闪退，g99也闪退，暂不适配"
        )
        app._automation_write_sheet_outcome_sync.assert_called_once_with(
            "not_adapted", "闪退，g99也闪退，暂不适配"
        )
        assert app._automation_task_outcome == "g99_crash_not_adapted"
        assert app._automation_last_result_code == "G99_APP_CRASHED"
        app._set_precheck_task_status.assert_called_once_with("item-1", "包体闪退")
        app._automation_mark_failed.assert_not_called()

    @pytest.mark.parametrize(
        ("device_profile", "code"),
        [
            ({"is_g99": False}, "APP_CRASHED"),
            ({"is_g99": True}, "APP_EXITED_DURING_AUTOMATION"),
            ({"is_g99": True}, "APP_LAUNCH_NOT_CONFIRMED"),
        ],
    )
    def test_g99_terminal_rule_rejects_non_g99_or_non_crash_results(
        self, device_profile, code
    ):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_batch_active = True
        app._automation_batch_device_profile = device_profile

        assert app._automation_is_g99_confirmed_crash({"code": code}) is False

    def test_g99_unconfirmed_launch_explains_why_crash_rule_did_not_run(self):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_context_version = 1
        app._automation_batch_active = True
        app._automation_current_package_name = lambda: "com.bright.pdf.qmom"
        app._automation_batch_device_profile = {"is_g99": True}
        app._automation_stop_event = threading.Event()
        app._automation_save_checkpoint = MagicMock()
        app._automation_set_batch_stage = MagicMock()
        app._automation_prepare_detection_sync = MagicMock(return_value={})
        app._automation_apply_manifest_attribution_fallback_sync = lambda result: result
        app._automation_apply_suspected_white_package_rule_sync = lambda result: result
        app._automation_render_fields = MagicMock()
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_mark_failed = MagicMock()
        app._automation_comment_failure = MagicMock()
        app._automation_persist_detected_failure_fields_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock()
        app._automation_current_task_gid = lambda: 'task-1'
        app._automation_current_appid = lambda: 'app-1'
        app._automation_report_event = MagicMock()
        app._automation_comment_review = MagicMock()
        app._automation_fill_asana_sync = MagicMock()
        for name in ('cp_adapt_api_url_var', 'cp_adapt_x_token_var', 'cp_adapt_token_var', 'cp_adapt_assign_var'):
            setattr(app, name, MagicMock(**{'get.return_value': 'test-value'}))
        detection = {
            "ok": False,
            "code": "APP_LAUNCH_NOT_CONFIRMED",
            "message": "启动应用后 25 秒内未检测到目标进程",
            "fields": {
                "ok": False,
                "_runtime_summary": "am_kill: force stop com.bright.pdf.qmom",
                "_runtime_reason": "应用任务被移除",
                "_runtime_rule_id": "TASK_REMOVED",
            },
        }
        with patch("gui.PackageRuntimeMonitor"), patch(
            "gui.detect_aggregation_with_one_retry", return_value=detection
        ), patch("gui.reconcile_detection_result", side_effect=lambda result: result), patch(
            'gui.private_feature_enabled', return_value=True
        ), patch('gui.clear_backend_adaptation_via_api', return_value={
            'ok': True, 'backend_record': {'attribution_platform': 'Adjust'}
        }) as clear:
            assert app._automation_process_current_task_sync() is False

        app._automation_clear_inferred_backend_sync.assert_not_called()
        clear.assert_not_called()
        app._automation_fill_asana_sync.assert_not_called()
        assert app._automation_comment_review.call_args.kwargs['write_comment'] is False
        comment = app._automation_comment_review.call_args.args
        assert comment[0] == "APP_LAUNCH_NOT_CONFIRMED"
        assert "G99复核：未取得该包的崩溃堆栈" in comment[1]
        assert "运行状态说明：应用任务被移除" in comment[1]
        assert "关键运行日志" in comment[1]
        assert "关键崩溃日志" not in comment[1]

    @pytest.mark.parametrize(
        ("fields", "note"),
        [
            (
                {
                    "应用类型": "Native",
                    "最终判断": "未检测到主要聚合平台",
                    "归因平台": "Adjust",
                },
                "聚合类型识别为空，暂不适配",
            ),
            (
                {
                    "应用类型": "Flutter",
                    "最终判断": "AdMob聚合（自动化检测确认）",
                    "归因平台": "Adjust",
                },
                "聚合id识别为空",
            ),
        ],
    )
    def test_non_game_empty_detection_submits_terminal_backend_note(
        self, fields, note
    ):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_fields = fields
        app._automation_current_package_name = lambda: "com.demo.utility"
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = ""
        app._automation_log = MagicMock()
        app._automation_set_status = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "后台备注已生效"}
        )
        app._automation_write_sheet_outcome_sync = MagicMock()

        result = app._automation_complete_non_game_empty_detection_sync(note)

        assert result is False
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_missing_aggregation=True,
            allow_unsupported_attribution=False,
            terminal_note=note,
        )
        app._automation_clear_inferred_backend_sync.assert_called_once_with(note=note)
        assert app._automation_comment_business_outcome.call_args.args[1].startswith(note)
        app._automation_write_sheet_outcome_sync.assert_called_once_with(
            "not_adapted", note
        )
        assert app._automation_task_outcome == "not_adapted"
        app._automation_set_status.assert_called_with(
            "非游戏参数为空，暂不适配", "#ef6c00"
        )

    @pytest.mark.parametrize("backend_ok", [True, False])
    def test_high_download_unity_empty_result_writes_same_note_to_asana_and_backend(self, backend_ok):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_fields = {"应用类型": "Unity", "最终判断": "",
                                  "归因平台": "AppsFlyer, Adjust",
                                  "_google_play_installs": 1000000}
        app._automation_current_package_name = lambda: "com.solitaire.cozy.nest.quilt.memory"
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = ""
        app._automation_log = app._automation_set_status = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(return_value={
            "ok": backend_ok, "code": "BACKEND_PROTECTION_FAILED", "message": "backend result"})
        app._automation_write_sheet_outcome_sync = MagicMock()
        app._automation_mark_failed = app._automation_comment_failure = MagicMock()
        note = "聚合类型识别为空（下载量已经超过100w），暂不适配"

        assert app._automation_complete_non_game_empty_detection_sync(note) is False
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_missing_aggregation=True, allow_unsupported_attribution=False, terminal_note=note)
        app._automation_clear_inferred_backend_sync.assert_called_once_with(note=note)
        if backend_ok:
            assert app._automation_task_outcome == "not_adapted"
            assert app._automation_comment_business_outcome.call_args.args[0] == "AGGREGATION_TYPE_EMPTY_NOT_ADAPTED"
            assert app._automation_comment_business_outcome.call_args.args[1].startswith(note)
            app._automation_write_sheet_outcome_sync.assert_called_once_with("not_adapted", note)
        else:
            app._automation_comment_business_outcome.assert_not_called()
            app._automation_write_sheet_outcome_sync.assert_not_called()
            assert app._automation_mark_failed.called

    def test_single_extract_unknown_attribution_fills_asana_and_skips_replay(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.unknown.attribution")
                fields = {
                    "ok": True,
                    "最终判断": "MAX聚合（强关系证据确认）",
                    "初始Activity": "MainActivity",
                    "归因平台": "",
                    "插屏聚合id": "inter-1",
                }
                detection = {
                    "ok": False,
                    "code": "UNSUPPORTED_ATTRIBUTION",
                    "message": "未知归因，暂不适配",
                    "fields": fields,
                }

                with patch("gui.threading.Thread", ImmediateThread), patch.object(
                    app, "_automation_prepare_detection_sync", return_value=fields
                ), patch(
                    "gui.detect_aggregation_with_one_retry", return_value=detection
                ), patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app,
                    "_automation_clear_inferred_backend_sync",
                    return_value={"ok": True, "message": "后台已生效"},
                ) as submit, patch.object(
                    app, "_automation_replay_sync"
                ) as replay, patch.object(
                    app, "_automation_comment_business_outcome"
                ) as comment:
                    app._automation_extract_fields()

                fill_asana.assert_called_once_with(
                    allow_unsupported_attribution=True
                )
                submit.assert_called_once_with(note="归因为未知，暂不适配")
                replay.assert_not_called()
                comment.assert_called_once_with(
                    "UNSUPPORTED_ATTRIBUTION",
                    "未知归因，暂不适配\n包名：com.unknown.attribution",
                )
                assert "已回填至 Asana 描述" in app.automation_log_text.get(
                    "1.0", tk.END
                )
        finally:
            root.destroy()

    def test_single_extract_high_confidence_auto_runs_fill_submit_and_replay(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.high.confidence")
                fields = {
                    "ok": True,
                    "最终判断": "MAX聚合（强关系证据确认）",
                    "初始Activity": "com.demo.MainActivity",
                    "应用类型": "Native",
                    "归因平台": "Adjust, AppMetrica",
                    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                    "插屏聚合id": "inter-1",
                }
                detection = {
                    "ok": True,
                    "code": "AGGREGATION_TYPE_DETECTED",
                    "message": "已识别聚合类型",
                    "fields": fields,
                }
                replay_result = {
                    "ok": True,
                    "message": "聚合广告回放成功",
                    "interstitial": {"required": True, "displayed": True},
                    "rewarded": {"required": False, "displayed": False},
                }

                with patch("gui.threading.Thread", ImmediateThread), patch.object(
                    app, "_automation_prepare_detection_sync", return_value=fields
                ), patch(
                    "gui.detect_aggregation_with_one_retry", return_value=detection
                ), patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app,
                    "_automation_submit_backend_sync",
                    return_value={"ok": True, "message": "后台已生效"},
                ) as submit, patch.object(
                    app, "_automation_replay_sync", return_value=replay_result
                ) as replay, patch.object(
                    app, "_automation_comment_success"
                ) as comment_success, patch.object(
                    app, "_automation_confirm_cleanup_after_replay_sync", return_value=True
                ):
                    app._automation_extract_fields()
                    root.update()

                fill_asana.assert_called_once_with()
                submit.assert_called_once_with()
                replay.assert_called_once_with()
                assert comment_success.call_count == 1, app.automation_log_text.get("1.0", tk.END)
                recorded = comment_success.call_args.args[0]
                assert all(recorded[key] == value for key, value in replay_result.items())
                assert 'replay_timing' in recorded
                assert recorded['prior_display_evidence'] == []
                log = app.automation_log_text.get("1.0", tk.END)
                assert "高置信度且参数校验通过" in log
                assert "[1/3] 回填 Asana 描述" in log
                assert "[2/3] 接口提交适配后台" in log
                assert "[3/3] 重启应用并检测聚合回放" in log
        finally:
            root.destroy()

    def test_multi_id_replay_locks_success_and_only_advances_failed_type(self):
        root = tk.Tk()
        try:
            from gui import (
                APKToolApp,
                INTERSTITIAL,
                MULTI_ID_REPLAY_TIMEOUT_SECONDS,
                REWARDED,
            )

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._automation_fields = {
                    "最终判断": "MAX聚合（强关系证据确认）",
                    "归因平台": "AppsFlyer",
                    "插屏聚合id": "inter-1, inter-2",
                    "激励视频聚合id": "reward-1, reward-2, reward-3",
                }
                app._automation_prepare_replay_id_candidates()
                replay_results = [
                    {
                        "ok": False,
                        "code": "REPLAY_TIMEOUT",
                        "interstitial": {"required": True, "displayed": False},
                        "rewarded": {"required": True, "displayed": False},
                    },
                    {
                        "ok": False,
                        "code": "REPLAY_TIMEOUT",
                        "interstitial": {
                            "required": True,
                            "displayed": True,
                            "evidence": ["inter-2 displayed"],
                        },
                        "rewarded": {"required": True, "displayed": False},
                    },
                    {
                        "ok": True,
                        "code": "AGGREGATION_REPLAY_SUCCESS",
                        "interstitial": {"required": False, "displayed": False},
                        "rewarded": {
                            "required": True,
                            "displayed": True,
                            "evidence": ["reward-3 displayed"],
                        },
                    },
                ]

                with patch.object(
                    app,
                    "_automation_replay_sync",
                    side_effect=replay_results,
                ) as replay, patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app,
                    "_automation_submit_backend_sync",
                    return_value={"ok": True, "message": "后台已生效"},
                ) as submit:
                    result = app._automation_replay_with_id_rotation_sync()

                assert result["ok"] is True
                assert result["interstitial"]["displayed"] is True
                assert result["rewarded"]["displayed"] is False
                assert result["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
                assert app._automation_fields["插屏聚合id"] == "inter-2"
                assert app._automation_fields["激励视频聚合id"] == "reward-2"
                assert replay.call_args_list == [
                    call(timeout_seconds=MULTI_ID_REPLAY_TIMEOUT_SECONDS),
                    call(
                        required_types={INTERSTITIAL, REWARDED},
                        timeout_seconds=MULTI_ID_REPLAY_TIMEOUT_SECONDS,
                    ),
                ]
                assert fill_asana.call_count == 1
                assert submit.call_count == 1
        finally:
            root.destroy()

    def test_single_id_replay_retries_only_transient_failed_type(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._automation_fields = {
                    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                    "最终判断": "MAX聚合",
                    "归因平台": "Adjust",
                    "插屏聚合id": "inter-only",
                    "激励视频聚合id": "reward-only",
                }
                replay_results = [
                    {
                        "ok": False,
                        "code": "REPLAY_TIMEOUT",
                        "interstitial": {
                            "required": True,
                            "displayed": True,
                            "evidence": ["inter displayed"],
                        },
                        "rewarded": {
                            "required": True,
                            "displayed": False,
                            "errors": ["No Fill：本次请求无广告填充"],
                        },
                    },
                    {
                        "ok": True,
                        "code": "AGGREGATION_REPLAY_SUCCESS",
                        "interstitial": {"required": False, "displayed": False},
                        "rewarded": {
                            "required": True,
                            "displayed": True,
                            "evidence": ["reward displayed"],
                        },
                    },
                ]
                with patch.object(
                    app, "_automation_replay_sync", side_effect=replay_results
                ) as replay, patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app, "_automation_submit_backend_sync"
                ) as submit:
                    result = app._automation_replay_with_id_rotation_sync()

                assert result["ok"] is True
                assert result["interstitial"]["displayed"] is True
                assert result["rewarded"]["displayed"] is False
                assert result["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
                replay.assert_called_once_with()
                fill_asana.assert_not_called()
                submit.assert_not_called()
        finally:
            root.destroy()

    def test_single_id_transient_retry_stops_after_one_retry(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp, REWARDED

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._automation_fields = {
                    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                    "最终判断": "MAX聚合",
                    "归因平台": "Adjust",
                    "插屏聚合id": "inter-only",
                    "激励视频聚合id": "reward-only",
                }
                failed = {
                    "ok": False,
                    "code": "REPLAY_TIMEOUT",
                    "interstitial": {
                        "required": True,
                        "displayed": True,
                        "evidence": ["inter displayed"],
                    },
                    "rewarded": {
                        "required": True,
                        "displayed": False,
                        "errors": ["No Fill：本次请求无广告填充"],
                    },
                }
                with patch.object(
                    app, "_automation_replay_sync", return_value=failed
                ) as replay:
                    result = app._automation_replay_with_id_rotation_sync()

                assert result["ok"] is True
                assert result["code"] == "AGGREGATION_REPLAY_PARTIAL_SUCCESS"
                assert result["interstitial"]["displayed"] is True
                replay.assert_called_once_with()
        finally:
            root.destroy()

    def test_legacy_symbolic_ironsource_stops_before_backend_and_replay(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            fields = {
                "ok": True,
                "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
                "_aggregation_type_inferred": True,
                "初始Activity": "com.demo.MainActivity",
                "应用类型": "Native",
                "归因平台": "Adjust",
                "激励视频聚合id": "video",
                "插屏聚合id": "inter",
            }
            detection = {
                "ok": True,
                "code": "AGGREGATION_TYPE_DETECTED",
                "message": "已识别聚合类型",
                "fields": fields,
            }
            replay = {
                "ok": False,
                "code": "REPLAY_TIMEOUT",
                "message": "回放监听超时",
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.inferred.game")
                with patch.object(
                    app, "_automation_prepare_detection_sync", return_value=fields
                ), patch(
                    "gui.detect_aggregation_with_one_retry", return_value=detection
                ), patch.object(
                    app, "_automation_fill_asana_sync"
                ) as fill_asana, patch.object(
                    app,
                    "_automation_submit_backend_sync",
                    return_value={"ok": True, "message": "后台已生效"},
                ) as submit, patch.object(
                    app, "_automation_replay_sync", return_value=replay
                ) as replay_mock, patch.object(
                    app,
                    "_automation_clear_inferred_backend_sync",
                    return_value={
                        "ok": True,
                        "message": "后台适配参数已全部清空",
                    },
                ) as clear_backend, patch.object(
                    app, "_automation_comment_review"
                ) as review, patch(
                    "gui.fetch_google_play_install_count",
                    return_value={
                        "ok": True,
                        "installs": 180000,
                        "display": "180,000+",
                    },
                ):
                    result = app._automation_process_current_task_sync()

                assert result is False
                submit.assert_not_called()
                replay_mock.assert_not_called()
                clear_backend.assert_not_called()
                assert not app._automation_fields.get("_aggregation_type_inferred")
        finally:
            root.destroy()

    def test_replay_explicit_max_clears_ironsource_then_runs_standard_max_tail(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            inferred = {
                "ok": True,
                "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
                "_aggregation_type_inferred": True,
                "归因平台": "Adjust",
                "激励视频聚合id": "video",
                "插屏聚合id": "inter",
            }
            max_fields = {
                "ok": True,
                "最终判断": "MAX聚合（强关系证据确认）",
                "初始Activity": "com.demo.MainActivity",
                "应用类型": "Unity",
                "归因平台": "Adjust",
                "激励视频聚合id": "reward-max",
                "插屏聚合id": "inter-max",
                "SDK列表": [{"名称": "AppLovin", "key": "max-sdk-key"}],
            }
            replay = {
                "ok": False,
                "code": "AGGREGATION_TYPE_CHANGED_DURING_REPLAY",
                "detected_fields": max_fields,
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.demo")
                app._automation_fields = inferred
                with patch.object(
                    app,
                    "_automation_clear_inferred_backend_sync",
                    return_value={"ok": True, "message": "已清空"},
                ) as clear_backend, patch.object(
                    app, "_automation_execute_post_detection_sync", return_value=True
                ) as max_tail:
                    result = app._automation_handle_replay_type_change_sync(replay)

                assert result is True
                clear_backend.assert_called_once_with(
                    note="回放检测到 MAX，清理临时 IronSource 参数"
                )
                max_tail.assert_called_once_with()
                assert app._automation_fields["最终判断"].startswith("MAX聚合")
                assert app._automation_fields["激励视频聚合id"] == "reward-max"
                assert app._automation_fields["插屏聚合id"] == "inter-max"
                assert "_aggregation_type_inferred" not in app._automation_fields
                assert app._automation_fields["_aggregation_type_changed_during_replay"] is True
        finally:
            root.destroy()

    def test_preparation_requeues_when_device_health_reports_missing_app(self):
        root = tk.Tk()
        try:
            from device_health import DeviceHealthReport, HealthCheck
            from gui import APKToolApp, AutomationTaskRequeued

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.example.missing")
                app.automation_appid_var.set("up2-appid")
                report = DeviceHealthReport(
                    ok=False,
                    checks=(
                        HealthCheck("ADB", "ok", "可用"),
                        HealthCheck(
                            "目标应用",
                            "error",
                            "未安装: com.example.missing",
                        ),
                    ),
                )

                with patch.object(
                    app, "_automation_device_health_sync", return_value=report
                ):
                    with pytest.raises(
                        AutomationTaskRequeued,
                        match="未安装: com.example.missing",
                    ):
                        app._automation_prepare_detection_sync()
        finally:
            root.destroy()

    def test_batch_preparation_runs_full_adb_setup_and_writes_task_config(
        self, tmp_path
    ):
        root = tk.Tk()
        try:
            from gui import (APKToolApp, build_push_config_cmd, build_zygote_build_cmd,
                             build_open_app_cmd)

            config_path = tmp_path / "config.json"
            config_path.write_text('{"data": [{}]}', encoding="utf-8")
            (tmp_path / "zygote_build.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            detected = {
                "ok": True,
                "最终判断": "MAX聚合",
                "归因平台": "AppsFlyer",
                "af_key": "af-key-123",
                "插屏聚合id": "inter-id",
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.batch.game")
                app.automation_appid_var.set("up2-appid")
                app.config_path_var.set(str(config_path))
                app.work_dir_var.set(str(tmp_path))
                app.task_uuid_var.set("test_snow")

                with patch("gui.check_device", return_value=True), \
                     patch("gui.get_app_uid", return_value=(True, "10123")), \
                     patch("gui.clear_logcat_buffer"), \
                     patch("gui.PackageRuntimeMonitor") as runtime_monitor, \
                     patch.object(
                         app,
                         "_automation_device_health_sync",
                         return_value=MagicMock(ok=True, checks=[]),
                     ), \
                     patch.object(app, "_automation_run_command_sync", return_value="") as mock_command, \
                     patch.object(
                         app,
                         "_automation_extract_logcat_fields",
                         return_value=detected,
                     ):
                    runtime_monitor.return_value.poll.return_value = {"ok": True}
                    result = app._automation_prepare_detection_sync()
                    root.update()

                saved = json.loads(config_path.read_text(encoding="utf-8"))
                assert saved["data"][0]["packageName"] == "com.batch.game"
                assert saved["data"][0]["appId"] == "up2-appid"
                assert saved["data"][0]["taskUUID"] == "mediation_test_snow"
                # 自动化写入的最新检测配置会同步到手动 ADB 页，原有
                # 读取/写入按钮仍然保留并继续操作同一份 config.json。
                assert app.pkg_entry.get() == "com.batch.game"
                assert app.appid_entry.get() == "up2-appid"
                assert app.task_uuid_var.get() == "mediation_test_snow"
                assert app.uid_var.get() == "10123"
                # History is intentionally returned alongside the unchanged
                # current parameters; it must not alter the detector fixture.
                assert {k: v for k, v in result.items() if k != '_launch_detection_history'} == detected
                assert '_launch_detection_history' not in detected
                history = result['_launch_detection_history']
                assert len(history) == 1 and history[0]['attempt'] == 1
                assert history[0]['package'] == 'com.batch.game'
                assert history[0]['parameters']['af_key'] == detected['af_key']
                assert history[0]['ad_units']['插屏聚合id'] == [detected['插屏聚合id']]
                assert mock_command.call_args_list == [
                    call(build_push_config_cmd(str(config_path)), cwd=None, timeout=45, respect_control=True),
                    call(build_zygote_build_cmd(str(tmp_path)), cwd=str(tmp_path), timeout=180, respect_control=True),
                    call(build_open_app_cmd('com.batch.game'), cwd=None, timeout=20, respect_control=True),
                ]
        finally:
            root.destroy()

    def test_notification_then_guest_entry_precedes_admob_detection(self, tmp_path, monkeypatch):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            from adb_pusher import dismiss_safe_interrupting_dialog
            config = tmp_path / "config.json"
            config.write_text('{"data": [{}]}')
            (tmp_path / "zygote_build.sh").write_text("#!/bin/sh\n")
            app = APKToolApp(root)
            app.automation_package_var.set("com.meta.inno.sticker")
            app.automation_appid_var.set("test-app-id")
            app.config_path_var.set(str(config))
            app.work_dir_var.set(str(tmp_path))
            def node(text):
                return {"text": text, "enabled": True, "bounds": "[30,400][250,460]"}
            deny, guest = node("Don't allow"), node("Log in as guest")
            screens = [[node("Allow notifications: send you notifications"), deny],
                       [node("Continue with Google"), guest]]
            detected = {"ok": True, "最终判断": "admob聚合（自动化检测确认）",
                        "归因平台": "Adjust", "插屏聚合id": "ca-app-pub-1710697774717409/2895043681"}
            events = []
            now = [0.]
            monkeypatch.setattr('gui.time.monotonic', lambda: now[0])
            monkeypatch.setattr('gui.time.sleep', lambda seconds: now.__setitem__(0, now[0]+seconds))
            def tap(node):
                events.append(node['text'])
                return True
            def extract(*args, **kwargs):
                events.append('extract')
                return detected if events.count('extract') == 2 else {'ok': True, '最终判断': ''}
            with patch("gui.get_app_uid", return_value=(True, "10123")), \
                 patch("gui.get_app_bitness", return_value=(True, "64位")), \
                 patch("gui.clear_logcat_buffer"), \
                 patch("gui.dismiss_safe_interrupting_dialog", wraps=dismiss_safe_interrupting_dialog) as dialogs, \
                 patch("adb_pusher.collect_device_ui_nodes", side_effect=screens), \
                 patch("adb_pusher._tap_ui_node", side_effect=tap) as taps, \
                 patch("gui.PackageRuntimeMonitor") as runtime, \
                 patch.object(app, "_automation_device_health_sync", return_value=MagicMock(ok=True, checks=[])), \
                 patch.object(app, "_automation_run_command_sync", return_value=""), \
                 patch.object(app, "_automation_extract_logcat_fields", side_effect=extract):
                runtime.return_value.poll.return_value = {"ok": True}
                result = app._automation_prepare_detection_sync()
            assert {k: v for k, v in result.items() if k != '_launch_detection_history'} == detected
            assert '_launch_detection_history' not in detected
            history = result['_launch_detection_history']
            assert len(history) == 2 and all(row['attempt'] == 1 for row in history)
            assert not history[0]['parameters']
            assert history[1]['ad_units']['插屏聚合id'] == [detected['插屏聚合id']]
            assert dialogs.call_count == 2
            assert taps.call_args_list == [call(deny), call(guest)]
            assert events == ["Don't allow", 'extract', 'Log in as guest', 'extract']
        finally:
            root.destroy()

    def test_batch_preparation_relaunches_once_when_first_pid_is_not_confirmed(
        self, tmp_path
    ):
        root = tk.Tk()
        try:
            from gui import (APKToolApp, build_push_config_cmd, build_zygote_build_cmd,
                             build_open_app_cmd, build_force_stop_cmd)
            from adb_pusher import _bound_device_serial
            from tests.test_launch_recovery import details

            config_path = tmp_path / "config.json"
            config_path.write_text('{"data": [{}]}', encoding="utf-8")
            (tmp_path / "zygote_build.sh").write_text("#!/bin/sh\n", encoding="utf-8")
            detected = {
                "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                "ok": True,
                "最终判断": "MAX聚合",
                "归因平台": "Adjust",
                "插屏聚合id": "inter-id",
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.first.run.game")
                app.automation_appid_var.set("up2-appid")
                app.config_path_var.set(str(config_path))
                app.work_dir_var.set(str(tmp_path))
                device_bindings = []
                def command(*args, **kwargs):
                    device_bindings.append(_bound_device_serial.get())
                    return ''
                def explicit_launch(package, **options):
                    device_bindings.append(_bound_device_serial.get())
                    return {'ok': True, 'output': 'Status: ok'}

                with patch("gui.get_app_uid", return_value=(True, "10123")), \
                     patch("gui.get_app_bitness", return_value=(True, "64位")), \
                     patch("gui.clear_logcat_buffer"), \
                     patch("gui.dismiss_safe_interrupting_dialog"), \
                     patch("gui.PackageRuntimeMonitor") as runtime_monitor, \
                     patch.object(
                         app,
                         "_automation_device_health_sync",
                         return_value=MagicMock(ok=True, checks=[]),
                     ), \
                     patch('gui.collect_launch_failure_diagnostics', return_value=details()) as diagnose, \
                     patch('gui.launch_app_with_fallback', side_effect=explicit_launch) as launch, \
                     patch.object(app, "_automation_run_command_sync", side_effect=command) as mock_command, \
                     patch.object(
                         app,
                         "_automation_extract_logcat_fields",
                         side_effect=[{"ok": True, "最终判断": ""}, detected],
                     ):
                    runtime_monitor.return_value.poll.side_effect = [
                        {
                            "ok": False,
                            "code": "APP_LAUNCH_NOT_CONFIRMED",
                            "message": "首次启动未检测到进程",
                            "summary": "permission controller hand-off",
                        },
                        {"ok": True, "code": "APP_RUNNING"},
                    ]
                    result = app._automation_prepare_detection_sync()
                    root.update()

                assert {k: v for k, v in result.items() if k != '_launch_detection_history'} == detected
                assert '_launch_detection_history' not in detected
                history = result['_launch_detection_history']
                assert [row['attempt'] for row in history] == [1, 2]
                assert not history[0]['parameters']
                assert history[1]['parameters']['最终判断'] == detected['最终判断']
                runtime_monitor.return_value.reset.assert_called_once_with(
                    launch_started_at=app._automation_launch_started_at)
                # Recovery uses an explicit Activity, not another monkey call.
                assert mock_command.call_args_list == [
                    call(build_push_config_cmd(str(config_path)), cwd=None, timeout=45, respect_control=True),
                    call(build_zygote_build_cmd(str(tmp_path)), cwd=str(tmp_path), timeout=180, respect_control=True),
                    call(build_open_app_cmd('com.first.run.game'), cwd=None, timeout=20, respect_control=True),
                    call(build_force_stop_cmd('com.first.run.game'), cwd=None, timeout=15, respect_control=True),
                ]
                launch.assert_called_once_with('com.first.run.game', timeout=15, explicit_only=True)
                diagnose.assert_called_once()
                assert device_bindings[-2:] == ['original-device', 'original-device']
                assert [row['method'] for row in app._automation_launch_attempts] == ['monkey', 'explicit_activity']
                output = app.automation_log_text.get("1.0", tk.END)
                assert "改用真实Activity启动复检" in output
        finally:
            root.destroy()

    def test_automation_cleanup_force_stops_current_package(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.automation_package_var.set("com.finished.game")
                with patch.object(app, "_automation_stop_active_logcat") as stop_logcat, \
                     patch.object(app, "_automation_run_command_sync") as run_command, \
                     patch.object(app, "_automation_package_processes_sync", return_value=[]):
                    cleaned = app._automation_cleanup_current_app_sync(
                        "聚合回放检查结束"
                    )

                assert cleaned is True
                stop_logcat.assert_called_once_with("聚合回放检查结束")
                command = run_command.call_args.args[0]
                assert "force-stop" in command
                assert "com.finished.game" in command
                assert run_command.call_args.kwargs["respect_control"] is False
        finally:
            root.destroy()

    def test_batch_automation_uses_only_eligible_precheck_rows_in_order(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=f"com.auto{index}.game",
                    up2_appid=f"appid-{index}",
                    gp_link="",
                )
                for index in (1, 2, 3, 4)
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.4执行",
                    "tasks": tasks,
                })
                item_ids = list(app.precheck_task_tree.get_children())
                app._set_precheck_task_status(item_ids[0], "启动正常")
                app._set_precheck_task_status(item_ids[1], "已加黑")
                app._set_precheck_task_status(item_ids[2], "安装完成")
                app._set_precheck_task_status(item_ids[3], "启动待复检")

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch.object(
                         app,
                         "_automation_process_current_task_sync",
                         side_effect=[True, False, True],
                     ) as mock_process, \
                     patch.object(app, "_automation_run_command_sync"):
                    app._automation_run_eligible_batch()

                assert mock_process.call_count == 3
                assert app.automation_package_var.get() == "com.auto4.game"
                output = app.automation_log_text.get("1.0", tk.END)
                assert "com.auto1.game" in output
                assert "com.auto2.game" not in output
                assert "com.auto3.game" in output
                assert "com.auto4.game" in output
                assert "成功 2，包体闪退 0，启动失败 0，处理异常 1" in output
                assert app.automation_batch_progress_var.get() == 3
                assert "已完成 3/3（100%）" in app.automation_batch_progress_text_var.get()
                assert "成功 2" in app.automation_batch_progress_text_var.get()
                assert "失败 1" in app.automation_batch_progress_text_var.get()
                assert "当前第 3/3 款：com.auto4.game" in app.automation_batch_stage_var.get()
                assert "全部处理完成" in app.automation_batch_stage_var.get()
        finally:
            root.destroy()

    def test_batch_progress_keeps_position_package_stage_and_counters_visible(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
            app._automation_batch_active = True
            app._automation_reset_batch_progress(5)
            app._automation_update_batch_progress(
                position=2,
                completed=1,
                package_name="com.example.second",
                stage="ADB 6/6：监听检测日志（剩余约 70 秒）",
                succeeded=1,
            )

            assert app.automation_batch_progress_var.get() == 1
            assert "已完成 1/5（20%）" in app.automation_batch_progress_text_var.get()
            assert "成功 1" in app.automation_batch_progress_text_var.get()
            assert "当前第 2/5 款：com.example.second" in app.automation_batch_stage_var.get()
            assert "剩余约 70 秒" in app.automation_batch_stage_var.get()
        finally:
            root.destroy()

    def test_unrelated_old_checkpoint_is_cleared_before_starting_current_batch(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from automation_checkpoint import new_batch_checkpoint
            from gui import APKToolApp

            current_task = AsanaPrecheckTask(
                gid="today-task",
                name="today-task",
                package_name="com.today.game",
                up2_appid="today-appid",
                gp_link="",
            )
            old_task = AsanaPrecheckTask(
                gid="old-task",
                name="old-task",
                package_name="com.old.game",
                up2_appid="old-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.31执行",
                    "tasks": [current_task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "安装完成")
                old_checkpoint = new_batch_checkpoint(
                    [("old-row", old_task)], replay_timeout_seconds=500
                )
                old_checkpoint = app._automation_checkpoint_store.mark_interrupted(
                    old_checkpoint, "工具窗口已关闭"
                )
                app._automation_checkpoint = old_checkpoint

                with patch.object(app, "_automation_start_batch_queue") as start:
                    started = app._automation_run_eligible_batch()

                assert started is True
                start.assert_called_once()
                stored = app._automation_checkpoint_store.load()
                assert stored["tasks"][0]["gid"] == "today-task"
                output = app.automation_log_text.get("1.0", tk.END)
                assert "已自动清理与当前任务列表无关的旧断点" in output
        finally:
            root.destroy()

    def test_related_checkpoint_blocks_batch_and_reports_reason_on_precheck_page(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from automation_checkpoint import new_batch_checkpoint
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="same-task",
                name="same-task",
                package_name="com.same.game",
                up2_appid="same-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.31执行",
                    "tasks": [task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "安装完成")
                checkpoint = new_batch_checkpoint(
                    [(item_id, task)], replay_timeout_seconds=500
                )
                checkpoint = app._automation_checkpoint_store.mark_interrupted(
                    checkpoint, "工具窗口已关闭"
                )
                app._automation_checkpoint = checkpoint

                with patch.object(app, "_automation_start_batch_queue") as start:
                    started = app._automation_run_eligible_batch()

                assert started is False
                start.assert_not_called()
                assert "恢复或放弃恢复记录" in app._precheck_status.cget("text")
                assert app._automation_checkpoint_store.load()["tasks"][0]["gid"] == "same-task"
        finally:
            root.destroy()

    def test_g99_batch_also_includes_failed_crashed_and_manual_review_rows(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            statuses = [
                "安装失败",
                "包体闪退",
                "待人工检查",
                "启动正常",
                "启动失败",
                "已加黑",
            ]
            tasks = [
                AsanaPrecheckTask(
                    gid=f"g99-task-{index}",
                    name=f"g99-task-{index}",
                    package_name=f"com.g99.{index}",
                    up2_appid=f"g99-appid-{index}",
                    gp_link="",
                )
                for index in range(len(statuses))
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.28执行",
                    "tasks": tasks,
                })
                item_ids = list(app.precheck_task_tree.get_children())
                for item_id, status in zip(item_ids, statuses):
                    app._set_precheck_task_status(item_id, status)

                ordinary = app._automation_eligible_precheck_tasks({
                    "is_g99": False,
                })
                g99 = app._automation_eligible_precheck_tasks({
                    "is_g99": True,
                })

                assert [task.package_name for _, task in ordinary] == [
                    "com.g99.2",
                    "com.g99.3",
                ]
                assert [task.package_name for _, task in g99] == [
                    "com.g99.0",
                    "com.g99.1",
                    "com.g99.2",
                    "com.g99.3",
                    "com.g99.4",
                ]
        finally:
            root.destroy()

    def test_g99_batch_installs_missing_package_before_adaptation(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="g99-install-task",
                name="g99-install-task",
                package_name="com.g99.install",
                up2_appid="g99-install-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.28执行",
                    "tasks": [task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "安装失败")

                with patch("gui.is_package_installed", return_value=False), \
                     patch.object(
                         app, "_download_third_party_package",
                         return_value={"ok": True, "code": "APKCOMBO_INSTALLED"},
                     ) as install:
                    prepared = app._automation_prepare_g99_task_sync(
                        item_id,
                        task,
                        {"is_g99": True},
                    )

                assert prepared is True
                install.assert_called_once()
                assert install.call_args.args[0] == "com.g99.install"
        finally:
            root.destroy()

    @pytest.mark.parametrize("status", ["待处理", "待人工检查", "待人工"])
    def test_normal_device_installs_actionable_package_before_adaptation(self, status):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="pending-install-task",
                name="pending-install-task",
                package_name="com.pending.install",
                up2_appid="pending-install-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "9.22执行",
                    "tasks": [task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, status)

                with patch("gui.is_package_installed", return_value=False), \
                     patch.object(app, "_run_precheck_with_unknown_retry", return_value={"code": "HAS_ADS"}), \
                     patch(
                         "gui.install_google_play_app",
                         return_value={"ok": True, "code": "INSTALLED"},
                     ) as install:
                    prepared = app._automation_prepare_g99_task_sync(
                        item_id,
                        task,
                        {"is_g99": False},
                    )

                assert prepared is True
                install.assert_called_once_with(
                    "com.pending.install",
                    on_progress=install.call_args.kwargs["on_progress"],
                    cancelled=app._automation_stop_event.is_set,
                )
                assert app.precheck_task_tree.item(item_id, "values")[3] == "安装完成"
        finally:
            root.destroy()

    @pytest.mark.parametrize("status", ["包体闪退", "启动失败"])
    def test_g99_batch_reinstalls_known_bad_package_before_adaptation(self, status):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="g99-reinstall-task",
                name="g99-reinstall-task",
                package_name="com.g99.reinstall",
                up2_appid="g99-reinstall-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.28执行",
                    "tasks": [task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, status)

                with patch("gui.is_package_installed", return_value=True), \
                     patch.object(
                         app, "_download_third_party_package",
                         return_value={"ok": True, "code": "APKCOMBO_INSTALLED"},
                     ) as install:
                    prepared = app._automation_prepare_g99_task_sync(
                        item_id,
                        task,
                        {"is_g99": True},
                    )

                assert prepared is True
                install.assert_called_once_with(
                    "com.g99.reinstall",
                    on_progress=install.call_args.kwargs["on_progress"],
                    force_reinstall=True,
                    cancelled=install.call_args.kwargs["cancelled"],
                    automatic=True,
                )
        finally:
            root.destroy()

    def test_g99_batch_skips_failed_install_and_continues_next_task(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"g99-continue-{index}",
                    name=f"g99-continue-{index}",
                    package_name=f"com.g99.continue{index}",
                    up2_appid=f"g99-continue-appid-{index}",
                    gp_link="",
                )
                for index in (1, 2)
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.28执行",
                    "tasks": tasks,
                })
                item_ids = list(app.precheck_task_tree.get_children())
                for item_id in item_ids:
                    app._set_precheck_task_status(item_id, "安装失败")

                with patch(
                    "gui.get_connected_device_profile",
                    return_value={"is_g99": True},
                ), patch("gui.threading.Thread", ImmediateThread), patch.object(
                    app,
                    "_automation_prepare_g99_task_sync",
                    side_effect=[False, True],
                ) as prepare, patch.object(
                    app,
                    "_automation_process_current_task_sync",
                    return_value=True,
                ) as process, patch.object(app, "_automation_run_command_sync"):
                    app._automation_run_eligible_batch()

                assert prepare.call_count == 2
                assert process.call_count == 1
                output = app.automation_log_text.get("1.0", tk.END)
                assert "com.g99.continue1" in output
                assert "com.g99.continue2" in output
                assert "成功 1，包体闪退 0，启动失败 0，处理异常 1" in output
        finally:
            root.destroy()

    def test_batch_summary_separates_crash_from_automation_failure(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="crashed-task",
                name="crashed-task",
                package_name="com.crashed.game",
                up2_appid="crashed-appid",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.28执行",
                    "tasks": [task],
                })
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "启动正常")

                def process_crashed_task():
                    app._automation_last_result_code = "APP_CRASHED"
                    return False

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch.object(
                         app,
                         "_automation_process_current_task_sync",
                         side_effect=process_crashed_task,
                     ), \
                     patch.object(app, "_automation_run_command_sync"):
                    app._automation_run_eligible_batch()

                output = app.automation_log_text.get("1.0", tk.END)
                assert "包体闪退 1" in output
                assert "处理异常 0" in output
        finally:
            root.destroy()

    def test_combined_precheck_starts_automation_only_after_successful_batch(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="combined-task",
                name="combined-task",
                package_name="com.combined.game",
                up2_appid="combined-appid",
                gp_link="https://play.google.com/store/apps/details?id=com.combined.game",
            )
            page_result = {
                "code": "HAS_ADS",
                "title": "检测到包含广告",
                "detail": "继续",
                "continue_adaptation": True,
                "package_name": task.package_name,
                "source": "UI 控件",
                "evidence": [],
                "visible_texts": ["Contains ads", "Install"],
            }
            installed_result = {
                **page_result,
                "install_result": {
                    "ok": True,
                    "code": "INSTALLED",
                    "message": "安装完成",
                },
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.18执行", "tasks": [task]}
                )
                app.precheck_launch_check_var.set(False)

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch(
                         "gui.get_asana_tasks_for_date",
                         return_value={"section_name": "8.18执行", "tasks": [task]},
                     ), \
                     patch("gui.run_google_play_precheck", return_value=page_result), \
                     patch.object(
                         app, "_install_after_precheck", return_value=installed_result
                     ), \
                     patch.object(
                         app,
                         "_launch_check_after_install",
                         side_effect=lambda result, _seconds: {
                             **result,
                             "launch_result": {
                                 "ok": True,
                                 "code": "LAUNCH_OK",
                                 "message": "启动预检通过",
                             },
                         },
                     ), \
                     patch("gui.add_precheck_comment_once"), \
                     patch.object(app, "_automation_run_eligible_batch") as run_batch:
                    app._on_start_precheck_then_automation()

                item_id = app.precheck_task_tree.get_children()[0]
                assert app.precheck_task_tree.item(item_id, "values")[3] == "启动正常"
                run_batch.assert_called_once_with(operation=app._batch_operation)
                assert app._batch_operation.counts()["total"] == 1
                assert "开始自动适配 1 个" in app._precheck_status.cget("text")
        finally:
            root.destroy()

    def test_combined_precheck_refreshes_asana_before_building_incremental_queue(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            old_task = AsanaPrecheckTask(
                gid="old-complete",
                name="old-complete",
                package_name="com.old.complete",
                up2_appid="old",
                gp_link="https://play.google.com/store/apps/details?id=com.old.complete",
                completed=True,
            )
            new_task = AsanaPrecheckTask(
                gid="new-since-refresh",
                name="new-since-refresh",
                package_name="com.new.today",
                up2_appid="new",
                gp_link="https://play.google.com/store/apps/details?id=com.new.today",
            )
            page_result = {
                "code": "HAS_ADS",
                "title": "检测到包含广告",
                "detail": "继续",
                "continue_adaptation": True,
                "package_name": new_task.package_name,
                "source": "UI 控件",
                "evidence": [],
                "visible_texts": ["Contains ads", "Install"],
            }
            installed_result = {
                **page_result,
                "install_result": {
                    "ok": True,
                    "code": "INSTALLED",
                    "message": "安装完成",
                },
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.31执行", "tasks": [old_task]}
                )
                app.precheck_launch_check_var.set(False)

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch(
                         "gui.get_asana_tasks_for_date",
                         return_value={
                             "section_name": "8.31执行",
                             "tasks": [new_task, old_task],
                         },
                     ), \
                     patch("gui.run_google_play_precheck", return_value=page_result) as precheck, \
                     patch.object(
                         app, "_install_after_precheck", return_value=installed_result
                     ), \
                     patch.object(
                         app,
                         "_launch_check_after_install",
                         side_effect=lambda result, _seconds: {
                             **result,
                             "launch_result": {
                                 "ok": True,
                                 "code": "LAUNCH_OK",
                                 "message": "启动预检通过",
                             },
                         },
                     ), \
                     patch("gui.add_precheck_comment_once"), \
                     patch.object(app, "_automation_run_eligible_batch"):
                    app._on_start_precheck_then_automation()

                precheck.assert_called_once_with(
                    new_task.gp_link,
                    verify_apkcombo=False,
                )
                packages = [
                    app.precheck_task_tree.item(item_id, "values")[1]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                assert packages == ["com.new.today", "com.old.complete"]
        finally:
            root.destroy()

    def test_precheck_result_is_rendered(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_precheck_result({
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "可以继续。",
                    "continue_adaptation": True,
                    "package_name": "com.example.game",
                    "source": "UI 控件",
                    "evidence": ["发现包含广告标识"],
                    "visible_texts": ["包含广告", "安装"],
                })

                output = app.precheck_output.get("1.0", tk.END)
                assert "继续下载安装和适配" in output
                assert "com.example.game" in output
                assert "发现包含广告标识" in output
        finally:
            root.destroy()

    def test_unlabeled_precheck_result_continues_to_automatic_adaptation(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            from auto_asana.main import AsanaPrecheckTask

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_precheck_result({
                    "code": "NO_ADS_OR_IAP",
                    "title": "未发现广告或应用内购标识（继续自动适配）",
                    "detail": "不能据此加黑，将继续下载安装。",
                    "continue_adaptation": True,
                    "package_name": "com.example.review",
                    "source": "UI 控件",
                })

                output = app.precheck_output.get("1.0", tk.END)
                assert "继续下载安装，启动检查后自动适配；不自动加黑" in output
                assert "加黑并跳过" not in output
                assert APKToolApp._precheck_task_status_for_result({
                    "code": "NO_ADS_OR_IAP",
                    "install_result": {
                        "ok": True,
                        "code": "INSTALLED",
                    },
                }) == "安装完成"
                task = AsanaPrecheckTask(
                    gid="review-task", name="test", package_name="com.example.review",
                    up2_appid="appid", gp_link="",
                )
                app._precheck_tasks = {"review-row": task}
                app.precheck_task_tree.insert(
                    "", "end", iid="review-row",
                    values=(1, task.package_name, "appid", "安装完成"),
                )
                assert app._automation_eligible_precheck_tasks() == [("review-row", task)]
        finally:
            root.destroy()

    def test_japanese_package_result_is_blacklisted_and_not_downloaded(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            result = {
                "code": "JAPANESE_PACKAGE",
                "title": "检测到日本包体",
                "detail": "包名包含 jp 段且页面包含明显日文内容。",
                "continue_adaptation": False,
                "package_name": "jp.co.barows.kenshowalkprotect",
                "source": "UI 控件",
            }
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_precheck_result(result)

                assert APKToolApp._precheck_task_status_for_result(result) == "已加黑"
                assert "加黑并跳过" in app.precheck_output.get("1.0", tk.END)
                with patch("gui.install_google_play_app") as install:
                    assert app._install_after_precheck(result) == result
                install.assert_not_called()
        finally:
            root.destroy()

    def test_apkcombo_available_result_uses_automatic_third_party_install(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            result = {
                "code": "APKCOMBO_AVAILABLE",
                "continue_adaptation": False,
                "package_name": "com.example.game",
            }
            installed = {
                "ok": True,
                "code": "APKCOMBO_INSTALLED",
                "message": "安装完成",
            }
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                with patch(
                    "gui.download_and_install_aptoide", return_value={**installed, "code": "APTOIDE_INSTALLED"}
                ) as install:
                    output = app._install_after_precheck(result)

            install.assert_called_once()
            assert output["install_result"]["ok"]
            assert output["install_result"]["code"] == "APTOIDE_INSTALLED"
            assert output["install_result"]["provider"] == "aptoide"
            assert APKToolApp._precheck_task_status_for_result(output) == "安装完成"
        finally:
            root.destroy()

    def test_launch_crash_result_maps_to_asana_comment_and_status(self):
        from gui import APKToolApp

        result = {
            "package_name": "com.example.game",
            "launch_result": {
                "ok": False,
                "code": "APP_CRASHED",
                "message": "包体闪退，暂不适配",
                "summary": "FATAL EXCEPTION: main",
            },
        }

        assert APKToolApp._precheck_task_status_for_result(result) == "包体闪退"
        comment_result = APKToolApp._comment_result_for_precheck(result)
        assert comment_result["code"] == "APP_CRASHED"
        assert "FATAL EXCEPTION" in comment_result["detail"]

    def test_launch_precheck_retries_once_and_uses_second_success(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            source = {
                "package_name": "com.example.game",
                "install_result": {"ok": True, "code": "INSTALLED"},
            }
            first = {
                "ok": False,
                "code": "APP_EXITED",
                "message": "应用启动后进程退出",
            }
            second = {
                "ok": True,
                "code": "LAUNCH_OK",
                "message": "应用持续运行 20 秒",
            }
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                with patch(
                    "gui.run_app_launch_precheck",
                    side_effect=[first, second],
                ) as launch, patch("gui.time.sleep"):
                    result = app._launch_check_after_install(source, 20)

            assert launch.call_count == 2
            assert result["launch_result"]["ok"] is True
            assert result["launch_result"]["code"] == "LAUNCH_OK"
            assert result["launch_result"]["recovered_after_retry"] is True
            assert result["launch_result"]["first_attempt"] == first
            assert APKToolApp._precheck_task_status_for_result(result) == "启动正常"
        finally:
            root.destroy()

    def test_launch_precheck_requires_two_failures_before_terminal_status(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            source = {
                "package_name": "com.example.game",
                "install_result": {"ok": True, "code": "INSTALLED"},
            }
            first = {
                "ok": False,
                "code": "APP_EXITED",
                "message": "首次进程退出",
            }
            second = {
                "ok": False,
                "code": "APP_CRASHED",
                "message": "包体闪退，暂不适配",
                "summary": "FATAL EXCEPTION: main",
            }
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                with patch(
                    "gui.run_app_launch_precheck",
                    side_effect=[first, second],
                ) as launch, patch("gui.time.sleep"):
                    result = app._launch_check_after_install(source, 20)

            assert launch.call_count == 2
            assert result["launch_result"]["ok"] is False
            assert result["launch_result"]["code"] == "APP_CRASHED"
            assert result["launch_result"]["attempts"] == 2
            assert "连续两次" in result["launch_result"]["message"]
            assert APKToolApp._precheck_task_status_for_result(result) == "包体闪退"
        finally:
            root.destroy()

    def test_batch_precheck_skips_completed_and_comments_results(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid="done",
                    name="done",
                    package_name="com.done.game",
                    up2_appid="",
                    gp_link="https://play.google.com/store/apps/details?id=com.done.game",
                    completed=True,
                ),
                AsanaPrecheckTask(
                    gid="iap",
                    name="iap",
                    package_name="com.iap.game",
                    up2_appid="",
                    gp_link="https://play.google.com/store/apps/details?id=com.iap.game",
                ),
                AsanaPrecheckTask(
                    gid="ads",
                    name="ads",
                    package_name="com.ads.game",
                    up2_appid="",
                    gp_link="https://play.google.com/store/apps/details?id=com.ads.game",
                ),
            ]
            results = [
                {
                    "code": "IAP_ONLY",
                    "title": "仅检测到应用内购",
                    "detail": "应加黑",
                    "continue_adaptation": False,
                    "package_name": "com.iap.game",
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["In-app purchases", "Install"],
                },
                {
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "继续",
                    "continue_adaptation": True,
                    "package_name": "com.ads.game",
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["Contains ads", "Install"],
                },
            ]

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "7.30执行",
                    "tasks": tasks,
                })
                app.precheck_auto_install_var.set(False)

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch("gui.run_google_play_precheck", side_effect=results) as mock_precheck, \
                     patch("gui.submit_precheck_blacklist_via_api", return_value={
                         "ok": True,
                         "code": "PRECHECK_BLACKLIST_SUBMITTED",
                         "message": "已提交、刷新缓存并回读确认",
                     }), \
                    patch("gui.add_precheck_comment_once") as mock_comment:
                    app._on_start_batch_precheck()

                assert mock_precheck.call_count == 2
                assert [call.args[0] for call in mock_precheck.call_args_list] == [
                    tasks[1].gp_link,
                    tasks[2].gp_link,
                ]
                assert [call.args[1] for call in mock_comment.call_args_list] == [
                    "iap",
                    "ads",
                ]
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                assert statuses == ["已完成", "已加黑(后台)", "有广告"]
                assert "批量预检完成" in app._precheck_status.cget("text")
        finally:
            root.destroy()

    def test_refresh_restores_comment_status_and_skips_terminal_issue(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid="issue",
                    name="issue",
                    package_name="com.issue.game",
                    up2_appid="",
                    gp_link="",
                    workflow_status="包体闪退",
                    workflow_terminal=True,
                ),
                AsanaPrecheckTask(
                    gid="pending",
                    name="pending",
                    package_name="com.pending.game",
                    up2_appid="",
                    gp_link="",
                ),
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.12执行", "tasks": tasks}
                )
                item_ids = list(app.precheck_task_tree.get_children())
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in item_ids
                ]
                queue, _start = app._precheck_batch_queue_from_selection()

                assert statuses == ["包体闪退", "新增待预检"]
                assert [task.gid for _item_id, task in queue] == ["pending"]
                assert "评论恢复 1 个状态" in app._precheck_asana_status.cget("text")
        finally:
            root.destroy()

    def test_refresh_keeps_restored_apkcombo_result_in_batch_queue(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="apkcombo-task",
                name="apkcombo",
                package_name="com.example.restricted",
                up2_appid="app-id",
                gp_link=(
                    "https://play.google.com/store/apps/details?"
                    "id=com.example.restricted"
                ),
                workflow_status="APKCombo有包",
                workflow_terminal=False,
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.21执行", "tasks": [task]}
                )
                item_id = app.precheck_task_tree.get_children()[0]
                queue, _start = app._precheck_batch_queue_from_selection()

                assert app.precheck_task_tree.item(item_id, "values")[3] == "APKCombo有包"
                assert [queued.gid for _item, queued in queue] == ["apkcombo-task"]
        finally:
            root.destroy()

    def test_pending_rows_without_new_tasks_enter_batch_precheck_queue(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            # "待处理" = 已从 Asana 读取过（历史上记为已见）但从未页面预检。
            tasks = [
                AsanaPrecheckTask(
                    gid="pending-old",
                    name="pending-old",
                    package_name="com.pending.old",
                    up2_appid="",
                    gp_link="",
                ),
                AsanaPrecheckTask(
                    gid="installed-old",
                    name="installed-old",
                    package_name="com.installed.old",
                    up2_appid="",
                    gp_link="",
                    workflow_status="已安装",
                ),
                AsanaPrecheckTask(
                    gid="pending-old-2",
                    name="pending-old-2",
                    package_name="com.pending.old2",
                    up2_appid="",
                    gp_link="",
                ),
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._settings["precheck_seen_task_gids"] = {
                    app._precheck_seen_key(): [
                        "pending-old",
                        "installed-old",
                        "pending-old-2",
                    ]
                }
                app._render_today_asana_tasks(
                    {"section_name": "8.31执行", "tasks": tasks}
                )
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                queue, _start = app._precheck_batch_queue_from_selection()

                assert statuses == ["待处理", "已安装", "待处理"]
                assert [task.gid for _item, task in queue] == [
                    "pending-old",
                    "pending-old-2",
                ]
                # 待处理任务也会直接进入自动适配候选队列。
                assert [
                    task.gid for _item, task in app._automation_eligible_precheck_tasks(
                        {"is_g99": False}
                    )
                ] == ["pending-old", "installed-old", "pending-old-2"]
                assert [
                    task.gid for _item, task in app._automation_eligible_precheck_tasks(
                        {"is_g99": True}
                    )
                ] == ["pending-old", "installed-old", "pending-old-2"]
        finally:
            root.destroy()

    def test_restored_manual_review_rows_are_pending_and_queueable(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="manual-review-restored",
                name="manual-review-restored",
                package_name="com.manual.review.restored",
                up2_appid="",
                gp_link="https://play.google.com/store/apps/details?id=com.manual.review.restored",
                workflow_status="待处理",
                workflow_terminal=False,
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "9.3执行", "tasks": [task]}
                )
                item_id = app.precheck_task_tree.get_children()[0]
                queue, _start = app._precheck_batch_queue_from_selection()

                assert app.precheck_task_tree.item(item_id, "values")[3] == "待处理"
                assert [queued.gid for _item, queued in queue] == [task.gid]
        finally:
            root.destroy()

    def test_pending_rows_join_batch_precheck_alongside_new_tasks(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid="brand-new",
                    name="brand-new",
                    package_name="com.brand.new",
                    up2_appid="",
                    gp_link="",
                ),
                AsanaPrecheckTask(
                    gid="pending-old",
                    name="pending-old",
                    package_name="com.pending.old",
                    up2_appid="",
                    gp_link="",
                ),
                AsanaPrecheckTask(
                    gid="launched-old",
                    name="launched-old",
                    package_name="com.launched.old",
                    up2_appid="",
                    gp_link="",
                    workflow_status="启动正常",
                ),
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._settings["precheck_seen_task_gids"] = {
                    app._precheck_seen_key(): [
                        "pending-old",
                        "launched-old",
                    ]
                }
                app._render_today_asana_tasks(
                    {"section_name": "8.31执行", "tasks": tasks}
                )
                queue, _start = app._precheck_batch_queue_from_selection()

                assert [task.gid for _item, task in queue] == [
                    "brand-new",
                    "pending-old",
                ]
        finally:
            root.destroy()

    def test_combined_precheck_ignores_search_selection_and_scans_all_pending_rows(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"pending-{index}",
                    name=f"pending-{index}",
                    package_name=f"com.pending.{index}",
                    up2_appid=f"appid-{index}",
                    gp_link="",
                )
                for index in range(1, 4)
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "9.3执行", "tasks": tasks}
                )
                item_ids = list(app.precheck_task_tree.get_children())
                # Simulate the user searching for and selecting the last row.
                app.precheck_task_tree.selection_set(item_ids[-1])
                app._precheck_manual_selection = True

                queue, start = app._precheck_batch_queue_from_selection(
                    ignore_selection=True
                )

                assert start == 1
                assert [task.gid for _item, task in queue] == [
                    "pending-1",
                    "pending-2",
                    "pending-3",
                ]

                with patch.object(app, "_on_start_batch_precheck") as start_batch:
                    app._start_precheck_then_automation_from_current_list()

                start_batch.assert_called_once_with(
                    start_automation_after=True,
                    ignore_selection=True,
                )
        finally:
            root.destroy()

    def test_combined_entry_prechecks_pending_rows_then_adapts(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="pending-combined",
                name="pending-combined",
                package_name="com.pending.combined",
                up2_appid="",
                gp_link=(
                    "https://play.google.com/store/apps/details?"
                    "id=com.pending.combined"
                ),
            )
            page_result = {
                "code": "HAS_ADS",
                "title": "检测到包含广告",
                "detail": "继续",
                "continue_adaptation": True,
                "package_name": task.package_name,
                "source": "UI 控件",
                "evidence": [],
                "visible_texts": ["Contains ads", "Install"],
            }
            installed_result = {
                **page_result,
                "install_result": {
                    "ok": True,
                    "code": "INSTALLED",
                    "message": "安装完成",
                },
            }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._settings["precheck_seen_task_gids"] = {
                    app._precheck_seen_key(): ["pending-combined"]
                }
                app.precheck_launch_check_var.set(False)

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch(
                         "gui.get_asana_tasks_for_date",
                         return_value={"section_name": "8.31执行", "tasks": [task]},
                     ), \
                     patch(
                         "gui.run_google_play_precheck", return_value=page_result
                     ) as mock_precheck, \
                     patch.object(
                         app, "_install_after_precheck", return_value=installed_result
                     ), \
                     patch.object(
                         app,
                         "_launch_check_after_install",
                         side_effect=lambda result, _seconds: {
                             **result,
                             "launch_result": {
                                 "ok": True,
                                 "code": "LAUNCH_OK",
                                 "message": "启动预检通过",
                             },
                         },
                     ), \
                     patch("gui.add_precheck_comment_once"), \
                     patch.object(app, "_automation_run_eligible_batch") as run_batch:
                    app._on_start_precheck_then_automation()

                # 读取后仍为待处理，但组合入口必须先预检再进入适配队列。
                assert mock_precheck.call_count == 1
                assert mock_precheck.call_args[0] == (task.gp_link,)
                item_id = app.precheck_task_tree.get_children()[0]
                assert app.precheck_task_tree.item(item_id, "values")[3] == "启动正常"
                run_batch.assert_called_once_with(operation=app._batch_operation)
                assert app._batch_operation.counts()["total"] == 1
        finally:
            root.destroy()

    def test_refresh_preserves_local_status_when_comment_has_no_decision(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="same-task",
                name="same",
                package_name="com.same.game",
                up2_appid="",
                gp_link="",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                result = {"section_name": "8.12执行", "tasks": [task]}
                app._render_today_asana_tasks(result)
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "安装完成")

                app._render_today_asana_tasks(result)

                refreshed = app.precheck_task_tree.get_children()[0]
                assert app.precheck_task_tree.item(refreshed, "values")[3] == "安装完成"
        finally:
            root.destroy()

    def test_refresh_reconciles_late_background_installation(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="late-install",
                name="late-install",
                package_name="com.Blox.Tower.Slap.Master",
                up2_appid="",
                gp_link=(
                    "https://play.google.com/store/apps/details?id="
                    "com.Blox.Tower.Slap.Master"
                ),
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                result = {"section_name": "8.19执行", "tasks": [task]}
                app._render_today_asana_tasks(result)
                item_id = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(item_id, "后台下载中")

                with patch("gui.is_package_installed", return_value=True) as installed:
                    app._render_today_asana_tasks(result)

                refreshed = app.precheck_task_tree.get_children()[0]
                assert (
                    app.precheck_task_tree.item(refreshed, "values")[3]
                    == "安装完成"
                )
                installed.assert_called_once_with("com.Blox.Tower.Slap.Master")
                assert "1 个后台下载包体安装完成" in app._precheck_status.cget(
                    "text"
                )
        finally:
            root.destroy()

    def test_refresh_queues_only_tasks_added_after_the_daily_baseline(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            old_task = AsanaPrecheckTask(
                gid="old-task",
                name="old",
                package_name="com.old.game",
                up2_appid="",
                gp_link="https://play.google.com/store/apps/details?id=com.old.game",
            )
            new_task = AsanaPrecheckTask(
                gid="new-task",
                name="new",
                package_name="com.new.game",
                up2_appid="",
                gp_link="https://play.google.com/store/apps/details?id=com.new.game",
            )
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.13执行", "tasks": [old_task]}
                )
                old_item = app.precheck_task_tree.get_children()[0]
                app._set_precheck_task_status(old_item, "有广告")

                app._render_today_asana_tasks(
                    {"section_name": "8.13执行", "tasks": [new_task, old_task]}
                )
                queue, _start = app._precheck_batch_queue_from_selection()

                assert [task.gid for _item, task in queue] == ["new-task"]
                assert "本次新增 1 个" in app._precheck_asana_status.cget("text")
        finally:
            root.destroy()

    def test_batch_precheck_starts_from_selected_row(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=f"com.selected{index}.game",
                    up2_appid="",
                    gp_link=(
                        "https://play.google.com/store/apps/details?id="
                        f"com.selected{index}.game"
                    ),
                )
                for index in (1, 2, 3)
            ]
            results = [
                {
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "继续",
                    "continue_adaptation": True,
                    "package_name": task.package_name,
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["Contains ads", "Install"],
                }
                for task in tasks[1:]
            ]

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.4执行",
                    "tasks": tasks,
                })
                item_ids = list(app.precheck_task_tree.get_children())
                app.precheck_task_tree.selection_set(item_ids[1])
                app.precheck_task_tree.focus(item_ids[1])
                app.precheck_auto_install_var.set(False)

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch(
                         "gui.run_google_play_precheck", side_effect=results
                     ) as mock_precheck, \
                     patch("gui.add_precheck_comment_once"):
                    app._on_start_batch_precheck()

                assert [call.args[0] for call in mock_precheck.call_args_list] == [
                    tasks[1].gp_link,
                    tasks[2].gp_link,
                ]
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in item_ids
                ]
                assert statuses == ["新增待预检", "有广告", "有广告"]
        finally:
            root.destroy()

    def test_batch_auto_download_revisits_items_deferred_by_download_limit(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=f"com.game{index}.app",
                    up2_appid="",
                    gp_link=f"https://play.google.com/store/apps/details?id=com.game{index}.app",
                )
                for index in (1, 2)
            ]
            results = [
                {
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "继续",
                    "continue_adaptation": True,
                    "package_name": task.package_name,
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["Contains ads", "Install"],
                }
                for task in tasks
            ]

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "7.30执行",
                    "tasks": tasks,
                })
                app.precheck_auto_install_var.set(True)
                app.precheck_launch_check_var.set(False)
                app.precheck_download_limit_var.set("1")
                app.precheck_download_cooldown_var.set("0")

                def installed(result, return_after_start=False):
                    return {
                        **result,
                        "install_result": {
                            "ok": True,
                            "code": "INSTALLED",
                            "message": "安装完成",
                        },
                    }

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch("gui.run_google_play_precheck", side_effect=results), \
                     patch("gui.open_google_play_page", return_value=(True, "已打开", "")), \
                     patch.object(app, "_install_after_precheck", side_effect=installed) as mock_install, \
                    patch("gui.add_precheck_comment_once"):
                    app._on_start_batch_precheck()

                assert mock_install.call_count == 2
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                assert statuses == ["安装完成", "安装完成"]
                assert "新增下载 2 个" in app._precheck_status.cget("text")
        finally:
            root.destroy()

    def test_batch_auto_download_does_not_wait_for_or_pause_after_large_download(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=f"com.large{index}.game",
                    up2_appid="",
                    gp_link=(
                        "https://play.google.com/store/apps/details?id="
                        f"com.large{index}.game"
                    ),
                )
                for index in (1, 2)
            ]
            page_results = [
                {
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "继续",
                    "continue_adaptation": True,
                    "package_name": task.package_name,
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["Contains ads", "Install"],
                }
                for task in tasks
            ]

            def started(result, return_after_start=False):
                assert return_after_start is True
                return {
                    **result,
                    "install_result": {
                        "ok": None,
                        "code": "DOWNLOAD_STARTED",
                        "message": "后台下载中",
                    },
                }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.4执行",
                    "tasks": tasks,
                })
                app.precheck_auto_install_var.set(True)
                app.precheck_launch_check_var.set(False)
                app.precheck_download_limit_var.set("6")
                app.precheck_download_cooldown_var.set("0")

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch("gui.run_google_play_precheck", side_effect=page_results), \
                     patch.object(
                         app, "_install_after_precheck", side_effect=started
                     ) as mock_install, \
                     patch.object(app, "_ensure_background_install_watcher"), \
                     patch("gui.is_package_installed", return_value=False), \
                     patch("gui.time.monotonic", side_effect=[0, 601]), \
                     patch("gui.time.sleep"), \
                     patch("gui.add_precheck_comment_once"):
                    app._on_start_batch_precheck()

                assert mock_install.call_count == 2
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                assert statuses == ["后台下载中", "后台下载中"]
                assert "新增下载 2 个" in app._precheck_status.cget("text")
        finally:
            root.destroy()

    def test_combined_precheck_forces_install_and_waits_before_automation(self):
        """The combined action must not stop after page inspection.

        Even when the optional launch-observation checkbox is off, a
        DOWNLOAD_STARTED result has to be polled until the package is
        installed so the follow-up automation queue can consume it.
        """
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            task = AsanaPrecheckTask(
                gid="combined-task",
                name="combined-task",
                package_name="com.combined.download",
                up2_appid="",
                gp_link=(
                    "https://play.google.com/store/apps/details?id="
                    "com.combined.download"
                ),
            )
            page_result = {
                "code": "HAS_ADS",
                "title": "检测到包含广告",
                "detail": "继续",
                "continue_adaptation": True,
                "package_name": task.package_name,
                "source": "UI 控件",
                "evidence": [],
                "visible_texts": ["Contains ads", "Install"],
            }

            def started(result, return_after_start=False):
                assert return_after_start is True
                return {
                    **result,
                    "install_result": {
                        "ok": None,
                        "code": "DOWNLOAD_STARTED",
                        "message": "后台下载中",
                    },
                }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.4执行",
                    "tasks": [task],
                })
                app.precheck_auto_install_var.set(False)
                app.precheck_launch_check_var.set(False)
                app.precheck_download_limit_var.set("6")
                app.precheck_download_cooldown_var.set("0")

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch(
                         "gui.get_asana_tasks_for_date",
                         return_value={"section_name": "8.4执行", "tasks": [task]},
                     ), \
                     patch("gui.run_google_play_precheck", return_value=page_result), \
                     patch.object(app, "_install_after_precheck", side_effect=started), \
                     patch("gui.is_package_installed", side_effect=[False, True]), \
                     patch.object(
                         app._background_install_watch_stop_event,
                         "wait",
                         return_value=False,
                     ), \
                     patch.object(
                         app,
                         "_launch_check_after_install",
                         side_effect=lambda result, _seconds: {
                             **result,
                             "launch_result": {
                                 "ok": True,
                                 "code": "LAUNCH_OK",
                                 "message": "启动预检通过",
                             },
                         },
                     ), \
                     patch("gui.add_precheck_comment_once"), \
                     patch.object(app, "_automation_run_eligible_batch") as run_automation:
                    app._on_start_precheck_then_automation()

                run_automation.assert_called_once_with(operation=app._batch_operation)
                assert app._batch_operation.counts()["total"] == 1
                item_id = app.precheck_task_tree.get_children()[0]
                assert app.precheck_task_tree.item(item_id, "values")[3] == "启动正常"
                assert "批量预检完成，开始自动适配 1 个合格任务" in app._precheck_status.cget("text")
        finally:
            root.destroy()

    def test_batch_monitors_all_downloads_and_checks_whichever_finishes_first(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"task-{index}",
                    name=f"task-{index}",
                    package_name=f"com.background{index}.game",
                    up2_appid="",
                    gp_link=(
                        "https://play.google.com/store/apps/details?id="
                        f"com.background{index}.game"
                    ),
                )
                for index in (1, 2)
            ]
            page_results = [
                {
                    "code": "HAS_ADS",
                    "title": "检测到包含广告",
                    "detail": "继续",
                    "continue_adaptation": True,
                    "package_name": task.package_name,
                    "source": "UI 控件",
                    "evidence": [],
                    "visible_texts": ["Contains ads", "Install"],
                }
                for task in tasks
            ]

            def started(result, return_after_start=False):
                return {
                    **result,
                    "install_result": {
                        "ok": None,
                        "code": "DOWNLOAD_STARTED",
                        "message": "后台下载中",
                    },
                }

            first_package_checks = 0

            def installed(package_name):
                nonlocal first_package_checks
                if package_name == "com.background1.game":
                    first_package_checks += 1
                    return first_package_checks > 1
                return True

            def launch_checked(result, observation_seconds):
                return {
                    **result,
                    "launch_result": {
                        "ok": True,
                        "code": "LAUNCH_OK",
                        "message": "启动正常",
                    },
                }

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks({
                    "section_name": "8.4执行",
                    "tasks": tasks,
                })
                app.precheck_auto_install_var.set(True)
                app.precheck_launch_check_var.set(True)
                app.precheck_download_limit_var.set("6")
                app.precheck_download_cooldown_var.set("0")
                app.precheck_launch_observation_var.set("5")

                with patch("gui.threading.Thread", ImmediateThread), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch("gui.run_google_play_precheck", side_effect=page_results), \
                     patch.object(app, "_install_after_precheck", side_effect=started), \
                     patch("gui.is_package_installed", side_effect=installed), \
                     patch.object(
                         app, "_launch_check_after_install", side_effect=launch_checked
                     ) as mock_launch, \
                     patch.object(
                         app._background_install_watch_stop_event,
                         "wait",
                         return_value=False,
                     ), \
                     patch("gui.add_precheck_comment_once"):
                    app._on_start_batch_precheck()

                assert [
                    call.args[0]["package_name"]
                    for call in mock_launch.call_args_list
                ] == ["com.background2.game", "com.background1.game"]
                statuses = [
                    app.precheck_task_tree.item(item_id, "values")[3]
                    for item_id in app.precheck_task_tree.get_children()
                ]
                assert statuses == ["启动正常", "启动正常"]
        finally:
            root.destroy()

    def test_background_install_watch_keeps_late_packages_and_resumes_each_one(self):
        root = tk.Tk()
        try:
            from auto_asana.main import AsanaPrecheckTask
            from gui import APKToolApp

            tasks = [
                AsanaPrecheckTask(
                    gid=f"late-{index}",
                    name=f"late-{index}",
                    package_name=f"com.late{index}.game",
                    up2_appid="",
                    gp_link="",
                )
                for index in (1, 2)
            ]
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._render_today_asana_tasks(
                    {"section_name": "8.31执行", "tasks": tasks}
                )
                item_ids = list(app.precheck_task_tree.get_children())
                entries = []
                for item_id, task in zip(item_ids, tasks):
                    app._set_precheck_task_status(item_id, "后台下载中")
                    entries.append(
                        (
                            item_id,
                            task,
                            {
                                "code": "HAS_ADS",
                                "continue_adaptation": True,
                                "package_name": task.package_name,
                                "install_result": {
                                    "ok": None,
                                    "code": "DOWNLOAD_STARTED",
                                    "message": "后台下载中",
                                },
                            },
                        )
                    )

                installed = {task.package_name: False for task in tasks}
                with patch.object(app, "_ensure_background_install_watcher"), \
                     patch(
                         "gui.is_package_installed",
                         side_effect=lambda package: installed[package],
                     ), \
                     patch("gui.build_asana_client", return_value=MagicMock()), \
                     patch("gui.add_precheck_comment_once"), \
                     patch.object(app, "_schedule_background_auto_adapt") as schedule:
                    app._enqueue_background_install_watch(
                        entries,
                        asana_pat="pat",
                        launch_check=False,
                        launch_observation=20,
                        auto_adapt=True,
                    )
                    app._poll_background_install_watch_once()
                    assert app._background_install_watch_count() == 2

                    installed[tasks[1].package_name] = True
                    app._poll_background_install_watch_once()
                    assert app._background_install_watch_count() == 1
                    assert app.precheck_task_tree.item(item_ids[1], "values")[3] == "安装完成"
                    assert app.precheck_task_tree.item(item_ids[0], "values")[3] == "后台下载中"

                    # There is deliberately no elapsed-time cutoff: the first
                    # package remains queued and succeeds on any later poll.
                    installed[tasks[0].package_name] = True
                    app._poll_background_install_watch_once()
                    assert app._background_install_watch_count() == 0
                    assert app.precheck_task_tree.item(item_ids[0], "values")[3] == "安装完成"
                    assert schedule.call_count == 2
        finally:
            root.destroy()


class TestGenerateQrAction:
    def test_generates_qr_and_updates_display(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                # 模拟输入 URL
                app.url_entry.insert(0, "https://play.google.com/store/apps/details?id=com.test.app")
                app._on_generate_qr()
                # 验证状态更新
                assert "成功" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_empty_url_shows_error(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._on_generate_qr()
                assert "请输入" in app.status_label.cget("text")
        finally:
            root.destroy()


class TestGuiSettings:
    def test_save_and_load_gui_settings(self, tmp_path):
        from gui import load_gui_settings, save_gui_settings

        settings_path = tmp_path / "settings.json"
        save_gui_settings(
            {
                "config_path": "/tmp/config.json",
                "work_dir": "/tmp/work",
            },
            str(settings_path),
        )

        assert json.loads(settings_path.read_text()) == {
            "config_path": "/tmp/config.json",
            "work_dir": "/tmp/work",
        }
        assert load_gui_settings(str(settings_path)) == {
            "config_path": "/tmp/config.json",
            "work_dir": "/tmp/work",
        }

    def test_load_gui_settings_returns_empty_for_missing_or_invalid_file(self, tmp_path):
        from gui import load_gui_settings

        missing_path = tmp_path / "missing.json"
        invalid_path = tmp_path / "invalid.json"
        invalid_path.write_text("{")

        assert load_gui_settings(str(missing_path)) == {}
        assert load_gui_settings(str(invalid_path)) == {}

    def test_get_remembered_path_falls_back_to_default(self):
        from gui import get_remembered_path

        assert get_remembered_path({}, "config_path", "/default/config.json") == "/default/config.json"
        assert get_remembered_path({"config_path": ""}, "config_path", "/default/config.json") == "/default/config.json"
        assert get_remembered_path({"config_path": "/saved/config.json"}, "config_path", "/default/config.json") == "/saved/config.json"


class TestPushApkAction:
    def test_empty_url_shows_warning(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app._on_push_apk()
                assert "请输入" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_url_opens_on_device(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("subprocess.run") as mock_run, \
                 patch.object(root, "mainloop"):
                mock_run.return_value.returncode = 0
                app = APKToolApp(root)
                app.url_entry.insert(0, "https://play.google.com/store/apps/details?id=com.test.app")
                with patch("gui.threading.Thread", ImmediateThread):
                    app._on_push_apk()
                cmd = mock_run.call_args.args[0]
                assert "market://details?id=com.test.app" in cmd
                assert "com.android.vending" in cmd
                assert "手机" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_local_apk_no_device_shows_error(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.check_device") as mock_check, \
                 patch("os.path.isfile") as mock_isfile, \
                 patch.object(root, "mainloop"):
                mock_check.return_value = False
                mock_isfile.return_value = True
                app = APKToolApp(root)
                app.url_entry.insert(0, "/tmp/test.apk")
                app._on_push_apk()
                assert "设备" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_local_apk_file_not_found(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("os.path.isfile") as mock_isfile, \
                 patch("os.path.isdir") as mock_isdir, \
                 patch.object(root, "mainloop"):
                mock_isfile.return_value = False
                mock_isdir.return_value = False
                app = APKToolApp(root)
                app.url_entry.insert(0, "/tmp/nonexistent.apk")
                app._on_push_apk()
                assert "不存在" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_directory_path_installs_when_device_connected(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.check_device") as mock_check, \
                 patch("gui.push_apk_with_acceptance") as mock_push, \
                 patch("os.path.isfile") as mock_isfile, \
                 patch("os.path.isdir") as mock_isdir, \
                 patch.object(root, "mainloop"):
                mock_check.return_value = True
                mock_push.return_value = (True, "安装成功")
                mock_isfile.return_value = False
                mock_isdir.return_value = True
                app = APKToolApp(root)
                app.url_entry.insert(0, "/tmp/split-apks")
                with patch("gui.threading.Thread", ImmediateThread):
                    app._on_push_apk()
                mock_push.assert_called_once()
                assert mock_push.call_args.args == ("/tmp/split-apks",)
                assert callable(mock_push.call_args.kwargs["on_progress"])
                assert "安装成功" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_apkcombo_button_installs_local_xapk_path(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.check_device") as mock_check, \
                 patch("gui.push_apk_with_acceptance") as mock_push, \
                 patch("os.path.isfile") as mock_isfile, \
                 patch("os.path.isdir") as mock_isdir, \
                 patch.object(root, "mainloop"):
                mock_check.return_value = True
                mock_push.return_value = (True, "安装成功")
                mock_isfile.return_value = True
                mock_isdir.return_value = False
                app = APKToolApp(root)
                app.url_entry.insert(0, "/tmp/app.xapk")
                with patch("gui.threading.Thread", ImmediateThread):
                    app._on_apkcombo_download()
                mock_push.assert_called_once()
                assert mock_push.call_args.args == ("/tmp/app.xapk",)
                assert callable(mock_push.call_args.kwargs["on_progress"])
                assert "安装成功" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_apkcombo_button_downloads_xapk_url_with_query(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.check_device") as mock_check, \
                 patch.object(root, "mainloop"):
                mock_check.return_value = True
                app = APKToolApp(root)
                url = "https://cdn.example.com/game.XAPK?token=abc"
                app.url_entry.insert(0, url)
                with patch("gui.threading.Thread") as mock_thread:
                    app._on_apkcombo_download()

                mock_thread.assert_called_once()
                assert mock_thread.call_args.kwargs["args"] == (url,)
                mock_thread.return_value.start.assert_called_once()
                assert "正在下载" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_apkcombo_button_prefills_google_play_url_in_downloader(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            gp_url = "https://play.google.com/store/apps/details?id=com.example.game"
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.url_entry.insert(0, gp_url)
                with patch("webbrowser.open") as mock_open:
                    app._on_apkcombo_download()

                mock_open.assert_called_once_with(
                    "https://apkcombo.com/search/"
                    "https:%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3F"
                    "id=com.example.game"
                    "#gsc.tab=0&gsc.q=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2F"
                    "details%3Fid%3Dcom.example.game&gsc.sort="
                )
                assert "搜索结果页" in app.status_label.cget("text")
        finally:
            root.destroy()


class TestAdbCommandActions:
    def test_browse_config_remembers_selected_path(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.filedialog.askopenfilename", return_value="/tmp/new/config.json"), \
                 patch("gui.save_gui_settings") as mock_save, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)

                app._on_browse_config()

                assert app.config_path_var.get() == "/tmp/new/config.json"
                mock_save.assert_called_with(app._settings)
                assert app._settings["config_path"] == "/tmp/new/config.json"
        finally:
            root.destroy()

    def test_browse_work_dir_remembers_selected_path(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.filedialog.askdirectory", return_value="/tmp/new-work"), \
                 patch("gui.save_gui_settings") as mock_save, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)

                app._on_browse_work_dir()

                assert app.work_dir_var.get() == "/tmp/new-work"
                mock_save.assert_called_with(app._settings)
                assert app._settings["work_dir"] == "/tmp/new-work"
        finally:
            root.destroy()

    def test_browse_sa_file_remembers_selected_path(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch("gui.filedialog.askopenfilename", return_value="/tmp/new-sa.json"), \
                 patch("gui.save_gui_settings") as mock_save, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)

                app._on_browse_sa_file()

                assert app.sa_file_var.get() == "/tmp/new-sa.json"
                mock_save.assert_called_with(app._settings)
                assert app._settings["sync_sa_file"] == "/tmp/new-sa.json"
        finally:
            root.destroy()

    def test_fix_zygotehole_permissions_runs_expected_command(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            expected_cmd = [
                "adb",
                "shell",
                (
                    "chmod 777 /data/local/tmp/zygotehole/config.json; "
                    "chmod 444 /data/local/tmp/zygotehole/zygotehole.apk; "
                    "chmod 777 /data/local/tmp/zygotehole; "
                    "chown root:root /data/local/tmp/zygotehole/zygotehole.apk"
                ),
            ]
            with patch("gui.check_device", return_value=True), \
                 patch("gui.build_fix_zygotehole_permissions_cmd", return_value=expected_cmd) as mock_build, \
                 patch.object(APKToolApp, "_run_command") as mock_run, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)

                app._on_fix_zygotehole_permissions()

                mock_build.assert_called_once_with()
                mock_run.assert_called_once_with(expected_cmd)
        finally:
            root.destroy()

    def test_zygote_build_runs_permission_repair_command(self, tmp_path):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            work_dir = tmp_path / "zygote-work"
            work_dir.mkdir()
            (work_dir / "zygote_build.sh").write_text("echo build\n")
            expected_cmd = [
                "sh",
                "-c",
                "sh '/tmp/zygote-work/zygote_build.sh' && adb shell 'chmod 444'",
            ]

            with patch("gui.check_device", return_value=True), \
                 patch("gui.build_zygote_build_cmd", return_value=expected_cmd) as mock_build, \
                 patch.object(APKToolApp, "_run_command") as mock_run, \
                 patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.work_dir_var.set(str(work_dir))

                app._on_zygote_build()

                mock_build.assert_called_once_with(str(work_dir))
                mock_run.assert_called_once_with(
                    expected_cmd, cwd=str(work_dir), timeout=180
                )
        finally:
            root.destroy()

    def test_close_stops_logcat_with_short_timeout(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                proc = MagicMock()
                app._logcat_proc = proc

                with patch("gui.stop_logcat_stream") as mock_stop:
                    app._on_close()

                mock_stop.assert_called_once_with(proc, timeout=0.2)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass


class TestActionDelayTool:
    def test_has_action_script_delay_widgets(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                assert hasattr(app, "action_script_text")
                assert hasattr(app, "following_action_delay_var")
                assert hasattr(app, "_on_normalize_action_delays")
                assert hasattr(app, "_on_copy_action_script")
        finally:
            root.destroy()

    def test_cleanup_keep_packages_includes_current_package(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.cleanup_keep_packages_var.set("com.keep.one, com.keep.two")
                app.pkg_entry.insert(0, "com.current.app")

                assert app._cleanup_keep_packages() == [
                    "com.apktool.sharereceiver",
                    "com.current.app",
                    "com.keep.one",
                    "com.keep.two",
                ]
                assert int(app.cleanup_keep_entry.cget("height")) >= 3
        finally:
            root.destroy()

    def test_cleanup_keep_packages_reads_multiline_editor(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.cleanup_keep_entry.delete("1.0", tk.END)
                app.cleanup_keep_entry.insert(
                    "1.0",
                    "com.keep.one\ncom.keep.two, com.keep.three",
                )

                assert app._cleanup_keep_packages() == [
                    "com.apktool.sharereceiver",
                    "com.keep.one",
                    "com.keep.three",
                    "com.keep.two",
                ]
        finally:
            root.destroy()

    def test_preview_third_party_cleanup_lists_targets(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.cleanup_keep_packages_var.set("com.keep")

                with patch("gui.check_device", return_value=True), \
                     patch("gui.list_third_party_packages", return_value=["com.keep", "com.remove"]), \
                     patch("gui.save_gui_settings"), \
                     patch.object(app, "_console_line") as mock_line, \
                    patch("gui.threading.Thread", ImmediateThread):
                    app._on_preview_third_party_cleanup()

                assert any("[将卸载] com.remove" in call.args[0] for call in mock_line.call_args_list)
                preview = app.cleanup_preview_text.get("1.0", tk.END)
                assert "将卸载:" in preview
                assert "com.remove" in preview
                assert "保留:" in preview
                assert "com.keep" in preview
                assert "将卸载 1 个" in app.cleanup_preview_var.get()
        finally:
            root.destroy()

    def test_cleanup_third_party_packages_updates_uninstall_progress(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.cleanup_keep_packages_var.set("com.keep")

                with patch("gui.check_device", return_value=True), \
                     patch("gui.list_third_party_packages", return_value=["com.keep", "com.remove"]), \
                     patch("gui.messagebox.askyesno", return_value=True) as mock_confirm, \
                     patch("gui.check_package_manager_ready", return_value=(True, "Package Manager 正常")), \
                     patch("gui.uninstall_third_party_package", return_value=(True, "卸载成功")) as mock_uninstall, \
                     patch("gui.save_gui_settings"), \
                    patch("gui.threading.Thread", ImmediateThread):
                    app._on_cleanup_third_party_packages()

                mock_confirm.assert_called_once()
                mock_uninstall.assert_called_once_with("com.remove")
                assert app.cleanup_progress_var.get() == 1
                assert "卸载完成：1/1" in app.cleanup_progress_text_var.get()
                assert "成功 1 个，失败 0 个" in app.cleanup_preview_var.get()
        finally:
            root.destroy()

    def test_cleanup_stops_immediately_when_package_manager_pipe_breaks(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp

            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                packages = ["com.one", "com.two", "com.three"]
                fatal_message = "cmd: Failure calling service package: Broken pipe (32)"

                with patch("gui.check_device", return_value=True), \
                     patch("gui.list_third_party_packages", return_value=packages), \
                     patch("gui.messagebox.askyesno", return_value=True), \
                     patch("gui.check_package_manager_ready", return_value=(True, "Package Manager 正常")), \
                     patch("gui.uninstall_third_party_package", return_value=(False, fatal_message)) as mock_uninstall, \
                     patch("gui.save_gui_settings"), \
                     patch("gui.time.sleep"), \
                     patch("gui.threading.Thread", ImmediateThread):
                    app._on_cleanup_third_party_packages()

                mock_uninstall.assert_called_once_with("com.one")
                assert "保护性停止" in app.cleanup_preview_var.get()
                assert "1/3" in app.cleanup_progress_text_var.get()
                assert "剩余 2 个未执行" in app.cleanup_preview_var.get()
        finally:
            root.destroy()

    def test_normalize_action_delays_replaces_pasted_text(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.following_action_delay_var.set("6")
                app.action_script_text.insert(
                    "1.0",
                    '{"ActivityA": [{"delay": 500}, {"delay": 4500}]}',
                )

                app._on_normalize_action_delays()
                result = app.action_script_text.get("1.0", tk.END)

                assert '"delay": 15000' in result
                assert '"delay": 6000' in result
                assert "已调整" in app.status_label.cget("text")
        finally:
            root.destroy()

    def test_normalize_action_delays_rejects_invalid_config(self):
        root = tk.Tk()
        try:
            from gui import APKToolApp
            with patch.object(root, "mainloop"):
                app = APKToolApp(root)
                app.following_action_delay_var.set("abc")
                app.action_script_text.insert("1.0", '{"ActivityA": [{"delay": 500}]}')

                app._on_normalize_action_delays()

                assert "必须是数字" in app.status_label.cget("text")
        finally:
            root.destroy()


class TestEmptyAggregationAsanaBackfill:
    def test_empty_aggregation_writes_detected_fields_and_result_to_description(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_fields = {
            "最终判断": "",
            "初始Activity": "",
            "应用类型": "",
            "插屏聚合id": "",
            "激励视频聚合id": "",
            "归因平台": "",
            "_google_play_installs_text": "10000w+",
        }
        app._automation_task_notes = (
            "包名：br.com.brainweb.ifood\n"
            "UP2 appid：demo\n"
            "GP链接：https://play.google.com/store/apps/details?id=br.com.brainweb.ifood\n\n"
            "最终判断:旧的MAX聚合\n"
        )
        app._automation_set_batch_stage = MagicMock()
        app._automation_current_task_gid = lambda: "task-1"
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        client = MagicMock()
        app._automation_asana_client = lambda: client

        with patch("gui.private_feature_enabled", return_value=True):
            persisted = app._automation_persist_detected_failure_fields_sync(
                "AGGREGATION_TYPE_EMPTY",
                "聚合类型识别为空\nGoogle Play下载量：10000w+",
            )

        assert persisted is True
        notes = client.tasks.update_task.call_args.args[1]["notes"]
        assert "包名：br.com.brainweb.ifood" in notes
        assert "UP2 appid：demo" in notes
        assert "最终判断:" in notes
        assert "初始Activity:" in notes
        assert "插屏聚合id:" in notes
        assert "激励视频聚合id:" in notes
        assert "归因平台:" in notes
        assert "Google Play下载量:10000w+" in notes
        assert "适配结论:聚合类型识别为空" in notes
        assert "复核缺失项：聚合类型、广告 ID" in notes
        assert "广告 ID 线索：插屏未识别、激励视频未识别" in notes
        assert "旧的MAX聚合" not in notes

    def test_no_extracted_fields_still_writes_explicit_empty_result(self):
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_fields = {}
        app._automation_task_notes = "包名：br.com.brainweb.ifood\nGP链接：https://example.test"
        app._automation_set_batch_stage = MagicMock()
        app._automation_current_task_gid = lambda: "task-1"
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        client = MagicMock()
        app._automation_asana_client = lambda: client

        with patch("gui.private_feature_enabled", return_value=True):
            persisted = app._automation_persist_detected_failure_fields_sync(
                "AGGREGATION_TYPE_EMPTY", "聚合类型识别为空"
            )

        assert persisted is True
        notes = client.tasks.update_task.call_args.args[1]["notes"]
        assert "最终判断:\n" in notes
        assert "适配结论:聚合类型识别为空" in notes
        assert "复核缺失项：聚合类型、广告 ID" in notes

    def test_batch_empty_detection_backfills_before_recording_failure(self):
        import threading
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_context_version = 1
        app._automation_current_package_name = lambda: "br.com.brainweb.ifood"
        app._automation_current_task_gid = lambda: "task-1"
        app._automation_task_notes = (
            "包名：br.com.brainweb.ifood\nGP链接：https://example.test"
        )
        app._automation_batch_active = True
        app._automation_batch_device_profile = {}
        app._automation_stop_event = threading.Event()
        app._automation_save_checkpoint = MagicMock()
        app._automation_set_batch_stage = MagicMock()
        app._automation_prepare_detection_sync = MagicMock(return_value={})
        app._automation_apply_manifest_attribution_fallback_sync = lambda result: result
        app._automation_apply_suspected_white_package_rule_sync = lambda result: result
        app._automation_render_fields = MagicMock()
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_mark_failed = MagicMock()
        app._automation_comment_failure = MagicMock()
        app._automation_submit_backend_sync = MagicMock()
        client = MagicMock()
        app._automation_asana_client = lambda: client
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空\nGoogle Play下载量：10000w+",
            "fields": {
                "最终判断": "",
                "_google_play_installs_text": "10000w+",
            },
        }

        with patch("gui.PackageRuntimeMonitor"), patch(
            "gui.detect_aggregation_with_one_retry", return_value=detection
        ), patch("gui.reconcile_detection_result", side_effect=lambda result: result), patch(
            "gui.private_feature_enabled", return_value=True
        ):
            assert app._automation_process_current_task_sync() is False

        notes = client.tasks.update_task.call_args.args[1]["notes"]
        assert "Google Play下载量:10000w+" in notes
        assert "适配结论:聚合类型识别为空" in notes
        assert "复核缺失项：聚合类型、广告 ID" in notes
        app._automation_submit_backend_sync.assert_not_called()
        app._automation_comment_failure.assert_called_once()


class TestManifestAttributionFallback:
    @staticmethod
    def _app():
        from gui import APKToolApp

        app = object.__new__(APKToolApp)
        app._automation_current_package_name = lambda: "com.example.game"
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        return app

    @staticmethod
    def _detection():
        return {
            "ok": False,
            "code": "UNSUPPORTED_ATTRIBUTION",
            "message": "未知归因，暂不适配",
            "fields": {
                "最终判断": "MAX聚合（强关系证据确认）",
                "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                "插屏聚合id": "inter-123",
                "激励视频聚合id": "reward-456",
                "归因平台": "",
            },
        }

    def test_manifest_adjust_recovers_missing_dynamic_attribution(self):
        app = self._app()
        with patch("gui.get_adb_path", return_value="/opt/homebrew/bin/adb"), patch(
            "gui.inspect_installed_package_attribution",
            return_value={
                "ok": True,
                "platforms": ["Adjust"],
                "evidence": ["Adjust: com.adjust.sdk.Adjust"],
            },
        ):
            result = app._automation_apply_manifest_attribution_fallback_sync(
                self._detection()
            )

        assert result["ok"] is True
        assert result["code"] == "MANIFEST_ATTRIBUTION_RECOVERED"
        assert result["fields"]["归因平台"] == "Adjust"
        assert result["fields"]["_attribution_source"] == "AndroidManifest.xml 兜底"

    def test_manifest_without_known_sdk_becomes_unknown_attribution(self):
        app = self._app()
        with patch("gui.get_adb_path", return_value="/opt/homebrew/bin/adb"), patch(
            "gui.inspect_installed_package_attribution",
            return_value={"ok": True, "platforms": [], "evidence": []},
        ):
            result = app._automation_apply_manifest_attribution_fallback_sync(
                self._detection()
            )

        assert result["ok"] is False
        assert result["code"] == "UNSUPPORTED_ATTRIBUTION"
        assert result["fields"]["归因平台"] == "未知"
        assert result["fields"]["_attribution_evidence"] == [
            "AndroidManifest.xml 未检测到已知归因 SDK"
        ]


class TestSuspectedWhitePackageRule:
    @staticmethod
    def _app():
        from gui import APKToolApp
        import threading

        app = object.__new__(APKToolApp)
        app._automation_current_package_name = lambda: "com.example.game"
        app._automation_log = MagicMock()
        app._safe_after = lambda _delay, callback, *args: callback(*args)
        app._automation_stop_event = threading.Event()
        app._automation_batch_active = False
        app._automation_precheck_item_id = ""
        app._automation_finish_report = MagicMock()
        app._automation_current_task_gid = lambda: ""
        app._automation_set_status = MagicMock()
        app._automation_deferred_failure = None
        return app

    def test_white_package_check_uses_gui_proxy_setting(self):
        app = self._app()
        app.proxy_url_var = MagicMock()
        app.proxy_url_var.get.return_value = "http://127.0.0.1:7890"
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {"最终判断": "", "归因平台": "Adjust"},
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 500, "display": "500+"},
        ) as fetch_installs:
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        fetch_installs.assert_called_once_with(
            "com.example.game", proxy_url="http://127.0.0.1:7890"
        )
        assert result["code"] == "SUSPECTED_WHITE_PACKAGE"

    @pytest.mark.parametrize("installs", [50000, 100000, 160000, 179999])
    def test_low_download_explicit_max_without_ids_is_not_white(self, installs):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AD_IDS_EMPTY",
            "message": "聚合 ID 为空",
            "fields": {
                "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                "最终判断": "MAX聚合",
                "归因平台": "Adjust",
                "插屏聚合id": "",
                "激励视频聚合id": "",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={
                "ok": True,
                "installs": installs,
                "display": f"{installs:,}+",
            },
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["ok"] is False
        assert result["code"] == "AD_IDS_EMPTY"
        assert result["fields"]["_google_play_installs"] == installs

    def test_low_download_native_empty_detection_becomes_white_package(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {
                "应用类型": "Native",
                "最终判断": "未检测到主要聚合平台",
                "归因平台": "Adjust",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 500, "display": "500+"},
        ) as fetch_installs:
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "SUSPECTED_WHITE_PACKAGE"
        assert result["fields"]["_google_play_installs"] == 500
        fetch_installs.assert_called_once_with(
            "com.example.game", proxy_url="http://127.0.0.1:7897"
        )

    def test_high_download_native_empty_detection_is_not_white_package(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {
                "应用类型": "Native",
                "最终判断": "未检测到主要聚合平台",
                "归因平台": "Adjust",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 180000, "display": "180,000+"},
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "AGGREGATION_TYPE_EMPTY"

    def test_rejected_placeholders_with_low_downloads_become_white_package(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_RESULT_INCOMPLETE",
            "message": "已检测到聚合参数，但综合检测结果未完整输出，需要人工确认",
            "fields": {
                "应用类型": "Native",
                "最终判断": "",
                "_symbolic_ad_ids_rejected": True,
                "_detection_retry_exhausted": True,
                "SDK列表": [{"名称": "IronSource", "key": ""}],
                "归因平台": "AppsFlyer, Adjust",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 1000, "display": "1K+"},
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(detection)

        assert result["code"] == "SUSPECTED_WHITE_PACKAGE"
        assert "疑似白包，暂不适配" in result["message"]
        assert result["fields"]["最终判断"] == ""
        assert not result["fields"].get("_aggregation_type_inferred")

    def test_native_with_max_key_is_not_white_package_even_at_low_downloads(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {
                "应用类型": "Native",
                "最终判断": "未检测到主要聚合平台",
                "AppLovin SDK Key": "valid-key",
                "归因平台": "Adjust",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 500, "display": "500+"},
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "AGGREGATION_RESULT_INCOMPLETE"

    def test_native_without_install_count_does_not_guess_white_package(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {
                "应用类型": "Native",
                "最终判断": "未检测到主要聚合平台",
                "归因平台": "Adjust",
            },
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": False, "message": "Google Play 下载量读取失败"},
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "AGGREGATION_TYPE_EMPTY"
        assert "_google_play_installs" not in result["fields"]
        assert result["_white_package_check_message"] == "Google Play 下载量读取失败"
        assert "白包复核：Google Play 下载量读取失败" in result["message"]

    def test_inferred_replay_review_explains_unverified_install_count(self):
        app = self._app()
        app._automation_fields = {
            "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
            "_aggregation_type_inferred": True,
            "应用类型": "Native",
            "归因平台": "Adjust",
            "激励视频聚合id": "video",
            "插屏聚合id": "inter",
        }
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "后台适配参数已清空"}
        )
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_review = MagicMock()
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": False, "message": "Google Play 下载量读取失败"},
        ):
            app._automation_handle_inferred_replay_failure_sync({
                "ok": False,
                "code": "REPLAY_NOT_TRIGGERED",
                "message": "未观察到目标广告请求",
            })

        comment = app._automation_comment_review.call_args.args[1]
        assert "疑似白包条件未核实：Google Play 下载量读取失败" in comment

    def test_180k_downloads_preserves_original_detection_result(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型为空",
            "fields": {"最终判断": "", "归因平台": "AppsFlyer"},
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={
                "ok": True,
                "installs": 180000,
                "display": "180,000+",
            },
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "AGGREGATION_TYPE_EMPTY"
        assert result["fields"]["_google_play_installs_text"] == "180,000+"
        assert result["message"] == (
            "聚合类型识别为空（下载量已经超过18w），暂不适配"
        )

    def test_failed_inferred_ironsource_rechecks_and_becomes_white_package(self):
        app = self._app()
        app._automation_fields = {
            "ok": True,
            "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
            "_raw_aggregation_verdict": "未检测到主要聚合平台",
            "_aggregation_type_inferred": True,
            "归因平台": "Adjust",
            "激励视频聚合id": "video",
            "插屏聚合id": "inter",
        }
        app._automation_complete_suspected_white_package_sync = MagicMock(
            return_value=False
        )
        app._automation_clear_inferred_backend_sync = MagicMock()

        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 5, "display": "5+"},
        ):
            result = app._automation_handle_inferred_replay_failure_sync(
                {"ok": False, "message": "回放监听超时"}
            )

        assert result is False
        assert app._automation_fields["最终判断"] == ""
        assert app._automation_fields["激励视频聚合id"] == ""
        assert app._automation_fields["插屏聚合id"] == ""
        assert app._automation_fields["_google_play_installs"] == 5
        assert "_aggregation_type_inferred" not in app._automation_fields
        terminal_message = (
            app._automation_complete_suspected_white_package_sync.call_args.args[0]
        )
        assert "Google Play 下载量5+" in terminal_message
        assert "临时 IronSource 回放结果：回放监听超时" in terminal_message
        assert app._automation_complete_suspected_white_package_sync.call_args.kwargs == {
            "clear_provisional": True
        }
        app._automation_clear_inferred_backend_sync.assert_not_called()

    def test_colorblock_failed_symbolic_replay_ignores_remaining_applovin_key(self):
        app = self._app()
        app._automation_current_package_name = lambda: "com.colorblock.mania.puzzlegame"
        app._automation_fields = {
            "ok": True,
            "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
            "_raw_aggregation_verdict": "未检测到主要聚合平台",
            "_aggregation_type_inferred": True,
            "归因平台": "Adjust",
            "SDK列表": [{"名称": "AppLovin", "key": "existing-key"}],
            "插屏聚合id": "inter", "激励视频聚合id": "video",
        }
        app._automation_replay_id_candidates = {"interstitial": ("inter",), "rewarded": ("video",)}
        app._automation_complete_suspected_white_package_sync = MagicMock(return_value=False)
        with patch("gui.fetch_google_play_install_count", return_value={
            "ok": True, "installs": 10000, "display": "10K+",
        }):
            app._automation_handle_inferred_replay_failure_sync({
                "ok": False, "code": "REPLAY_NOT_TRIGGERED",
                "message": "未观察到目标广告请求",
            })
        app._automation_complete_suspected_white_package_sync.assert_called_once()
        assert app._automation_complete_suspected_white_package_sync.call_args.kwargs == {"clear_provisional": True}
        assert app._automation_fields["最终判断"] == ""
        assert app._automation_fields["插屏聚合id"] == ""
        assert app._automation_fields["激励视频聚合id"] == ""
        assert app._automation_fields["SDK列表"][0]["key"] == "existing-key"
        assert app._automation_replay_id_candidates == {}

    def test_dramahome_native_inferred_replay_untriggered_becomes_white_review(self):
        app = self._app()
        app._automation_current_package_name = lambda: "dramahome.drama.shorts"
        app._automation_fields = {
            "ok": True,
            "最终判断": "IronSource聚合（根据 video/inter 自动推断）",
            "_raw_aggregation_verdict": "未检测到主要聚合平台",
            "_aggregation_type_inferred": True,
            "初始Activity": "com.dramalauncher.ui.activities.LandingActivity",
            "AppLovin SDK Key": "未找到",
            "IronSource SDK Key": "",
            "LevelPlay SDK Key": "未找到",
            "应用类型": "Native",
            "归因平台": "Adjust",
            "激励视频聚合id": "video",
            "插屏聚合id": "inter",
        }
        app._automation_complete_suspected_white_package_sync = MagicMock(
            return_value=False
        )
        app._automation_clear_inferred_backend_sync = MagicMock()
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 500, "display": "500+"},
        ) as fetch_installs:
            result = app._automation_handle_inferred_replay_failure_sync({
                "ok": False,
                "code": "REPLAY_NOT_TRIGGERED",
                "message": "未观察到目标广告请求",
            })

        assert result is False
        assert app._automation_fields["最终判断"] == ""
        assert app._automation_fields["激励视频聚合id"] == ""
        assert app._automation_fields["插屏聚合id"] == ""
        assert app._automation_fields["_google_play_installs"] == 500
        fetch_installs.assert_called_once_with(
            "dramahome.drama.shorts", proxy_url="http://127.0.0.1:7897"
        )
        app._automation_complete_suspected_white_package_sync.assert_called_once()
        assert app._automation_complete_suspected_white_package_sync.call_args.kwargs == {
            "clear_provisional": True
        }
        app._automation_clear_inferred_backend_sync.assert_not_called()

    def test_failed_inferred_max_clears_backend_and_restores_empty_verdict(self):
        import threading

        app = self._app()
        app._automation_fields = {
            "ok": True,
            "最终判断": "MAX聚合（根据 AppLovin SDK Key 与广告 ID 自动推断）",
            "_raw_aggregation_verdict": "未检测到主要聚合平台",
            "_max_aggregation_type_inferred": True,
            "初始Activity": "com.unity3d.player.UnityPlayerActivity",
            "AppLovin SDK Key": "sdk-key",
            "应用类型": "Unity",
            "归因平台": "Adjust",
            "激励视频聚合id": "reward-123",
            "插屏聚合id": "inter-123",
        }
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = ""
        app._automation_context_version = 1
        app._automation_replay_id_candidates = {"old": ["candidate"]}
        app._automation_render_fields = MagicMock()
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_review = MagicMock()
        app._automation_comment_failure = MagicMock()
        app._automation_mark_failed = MagicMock()
        app._automation_set_status = MagicMock()
        app._automation_write_sheet_outcome_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "后台参数已清空"}
        )

        result = app._automation_handle_inferred_max_replay_failure_sync(
            {"ok": False, "message": "回放监听超时"}
        )

        assert result is False
        assert app._automation_fields["最终判断"] == ""
        assert app._automation_fields["激励视频聚合id"] == "reward-123"
        assert app._automation_fields["插屏聚合id"] == "inter-123"
        assert "_max_aggregation_type_inferred" not in app._automation_fields
        assert app._automation_replay_id_candidates == {}
        app._automation_clear_inferred_backend_sync.assert_called_once_with(
            note="MAX聚合推断未验证，待人工触发广告复检"
        )
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_missing_aggregation=True,
            terminal_note="MAX聚合推断未验证，待人工触发广告复检",
        )
        comment = app._automation_comment_review.call_args.args
        assert comment[0] == "MAX_INFERRED_REPLAY_UNVERIFIED"
        assert comment[1].startswith("MAX聚合推断未验证")
        app._automation_write_sheet_outcome_sync.assert_not_called()

    def test_high_download_empty_aggregation_uses_w_unit_in_failure_message(self):
        app = self._app()
        detection = {
            "ok": False,
            "code": "AGGREGATION_TYPE_EMPTY",
            "message": "聚合类型识别为空",
            "fields": {"最终判断": "", "归因平台": "AppsFlyer"},
        }
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={
                "ok": True,
                "installs": 500_000_000,
                "display": "500M+",
            },
        ):
            result = app._automation_apply_suspected_white_package_rule_sync(
                detection
            )

        assert result["code"] == "AGGREGATION_TYPE_EMPTY"
        assert result["message"] == (
            "聚合类型识别为空（下载量已经超过50000w），暂不适配"
        )

    def test_white_package_submits_backend_note_and_marks_not_adapted(self):
        import threading

        app = self._app()
        app._automation_fields = {
            "最终判断": "",
            "_google_play_installs": 10000,
            "_google_play_installs_text": "10,000+",
        }
        app._automation_stop_event = threading.Event()
        app._automation_precheck_item_id = ""
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "提交并刷新成功"}
        )
        app._automation_write_sheet_outcome_sync = MagicMock()

        result = app._automation_complete_suspected_white_package_sync(
            "Google Play 下载量10,000+，疑似白包，暂不适配"
        )

        assert result is False
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_unsupported_attribution=True,
            allow_missing_aggregation=True,
            terminal_note="疑似白包，暂不适配",
        )
        assert app._automation_comment_business_outcome.call_args.args[0] == (
            "SUSPECTED_WHITE_PACKAGE"
        )
        app._automation_clear_inferred_backend_sync.assert_called_once_with(
            note="疑似白包，暂不适配"
        )
        comment = app._automation_comment_business_outcome.call_args.args[1]
        assert comment.startswith("疑似白包，暂不适配\n")
        assert "后台：已提交“疑似白包，暂不适配”并回读确认" in comment
        assert app._automation_task_outcome == "not_adapted"
        app._automation_write_sheet_outcome_sync.assert_called_once_with(
            "not_adapted", "疑似白包，暂不适配"
        )

    def test_inferred_ironsource_timeout_is_review_not_business_rejection(self):
        app = self._app()
        app._automation_fields = {
            "最终判断": "IronSource聚合（自动推断）",
            "_aggregation_type_inferred": True,
            "激励视频聚合id": "video",
            "插屏聚合id": "inter",
        }
        app._automation_fill_asana_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "已清空"}
        )
        app._automation_comment_review = MagicMock()
        app._automation_comment_failure = MagicMock()
        with patch(
            "gui.fetch_google_play_install_count",
            return_value={"ok": True, "installs": 180000, "display": "180,000+"},
        ):
            result = app._automation_handle_inferred_replay_failure_sync(
                {"ok": False, "code": "REPLAY_NOT_TRIGGERED", "message": "未观察到广告请求"}
            )

        assert result is False
        assert app._automation_fields["最终判断"] == ""
        assert app._automation_fields["激励视频聚合id"] == ""
        app._automation_clear_inferred_backend_sync.assert_called_once_with(
            note="聚合类型未确认，待人工触发广告复检"
        )
        app._automation_fill_asana_sync.assert_called_once_with(
            allow_missing_aggregation=True,
            terminal_note="聚合类型未确认，待人工触发广告复检",
        )
        assert app._automation_comment_review.call_args.args[0] == (
            "INFERRED_REPLAY_UNVERIFIED"
        )
        app._automation_comment_failure.assert_not_called()

    def test_logcat_ended_is_environment_review_and_stops_batch(self):
        app = self._app()
        app._automation_batch_active = True
        app._automation_comment_review = MagicMock()

        assert app._automation_handle_replay_environment({
            "code": "LOGCAT_ENDED", "message": "监听进程提前结束"
        }) is True
        assert app._automation_comment_review.call_args.args[0] == (
            "REPLAY_ENVIRONMENT_REVIEW"
        )
        assert app._automation_stop_event.is_set()

    def test_device_loss_and_user_stop_are_not_package_failures(self):
        app = self._app()
        assert app._automation_handle_execution_exception(
            RuntimeError("设备体检未通过: 未检测到在线设备")
        ) is True
        assert app._automation_last_result_code == "DEVICE_ENVIRONMENT_FAILED"
        assert app._automation_stop_event.is_set()

        stopped = self._app()
        assert stopped._automation_handle_execution_exception(
            RuntimeError("用户已停止自动化")
        ) is True
        assert stopped._automation_last_result_code == "AUTOMATION_CANCELLED"
        assert stopped._automation_stop_event.is_set()

    def test_white_package_clear_failure_does_not_write_review_description(self):
        app = self._app()
        app._automation_batch_active = True
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_comment_failure = MagicMock()
        app._automation_mark_failed = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": False, "code": "BACKEND_CLEAR_FAILED", "message": "回读不一致"}
        )

        assert app._automation_complete_suspected_white_package_sync(
            "疑似白包，暂不适配", clear_provisional=True
        ) is False
        app._automation_fill_asana_sync.assert_not_called()
        app._automation_comment_business_outcome.assert_not_called()
        assert app._automation_comment_failure.call_args.args[0] == (
            "BACKEND_CLEAR_FAILED"
        )
        assert app._automation_stop_event.is_set()

    def test_white_package_after_provisional_submit_clears_only_that_submit(self):
        app = self._app()
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_business_outcome = MagicMock()
        app._automation_write_sheet_outcome_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "已清空并回读"}
        )

        assert app._automation_complete_suspected_white_package_sync(
            "疑似白包，暂不适配", clear_provisional=True
        ) is False
        app._automation_clear_inferred_backend_sync.assert_called_once_with(
            note="疑似白包，暂不适配"
        )
        assert "后台：已提交“疑似白包，暂不适配”并回读确认" in (
            app._automation_comment_business_outcome.call_args.args[1]
        )

    def test_inferred_max_logcat_failure_stops_after_safe_rollback(self):
        app = self._app()
        app._automation_batch_active = True
        app._automation_fields = {
            "最终判断": "MAX聚合（自动推断）",
            "_max_aggregation_type_inferred": True,
            "插屏聚合id": "real-id",
        }
        app._automation_context_version = 1
        app._automation_replay_id_candidates = {}
        app._automation_render_fields = MagicMock()
        app._automation_fill_asana_sync = MagicMock()
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "已清空并回读"}
        )
        app._automation_comment_review = MagicMock()

        assert app._automation_handle_inferred_max_replay_failure_sync({
            "ok": False, "code": "LOGCAT_ENDED", "message": "监听进程提前结束"
        }) is False
        assert app._automation_fields["插屏聚合id"] == "real-id"
        assert app._automation_comment_review.call_args.args[0] == (
            "MAX_INFERRED_REPLAY_UNVERIFIED"
        )
        assert app._automation_stop_event.is_set()

    def test_cancelled_inferred_replay_rolls_back_without_asana_write(self):
        app = self._app()
        app._automation_stop_event.set()
        app._automation_fields = {
            "最终判断": "IronSource聚合（自动推断）",
            "_aggregation_type_inferred": True,
            "插屏聚合id": "inter",
            "激励视频聚合id": "video",
        }
        app._automation_clear_inferred_backend_sync = MagicMock(
            return_value={"ok": True, "message": "已清空"}
        )
        app._automation_fill_asana_sync = MagicMock()
        app._automation_comment_review = MagicMock()

        with patch("gui.fetch_google_play_install_count") as fetch_installs:
            assert app._automation_handle_inferred_replay_failure_sync({
                "ok": False, "code": "REPLAY_CANCELLED", "message": "用户已停止"
            }) is False

        fetch_installs.assert_not_called()
        app._automation_clear_inferred_backend_sync.assert_called_once()
        app._automation_fill_asana_sync.assert_not_called()
        app._automation_comment_review.assert_not_called()


def test_batch_checkpoint_keeps_unstarted_task_after_first_finishes(tmp_path):
    from types import SimpleNamespace
    from automation_checkpoint import AutomationCheckpointStore, new_batch_checkpoint
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_checkpoint_store = AutomationCheckpointStore(
        str(tmp_path / "checkpoint.json")
    )
    queue = [
        ("one", SimpleNamespace(package_name="com.example.one")),
        ("two", SimpleNamespace(package_name="com.example.two")),
    ]
    app._automation_checkpoint = app._automation_checkpoint_store.save(
        new_batch_checkpoint(queue, replay_timeout_seconds=300)
    )
    app._automation_finish_report = MagicMock()
    app._automation_refresh_checkpoint_ui = MagicMock()
    app._safe_after = lambda _delay, callback, *args: callback(*args)

    app._automation_finish_checkpoint_task(0, success=True)

    saved = app._automation_checkpoint_store.load()
    assert saved is not None
    assert saved["current_index"] == 1
    assert [task["result"] for task in saved["tasks"]] == ["success", "pending"]


def test_replay_foreground_reports_confirmed_activity_on_bound_device():
    from adb_pusher import bound_adb_serial
    from ad_replay import MAX_DEBUGGER_ACTIVITY
    from foreground_state import probe_foreground_state
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_report_event = MagicMock()

    def adb_response(command, **kwargs):
        assert command[:3] == ['adb', '-s', 'test-device']
        stdout = (f'mCurrentFocus=Window{{123 u0 com.example.app/{MAX_DEBUGGER_ACTIVITY}}}'
                  if 'dumpsys' in command else '1234')
        return MagicMock(returncode=0, stdout=stdout)

    with (
        patch('gui.get_adb_path', return_value='adb'),
        patch('gui.probe_foreground_state', probe_foreground_state),
        patch('gui.subprocess.run', side_effect=adb_response),
    ):
        with bound_adb_serial('test-device'):
            result = app._automation_restore_replay_foreground_sync('com.example.app')

    assert result == {'activity': MAX_DEBUGGER_ACTIVITY}
    assert app._automation_report_event.call_args.kwargs['details']['activity'] == MAX_DEBUGGER_ACTIVITY


def test_resume_checkpoint_includes_deferred_task_before_current_index(tmp_path):
    from threading import Event
    from types import SimpleNamespace
    from automation_checkpoint import AutomationCheckpointStore, new_batch_checkpoint
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_checkpoint_store = AutomationCheckpointStore(
        str(tmp_path / "checkpoint.json")
    )
    queue = [
        (str(index), SimpleNamespace(package_name=f"com.example.{index}"))
        for index in range(3)
    ]
    checkpoint = new_batch_checkpoint(queue, replay_timeout_seconds=300)
    checkpoint["tasks"][1]["result"] = "success"
    checkpoint["current_index"] = 2
    app._automation_checkpoint_store.mark_interrupted(checkpoint, "中断")
    app._automation_access_allowed = MagicMock(return_value=True)
    app._automation_running = False
    app._automation_pause_event = Event()
    app._automation_pause_event.set()
    app._automation_stop_event = Event()
    app._automation_stop_event.set()
    app._automation_refresh_checkpoint_ui = MagicMock()
    app._automation_set_status = MagicMock()
    app._automation_log = MagicMock()
    app._automation_checkpoint_item_id = lambda record: record["item_id"]
    def start(*_args, **_kwargs):
        assert app._automation_pause_event.is_set()
        return True

    app._automation_start_batch_queue = MagicMock(side_effect=start)
    app.automation_replay_timeout_var = MagicMock()

    app._automation_resume_checkpoint()

    call_args = app._automation_start_batch_queue.call_args
    assert [task.package_name for _item, task in call_args.args[0]] == [
        "com.example.2", "com.example.0"
    ]
    assert call_args.kwargs["checkpoint_indices"] == [2, 0]
    assert not app._automation_pause_event.is_set()


def test_untriggered_replay_goes_to_review_without_failure_comment():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_current_package_name = MagicMock(return_value="com.example.game")
    app._automation_comment_replay_review = MagicMock()
    app._automation_mark_failed = MagicMock()
    app._automation_comment_failure = MagicMock()
    app._automation_log = MagicMock()
    app._automation_set_status = MagicMock()
    app._automation_precheck_item_id = ""

    app._automation_handle_replay_result({
        "ok": False,
        "code": "REPLAY_NOT_TRIGGERED",
        "elapsed_seconds": 300,
        "interstitial": {
            "required": True, "displayed": False,
            "request_observed": False, "errors": [],
        },
        "rewarded": {"required": False, "displayed": False},
    })

    assert "未观察到目标广告请求" in (
        app._automation_comment_replay_review.call_args.args[0]
    )
    app._automation_mark_failed.assert_not_called()
    app._automation_comment_failure.assert_not_called()


def test_requested_but_unverified_replay_is_review_not_failure():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_batch_active = False
    app._automation_current_package_name = MagicMock(return_value="com.demo")
    app._automation_comment_review = MagicMock()
    app._automation_mark_failed = MagicMock()
    app._automation_comment_failure = MagicMock()

    app._automation_handle_replay_result({
        "ok": False,
        "code": "REPLAY_ID_CANDIDATES_EXHAUSTED",
        "elapsed_seconds": 331.7,
        "interstitial": {
            "required": True, "displayed": False, "request_observed": True,
            "errors": ["广告加载超时", "No Fill"],
        },
        "rewarded": {
            "required": True, "displayed": True, "request_observed": True,
            "errors": [],
        },
    })

    args = app._automation_comment_review.call_args.args
    assert args[0] == "REPLAY_UNVERIFIED"
    assert "插屏广告：未检测到真实展示" in args[1]
    assert "激励视频：回放成功" in args[1]
    assert args[2] == "广告展示待验证"
    app._automation_mark_failed.assert_not_called()
    app._automation_comment_failure.assert_not_called()


def test_batch_unverified_replay_defers_once_then_needs_review():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_batch_active = True
    app._automation_batch_attempt = 0
    app._automation_current_package_name = MagicMock(return_value="com.demo")
    app._automation_comment_failure = MagicMock()
    app._automation_comment_review = MagicMock()
    replay = {
        "ok": False,
        "code": "REPLAY_TIMEOUT",
        "interstitial": {
            "required": True, "displayed": False, "request_observed": True,
            "errors": ["No Fill"],
        },
        "rewarded": {"required": False, "displayed": False},
    }

    assert app._automation_handle_unverified_replay(replay) is True
    assert app._automation_comment_failure.call_args.args[0] == "REPLAY_UNVERIFIED"
    app._automation_comment_review.assert_not_called()

    app._automation_batch_attempt = 1
    assert app._automation_handle_unverified_replay(replay) is True
    assert app._automation_comment_review.call_args.args[0] == "REPLAY_UNVERIFIED"
    assert app._automation_comment_failure.call_count == 1


@pytest.mark.parametrize('failure_code,verdict', [
    ('APP_RUNTIME_INJECTION_FAILED', 'AdMob聚合'),
    ('SDK_INITIALIZATION_NOT_READY', 'LevelPlay聚合'),
    ('REPLAY_ACTIVITY_UNAVAILABLE', 'MAX聚合'),
    ('APP_LAUNCH_ENTRY_REVIEW', 'AdMob聚合'),
])
def test_gma_incompatibility_stops_rotation_and_enters_review_without_losing_fields(failure_code, verdict):
    import threading
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    fields = {"最终判断": verdict, "插屏聚合id": "inter-1, inter-2"}
    app._automation_fields = dict(fields)
    app._automation_replay_id_candidates = {"interstitial": ("inter-1", "inter-2")}
    app._automation_stop_event = threading.Event()
    replay = {
        "ok": False, "code": failure_code,
        "message": "AdMob load() 调用与目标 SDK 不兼容（NoSuchMethodError）",
        "interstitial": {"required": True, "displayed": False,
                         "request_observed": True, "errors": ["广告加载或展示失败"]},
        "rewarded": {"required": False, "displayed": False},
    }
    app._automation_replay_sync = MagicMock(return_value=replay)
    app._automation_report_event = MagicMock()
    app._automation_current_package_name = MagicMock(return_value="com.demo")
    app._automation_comment_failure = MagicMock()
    app._automation_comment_review = MagicMock()
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_log = MagicMock()

    result = app._automation_replay_with_id_rotation_sync()

    assert all(result[key] == value for key, value in replay.items())
    assert 'replay_timing' in result
    app._automation_replay_sync.assert_called_once()
    assert app._automation_handle_unverified_replay(result) is False
    assert app._automation_handle_replay_environment(result) is True
    assert app._automation_comment_review.call_args.args[0] == "REPLAY_ENVIRONMENT_REVIEW"
    app._automation_comment_failure.assert_not_called()
    assert app._automation_fields == fields


def test_replay_rotation_preserves_untriggered_result():
    import threading
    from ad_replay import AdReplayEvaluator, ReplayExpectation
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_fields = {"插屏聚合id": "inter-1"}
    app._automation_replay_id_candidates = {"interstitial": ("inter-1",)}
    app._automation_stop_event = threading.Event()
    app._automation_replay_sync = MagicMock(return_value=(
        AdReplayEvaluator(ReplayExpectation.from_values("inter-1", ""))
        .result(timed_out=True, elapsed_seconds=300)
    ))
    app._safe_after = lambda _delay, callback, *args: callback(*args)
    app._automation_log = MagicMock()

    result = app._automation_replay_with_id_rotation_sync()

    assert result["code"] == "REPLAY_NOT_TRIGGERED"
    assert result["interstitial"]["request_observed"] is False
    app._automation_replay_sync.assert_called_once_with()


def test_replay_review_records_nonfailure_outcome():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app._automation_task_outcome = ""
    app._automation_deferred_failure = {"code": "OLD"}
    app._automation_precheck_item_id = "item-1"
    app._automation_finish_report = MagicMock()
    app._automation_set_status = MagicMock()
    app._automation_log = MagicMock()
    app._set_precheck_task_status = MagicMock()
    app._automation_current_task_gid = MagicMock(return_value="task-1")
    app._automation_asana_client = MagicMock(return_value=object())
    app._safe_after = lambda _delay, callback, *args: callback(*args)

    with patch("gui.add_automation_comment_once") as add_comment:
        app._automation_comment_replay_review("未观察到目标广告请求")

    assert app._automation_task_outcome == "needs_review"
    assert app._automation_deferred_failure is None
    app._automation_finish_report.assert_called_once_with(
        "needs_review", "REPLAY_NOT_TRIGGERED", "未观察到目标广告请求"
    )
    app._set_precheck_task_status.assert_called_once_with(
        "item-1", "广告未触发待验证"
    )
    assert add_comment.call_args.args[2] == "REPLAY_NOT_TRIGGERED"


def test_precheck_queue_hint_tracks_live_tasks_and_completion_with_real_widgets():
    from gui import APKToolApp
    from auto_asana.main import AsanaPrecheckTask
    root = tk.Tk()
    root.withdraw()
    try:
        with patch.object(root, 'mainloop'):
            app = APKToolApp(root)
        tasks = [AsanaPrecheckTask(gid=f'live-hint-{n}', name=p, package_name=p,
                 up2_appid='', gp_link='') for n, p in enumerate(('com.translator', 'com.goguru'))]
        app._render_today_asana_tasks({'section_name': '10.28执行', 'tasks': tasks})
        queue = list(zip(app.precheck_task_tree.get_children(), tasks))
        for (row, _), status in zip(queue, ('启动正常', '安装完成')):
            app._set_precheck_task_status(row, status)
        operation = app._batch_progress_begin(queue)
        app._batch_render_precheck_status(operation, force=True)
        app._automation_running = True
        operation.record(tasks[0], '', '适配中')
        app._automation_update_batch_progress()
        assert '适配中：com.translator' in app._precheck_status.cget('text')
        assert '等待适配：com.goguru' in app._precheck_status.cget('text')
        operation.record(tasks[0], 'succeeded', '适配已结束')
        operation.record(tasks[1], '', '适配中')
        app._automation_update_batch_progress()
        assert app._precheck_status.cget('text') == '适配中：com.goguru'
        operation.record(tasks[1], 'needs_review', '适配已结束')
        app._automation_running = False
        app._automation_update_batch_progress()
        assert app._precheck_status.cget('text') == '本批处理已结束：2/2'
        assert '已完成 2/2' in app.automation_batch_progress_text_var.get()
    finally:
        root.destroy()


def test_twelve_package_combined_operation_keeps_results_across_two_real_child_workers():
    from gui import APKToolApp
    from auto_asana.main import AsanaPrecheckTask
    root = tk.Tk()
    try:
        with patch.object(root, 'mainloop'):
            app = APKToolApp(root)
        tasks = [AsanaPrecheckTask(gid=f'aggregate-{n}', name=f'app{n}',
                 package_name=f'com.aggregate.app{n}', up2_appid='', gp_link='') for n in range(12)]
        app._render_today_asana_tasks({'section_name':'10.23执行','tasks':tasks})
        queue = list(zip(app.precheck_task_tree.get_children(), tasks))
        operation = app._batch_progress_begin(queue)
        operation.precheck(tasks[0], {'code':'HAS_ADS','launch_result':{'code':'APP_CRASHED'}})

        def process():
            app._automation_task_outcome = 'needs_review'
            app._automation_last_result_code = 'REPLAY_UNVERIFIED'
            return False

        with patch('gui.threading.Thread', ImmediateThread), \
             patch.object(app, '_automation_task_blacklist_guard_sync', return_value=True), \
             patch.object(app, '_automation_process_current_task_sync', side_effect=process), \
             patch.object(app, '_automation_prepare_g99_task_sync', return_value=True), \
             patch.object(app, '_automation_cleanup_current_app_sync'), \
             patch.object(app, '_automation_finish_checkpoint_task'):
            app._automation_start_batch_queue(queue[1:6], start_index=0, resume_stage='queued', operation=operation)
            assert '已完成 6/12' in app.automation_batch_progress_text_var.get()
            app._automation_start_batch_queue(queue[6:], start_index=0, resume_stage='queued', operation=operation)
            assert '已完成 12/12（100%）' in app.automation_batch_progress_text_var.get()
            assert '包体闪退 1' in app.automation_batch_progress_text_var.get()
            assert '待人工检查 11' in app.automation_batch_progress_text_var.get()
            assert '当前子队列：6/6' in app.automation_batch_stage_var.get()
            # An explicit subsequent batch starts a separate operation.
            app._automation_start_batch_queue(queue[:1], start_index=0, resume_stage='queued')
            assert app._batch_operation is not operation
            assert app._batch_operation.counts()['total'] == 1
            assert operation.counts()['completed'] == 12
    finally:
        root.destroy()


def test_reset_two_background_download_rows_clears_watch_and_requeues_both():
    from gui import APKToolApp
    from auto_asana.main import AsanaPrecheckTask, reset_automation_failed_tasks_for_date
    from datetime import datetime
    root=tk.Tk()
    try:
        with patch.object(root,'mainloop'):
            app=APKToolApp(root)
        day=datetime.now().date()
        section=f'{day.month}.{day.day}执行'
        tasks=[AsanaPrecheckTask(gid=f'pending-{n}',name=p,package_name=p,up2_appid='',gp_link='')
               for n,p in enumerate(['com.application.zomato','com.naviapp'])]
        app._render_today_asana_tasks({'section_name':section,'tasks':tasks})
        entries=[]
        for row,t in zip(app.precheck_task_tree.get_children(),tasks):
            app._set_precheck_task_status(row,'后台下载中')
            entries.append((row,t,{'package_name':t.package_name,'code':'HAS_ADS',
                                  'install_result':{'code':'DOWNLOAD_STARTED'}}))
        with patch.object(app,'_ensure_background_install_watcher'):
            app._enqueue_background_install_watch(entries,asana_pat='test',launch_check=False,
                 launch_observation=20,auto_adapt=True)
        old_entries=list(app._background_install_watch_entries.values())
        snapshot={'section_name':section,'tasks':tasks}
        with patch('gui.threading.Thread',ImmediateThread), \
             patch('gui.messagebox.askyesno',return_value=True), \
             patch('auto_asana.main.get_asana_tasks_for_date',return_value=snapshot):
            assert app._on_reset_automation_failed_tasks()
        assert app._background_install_watch_count()==0
        assert not app._background_install_resetting_gids
        assert {t.gid for _,t in app._precheck_batch_queue_from_selection(ignore_selection=True)[0]}=={t.gid for t in tasks}
        assert all(app.precheck_task_tree.item(row,'values')[3]=='待处理'
                   for row in app.precheck_task_tree.get_children())
        # A completion already queued before reset cannot put the row back.
        for entry in old_entries:
            app._apply_background_install_completion(entry,{'code':'HAS_ADS','install_result':{'code':'INSTALLED','ok':True}})
        assert all(app.precheck_task_tree.item(row,'values')[3]=='待处理'
                   for row in app.precheck_task_tree.get_children())
    finally:
        root.destroy()


def test_device_selector_defaults_to_pixel_and_accepts_an_emulator():
    from device_selection import parse_devices, selected_serial, select_serial
    from gui import APKToolApp
    previous = selected_serial()
    root = tk.Tk()
    app = None
    try:
        app = APKToolApp(root)
        rows = parse_devices('List of devices attached\n'
                             'pixel device model:Pixel_5\n'
                             'emulator-5580 device model:Android_SDK\n')
        app._apply_device_choices(rows)
        assert app._device_choice == 'pixel'
        assert str(app._device_combo.cget('state')) == 'readonly'
        assert len(app._device_combo.cget('values')) == 2
        app._device_var.set(rows[1]['label'])
        app._on_device_selected()
        assert app._device_choice == 'emulator-5580'
        assert app._cached_uid is None
        assert app._settings['selected_adb_serial'] == 'emulator-5580'
    finally:
        if app is not None:
            app._on_close()
        else:
            root.destroy()
        select_serial(previous)
