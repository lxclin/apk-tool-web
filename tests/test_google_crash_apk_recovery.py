from pathlib import Path
from subprocess import CompletedProcess
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

import adb_pusher
import gui
from gui import APKToolApp
from workflow_engine import resolve_download_outcome


PACKAGE = "com.example.crashed"
APK_NAMES = ("base.apk", "split_config.arm64_v8a.apk", "split_config.zh.apk")
GOOGLE = {"serial": "pixel", "has_play_store": True, "has_google_play_services": True}
G99 = {"serial": "g99", "is_g99": True, "use_apkcombo_only": True}


def test_confirmed_google_crash_is_saved_and_reused_on_g99(tmp_path, monkeypatch):
    paths = [f"/data/app/{PACKAGE}/{name}" for name in APK_NAMES]
    failed_pull = set()

    def adb(args, timeout=8):
        serial = adb_pusher._bound_device_serial.get()
        if args[:3] == ["shell", "pm", "path"]:
            assert serial == "pixel" and args[3] == PACKAGE
            return CompletedProcess(args, 0, "\n".join(f"package:{path}" for path in paths), "")
        if args[0] == "pull":
            assert serial == "pixel"
            name = Path(args[1]).name
            if name in failed_pull:
                return CompletedProcess(args, 1, "", "device disconnected")
            with ZipFile(args[2], "w") as apk:
                apk.writestr("AndroidManifest.xml", name)
            return CompletedProcess(args, 0, "", "")
        assert serial == "g99" and args[:2] == ["install-multiple", "-r"]
        assert tuple(Path(path).name for path in args[2:]) == APK_NAMES
        for path in args[2:]:
            with ZipFile(path) as apk:
                assert apk.read("AndroidManifest.xml").decode() == Path(path).name
        return CompletedProcess(args, 0, "Success", "")

    monkeypatch.setattr(adb_pusher, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(adb_pusher, "_run_adb", adb)
    monkeypatch.setattr(gui, "get_connected_device_profile", lambda: GOOGLE)
    host = SimpleNamespace(
        _safe_after=Mock(), _automation_log=Mock(), _third_party_download_mode="apkcombo",
    )
    host._save_google_crash_apks = APKToolApp._save_google_crash_apks.__get__(host)
    result = APKToolApp._finalize_precheck_launch_result(
        host, {"package_name": PACKAGE}, {"code": "APP_CRASHED", "message": "包体闪退"},
        expected_serial="pixel",
    )
    assert "3 个 APK" in result["launch_result"]["message"]
    assert adb_pusher.has_google_crash_apks(PACKAGE)
    failed_pull.add(APK_NAMES[-1])
    with pytest.raises(OSError, match="device disconnected"):
        adb_pusher.save_google_crash_apks(PACKAGE, GOOGLE["serial"])

    monkeypatch.setattr(gui, "get_connected_device_profile", lambda: G99)
    lookup = Mock(side_effect=AssertionError("cached APK set should bypass network lookup"))
    monkeypatch.setattr(gui, "run_apkcombo_only_precheck", lookup)
    monkeypatch.setattr(gui, "download_and_install_third_party", lookup)
    precheck = APKToolApp._run_precheck_for_connected_device(host, PACKAGE, G99)
    assert precheck["code"] == "THIRD_PARTY_DOWNLOAD"
    row = SimpleNamespace(package_name=PACKAGE)
    host._precheck_tasks = {"row": row}
    host.precheck_task_tree = SimpleNamespace(
        get_children=lambda: ["row"], item=lambda *_: (1, PACKAGE, "", "全网无包"),
    )
    host._precheck_task_is_blacklisted = lambda *_: False
    host._automation_set_batch_stage = Mock()
    host._set_precheck_task_status = Mock()
    host._automation_stop_event = Event()
    host._download_third_party_package = APKToolApp._download_third_party_package.__get__(host)
    monkeypatch.setattr(gui, "is_package_installed", lambda package: True)
    assert APKToolApp._automation_eligible_precheck_tasks(host, G99) == [("row", row)]
    assert APKToolApp._automation_prepare_g99_task_sync(host, "row", row, G99)
    host._safe_after.assert_any_call(0, host._set_precheck_task_status, "row", "安装完成")
    lookup.assert_not_called()


@pytest.mark.parametrize("cached", [True, False])
def test_local_install_failure_does_not_become_no_package(monkeypatch, cached):
    monkeypatch.setattr(gui, "has_google_crash_apks", lambda package: cached)
    monkeypatch.setattr(gui, "get_connected_device_profile", lambda: G99)
    local_install = Mock(return_value={"ok": False, "code": "LOCAL_APK_INSTALL_FAILED",
                                       "message": "电脑缓存：安装失败"})
    download = Mock(return_value={"ok": False, "code": "THIRD_PARTY_NOT_FOUND",
                                  "message": "第三方无包"})
    monkeypatch.setattr(gui, "install_google_crash_apks", local_install)
    monkeypatch.setattr(gui, "download_and_install_third_party", download)
    result = APKToolApp._download_third_party_package(SimpleNamespace(), PACKAGE)
    outcome = resolve_download_outcome({"install_result": result}, play_unavailable=True)
    download.assert_called_once()
    if cached:
        local_install.assert_called_once()
        assert result["code"] == "LOCAL_APK_INSTALL_FAILED"
        assert "电脑缓存：安装失败" in result["message"]
        assert "code" not in outcome
    else:
        local_install.assert_not_called()
        assert outcome["code"] == "ALL_NETWORK_NO_PACKAGE"
