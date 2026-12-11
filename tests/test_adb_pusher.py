import pytest
from unittest.mock import patch, MagicMock, call
import subprocess
import json


def test_rewarded_entry_clicks_only_explicit_ad_control():
    from adb_pusher import trigger_visible_rewarded_ad

    nodes = [
        {"text": "Play", "clickable": True, "enabled": True, "bounds": "[0,0][100,50]"},
        {"text": "观看广告", "clickable": True, "enabled": True, "bounds": "[0,50][100,100]"},
    ]
    with patch("adb_pusher.collect_device_ui_nodes", return_value=nodes), \
         patch("adb_pusher._tap_ui_node", return_value=True) as tap:
        result = trigger_visible_rewarded_ad()
    assert result["triggered"] is True
    tap.assert_called_once_with(nodes[1])


def test_rewarded_entry_skips_unlabelled_and_purchase_screens():
    from adb_pusher import trigger_visible_rewarded_ad

    watch = {"text": "Watch ad", "clickable": True, "enabled": True,
             "bounds": "[0,0][100,50]"}
    with patch("adb_pusher.collect_device_ui_nodes", return_value=[watch, {"text": "Subscribe"}]), \
         patch("adb_pusher._tap_ui_node") as tap:
        result = trigger_visible_rewarded_ad()
    assert result["code"] == "SENSITIVE_SCREEN_SKIPPED"
    tap.assert_not_called()

    with patch("adb_pusher.collect_device_ui_nodes", return_value=[{"text": "Reward", "clickable": True}]), \
         patch("adb_pusher._tap_ui_node") as tap:
        result = trigger_visible_rewarded_ad()
    assert result["code"] == "REWARDED_ENTRY_NOT_VISIBLE"
    tap.assert_not_called()


class TestClashVPNPrerequisite:
    CONNECTED = "Current Networks:\n  NetworkAgentInfo{ ni{VPN CONNECTED extra: VPN} nc{[ Transports: VPN OwnerUid: 1002 ]}}\nNetwork Requests:\n"

    def test_transient_device_loss_recovers_on_the_bound_device(self):
        from adb_pusher import bound_adb_serial, ensure_clash_vpn_connected
        with bound_adb_serial('original'), \
             patch('adb_pusher.get_connected_device_profile', side_effect=[
                 {'connected': False, 'connection_state': 'offline'},
                 {'connected': True, 'serial': 'original'}]) as profile, \
             patch('adb_pusher.time.sleep'), \
             patch('adb_pusher.get_app_uid', return_value=(True, '1002')), \
             patch('adb_pusher._run_adb', return_value=subprocess.CompletedProcess([], 0, self.CONNECTED, '')):
            assert ensure_clash_vpn_connected()['ok']
            assert profile.call_count == 2

    def test_recovery_refuses_a_different_device(self):
        from adb_pusher import bound_adb_serial, ensure_clash_vpn_connected
        with bound_adb_serial('original'), \
             patch('adb_pusher.get_connected_device_profile', side_effect=[
                 {'connected': False, 'connection_state': 'missing'},
                 {'connected': True, 'serial': 'different'}]), \
             patch('adb_pusher.time.sleep'), \
             patch('adb_pusher.get_app_uid') as lookup:
            assert ensure_clash_vpn_connected()['code'] == 'CLASH_VPN_DEVICE_UNAVAILABLE'
            lookup.assert_not_called()

    def test_device_recovery_wait_can_be_cancelled(self):
        from threading import Event
        from unittest.mock import Mock
        from adb_pusher import ensure_clash_vpn_connected
        stop = Mock(spec=Event)
        stop.is_set.return_value = False
        stop.wait.return_value = True
        with patch('adb_pusher.get_connected_device_profile', return_value={
                'connected': False, 'connection_state': 'timeout'}) as profile:
            assert ensure_clash_vpn_connected(stop_event=stop)['code'] == 'AUTOMATION_STOPPED'
            assert profile.call_count == 1

    @pytest.mark.parametrize('state', ['unauthorized', 'multiple', 'changed'])
    def test_device_selection_errors_do_not_retry_or_start_vpn(self, state):
        from adb_pusher import ensure_clash_vpn_connected
        with patch('adb_pusher.get_connected_device_profile', return_value={
                'connected': False, 'connection_state': state}) as profile, \
             patch('adb_pusher.time.sleep') as sleep, \
             patch('adb_pusher.get_app_uid') as lookup:
            assert ensure_clash_vpn_connected()['code'] == 'CLASH_VPN_DEVICE_UNAVAILABLE'
            profile.assert_called_once()
            sleep.assert_not_called()
            lookup.assert_not_called()

    def test_parser_ignores_history_requests_and_disconnected_networks(self):
        from adb_pusher import connected_vpn_owner_uids
        assert connected_vpn_owner_uids(self.CONNECTED) == {1002}
        assert connected_vpn_owner_uids(self.CONNECTED.replace("CONNECTED", "DISCONNECTED")) == set()
        text = "Current Networks:\n  NetworkAgentInfo{WIFI CONNECTED OwnerUid: 1001}\nNetwork Requests:\n  NetworkAgentInfo{VPN CONNECTED OwnerUid: 1002}\n"
        assert connected_vpn_owner_uids(text) == set()

    def test_running_clash_does_not_toggle_or_open_app(self):
        from adb_pusher import ensure_clash_vpn_connected
        with patch("adb_pusher.get_connected_device_profile", return_value={"connected": True}), \
             patch("adb_pusher.get_app_uid", return_value=(True, "1002")), \
             patch("adb_pusher._run_adb", return_value=subprocess.CompletedProcess([], 0, self.CONNECTED, "")) as adb:
            result = ensure_clash_vpn_connected()
        assert result["ok"] is True
        assert adb.call_args_list == [call(["shell", "dumpsys", "connectivity"], timeout=5)]

    def test_stopped_clash_uses_ui_then_requires_vpn_connection(self):
        from adb_pusher import ensure_clash_vpn_connected
        networks = iter(["", "", self.CONNECTED])
        def run(args, **kwargs):
            output = ""
            if args[-1] == "connectivity":
                output = next(networks)
            elif args[-1] == "window":
                output = "mCurrentFocus=Window{com.github.kr328.clash/.MainActivity}"
            return subprocess.CompletedProcess(args, 0, output, "")
        node = {"text": "Stopped", "bounds": "[10,100][500,250]", "enabled": True}
        with patch("adb_pusher.get_connected_device_profile", return_value={"connected": True}), \
             patch("adb_pusher.get_app_uid", return_value=(True, "1002")), \
             patch("adb_pusher._run_adb", side_effect=run) as adb, \
             patch("adb_pusher.collect_device_ui_nodes", return_value=[node]), \
             patch("adb_pusher._tap_ui_node", return_value=True) as tap, \
             patch("adb_pusher.time.sleep"):
            result = ensure_clash_vpn_connected()
        assert result["ok"] is True
        tap.assert_called_once_with(node)
        assert any("monkey" in c.args[0] for c in adb.call_args_list)

    @pytest.mark.parametrize("problem", ["permission", "timeout", "other_vpn"])
    def test_vpn_not_ready_never_reports_success(self, problem):
        from adb_pusher import ensure_clash_vpn_connected
        def run(args, **kwargs):
            output = ""
            if args[-1] == "connectivity" and problem == "other_vpn":
                output = self.CONNECTED.replace("1002", "9999")
            elif args[-1] == "window":
                output = "mCurrentFocus=Window{com.android.vpndialogs/.ConfirmDialog}" if problem == "permission" else "mCurrentFocus=Window{com.github.kr328.clash/.MainActivity}"
            return subprocess.CompletedProcess(args, 0, output, "")
        with patch("adb_pusher.get_connected_device_profile", return_value={"connected": True}), \
             patch("adb_pusher.get_app_uid", return_value=(True, "1002")), \
             patch("adb_pusher._run_adb", side_effect=run), \
             patch("adb_pusher.collect_device_ui_nodes", return_value=[]), \
             patch("adb_pusher._tap_ui_node") as tap, \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0, 2]), \
             patch("adb_pusher.time.sleep"):
            result = ensure_clash_vpn_connected(timeout_seconds=1)
        expected = {"permission": "CLASH_VPN_PERMISSION_REQUIRED", "timeout": "CLASH_VPN_TIMEOUT", "other_vpn": "OTHER_VPN_CONNECTED"}
        assert result["ok"] is False
        assert result["code"] == expected[problem]
        tap.assert_not_called()

    @pytest.mark.parametrize("problem", ["no_device", "not_installed", "stopped"])
    def test_missing_prerequisites_do_not_start_clash(self, problem):
        import threading
        from adb_pusher import ensure_clash_vpn_connected
        stop = threading.Event()
        if problem == "stopped":
            stop.set()
        with patch("adb_pusher.get_connected_device_profile", return_value={"connected": problem != "no_device"}), \
             patch("adb_pusher.get_app_uid", return_value=(False, "未安装")), \
             patch("adb_pusher._run_adb") as adb:
            result = ensure_clash_vpn_connected(stop_event=stop)
        assert result["ok"] is False
        adb.assert_not_called()

    def test_external_control_start_is_verified_not_trusted_blindly(self):
        from adb_pusher import ensure_clash_vpn_connected
        networks = iter(["", self.CONNECTED])
        def run(args, **kwargs):
            output = next(networks) if args[-1] == "connectivity" else ""
            if "resolve-activity" in args:
                output = "com.github.kr328.clash/com.github.kr328.clash.ExternalControlActivity"
            return subprocess.CompletedProcess(args, 0, output, "")
        with patch("adb_pusher.get_connected_device_profile", return_value={"connected": True}), \
             patch("adb_pusher.get_app_uid", return_value=(True, "1002")), \
             patch("adb_pusher._run_adb", side_effect=run) as adb:
            result = ensure_clash_vpn_connected()
        assert result["ok"] is True
        assert any("am" in c.args[0] and "start" in c.args[0] for c in adb.call_args_list)
        assert not any("monkey" in c.args[0] for c in adb.call_args_list)


@pytest.mark.parametrize(
    "placeholder",
    ["未找到", "未提取到", "暂未找到", "暂未提取到", "暂未检测到"],
)
def test_normalize_optional_parameter_omits_detector_placeholders(placeholder):
    from adb_pusher import normalize_optional_parameter

    assert normalize_optional_parameter(placeholder) == ""


class TestCheckDevice:
    def test_returns_true_when_device_connected(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="List of devices attached\n192.168.1.1:5555\tdevice\n")
            from adb_pusher import check_device
            assert check_device() is True

    def test_returns_false_when_no_device(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            from adb_pusher import check_device
            assert check_device() is False


class TestConnectedDeviceRouting:
    def test_g99_uses_apkcombo_even_when_gms_package_exists(self):
        from adb_pusher import get_connected_device_profile

        responses = [
            MagicMock(
                returncode=0,
                stdout=(
                    "List of devices attached\n"
                    "SERIAL\tdevice product:G99 model:G99 device:G99 usb:1-1\n"
                ),
            ),
            MagicMock(returncode=0, stdout="package:/system/app/Phonesky.apk\n"),
            MagicMock(returncode=0, stdout="package:/system/priv-app/GmsCore.apk\n"),
        ]
        with patch("adb_pusher._run_adb", side_effect=responses):
            profile = get_connected_device_profile()

        assert profile["connected"] is True
        assert profile["is_g99"] is True
        assert profile["has_play_store"] is True
        assert profile["has_google_play_services"] is True
        assert profile["use_apkcombo_only"] is True

    def test_regular_google_device_keeps_google_play_route(self):
        from adb_pusher import get_connected_device_profile

        responses = [
            MagicMock(
                returncode=0,
                stdout=(
                    "List of devices attached\n"
                    "SERIAL\tdevice product:panther model:Pixel_7 device:panther\n"
                ),
            ),
            MagicMock(returncode=0, stdout="package:/data/app/vending/base.apk\n"),
            MagicMock(returncode=0, stdout="package:/data/app/gms/base.apk\n"),
        ]
        with patch("adb_pusher._run_adb", side_effect=responses):
            profile = get_connected_device_profile()

        assert profile["is_g99"] is False
        assert profile["has_google_play_services"] is True
        assert profile["use_apkcombo_only"] is False


class TestMandatoryGoogleLoginDetection:
    @staticmethod
    def _node(text, *, clickable=True):
        return {
            "text": text,
            "content_desc": "",
            "resource_id": "",
            "enabled": True,
            "clickable": clickable,
            "bounds": "[10,10][300,80]",
        }

    def test_google_sign_in_without_bypass_is_terminal(self):
        from adb_pusher import detect_mandatory_google_login_screen

        nodes = [
            self._node("Hi there,"),
            self._node("Sign in with Google"),
            self._node("Already have an account? Log in"),
        ]
        with patch("adb_pusher.collect_device_ui_nodes", return_value=nodes), \
             patch("adb_pusher.collect_device_ocr_text", return_value="Sign in with Google\nLog in"):
            result = detect_mandatory_google_login_screen()

        assert result["required"] is True
        assert result["code"] == "GOOGLE_LOGIN_REQUIRED"

    @pytest.mark.parametrize("bypass", ["Continue as guest", "Log in as guest", "Login as guest",
                                        "Sign in as guest", "Play as guest", "Log in\n as   guest", "Skip", "稍后"])
    def test_google_sign_in_with_bypass_remains_adaptable(self, bypass):
        from adb_pusher import detect_mandatory_google_login_screen

        nodes = [
            self._node("Sign in with Google"),
            self._node(bypass),
        ]
        with patch("adb_pusher.collect_device_ui_nodes", return_value=nodes):
            result = detect_mandatory_google_login_screen()

        assert result["required"] is False
        assert result["code"] == "GOOGLE_LOGIN_HAS_BYPASS"

    def test_disabled_guest_prevents_blacklist(self):
        from adb_pusher import detect_mandatory_google_login_screen
        guest = self._node("Log in as guest")
        guest.update(enabled=False, bounds="")
        with patch("adb_pusher.collect_device_ui_nodes", return_value=[self._node("Continue with Google"), guest]), \
             patch("adb_pusher.collect_device_ocr_text") as ocr:
            result = detect_mandatory_google_login_screen()
        assert not result["required"]
        assert result["code"] == "GOOGLE_LOGIN_HAS_BYPASS"
        ocr.assert_not_called()

    @pytest.mark.parametrize("visual, code", [
        ("Continue with Google\nLog in as guest", "GOOGLE_LOGIN_HAS_BYPASS"),
        ("", "GOOGLE_LOGIN_UNVERIFIED"),
        ("Welcome to the game", "GOOGLE_LOGIN_UNVERIFIED"),
    ])
    def test_partial_hierarchy_cannot_blacklist_without_visual_confirmation(self, visual, code):
        from adb_pusher import detect_mandatory_google_login_screen
        with patch("adb_pusher.collect_device_ui_nodes", return_value=[self._node("Continue with Google")]), \
             patch("adb_pusher.collect_device_ocr_text", return_value=visual):
            result = detect_mandatory_google_login_screen()
        assert not result["required"]
        assert result["code"] == code

    @pytest.mark.parametrize("label", ["Log in as guest", "Login as guest", "Play as guest",
                                      "Log in\nas   guest", "游客登录"])
    def test_stickerhub_guest_button_is_selected_before_generic_continue(self, label):
        from adb_pusher import dismiss_safe_first_run_dialog
        google = self._node("Continue with Google")
        generic = self._node("Continue")
        guest = self._node(label)
        with patch("adb_pusher._tap_ui_node", return_value=True) as tap:
            result = dismiss_safe_first_run_dialog([google, generic, guest])
        tap.assert_called_once_with(guest)
        assert result["dismissed"]
        assert result["guest_entry"]

    def test_guest_content_description_with_nonempty_text_is_supported(self):
        from adb_pusher import dismiss_safe_first_run_dialog
        guest = self._node("Account")
        guest["content_desc"] = "Log in as guest"
        with patch("adb_pusher._tap_ui_node", return_value=True) as tap:
            result = dismiss_safe_first_run_dialog([guest])
        tap.assert_called_once_with(guest)
        assert result["guest_entry"]

    def test_generic_login_is_not_mistaken_for_google_only_gate(self):
        from adb_pusher import detect_mandatory_google_login_screen

        with patch(
            "adb_pusher.collect_device_ui_nodes",
            return_value=[self._node("Log in"), self._node("Create account")],
        ):
            result = detect_mandatory_google_login_screen()

        assert result["required"] is False

    def test_changed_foreground_cannot_confirm_mandatory_login(self):
        from adb_pusher import detect_mandatory_google_login_screen
        with patch("adb_pusher.collect_device_ui_nodes", return_value=[self._node("Continue with Google")]), \
             patch("adb_pusher.collect_device_ocr_text", return_value="Continue with Google"), \
             patch("foreground_state.read_foreground_sample", side_effect=[
                 {"status": "target_foreground"}, {"status": "other_foreground"}
             ]):
            result = detect_mandatory_google_login_screen("com.meta.inno.sticker")
        assert not result["required"]
        assert result["code"] == "GOOGLE_LOGIN_UNVERIFIED"

    def test_successful_guest_entry_continues_launch_precheck(self):
        from adb_pusher import run_app_launch_precheck
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", return_value=MagicMock(returncode=0, stdout="Events injected: 1", stderr="")), \
             patch("adb_pusher._is_app_process_running", return_value=True), \
             patch("adb_pusher._read_crash_logcat", return_value=""), \
             patch("adb_pusher.dismiss_safe_interrupting_dialog", return_value={"dismissed": True, "guest_entry": True}), \
             patch("adb_pusher.detect_mandatory_google_login_screen") as gate, \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.1, 1.1]):
            result = run_app_launch_precheck("com.meta.inno.sticker", observation_seconds=1, poll_interval_seconds=0)
        assert result["ok"]
        assert result["code"] == "LAUNCH_OK"
        gate.assert_not_called()

    def test_g99_apkcombo_precheck_returns_installable_result(self):
        from adb_pusher import run_apkcombo_only_precheck

        apkcombo = {
            "available": True,
            "code": "APKCOMBO_AVAILABLE",
            "message": "APKCombo 已找到完全一致的包名和可下载版本",
        }
        profile = {
            "connected": True,
            "model": "G99",
            "use_apkcombo_only": True,
        }
        with patch("adb_pusher.inspect_apkcombo_package", return_value=apkcombo):
            result = run_apkcombo_only_precheck(
                "https://play.google.com/store/apps/details?id=com.example.game",
                device_profile=profile,
            )

        assert result["code"] == "APKCOMBO_AVAILABLE"
        assert result["package_name"] == "com.example.game"
        assert result["device_route"] == "g99_apkcombo"
        assert "跳过手机 Google Play" in "；".join(result["evidence"])

    def test_g99_apkcombo_missing_package_is_terminal(self):
        from adb_pusher import run_apkcombo_only_precheck

        apkcombo = {
            "available": False,
            "code": "APKCOMBO_NOT_FOUND",
            "message": "APKCombo 搜索未找到完全一致的包名",
        }
        with patch("adb_pusher.inspect_apkcombo_package", return_value=apkcombo):
            result = run_apkcombo_only_precheck(
                "com.example.missing",
                device_profile={"connected": True, "model": "G99"},
            )

        assert result["code"] == "ALL_NETWORK_NO_PACKAGE"
        assert result["continue_adaptation"] is False


class TestAdbConnectionState:
    def test_distinguishes_unauthorized_device(self):
        from adb_pusher import get_adb_connection_state

        with patch(
            "adb_pusher._run_adb",
            return_value=MagicMock(
                returncode=0,
                stdout="List of devices attached\nABC123\tunauthorized\n",
            ),
        ):
            assert get_adb_connection_state() == "unauthorized"

    def test_prefers_an_online_device_when_other_device_is_offline(self):
        from adb_pusher import get_adb_connection_state

        with patch(
            "adb_pusher._run_adb",
            return_value=MagicMock(
                returncode=0,
                stdout=(
                    "List of devices attached\n"
                    "OLD\toffline\n"
                    "ACTIVE\tdevice\n"
                ),
            ),
        ):
            assert get_adb_connection_state() == "device"

    def test_returns_false_when_adb_not_found(self):
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            from adb_pusher import check_device
            assert check_device() is False


class TestAppBitness:
    def test_reports_running_64_bit_process_and_installed_abi(self):
        from adb_pusher import get_app_bitness

        responses = [
            MagicMock(
                returncode=0,
                stdout="primaryCpuAbi=arm64-v8a\nsecondaryCpuAbi=null\n",
                stderr="",
            ),
            MagicMock(returncode=0, stdout="12345\n", stderr=""),
            MagicMock(
                returncode=0,
                stdout="/system/bin/app_process64\n",
                stderr="",
            ),
        ]
        with patch("adb_pusher._run_adb", side_effect=responses):
            ok, message = get_app_bitness("com.example.game")

        assert ok is True
        assert "64 位运行" in message
        assert "arm64-v8a" in message

    def test_reports_32_bit_installed_app_when_not_running(self):
        from adb_pusher import get_app_bitness

        responses = [
            MagicMock(
                returncode=0,
                stdout="primaryCpuAbi=armeabi-v7a\nsecondaryCpuAbi=null\n",
                stderr="",
            ),
            MagicMock(returncode=1, stdout="", stderr=""),
        ]
        with patch("adb_pusher._run_adb", side_effect=responses):
            ok, message = get_app_bitness("com.example.game")

        assert ok is True
        assert message.startswith("32 位")
        assert "应用未运行" in message

    def test_does_not_guess_when_app_has_no_native_abi_and_is_not_running(self):
        from adb_pusher import get_app_bitness

        responses = [
            MagicMock(
                returncode=0,
                stdout="primaryCpuAbi=null\nsecondaryCpuAbi=null\n",
                stderr="",
            ),
            MagicMock(returncode=1, stdout="", stderr=""),
        ]
        with patch("adb_pusher._run_adb", side_effect=responses):
            ok, message = get_app_bitness("com.example.game")

        assert ok is True
        assert "需启动后确认" in message

class TestGetDeviceList:
    def test_returns_device_ids(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="List of devices attached\nABC123\tdevice\nDEF456\tdevice\n")
            from adb_pusher import get_device_list
            assert get_device_list() == ["ABC123", "DEF456"]

    def test_returns_empty_list_when_no_devices(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="")
            from adb_pusher import get_device_list
            assert get_device_list() == []


class TestStopLogcatStream:
    def test_kills_process_when_terminate_wait_times_out_without_closing_stdout(self):
        from adb_pusher import stop_logcat_stream

        proc = MagicMock()
        proc.stdout = MagicMock()
        proc.wait.side_effect = [
            subprocess.TimeoutExpired("adb logcat", 0.2),
            None,
        ]

        stop_logcat_stream(proc, timeout=0.2)

        proc.terminate.assert_called_once_with()
        proc.stdout.close.assert_not_called()
        proc.wait.assert_any_call(timeout=0.2)
        proc.kill.assert_called_once_with()


class TestPushApk:
    def test_successful_install(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="Success\n")
            from adb_pusher import push_apk
            ok, msg = push_apk("/path/to/app.apk")
            assert ok is True
            assert "成功" in msg

    def test_single_apk_install_uses_install_timeout(self):
        from adb_pusher import APK_INSTALL_TIMEOUT_SECONDS, push_apk

        with patch(
            "adb_pusher._run_adb",
            return_value=MagicMock(returncode=0, stdout="Success", stderr=""),
        ) as run_adb:
            ok, _message = push_apk("/path/to/app.apk")

        assert ok is True
        assert run_adb.call_args.kwargs["timeout"] == APK_INSTALL_TIMEOUT_SECONDS

    def test_single_apk_install_timeout_returns_reconcilable_message(self):
        from adb_pusher import APK_INSTALL_TIMEOUT_SECONDS, push_apk

        with patch(
            "adb_pusher._run_adb",
            side_effect=subprocess.TimeoutExpired("adb install", 90),
        ):
            ok, message = push_apk("/path/to/app.apk")

        assert ok is False
        assert message == f"安装超时：已等待 {APK_INSTALL_TIMEOUT_SECONDS} 秒"

    def test_failed_install(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stderr="INSTALL_FAILED\n")
            from adb_pusher import push_apk
            ok, msg = push_apk("/path/to/app.apk")
            assert ok is False
            assert "失败" in msg

    def test_adb_not_found(self):
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            from adb_pusher import push_apk
            ok, msg = push_apk("/path/to/app.apk")
            assert ok is False
            assert "ADB" in msg

    def test_no_device_connected(self):
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="no devices/emulators found")
            from adb_pusher import push_apk
            ok, msg = push_apk("/path/to/app.apk")
            assert ok is False

    def test_falls_back_to_xapk_when_downloaded_file_contains_apks(self, tmp_path):
        from adb_pusher import push_apk
        import zipfile

        downloaded = tmp_path / "download.apk"
        with zipfile.ZipFile(downloaded, "w") as z:
            z.writestr("base.apk", b"fake apk")

        failed_install = MagicMock(returncode=1, stdout="", stderr="not a valid APK")
        with patch("adb_pusher._run_adb", return_value=failed_install), \
             patch("adb_pusher._install_xapk", return_value=(True, "安装成功")) as mock_install_xapk:
            ok, msg = push_apk(str(downloaded))

        assert ok is True
        assert "成功" in msg
        mock_install_xapk.assert_called_once_with(str(downloaded))

    def test_install_multiple_uses_long_timeout(self, tmp_path):
        from adb_pusher import _install_apks

        apk_paths = [
            tmp_path / "base.apk",
            tmp_path / "config.arm64_v8a.apk",
            tmp_path / "config.en.apk",
            tmp_path / "config.xxhdpi.apk",
        ]
        for path in apk_paths:
            path.write_text("fake apk")

        with patch(
            "adb_pusher._run_adb",
            return_value=MagicMock(returncode=0, stdout="Success", stderr=""),
        ) as mock_run:
            ok, msg = _install_apks([str(path) for path in apk_paths])

        assert ok is True
        assert "4 个 APK" in msg
        mock_run.assert_called_once()
        assert mock_run.call_args.kwargs["timeout"] == 120


class TestInstallAcceptance:
    def test_extracts_package_from_xapk_manifest(self, tmp_path):
        import zipfile
        from adb_pusher import extract_package_name_from_artifact

        artifact = tmp_path / "game.xapk"
        with zipfile.ZipFile(artifact, "w") as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({"package_name": "com.example.game"}),
            )
            archive.writestr("base.apk", b"fake")

        assert extract_package_name_from_artifact(str(artifact)) == "com.example.game"
    def test_verifies_uid_and_launcher(self):
        from adb_pusher import verify_installed_app

        resolved = MagicMock(
            returncode=0,
            stdout="com.example.game/.MainActivity\n",
            stderr="",
        )
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher.get_app_uid", return_value=(True, "10123")), \
             patch("adb_pusher._run_adb", return_value=resolved):
            result = verify_installed_app("com.example.game")

        assert result["ok"] is True
        assert result["uid"] == "10123"
        assert result["launcher"].endswith(".MainActivity")

    def test_verifies_nonstandard_launcher_from_package_resolver_table(self):
        from adb_pusher import verify_installed_app

        unresolved = MagicMock(
            returncode=0,
            stdout="No activity found\n",
            stderr="",
        )
        dumped = MagicMock(
            returncode=0,
            stdout="""
            Activity Resolver Table:
              MIME Typed Actions:
                android.intent.action.MAIN:
                  433c346 com.example.game/com.vendor.feature.LaunchActivity filter edb4a34
                    Action: "android.intent.action.MAIN"
                    Category: "android.intent.category.LAUNCHER"
                    StaticType: "application/paths"
            """,
            stderr="",
        )
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher.get_app_uid", return_value=(True, "10123")), \
             patch("adb_pusher._run_adb", side_effect=[unresolved, dumped]):
            result = verify_installed_app("com.example.game")

        assert result["ok"] is True
        assert result["launcher"] == (
            "com.example.game/com.vendor.feature.LaunchActivity"
        )

    def test_ambiguous_install_is_reconciled_with_phone(self):
        from adb_pusher import push_apk_with_acceptance

        accepted = {
            "ok": True,
            "uid": "10123",
            "launcher": "com.example.game/.MainActivity",
        }
        with patch(
            "adb_pusher.push_apk",
            return_value=(False, "安装超时：已等待 90 秒"),
        ), patch(
            "adb_pusher.wait_for_package_install_confirmation", return_value=True
        ), patch("adb_pusher.verify_installed_app", return_value=accepted):
            ok, message = push_apk_with_acceptance(
                "/tmp/game.xapk",
                expected_package="com.example.game",
            )

        assert ok is True
        assert "手机已确认安装完成" in message
        assert "UID 10123" in message


class TestMaxDebuggerShareParsing:
    def test_uses_first_id_of_each_type_and_preserves_order(self):
        from adb_pusher import parse_max_debugger_ad_units

        text = """
---------- first_inter ----------
Identifier - d247de3c04245cc9
Format     - INTER
---------- second_inter ----------
Identifier - 3343cc667927214f
Format     - INTER
---------- first_reward ----------
Identifier - 49ccb1123804ca51
Format     - REWARDED
---------- second_reward ----------
Identifier - bccf27bfd37e10c9
Format     - REWARDED
"""
        result = parse_max_debugger_ad_units(text)

        assert result["ok"] is True
        assert result["interstitial_id"] == "d247de3c04245cc9"
        assert result["rewarded_id"] == "49ccb1123804ca51"
        assert result["interstitial_ids"] == [
            "d247de3c04245cc9",
            "3343cc667927214f",
        ]
        assert result["rewarded_ids"] == [
            "49ccb1123804ca51",
            "bccf27bfd37e10c9",
        ]

    def test_ignores_banner_units(self):
        from adb_pusher import parse_max_debugger_ad_units

        result = parse_max_debugger_ad_units(
            "Identifier - banner-id\nFormat - BANNER\n"
        )

        assert result["ok"] is False

    def test_install_multiple_timeout_has_short_message(self, tmp_path):
        from adb_pusher import _install_apks

        apk_paths = [tmp_path / "base.apk", tmp_path / "config.en.apk"]
        for path in apk_paths:
            path.write_text("fake apk")

        with patch(
            "adb_pusher._run_adb",
            side_effect=subprocess.TimeoutExpired("adb install-multiple", 90),
        ):
            ok, msg = _install_apks([str(path) for path in apk_paths])

        assert ok is False
        assert "拆分 APK 安装超时" in msg
        assert str(tmp_path) not in msg

    def test_delayed_package_manager_confirmation_recovers_timeout(self):
        from adb_pusher import wait_for_package_install_confirmation

        with patch(
            "adb_pusher.is_package_installed", side_effect=[False, True]
        ), patch("adb_pusher.time.sleep") as mock_sleep:
            installed = wait_for_package_install_confirmation(
                "com.example.delayed",
                timeout_seconds=5,
                poll_interval_seconds=0,
            )

        assert installed is True
        mock_sleep.assert_called_once_with(0)

    def test_max_debugger_ui_dump_timeout_is_a_recoverable_result(self):
        from adb_pusher import capture_max_debugger_ad_units

        progress = []
        with patch(
            "adb_pusher.ensure_share_receiver_installed",
            return_value=(True, "接收器已安装"),
        ), patch(
            "adb_pusher.collect_device_ui_nodes",
            side_effect=subprocess.TimeoutExpired("uiautomator dump", 10),
        ):
            result = capture_max_debugger_ad_units(on_progress=progress.append)

        assert result["ok"] is False
        assert result["code"] == "MAX_DEBUGGER_UI_READ_TIMEOUT"
        assert any("跳过辅助提取" in message for message in progress)


class TestApkDownloadUrl:
    def test_builds_apkcombo_search_url_from_google_play_url(self):
        from adb_pusher import build_apkcombo_search_url

        gp_url = "https://play.google.com/store/apps/details?id=com.Lightneer.BazookaBoy"

        assert build_apkcombo_search_url(gp_url) == (
            "https://apkcombo.com/search/"
            "https:%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3F"
            "id=com.lightneer.bazookaboy"
            "#gsc.tab=0&gsc.q=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2F"
            "details%3Fid%3Dcom.lightneer.bazookaboy&gsc.sort="
        )

    def test_builds_apkcombo_search_url_from_package(self):
        from adb_pusher import build_apkcombo_search_url

        assert build_apkcombo_search_url("com.Example.Game") == (
            "https://apkcombo.com/search/com.example.game"
            "#gsc.tab=0&gsc.q=com.example.game&gsc.sort="
        )

    def test_detects_xapk_url_with_query_and_uppercase_extension(self):
        from adb_pusher import is_apk_download_url

        assert is_apk_download_url("https://cdn.example.com/game.XAPK?token=abc")

    def test_infers_filename_from_url_path(self):
        from adb_pusher import download_artifact_filename

        assert download_artifact_filename(
            "https://cdn.example.com/path/game%20name.XAPK?token=abc"
        ) == "game name.XAPK"


class TestGooglePlayPrecheck:
    def test_ui_dump_retries_once_after_timeout(self):
        from adb_pusher import collect_device_ui_nodes

        xml = '<hierarchy><node text="Continue" bounds="[1,2][3,4]" /></hierarchy>'
        completed = lambda output="": subprocess.CompletedProcess(
            [], 0, output, ""
        )
        with patch(
            "adb_pusher._run_adb",
            side_effect=[
                subprocess.TimeoutExpired("uiautomator dump", 10),
                completed(),
                completed(),
                completed(xml),
                completed(),
            ],
        ) as run_adb, patch("adb_pusher.time.sleep") as sleep:
            nodes = collect_device_ui_nodes()

        assert nodes[0]["text"] == "Continue"
        assert sum(
            call_item.args[0][:3] == ["shell", "uiautomator", "dump"]
            for call_item in run_adb.call_args_list
        ) == 2
        sleep.assert_called_once_with(0.5)

    def test_safe_dialog_ui_timeout_returns_warning_instead_of_raising(self):
        from adb_pusher import dismiss_safe_interrupting_dialog

        with patch(
            "adb_pusher.collect_device_ui_nodes",
            side_effect=subprocess.TimeoutExpired("uiautomator dump", 10),
        ):
            result = dismiss_safe_interrupting_dialog()

        assert result["dismissed"] is False
        assert result["code"] == "UI_READ_FAILED"
        assert "继续自动化" in result["message"]

    def test_apkcombo_search_without_result_or_redirect_remains_unconfirmed(self):
        from adb_pusher import inspect_apkcombo_package

        with patch(
            "adb_pusher._apkcombo_fetch_text",
            return_value=(
                "<title>search</title>",
                "https://apkcombo.com/search/com.example.missing",
            ),
        ):
            result = inspect_apkcombo_package(
                "com.example.missing", attempts=1, retry_interval_seconds=0
            )

        assert result["code"] == "APKCOMBO_CHECK_FAILED"
        assert result["available"] is None

    def test_apkcombo_requires_real_download_variant(self):
        from adb_pusher import inspect_apkcombo_package

        with patch(
            "adb_pusher._apkcombo_fetch_text",
            side_effect=[
                (
                    '<a href="/game/com.example.game/download/apk">Download APK</a>',
                    "https://apkcombo.com/game/com.example.game/",
                ),
                (
                    '<a href="/r2?u=file" class="variant">Download</a>',
                    "https://apkcombo.com/game/com.example.game/download/apk",
                ),
            ],
        ):
            result = inspect_apkcombo_package(
                "com.example.game", attempts=1, retry_interval_seconds=0
            )

        assert result["code"] == "APKCOMBO_AVAILABLE"
        assert result["available"] is True
        assert result["artifact_url"] == "https://apkcombo.com/r2?u=file"

    def test_apkcombo_extracts_current_signed_download_link(self):
        from adb_pusher import inspect_apkcombo_package

        signed_link = (
            "https://apkcombo.com/d?u=signed-value&amp;fp=abc&amp;"
            "package_name=com.example.game"
        )
        with patch(
            "adb_pusher._apkcombo_fetch_text",
            side_effect=[
                (
                    '<a href="/game/com.example.game/download/xapk">Download XAPK</a>',
                    "https://apkcombo.com/game/com.example.game/",
                ),
                (
                    f'<a class="variant" href="{signed_link}">Download</a>',
                    "https://apkcombo.com/game/com.example.game/download/xapk",
                ),
            ],
        ):
            result = inspect_apkcombo_package(
                "com.example.game", attempts=1, retry_interval_seconds=0
            )

        assert result["code"] == "APKCOMBO_AVAILABLE"
        assert result["artifact_url"].startswith("https://apkcombo.com/d?u=")
        assert "&amp;" not in result["artifact_url"]

    def test_apkcombo_auto_install_verifies_target_package(self):
        from adb_pusher import download_and_install_apkcombo

        inspected = {
            "available": True,
            "code": "APKCOMBO_AVAILABLE",
            "artifact_url": "https://apkcombo.com/d?u=signed",
            "download_url": "https://apkcombo.com/game/com.example.game/download/xapk",
        }
        with patch("adb_pusher.is_package_installed", side_effect=[False, True]), \
             patch("adb_pusher.inspect_apkcombo_package", return_value=inspected), \
             patch("adb_pusher.download_and_install", return_value=(True, "安装成功")) as install:
            result = download_and_install_apkcombo("com.example.game")

        assert result["ok"] is True
        assert result["code"] == "APKCOMBO_INSTALLED"
        install.assert_called_once_with(
            inspected["artifact_url"],
            on_progress=install.call_args.kwargs["on_progress"],
            referer=inspected["download_url"],
        )

    def test_apkcombo_auto_install_can_force_reinstall_existing_package(self):
        from adb_pusher import download_and_install_apkcombo

        inspected = {
            "available": True,
            "code": "APKCOMBO_AVAILABLE",
            "artifact_url": "https://apkcombo.com/d?u=signed",
            "download_url": "https://apkcombo.com/game/com.example.game/download/xapk",
        }
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher.inspect_apkcombo_package", return_value=inspected), \
             patch("adb_pusher.download_and_install", return_value=(True, "安装成功")) as install:
            result = download_and_install_apkcombo(
                "com.example.game",
                force_reinstall=True,
            )

        assert result["ok"] is True
        assert result["code"] == "APKCOMBO_INSTALLED"
        install.assert_called_once()

    def test_apkcombo_auto_install_falls_back_to_browser_on_403(self):
        from adb_pusher import download_and_install_apkcombo

        inspected = {
            "available": True,
            "code": "APKCOMBO_AVAILABLE",
            "artifact_url": "https://apkcombo.com/d?u=signed",
            "download_url": "https://apkcombo.com/game/com.example.game/download/xapk",
        }
        with patch("adb_pusher.is_package_installed", side_effect=[False, True]), \
             patch("adb_pusher.inspect_apkcombo_package", return_value=inspected), \
             patch(
                 "adb_pusher.download_and_install",
                 return_value=(False, "下载失败（网络错误）: HTTP Error 403: Forbidden"),
             ), \
             patch(
                 "adb_pusher._download_apkcombo_via_browser",
                 return_value=(True, "Chrome 下载并安装完成"),
             ) as browser_download:
            result = download_and_install_apkcombo("com.example.game")

        assert result["ok"] is True
        assert result["code"] == "APKCOMBO_INSTALLED"
        browser_download.assert_called_once_with(
            inspected["artifact_url"],
            "com.example.game",
            on_progress=None,
        )

    def test_apkcombo_install_timeout_is_reconciled_with_package_manager(self):
        from adb_pusher import download_and_install_apkcombo

        inspected = {
            "available": True,
            "code": "APKCOMBO_AVAILABLE",
            "artifact_url": "https://apkcombo.com/d?u=signed",
            "download_url": "https://apkcombo.com/game/com.example.game/download/xapk",
        }
        progress = []
        with patch(
            "adb_pusher.is_package_installed", side_effect=[False, True]
        ), patch(
            "adb_pusher.inspect_apkcombo_package", return_value=inspected
        ), patch(
            "adb_pusher.download_and_install",
            return_value=(False, "拆分 APK 安装超时：共 3 个 APK"),
        ):
            result = download_and_install_apkcombo(
                "com.example.game",
                on_progress=progress.append,
            )

        assert result["ok"] is True
        assert result["code"] == "APKCOMBO_INSTALLED"
        assert "手机已确认安装完成" in result["message"]
        assert any("最终安装状态" in message for message in progress)

    def test_apkcombo_dynamic_download_not_found_is_unavailable(self):
        from adb_pusher import inspect_apkcombo_package

        dynamic_page = """
            <script>
            var xid = "abc123"
            fetchData("/game/com.example.game/" + xid + "/dl")
            </script>
        """
        with patch(
            "adb_pusher._apkcombo_fetch_text",
            side_effect=[
                (
                    '<a href="/game/com.example.game/download/apk">Download APK</a>',
                    "https://apkcombo.com/game/com.example.game/",
                ),
                (
                    dynamic_page,
                    "https://apkcombo.com/game/com.example.game/download/apk",
                ),
                (
                    "Sorry, the application was not found",
                    "https://apkcombo.com/game/com.example.game/abc123/dl",
                ),
            ],
        ):
            result = inspect_apkcombo_package(
                "com.example.game", attempts=1, retry_interval_seconds=0
            )

        assert result["code"] == "APKCOMBO_NOT_FOUND"
        assert result["available"] is False
        assert "application was not found" in result["message"]

    def test_apkcombo_unavailable_converts_play_restriction_to_all_network_missing(self):
        from adb_pusher import apply_apkcombo_check_to_precheck_result

        with patch(
            "adb_pusher.inspect_apkcombo_package",
            return_value={
                "code": "APKCOMBO_NOT_FOUND",
                "available": False,
                "message": "APKCombo 搜索未找到完全一致的包名",
            },
        ):
            result = apply_apkcombo_check_to_precheck_result({
                "code": "COUNTRY_UNSUPPORTED",
                "title": "所在国家或地区不支持",
                "package_name": "com.example.game",
                "source": "UI 控件",
                "evidence": ["发现地区限制"],
            })

        assert result["code"] == "ALL_NETWORK_NO_PACKAGE"
        assert result["continue_adaptation"] is False
        assert "全网无包" in result["detail"]

    def test_resolves_google_play_url_or_raw_package(self):
        from adb_pusher import resolve_google_play_package

        assert resolve_google_play_package(
            "https://play.google.com/store/apps/details?id=com.example.game"
        ) == "com.example.game"
        assert resolve_google_play_package("com.example.game") == "com.example.game"
        assert resolve_google_play_package("not a package") == ""

    def test_classifies_contains_ads_and_iap_as_continue(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "Contains ads · In-app purchases",
            "Install",
        ])

        assert result["code"] == "HAS_ADS"
        assert result["contains_ads"] is True
        assert result["contains_iap"] is True
        assert result["continue_adaptation"] is True

    def test_classifies_iap_only_as_blacklist(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(["应用内购商品", "安装"])

        assert result["code"] == "IAP_ONLY"
        assert result["continue_adaptation"] is False

    def test_classifies_japanese_package_as_blacklist_before_ads(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(
            [
                "懸賞ウォーク 毎日の歩数でポイントが貯まる",
                "このアプリについて",
                "広告を含む",
                "インストール",
            ],
            "jp.co.barows.kenshowalkprotect",
        )

        assert result["code"] == "JAPANESE_PACKAGE"
        assert result["continue_adaptation"] is False
        assert result["is_japanese_package"] is True
        assert "日文" in result["detail"]

    def test_jp_letters_inside_one_segment_do_not_blacklist(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(
            ["日本語のゲームです", "インストール", "Contains ads"],
            "com.example.jpuzzle",
        )

        assert result["code"] == "HAS_ADS"

    def test_jp_package_without_japanese_page_text_does_not_blacklist(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(
            ["English Game", "Contains ads", "Install"],
            "jp.example.englishgame",
        )

        assert result["code"] == "HAS_ADS"

    def test_classifies_loaded_page_without_labels_as_manual_review(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(["游戏名称", "开发者", "安装"])

        assert result["code"] == "NO_ADS_OR_IAP"
        assert result["page_ready"] is True
        assert result["continue_adaptation"] is True

    def test_does_not_blacklist_before_page_is_known_to_be_loaded(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts(["正在加载..."])

        assert result["code"] == "UNKNOWN"
        assert result["continue_adaptation"] is None

    def test_item_not_found_is_google_no_package_and_stops_workflow(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "Item not found",
            "Contains ads",
        ])

        assert result["code"] == "GOOGLE_NO_PACKAGE"
        assert result["continue_adaptation"] is False
        assert result["item_found"] is False
        assert "Item not found" in result["detail"]

    def test_incompatibility_blocks_download_when_app_contains_ads(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "Contains ads · In-app purchases",
            "Your device isn't compatible with this version.",
        ])

        assert result["code"] == "DEVICE_UNSUPPORTED"
        assert result["continue_adaptation"] is False

    def test_iap_only_has_priority_over_device_incompatibility(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "In-app purchases",
            "Your device isn't compatible with this version.",
        ])

        assert result["code"] == "IAP_ONLY"
        assert result["contains_ads"] is False
        assert result["contains_iap"] is True
        assert result["device_supported"] is False
        assert result["continue_adaptation"] is False

    def test_country_unavailable_without_monetization_stops_download(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "This item isn't available in your country",
        ])

        assert result["code"] == "COUNTRY_UNSUPPORTED"
        assert result["country_supported"] is False
        assert result["continue_adaptation"] is False

    def test_iap_only_has_priority_over_country_unavailable(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "In-app purchases",
            "This item isn't available in your country",
        ])

        assert result["code"] == "IAP_ONLY"
        assert result["country_supported"] is False
        assert result["continue_adaptation"] is False

    def test_device_unavailable_without_monetization_stops_download(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "Your device isn't compatible with this version.",
        ])

        assert result["code"] == "DEVICE_UNSUPPORTED"
        assert result["device_supported"] is False
        assert result["continue_adaptation"] is False

    def test_country_unavailable_is_recognized(self):
        from adb_pusher import classify_google_play_page_texts

        result = classify_google_play_page_texts([
            "Contains ads",
            "This item isn't available in your country",
        ])

        assert result["code"] == "COUNTRY_UNSUPPORTED"

    def test_parses_text_and_content_description_from_ui_xml(self):
        from adb_pusher import parse_uiautomator_texts

        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy><node text="包含广告" content-desc="" />'
            '<node text="" content-desc="安装" /></hierarchy>'
        )

        assert parse_uiautomator_texts(xml) == ["包含广告", "安装"]

    def test_parses_clickable_node_bounds_for_install_button(self):
        from adb_pusher import parse_uiautomator_nodes

        xml = (
            '<hierarchy><node text="Install" content-desc="" '
            'resource-id="com.android.vending:id/0_resource_name_obfuscated" '
            'clickable="true" enabled="true" bounds="[100,300][400,420]" />'
            '</hierarchy>'
        )

        nodes = parse_uiautomator_nodes(xml)
        assert nodes == [{
            "text": "Install",
            "content_desc": "",
            "resource_id": "com.android.vending:id/0_resource_name_obfuscated",
            "clickable": True,
            "enabled": True,
            "bounds": "[100,300][400,420]",
        }]

    def test_dismisses_notification_permission_with_dont_allow(self):
        from adb_pusher import dismiss_notification_permission_dialog

        prompt = {
            "text": "Allow Demo Game to send you notifications?",
            "content_desc": "",
            "enabled": True,
            "bounds": "[50,100][450,200]",
        }
        deny = {
            "text": "Don't allow",
            "content_desc": "",
            "enabled": True,
            "bounds": "[80,300][420,380]",
        }
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=[prompt, deny]
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_notification_permission_dialog()

        assert result["dismissed"] is True
        assert result["code"] == "NOTIFICATION_PERMISSION_DISMISSED"
        mock_tap.assert_called_once_with(deny)

    def test_does_not_deny_an_unrelated_permission_dialog(self):
        from adb_pusher import dismiss_notification_permission_dialog

        camera_prompt = {
            "text": "Allow Demo Game to take pictures and record video?",
            "content_desc": "",
            "enabled": True,
            "bounds": "[50,100][450,200]",
        }
        deny = {
            "text": "Don't allow",
            "content_desc": "",
            "enabled": True,
            "bounds": "[80,300][420,380]",
        }
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=[camera_prompt, deny]
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_notification_permission_dialog()

        assert result["dismissed"] is False
        assert result["code"] == "NO_NOTIFICATION_PERMISSION_DIALOG"
        mock_tap.assert_not_called()

    def test_safe_first_run_accepts_privacy_screen(self):
        from adb_pusher import dismiss_safe_first_run_dialog

        privacy = {
            "text": "Privacy Policy and Terms of Service",
            "content_desc": "",
            "enabled": True,
            "bounds": "[20,100][450,200]",
        }
        accept = {
            "text": "I agree",
            "content_desc": "",
            "enabled": True,
            "bounds": "[80,300][420,380]",
        }
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=[privacy, accept]
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_safe_first_run_dialog()

        assert result["dismissed"] is True
        assert result["code"] == "SAFE_FIRST_RUN_DIALOG_DISMISSED"
        mock_tap.assert_called_once_with(accept)

    def test_safe_first_run_never_touches_subscription_screen(self):
        from adb_pusher import dismiss_safe_first_run_dialog

        nodes = [
            {
                "text": "Start your subscription",
                "content_desc": "",
                "enabled": True,
                "bounds": "[20,100][450,200]",
            },
            {
                "text": "Continue",
                "content_desc": "",
                "enabled": True,
                "bounds": "[80,300][420,380]",
            },
        ]
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=nodes
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_safe_first_run_dialog()

        assert result["dismissed"] is False
        assert result["code"] == "SENSITIVE_DIALOG_SKIPPED"
        mock_tap.assert_not_called()

    def test_safe_first_run_does_not_click_generic_ad_skip_without_context(self):
        from adb_pusher import dismiss_safe_first_run_dialog

        nodes = [
            {
                "text": "Rewarded video",
                "content_desc": "",
                "enabled": True,
                "bounds": "[20,100][450,200]",
            },
            {
                "text": "Skip",
                "content_desc": "",
                "enabled": True,
                "bounds": "[350,20][450,80]",
            },
        ]
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=nodes
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_safe_first_run_dialog()

        assert result["dismissed"] is False
        assert result["code"] == "NO_SAFE_FIRST_RUN_DIALOG"
        mock_tap.assert_not_called()

    def test_safe_first_run_selects_english_before_continue(self):
        from adb_pusher import dismiss_safe_first_run_dialog

        language = {
            "text": "Select language",
            "content_desc": "",
            "enabled": True,
            "bounds": "[20,100][450,200]",
        }
        english = {
            "text": "English",
            "content_desc": "",
            "enabled": True,
            "bounds": "[80,220][420,280]",
        }
        with patch(
            "adb_pusher.collect_device_ui_nodes", return_value=[language, english]
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = dismiss_safe_first_run_dialog()

        assert result["code"] == "FIRST_RUN_LANGUAGE_SELECTED"
        mock_tap.assert_called_once_with(english)

    def test_auto_install_clicks_install_and_waits_for_package(self):
        from adb_pusher import install_google_play_app

        install_node = {
            "text": "Install",
            "content_desc": "",
            "enabled": True,
            "bounds": "[100,300][400,420]",
        }
        with patch(
            "adb_pusher.is_package_installed",
            side_effect=[False, False, True],
        ), patch(
            "adb_pusher.collect_device_ui_nodes",
            return_value=[install_node],
        ), patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = install_google_play_app(
                "com.example.game",
                timeout_seconds=10,
                poll_interval_seconds=0,
            )

        assert result["ok"] is True
        assert result["code"] == "INSTALLED"
        mock_tap.assert_called_once_with(install_node)

    def test_auto_install_stops_on_country_restriction_without_ads_label(self):
        from adb_pusher import install_google_play_app

        country_node = {
            "text": "This item isn't available in your country.",
            "content_desc": "",
            "enabled": True,
            "bounds": "[20,300][900,420]",
        }
        with patch(
            "adb_pusher.is_package_installed", return_value=False
        ), patch(
            "adb_pusher.collect_device_ui_nodes", return_value=[country_node]
        ), patch("adb_pusher._tap_ui_node") as mock_tap:
            result = install_google_play_app(
                "com.gpshopper.moneygram",
                timeout_seconds=1,
                poll_interval_seconds=0,
            )

        assert result["ok"] is False
        assert result["code"] == "COUNTRY_UNSUPPORTED"
        mock_tap.assert_not_called()

    def test_auto_install_stops_when_google_requests_verification(self):
        from adb_pusher import install_google_play_app

        auth_node = {
            "text": "Verify it's you",
            "content_desc": "",
            "enabled": True,
            "bounds": "[10,10][100,100]",
        }
        with patch("adb_pusher.is_package_installed", return_value=False), \
             patch("adb_pusher.collect_device_ui_nodes", return_value=[auth_node]):
            result = install_google_play_app(
                "com.example.game",
                timeout_seconds=10,
                poll_interval_seconds=0,
            )

        assert result["ok"] is False
        assert result["code"] == "AUTH_REQUIRED"

    def test_auto_install_can_return_immediately_after_starting_download(self):
        from adb_pusher import install_google_play_app

        install_node = {
            "text": "Install",
            "content_desc": "",
            "enabled": True,
            "bounds": "[100,300][400,420]",
        }
        with patch("adb_pusher.is_package_installed", return_value=False), \
             patch("adb_pusher.collect_device_ui_nodes", return_value=[install_node]), \
             patch("adb_pusher._tap_ui_node", return_value=True) as mock_tap:
            result = install_google_play_app(
                "com.example.largegame",
                timeout_seconds=10,
                poll_interval_seconds=0,
                return_after_start=True,
            )

        assert result["ok"] is None
        assert result["code"] == "DOWNLOAD_STARTED"
        mock_tap.assert_called_once_with(install_node)


class TestAppLaunchPrecheck:
    def test_launch_falls_back_to_explicit_activity_when_monkey_cannot_resolve(self):
        from adb_pusher import launch_app_with_fallback

        monkey_failed = MagicMock(
            returncode=0,
            stdout="** No activities found to run, monkey aborted.",
            stderr="",
        )
        unresolved = MagicMock(
            returncode=0,
            stdout="No activity found\n",
            stderr="",
        )
        dumped = MagicMock(
            returncode=0,
            stdout="""
            Activity Resolver Table:
              Non-Data Actions:
                android.intent.action.MAIN:
                  c32a05d com.example.game/com.vendor.Launch filter 358cdd2
                    Action: "android.intent.action.MAIN"
                    Category: "android.intent.category.LAUNCHER"
            """,
            stderr="",
        )
        explicit_started = MagicMock(
            returncode=0,
            stdout="Status: ok\nActivity: com.example.game/com.vendor.Launch\n",
            stderr="",
        )
        with patch(
            "adb_pusher._run_adb",
            side_effect=[monkey_failed, unresolved, dumped, explicit_started],
        ) as mock_run:
            result = launch_app_with_fallback("com.example.game")

        assert result["ok"] is True
        assert result["method"] == "explicit_activity"
        assert result["component"] == "com.example.game/com.vendor.Launch"
        assert mock_run.call_args_list[-1] == call(
            [
                "shell", "am", "start", "-W", "-n",
                "com.example.game/com.vendor.Launch",
            ],
            timeout=20,
        )

    def test_extracts_java_crash_for_target_package(self):
        from adb_pusher import extract_package_crash_evidence

        log_text = """
        E AndroidRuntime: FATAL EXCEPTION: main
        E AndroidRuntime: Process: com.example.game, PID: 1234
        E AndroidRuntime: java.lang.RuntimeException: startup failed
        E AndroidRuntime: Caused by: java.lang.IllegalStateException
        """

        result = extract_package_crash_evidence(log_text, "com.example.game")

        assert result["crashed"] is True
        assert result["crash_type"] == "JAVA_CRASH"
        assert "com.example.game" in result["summary"]

    def test_classifies_historical_missing_appsflyer_class_rule(self):
        from adb_pusher import extract_package_crash_evidence

        log_text = """
        E AndroidRuntime: FATAL EXCEPTION: Thread-51
        E AndroidRuntime: Process: com.sohi.rainbowarrow.gp, PID: 27445
        E AndroidRuntime: java.lang.NoClassDefFoundError: Failed resolution of: Lcom/appsflyer/exception_manager/ExceptionManager;
        E AndroidRuntime: Caused by: java.lang.ClassNotFoundException: com.appsflyer.exception_manager.ExceptionManager
        """

        result = extract_package_crash_evidence(
            log_text, "com.sohi.rainbowarrow.gp"
        )

        assert result["crashed"] is True
        assert result["rule_id"] == "JAVA_MISSING_CLASS"
        assert result["reason_code"] == "MISSING_RUNTIME_CLASS"
        assert result["missing_class"] == "com.appsflyer.exception_manager.ExceptionManager"
        assert "缺少运行时类" in result["root_cause"]

    def test_task_removal_is_not_classified_as_crash(self):
        from adb_pusher import extract_package_crash_evidence

        log_text = """
        I/wm_set_resumed_activity: com.android.launcher3/.QuickstepLauncher
        I/wm_destroy_activity: com.example.game/.MainActivity,finish-imm:remove-task
        I/wm_task_removed: com.example.game/.MainActivity
        """

        result = extract_package_crash_evidence(log_text, "com.example.game")

        assert result["crashed"] is False
        assert result["rule_id"] == "TASK_REMOVED"
        assert result["exit_reason"] == "TASK_REMOVED"

    def test_ignores_crash_from_another_package(self):
        from adb_pusher import extract_package_crash_evidence

        log_text = """
        E AndroidRuntime: FATAL EXCEPTION: main
        E AndroidRuntime: Process: com.other.game, PID: 1234
        """

        result = extract_package_crash_evidence(log_text, "com.example.game")

        assert result["crashed"] is False

    def test_launch_check_reports_normal_and_force_stops_after_observation(self):
        from adb_pusher import run_app_launch_precheck

        command_result = MagicMock(returncode=0, stdout="Events injected: 1", stderr="")
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", return_value=command_result) as mock_run, \
             patch("adb_pusher._is_app_process_running", return_value=True), \
             patch("adb_pusher._read_crash_logcat", return_value=""), \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.2, 1.2]):
            result = run_app_launch_precheck(
                "com.example.game",
                observation_seconds=1,
                poll_interval_seconds=0,
            )

        assert result["ok"] is True
        assert result["code"] == "LAUNCH_OK"
        assert mock_run.call_args_list[-1] == call(
            ["shell", "am", "force-stop", "com.example.game"], timeout=8
        )

    def test_launch_check_reports_confirmed_crash(self):
        from adb_pusher import run_app_launch_precheck

        command_result = MagicMock(returncode=0, stdout="Events injected: 1", stderr="")
        crash_log = """
        1793850000.600 4321 4321 E AndroidRuntime: FATAL EXCEPTION: main
        1793850000.600 4321 4321 E AndroidRuntime: Process: com.example.game, PID: 4321
        """
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", side_effect=lambda args, **kw:
                   MagicMock(returncode=0, stdout='1793850000.500', stderr='')
                   if 'date' in args else command_result), \
             patch("adb_pusher.time.time", return_value=1793850000.5), \
             patch(
                 "adb_pusher._is_app_process_running",
                 side_effect=[True, False, False],
             ), \
             patch("adb_pusher._read_crash_logcat", return_value=crash_log), \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.1, 0.2, 0.3]):
            result = run_app_launch_precheck(
                "com.example.game",
                observation_seconds=10,
                poll_interval_seconds=0,
            )

        assert result["ok"] is False
        assert result["code"] == "APP_CRASHED"
        assert result["message"] == "包体闪退，暂不适配"

    def test_launch_precheck_detects_stable_mandatory_google_login(self):
        from adb_pusher import run_app_launch_precheck

        command_result = MagicMock(returncode=0, stdout="Events injected: 1", stderr="")
        login_gate = {
            "required": True,
            "code": "GOOGLE_LOGIN_REQUIRED",
            "message": "应用只能通过 Google 登录进入，未发现游客入口",
            "evidence": "sign in with google",
        }
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", return_value=command_result), \
             patch("adb_pusher._is_app_process_running", return_value=True), \
             patch(
                 "adb_pusher.dismiss_safe_interrupting_dialog",
                 return_value={"dismissed": False},
             ), \
             patch(
                 "adb_pusher.detect_mandatory_google_login_screen",
                 return_value=login_gate,
             ) as detect, \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.1, 0.2]):
            result = run_app_launch_precheck(
                "com.google.login.game",
                observation_seconds=20,
                poll_interval_seconds=0,
            )

        assert detect.call_count == 2
        assert result["ok"] is False
        assert result["code"] == "GOOGLE_LOGIN_REVIEW"
        assert result["summary"] == "sign in with google"

    def test_launch_precheck_unentered_optional_login_requires_review_without_blacklist(self):
        from adb_pusher import run_app_launch_precheck

        command_result = MagicMock(returncode=0, stdout="Events injected: 1", stderr="")
        optional_login = {
            "required": False,
            "code": "GOOGLE_LOGIN_HAS_BYPASS",
            "message": "页面提供免登录入口",
        }
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", return_value=command_result), \
             patch("adb_pusher._is_app_process_running", return_value=True), \
             patch(
                 "adb_pusher.dismiss_safe_interrupting_dialog",
                 return_value={"dismissed": False},
             ), \
             patch(
                 "adb_pusher.detect_mandatory_google_login_screen",
                 return_value=optional_login,
             ), \
             patch("adb_pusher._read_crash_logcat", return_value=""), \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.1, 1.1]):
            result = run_app_launch_precheck(
                "com.optional.login.game",
                observation_seconds=1,
                poll_interval_seconds=0,
            )

        assert result["ok"] is False
        assert result["code"] == "LOGIN_ENTRY_REVIEW"

    def test_launch_precheck_continues_when_ui_dump_times_out(self):
        from adb_pusher import run_app_launch_precheck

        command_result = MagicMock(returncode=0, stdout="Events injected: 1", stderr="")
        progress = []
        with patch("adb_pusher.is_package_installed", return_value=True), \
             patch("adb_pusher._run_adb", return_value=command_result), \
             patch("adb_pusher._is_app_process_running", return_value=True), \
             patch(
                 "adb_pusher.dismiss_safe_interrupting_dialog",
                 return_value={
                     "dismissed": False,
                     "code": "UI_READ_FAILED",
                     "message": "UI 层级读取超时，继续自动化",
                 },
             ) as dismiss, \
             patch("adb_pusher.detect_mandatory_google_login_screen") as login, \
             patch("adb_pusher._read_crash_logcat", return_value=""), \
             patch("adb_pusher.time.monotonic", side_effect=[0, 0.1, 0.2, 1.1]):
            result = run_app_launch_precheck(
                "com.ui.timeout.game",
                observation_seconds=1,
                poll_interval_seconds=0,
                on_progress=progress.append,
            )

        assert result["ok"] is True
        assert result["code"] == "LAUNCH_OK"
        dismiss.assert_called_once_with()
        login.assert_not_called()
        assert any("UI 层级读取超时" in message for message in progress)


class TestPackageRuntimeMonitor:
    def test_parses_focused_anr_package(self):
        from adb_pusher import parse_focused_anr_package

        text = (
            "mCurrentFocus=Window{123 u0 Application Not Responding: "
            "co.vybs.app}\n"
        )

        assert parse_focused_anr_package(text) == "co.vybs.app"

    def test_automation_keeps_selecting_wait_for_repeated_anr(self):
        from adb_pusher import PackageRuntimeMonitor

        action = {
            "dismissed": True,
            "code": "ANR_WAIT_SELECTED",
            "message": "已点击等待",
        }
        with patch(
            "adb_pusher.get_focused_anr_package",
            return_value="com.example.game",
        ), patch(
            "adb_pusher.dismiss_anr_wait_dialog",
            return_value=action,
        ) as dismiss, patch(
            "adb_pusher.time.monotonic",
            side_effect=[0, 6, 12, 18],
        ):
            monitor = PackageRuntimeMonitor(
                "com.example.game",
                auto_recover_anr=True,
                anr_repeat_threshold=2,
            )
            results = [monitor.poll(), monitor.poll(), monitor.poll()]

        assert all(result["ok"] for result in results)
        assert all(result["code"] == "APP_ANR_RECOVERY_WAIT" for result in results)
        assert dismiss.call_count == 3

    def test_process_lookup_accepts_package_child_process(self):
        from adb_pusher import _is_app_process_running

        with patch(
            "adb_pusher._run_adb",
            side_effect=[
                MagicMock(returncode=1, stdout=""),
                MagicMock(
                    returncode=0,
                    stdout=(
                        "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n"
                        "u0_a1 123 1 0 0 0 0 S com.example.game:worker\n"
                    ),
                ),
            ],
        ):
            assert _is_app_process_running("com.example.game") is True

    def test_process_lookup_accepts_resumed_package_activity(self):
        from adb_pusher import _is_app_process_running

        with patch(
            "adb_pusher._run_adb",
            side_effect=[
                MagicMock(returncode=1, stdout=""),
                MagicMock(returncode=0, stdout="USER PID NAME\n"),
                MagicMock(
                    returncode=0,
                    stdout=(
                        "mResumedActivity: ActivityRecord{abc "
                        "com.example.game/.MainActivity}\n"
                    ),
                    stderr="",
                ),
            ],
        ):
            assert _is_app_process_running("com.example.game") is True

    def test_default_startup_grace_is_25_seconds(self):
        from adb_pusher import PackageRuntimeMonitor

        monitor = PackageRuntimeMonitor("com.example.game")

        assert monitor.startup_grace_seconds == 25

    def test_reports_explicit_delayed_crash_immediately(self):
        from adb_pusher import PackageRuntimeMonitor

        crash_log = """
        1793850000.600 1234 1234 E AndroidRuntime: FATAL EXCEPTION: main
        1793850000.600 1234 1234 E AndroidRuntime: Process: com.example.game, PID: 1234
        """
        with patch("adb_pusher._is_app_process_running", return_value=False), \
             patch("adb_pusher.PackageRuntimeMonitor._poll_anr", return_value=None), \
             patch("adb_pusher.time.time", return_value=1793850000.5), \
             patch("adb_pusher._run_adb", return_value=MagicMock(
                 returncode=0, stdout='1793850000.500', stderr='')), \
             patch("adb_pusher._read_crash_logcat", return_value=crash_log):
            result = PackageRuntimeMonitor("com.example.game").poll()

        assert result["ok"] is False
        assert result["code"] == "APP_CRASHED"
        assert "自动化检测过程中闪退" in result["message"]

    def test_keeps_target_specific_zygotehole_class_miss_as_warning(self):
        from adb_pusher import PackageRuntimeMonitor

        line = (
            "W [ZG:W]: Caused by: java.lang.ClassNotFoundException: Didn't find "
            'class "com.unity3d.mediation.impression.LevelPlayImpressionDataListener" '
            "on path: /data/user/0/com.example.game/files/zygotehole"
        )
        monitor = PackageRuntimeMonitor("com.example.game")

        result = monitor.observe_log_line(line)

        assert result is None
        assert len(monitor.injection_warnings) == 1
        assert "LevelPlayImpressionDataListener" in monitor.injection_warnings[0]

    def test_pairip_license_class_miss_does_not_terminate_replay(self):
        from adb_pusher import PackageRuntimeMonitor

        line = (
            "E Hook: Caused by: java.lang.ClassNotFoundException: Didn't find "
            'class "com.pairip.licensecheck.LicenseClient" on path: '
            "DexPathList[/data/user/0/com.example.game/files/zygotehole]"
        )
        monitor = PackageRuntimeMonitor("com.example.game")

        assert monitor.observe_log_line(line) is None
        assert "LicenseClient" in monitor.injection_warnings[0]

    def test_requires_two_missing_polls_for_unexplained_exit(self):
        from adb_pusher import PackageRuntimeMonitor

        with patch(
            "adb_pusher._is_app_process_running",
            side_effect=[True, False, False],
        ), \
             patch("adb_pusher._read_crash_logcat", return_value=""):
            monitor = PackageRuntimeMonitor(
                "com.example.game", startup_grace_seconds=0
            )
            running = monitor.poll()
            first = monitor.poll()
            second = monitor.poll()

        assert running["code"] == "APP_RUNNING"
        assert first["ok"] is True
        assert second["ok"] is False
        assert second["code"] == "APP_EXITED_DURING_AUTOMATION"

    def test_startup_pid_delay_is_not_reported_as_crash(self):
        from adb_pusher import PackageRuntimeMonitor

        with patch("adb_pusher._is_app_process_running", return_value=False), \
             patch("adb_pusher._read_crash_logcat", return_value=""), \
             patch("adb_pusher.time.monotonic", side_effect=[0, 5, 10]):
            monitor = PackageRuntimeMonitor(
                "com.example.game", startup_grace_seconds=10
            )
            starting = monitor.poll()
            not_started = monitor.poll()

        assert starting["ok"] is True
        assert starting["code"] == "APP_STARTING"
        assert not_started["ok"] is False
        assert not_started["code"] == "APP_LAUNCH_NOT_CONFIRMED"
        assert "闪退" not in not_started["message"]

    def test_precheck_requires_two_matching_reads_before_blacklist(self):
        from adb_pusher import run_google_play_precheck

        with patch("adb_pusher.check_device", return_value=True), \
             patch(
                 "adb_pusher.open_google_play_page",
                 return_value=(True, "已打开", "com.example.game"),
             ), \
             patch(
                 "adb_pusher.collect_device_ui_texts",
                 side_effect=[["应用内购", "安装"], ["应用内购", "安装"]],
             ), \
             patch("adb_pusher.collect_device_ocr_text", return_value=""):
            result = run_google_play_precheck(
                "com.example.game",
                attempts=2,
                interval_seconds=0,
            )

        assert result["code"] == "IAP_ONLY"

    def test_single_no_ads_read_is_manual_review_not_blacklist(self):
        from adb_pusher import run_google_play_precheck

        with patch("adb_pusher.check_device", return_value=True), \
             patch(
                 "adb_pusher.open_google_play_page",
                 return_value=(True, "已打开", "com.example.game"),
             ), \
             patch("adb_pusher.collect_device_ui_texts", return_value=["安装"]), \
             patch("adb_pusher.collect_device_ocr_text", return_value=""):
            result = run_google_play_precheck(
                "com.example.game",
                attempts=1,
                interval_seconds=0,
            )

        assert result["code"] == "NO_ADS_OR_IAP"
        assert result["continue_adaptation"] is True


class TestAdbCommandBuilders:
    def test_clear_app_cache_stops_app_and_clears_data(self):
        from adb_pusher import clear_app_cache

        force_stop = MagicMock(returncode=0, stdout="", stderr="")
        clear_cache = MagicMock(returncode=0, stdout="Success\n", stderr="")
        with patch(
            "adb_pusher._run_adb",
            side_effect=[force_stop, clear_cache],
        ) as mock_run:
            ok, msg = clear_app_cache("com.example.app")

        assert ok is True
        assert msg == "应用数据清除成功（含缓存，应用已停止）"
        assert mock_run.call_args_list == [
            call(["shell", "am", "force-stop", "com.example.app"], timeout=5),
            call(
                ["shell", "pm", "clear", "com.example.app"],
                timeout=8,
            ),
        ]

    def test_build_clear_cache_cmd_stops_app_and_clears_data(self):
        from adb_pusher import build_clear_cache_cmd

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"):
            cmd = build_clear_cache_cmd("com.example.app")

        assert cmd == [
            "sh",
            "-c",
            (
                "/usr/bin/adb shell am force-stop com.example.app && "
                "/usr/bin/adb shell pm clear com.example.app"
            ),
        ]

    def test_packages_to_uninstall_keeps_whitelisted_packages(self):
        from adb_pusher import packages_to_uninstall

        assert packages_to_uninstall(
            ["com.keep", "com.remove", "com.other"],
            ["com.keep", "com.other"],
        ) == ["com.remove"]

    def test_uninstall_third_party_package_reports_success(self):
        from adb_pusher import uninstall_third_party_package

        result = MagicMock(returncode=0, stdout="Success\n", stderr="")
        with patch("adb_pusher._run_adb", return_value=result) as mock_run:
            ok, message = uninstall_third_party_package("com.example.app")

        assert ok is True
        assert message == "卸载成功"
        mock_run.assert_called_once_with(
            ["shell", "pm", "uninstall", "com.example.app"],
            timeout=30,
        )

    def test_uninstall_third_party_package_rejects_invalid_name(self):
        from adb_pusher import uninstall_third_party_package

        with patch("adb_pusher._run_adb") as mock_run:
            ok, message = uninstall_third_party_package("bad package")

        assert ok is False
        assert message == "无效的应用包名"
        mock_run.assert_not_called()

    @pytest.mark.parametrize(
        "message",
        [
            "cmd: Failure calling service package: Broken pipe (32)",
            "cmd: Can't find service: package",
            "卸载超时",
            "error: device offline",
        ],
    )
    def test_package_manager_fatal_errors_stop_bulk_cleanup(self, message):
        from adb_pusher import is_package_manager_fatal_error

        assert is_package_manager_fatal_error(message) is True

    def test_regular_package_failure_is_not_a_system_fatal_error(self):
        from adb_pusher import is_package_manager_fatal_error

        assert is_package_manager_fatal_error(
            "Failure [DELETE_FAILED_DEVICE_POLICY_MANAGER]"
        ) is False

    def test_package_manager_health_check_uses_lightweight_service_lookup(self):
        from adb_pusher import check_package_manager_ready

        result = MagicMock(
            returncode=0,
            stdout="Service package: found\n",
            stderr="",
        )
        with patch("adb_pusher._run_adb", return_value=result) as mock_run:
            ready, message = check_package_manager_ready()

        assert ready is True
        assert message == "Package Manager 正常"
        mock_run.assert_called_once_with(
            ["shell", "service", "check", "package"],
            timeout=5,
        )

    def test_build_bulk_uninstall_cmd_filters_invalid_package_names(self):
        from adb_pusher import build_bulk_uninstall_cmd

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"):
            cmd = build_bulk_uninstall_cmd(["com.good.app", "bad name", "org.ok"])

        assert cmd[:4] == ["/usr/bin/adb", "shell", "sh", "-c"]
        assert "pm uninstall com.good.app" in cmd[4]
        assert "pm uninstall org.ok" in cmd[4]
        assert "bad name" not in cmd[4]

    def test_build_fix_zygotehole_permissions_cmd(self):
        from adb_pusher import build_fix_zygotehole_permissions_cmd

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"):
            assert build_fix_zygotehole_permissions_cmd() == [
                "/usr/bin/adb",
                "shell",
                (
                    "chmod 777 /data/local/tmp/zygotehole/config.json; "
                    "chmod 444 /data/local/tmp/zygotehole/zygotehole.apk; "
                    "chmod 777 /data/local/tmp/zygotehole; "
                    "chown root:root /data/local/tmp/zygotehole/zygotehole.apk"
                ),
            ]

    def test_build_zygote_build_cmd_repairs_permissions_after_build(self):
        from adb_pusher import build_zygote_build_cmd

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"):
            cmd = build_zygote_build_cmd("/tmp/work dir")

        assert cmd[0:2] == ["sh", "-c"]
        assert "sh '/tmp/work dir/zygote_build.sh'" in cmd[2]
        assert "&& /usr/bin/adb shell" in cmd[2]
        assert "chmod 444 /data/local/tmp/zygotehole/zygotehole.apk" in cmd[2]
        assert "chown root:root /data/local/tmp/zygotehole/zygotehole.apk" in cmd[2]


class TestCancelZygoteholeInjection:
    def test_remove_package_preserves_other_entries_and_top_level_fields(self):
        from adb_pusher import remove_package_from_zygotehole_config

        original = {
            "version": 3,
            "data": [
                {"packageName": "com.current.game", "appId": "current"},
                {"packageName": "com.other.game", "appId": "other"},
            ],
        }

        updated, removed_count = remove_package_from_zygotehole_config(
            original,
            "com.current.game",
        )

        assert removed_count == 1
        assert updated == {
            "version": 3,
            "data": [{"packageName": "com.other.game", "appId": "other"}],
        }
        assert len(original["data"]) == 2

    def test_cancel_updates_device_config_then_force_stops_package(self):
        from adb_pusher import cancel_zygotehole_injection

        current = json.dumps({
            "data": [
                {"packageName": "com.current.game", "appId": "current"},
                {"packageName": "com.other.game", "appId": "other"},
            ]
        })
        read_result = MagicMock(returncode=0, stdout=current, stderr="")
        pushed_config = {}

        call_count = 0

        def fake_run(args, timeout=8):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return read_result
            if args[:1] == ["push"]:
                with open(args[1], "r", encoding="utf-8") as config_file:
                    pushed_config.update(json.load(config_file))
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("adb_pusher._run_adb", side_effect=fake_run) as mock_run:
            ok, msg = cancel_zygotehole_injection("com.current.game")

        assert ok is True
        assert "保留其他配置 1 条" in msg
        assert pushed_config["data"] == [
            {"packageName": "com.other.game", "appId": "other"}
        ]
        assert mock_run.call_args_list[-1] == call(
            ["shell", "am", "force-stop", "com.current.game"],
            timeout=8,
        )

    def test_cancel_does_not_write_when_package_is_absent(self):
        from adb_pusher import cancel_zygotehole_injection

        read_result = MagicMock(
            returncode=0,
            stdout=json.dumps({"data": [{"packageName": "com.other.game"}]}),
            stderr="",
        )
        with patch("adb_pusher._run_adb", return_value=read_result) as mock_run:
            ok, msg = cancel_zygotehole_injection("com.current.game")

        assert ok is False
        assert "没有找到" in msg
        mock_run.assert_called_once()


class TestNormalizeActionDelays:
    def test_raises_first_delay_to_15s_and_others_to_configured_minimum(self):
        from adb_pusher import normalize_action_delays

        script = {
            "ActivityA": [
                {"delay": 1000, "type": "click"},
                {"delay": 3999, "type": "click"},
                {"delay": 4500, "type": "click"},
            ],
            "ActivityB": [
                {"delay": 300, "type": "click"},
            ],
        }

        normalized, stats = normalize_action_delays(script, min_delay_ms=6000)

        assert [item["delay"] for item in normalized["ActivityA"]] == [
            15000,
            6000,
            6000,
        ]
        assert normalized["ActivityB"][0]["delay"] == 6000
        assert stats["delay_count"] == 4
        assert stats["updated_count"] == 4
        assert stats["first_delay_ms"] == 15000
        assert stats["min_delay_ms"] == 6000
        assert script["ActivityA"][0]["delay"] == 1000

    def test_keeps_existing_delays_when_already_above_minimums(self):
        from adb_pusher import normalize_action_delays

        script = {"ActivityA": [{"delay": 18383}, {"delay": 5427}]}

        normalized, stats = normalize_action_delays(script)

        assert [item["delay"] for item in normalized["ActivityA"]] == [18383, 5427]
        assert stats["updated_count"] == 0

    def test_normalizes_pasted_fragment_without_opening_brace(self):
        from adb_pusher import normalize_action_script_text

        text, stats = normalize_action_script_text(
            '"ActivityA": [{"delay": 500}], "ActivityB": [{"delay": 900}]}',
            min_delay_ms=7000,
        )

        assert '"delay": 15000' in text
        assert '"delay": 7000' in text
        assert stats["delay_count"] == 2


class TestBuildBackendUrl:
    @pytest.mark.parametrize(
        ("verdict", "platform"),
        [
            ("MAX聚合", "max"),
            ("IronSource聚合", "iron_source"),
            ("AdMob聚合", "admob"),
            ("TopOn聚合", "topon"),
            ("Fyber聚合", "fyber"),
            ("LevelPlay聚合", "level_play"),
            ("AnyThink聚合", "topon"),
            ("Digital Turbine聚合", "fyber"),
        ],
    )
    def test_supported_platform_values_match_backend_options(self, verdict, platform):
        from urllib.parse import parse_qs

        from adb_pusher import build_backend_url

        url = build_backend_url({"最终判断": verdict}, "com.demo.game")
        assert parse_qs(url.split("?", 1)[1])["aggr_platform"] == [platform]

    def test_uses_hash_route_and_maps_fields(self):
        from urllib.parse import parse_qs

        from adb_pusher import build_backend_url

        url = build_backend_url(
            {
                "最终判断": "AppLovin Max",
                "归因平台": "AppsFlyer",
                "插屏聚合id": "inter_123",
                "激励视频聚合id": "reward_456",
                "初始Activity": "com.demo.MainActivity",
                "SDK列表": [
                    {"名称": "AppLovin", "key": "sdk-key-xxx"},
                ],
            },
            "com.demo.game",
        )

        prefix = "https://adaptation.example.test/#/CpAdaptManage/CpAdapt?"
        assert url.startswith(prefix)

        params = parse_qs(url.removeprefix(prefix))
        assert params["change"] == ["1"]
        assert params["package_name"] == ["com.demo.game"]
        assert params["aggr_platform"] == ["max"]
        assert params["attribution_platform"] == ["AppsFlyer"]
        assert params["aggr_chaping_id"] == ["inter_123"]
        assert params["aggr_jilishipin_id"] == ["reward_456"]
        assert params["activity_main_page"] == ["com.demo.MainActivity"]
        assert params["manual_applovin_sdk_key"] == ["sdk-key-xxx"]

    def test_backend_url_includes_af_key(self):
        from urllib.parse import parse_qs

        from adb_pusher import build_backend_url

        url = build_backend_url(
            {"af_key": "af-key-123"},
            "com.demo.game",
        )

        prefix = "https://adaptation.example.test/#/CpAdaptManage/CpAdapt?"
        params = parse_qs(url.removeprefix(prefix))
        assert params["af_key"] == ["af-key-123"]

    def test_tradplus_backend_url_uses_normal_platform_and_ad_units(self):
        from urllib.parse import parse_qs
        from adb_pusher import build_backend_url
        url = build_backend_url({
            "最终判断": "TradPlus聚合（自动化检测确认）",
            "归因平台": "Adjust", "插屏聚合id": "tradplus-inter",
            "激励视频聚合id": "tradplus-reward",
            "初始Activity": "com.demo.MainActivity",
        }, "com.demo.tradplus")
        params = parse_qs(url.split("?", 1)[1])
        assert params["aggr_platform"] == ["tradplus"]
        assert params["aggr_chaping_id"] == ["tradplus-inter"]
        assert params["aggr_jilishipin_id"] == ["tradplus-reward"]

    def test_backend_url_uses_appsflyer_sdk_key_as_af_key(self):
        from urllib.parse import parse_qs

        from adb_pusher import build_backend_url

        url = build_backend_url(
            {
                "SDK列表": [
                    {"名称": "Appsflyer", "key": "appsflyer-key-123"},
                ],
            },
            "com.demo.game",
        )

        prefix = "https://adaptation.example.test/#/CpAdaptManage/CpAdapt?"
        params = parse_qs(url.removeprefix(prefix))
        assert params["af_key"] == ["appsflyer-key-123"]

    def test_backend_url_uses_first_ad_unit_id_only(self):
        from urllib.parse import parse_qs

        from adb_pusher import build_backend_url

        url = build_backend_url(
            {
                "插屏聚合id": "first_inter, second_inter, third_inter",
                "激励视频聚合id": "first_reward, second_reward",
            },
            "com.demo.game",
        )

        prefix = "https://adaptation.example.test/#/CpAdaptManage/CpAdapt?"
        params = parse_qs(url.removeprefix(prefix))
        assert params["aggr_chaping_id"] == ["first_inter"]
        assert params["aggr_jilishipin_id"] == ["first_reward"]

    def test_backend_url_omits_detector_placeholder_values(self):
        from urllib.parse import parse_qs, urlsplit

        from adb_pusher import build_backend_url

        url = build_backend_url(
            {
                "最终判断": "MAX聚合（自动化检测确认）",
                "归因平台": "未找到",
                "初始Activity": "未提取到",
                "插屏聚合id": "inter-1",
                "激励视频聚合id": "未知",
                "af_key": "N/A",
                "SDK列表": [
                    {"名称": "AppLovin", "key": "未找到"},
                    {"名称": "Appsflyer", "key": "null"},
                ],
            },
            "com.demo.game",
        )

        params = parse_qs(urlsplit(url.replace("/#/", "/?")).query)
        assert params["package_name"] == ["com.demo.game"]
        assert params["aggr_platform"] == ["max"]
        assert params["aggr_chaping_id"] == ["inter-1"]
        assert "attribution_platform" not in params
        assert "activity_main_page" not in params
        assert "aggr_jilishipin_id" not in params
        assert "manual_applovin_sdk_key" not in params
        assert "af_key" not in params


class TestExtractUidFromDumpsys:
    def test_extracts_user_id(self):
        from adb_pusher import extract_uid_from_dumpsys

        output = """
Packages:
  Package [com.demo.game] (abc):
    userId=10234
"""

        assert extract_uid_from_dumpsys(output, "com.demo.game") == "10234"

    def test_extracts_app_id(self):
        from adb_pusher import extract_uid_from_dumpsys

        output = """
Packages:
  Package [mahjong.solitaire.puzzle.game] (d1ca149):
    appId=10275
    pkg=Package{2c856e9 mahjong.solitaire.puzzle.game}
"""

        assert extract_uid_from_dumpsys(
            output,
            "mahjong.solitaire.puzzle.game",
        ) == "10275"


class TestParseFillUrl:
    def test_parses_web_query_fill_fields(self):
        from adb_pusher import parse_fill_url

        data = parse_fill_url(
            "https://lxclin.github.io/apk-tool-web/"
            "?package_name=com.demo.game&appid=app-123"
            "&google_download_url=https%3A%2F%2Fplay.google.com%2Fstore%2Fapps%2Fdetails%3Fid%3Dcom.demo.game"
        )

        assert data == {
            "package_name": "com.demo.game",
            "appId": "app-123",
            "gpUrl": "https://play.google.com/store/apps/details?id=com.demo.game",
        }

    def test_parses_hash_route_query(self):
        from adb_pusher import parse_fill_url

        data = parse_fill_url(
            "https://adaptation.example.test/#/CpAdaptManage/CpAdapt"
            "?change=1&package_name=com.demo.game&aggr_platform=admob"
        )

        assert data == {"package_name": "com.demo.game"}

    def test_parses_google_play_package_id(self):
        from adb_pusher import parse_fill_url

        url = "https://play.google.com/store/apps/details?id=com.demo.game"

        assert parse_fill_url(url) == {
            "package_name": "com.demo.game",
            "gpUrl": url,
        }


class TestExtractGooglePlayPackage:
    def test_extracts_package_from_google_play_url(self):
        from adb_pusher import extract_google_play_package

        assert extract_google_play_package(
            "https://play.google.com/store/apps/details?id=com.demo.game&hl=en"
        ) == "com.demo.game"

    def test_ignores_non_google_play_url(self):
        from adb_pusher import extract_google_play_package

        assert extract_google_play_package("https://example.com/?id=com.demo.game") == ""


class TestExtractAfKey:
    def test_extracts_af_key_label(self):
        from adb_pusher import extract_af_key_from_content

        assert extract_af_key_from_content("af_key: 3F4A8Ct5TV8mYprgtEZhFF") == (
            "3F4A8Ct5TV8mYprgtEZhFF"
        )

    def test_extracts_appsflyer_sdk_key_label(self):
        from adb_pusher import extract_af_key_from_content

        assert extract_af_key_from_content("Appsflyer SDK Key: 3F4A8Ct5TV8mYprgtEZhFF") == (
            "3F4A8Ct5TV8mYprgtEZhFF"
        )


class TestParseAutodetectorFields:
    def test_prefers_active_admob_over_initialized_max_without_ad_units(self):
        from urllib.parse import parse_qs, urlparse

        from adb_pusher import build_backend_url, parse_autodetector_fields

        rewarded = "ca-app-pub-6149202861008113/2723389305"
        interstitial = "ca-app-pub-6149202861008113/7263756772"
        fields = parse_autodetector_fields([
            "09-30 11:48:20 I ZGSDK.AutoDetector: 最终判断: MAX聚合（强关系证据确认）",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AppLovin:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   SDK Key: max-key",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AdMob:",
            f"09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: [{rewarded}]",
            f"09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [{interstitial}]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 额外信息: {AppLovinPreferencesMaxRuntimeEvidence=false}",
            f"09-30 11:48:21 W Ads     : Empty activity context at preloading: {rewarded}",
            f"09-30 11:48:22 W Ads     : Empty activity context at preloading: {interstitial}",
        ])

        assert fields["最终判断"] == "AdMob聚合（运行期广告请求确认）"
        assert fields["_raw_aggregation_verdict"].startswith("MAX聚合")
        assert fields["激励视频聚合id"] == rewarded
        assert fields["插屏聚合id"] == interstitial
        url = build_backend_url(fields, "com.merge.horse")
        params = parse_qs(urlparse(url).fragment.split("?", 1)[1])
        assert params["aggr_platform"] == ["admob"]
        assert params["aggr_jilishipin_id"] == [rewarded]
        assert params["aggr_chaping_id"] == [interstitial]

    def test_keeps_max_when_admob_ids_have_no_runtime_request(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-30 11:48:20 I ZGSDK.AutoDetector: 最终判断: MAX聚合",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AppLovin:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AdMob:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: [ca-app-pub-0000000000000001/0000000002]",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [ca-app-pub-0000000000000001/0000000003]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 额外信息: {AppLovinPreferencesMaxRuntimeEvidence=false}",
        ])

        assert fields["最终判断"] == "MAX聚合"
        assert "_aggregation_platform_corrected" not in fields

    def test_corrects_max_when_only_one_admob_unit_is_actively_loaded(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-30 11:48:20 I ZGSDK.AutoDetector: 最终判断: MAX聚合",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AppLovin:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AdMob:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [ca-app-pub-0000000000000001/0000000003]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 额外信息: {AppLovinPreferencesMaxRuntimeEvidence=false}",
            "09-30 11:48:21 W Ads     : Empty activity context at preloading: ca-app-pub-0000000000000001/0000000003",
        ])

        assert fields["最终判断"] == "AdMob聚合（运行期广告请求确认）"
        assert fields["激励视频聚合id"] == ""
        assert fields["插屏聚合id"] == "ca-app-pub-0000000000000001/0000000003"

    def test_keeps_max_when_its_ad_unit_is_present(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-30 11:48:20 I ZGSDK.AutoDetector: 最终判断: MAX聚合",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AppLovin:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [0123456789abcdef]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AdMob:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: [ca-app-pub-0000000000000001/0000000002]",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [ca-app-pub-0000000000000001/0000000003]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 额外信息: {AppLovinPreferencesMaxRuntimeEvidence=false}",
            "09-30 11:48:21 W Ads     : Empty activity context at preloading: ca-app-pub-0000000000000001/0000000003",
        ])

        assert fields["最终判断"] == "MAX聚合"
        assert fields["插屏聚合id"] == "0123456789abcdef"

    def test_keeps_max_when_its_runtime_lifecycle_is_observed(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-30 11:48:20 I ZGSDK.AutoDetector: 最终判断: MAX聚合",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AppLovin:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: 未找到",
            "09-30 11:48:20 I ZGSDK.AutoDetector: AdMob:",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   激励视频聚合id: [ca-app-pub-0000000000000001/0000000002]",
            "09-30 11:48:20 I ZGSDK.AutoDetector:   插屏聚合id: [ca-app-pub-0000000000000001/0000000003]",
            "09-30 11:48:20 I ZGSDK.AutoDetector: 额外信息: {AppLovinPreferencesMaxRuntimeEvidence=false}",
            "09-30 11:48:21 W Ads     : Empty activity context at preloading: ca-app-pub-0000000000000001/0000000003",
            '09-30 11:48:22 D ZGSDK.mediationEvent: {"platform":"MAX","status":"load_start"}',
        ])

        assert fields["最终判断"] == "MAX聚合"
        assert "_aggregation_platform_corrected" not in fields

    def test_af_key_is_displayed_as_appsflyer_sdk_key(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "06-25 16:17:22.910 I ZGSDK.AutoDetector: af_key: EngPP6V7VKqrHykVBFGczi",
        ])

        assert fields["af_key"] == "EngPP6V7VKqrHykVBFGczi"
        assert {"名称": "Appsflyer", "key": "EngPP6V7VKqrHykVBFGczi"} in fields["SDK列表"]

    def test_uses_ids_for_detected_max_platform(self):
        from adb_pusher import parse_autodetector_fields

        lines = [
            "06-16 17:35:06.846 I ZGSDK.AutoDetector: 最终判断: max聚合（自动化检测确认）",
            "06-16 17:35:06.856 I ZGSDK.AutoDetector: AppLovin: ",
            "06-16 17:35:06.856 I ZGSDK.AutoDetector:   SDK Key: max-key",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector:   激励视频聚合id: [b5a21c21da9780f9]",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector:   插屏聚合id: [caa8fdbbdf51c161]",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector: IronSource: ",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector:   SDK Key: iron-key",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector:   激励视频聚合id: [wmnzcfb4fv7uxvba]",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector:   插屏聚合id: [u22erde2tomtjipg]",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector: LevelPlay: ",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector:   SDK Key: level-key",
            "06-16 17:35:06.860 I ZGSDK.AutoDetector:   激励视频聚合id: [level-reward]",
            "06-16 17:35:06.861 I ZGSDK.AutoDetector:   插屏聚合id: [level-inter]",
        ]

        fields = parse_autodetector_fields(lines)

        assert fields["最终判断"] == "max聚合（自动化检测确认）"
        assert fields["激励视频聚合id"] == "b5a21c21da9780f9"
        assert fields["插屏聚合id"] == "caa8fdbbdf51c161"

    def test_uses_ids_for_detected_ironsource_platform(self):
        from adb_pusher import parse_autodetector_fields

        lines = [
            "06-16 17:35:06.846 I ZGSDK.AutoDetector: 最终判断: IronSource聚合",
            "06-16 17:35:06.856 I ZGSDK.AutoDetector: AppLovin: ",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector:   激励视频聚合id: [max-reward]",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector:   插屏聚合id: [max-inter]",
            "06-16 17:35:06.857 I ZGSDK.AutoDetector: IronSource: ",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector:   激励视频聚合id: [iron-reward]",
            "06-16 17:35:06.858 I ZGSDK.AutoDetector:   插屏聚合id: [iron-inter]",
        ]

        fields = parse_autodetector_fields(lines)

        assert fields["激励视频聚合id"] == "iron-reward"
        assert fields["插屏聚合id"] == "iron-inter"

    def test_uses_ids_for_detected_tradplus_platform(self):
        from adb_pusher import parse_autodetector_fields

        lines = [
            "08-26 10:00:00 I ZGSDK.AutoDetector: 最终判断: TradPlus聚合（自动化检测确认）",
            "08-26 10:00:00 I ZGSDK.AutoDetector: AppLovin:",
            "08-26 10:00:00 I ZGSDK.AutoDetector:   激励视频聚合id: [max-reward]",
            "08-26 10:00:00 I ZGSDK.AutoDetector:   插屏聚合id: [max-inter]",
            "08-26 10:00:00 I ZGSDK.AutoDetector: TradPlus:",
            "08-26 10:00:00 I ZGSDK.AutoDetector:   激励视频聚合id: [tp-reward]",
            "08-26 10:00:00 I ZGSDK.AutoDetector:   插屏聚合id: [tp-inter]",
        ]

        fields = parse_autodetector_fields(lines)

        assert fields["最终判断"].startswith("TradPlus聚合")
        assert fields["激励视频聚合id"] == "tp-reward"
        assert fields["插屏聚合id"] == "tp-inter"

    def test_recovers_admob_interstitial_id_from_runtime_activity_correlation(self):
        from adb_pusher import parse_autodetector_fields

        lines = [
            "09-21 12:10:05.497 E YouDrama: [AdmobInterstitialAdProvider] onAdFailedToPreload",
            "09-21 12:10:39.253 I ZGSDK.AutoDetector: 最终判断: admob聚合（自动化检测确认）",
            "09-21 12:10:40.000 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-21 12:10:49.923 E ZGSDK.actMonitor: onActivityCreated:com.google.android.libraries.ads.mobile.sdk.common.AdActivity@46a9ae8",
            "09-21 12:10:53.752 E FA: Call to endAdUnitExposure for unknown ad unit id: ca-app-pub-6289051987561348/2495281954",
        ]

        fields = parse_autodetector_fields(lines)

        assert fields["激励视频聚合id"] == ""
        assert fields["插屏聚合id"] == "ca-app-pub-6289051987561348/2495281954"
        assert fields["广告ID识别来源"] == "admob_runtime_log_correlation"
        assert fields["广告ID识别置信度"] == "中高"
        assert fields["AdMob运行时候选ID"] == [
            "ca-app-pub-6289051987561348/2495281954"
        ]
        assert "endAdUnitExposure" in fields["完整日志"]

    def test_keeps_ambiguous_admob_runtime_ids_as_candidates_only(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: admob聚合",
            "09-21 12:00:00 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-21 12:00:01 E Host: [AdmobInterstitialAdProvider] preload",
            "09-21 12:00:02 E Host: [AdmobRewardedAdProvider] preload",
            "09-21 12:00:03 E Host: onActivityCreated:com.google.android.gms.ads.AdActivity@1",
            "09-21 12:00:04 E FA: endAdUnitExposure unknown ad unit id: ca-app-pub-0000000000000001/0000000002",
        ])

        assert fields["激励视频聚合id"] == ""
        assert fields["插屏聚合id"] == ""
        assert fields["AdMob运行时候选ID"] == ["ca-app-pub-0000000000000001/0000000002"]
        assert fields["AdMob运行时候选ID详情"] == [{
            "id": "ca-app-pub-0000000000000001/0000000002",
            "type": "",
            "confidence": "待验证",
            "reason": "发现运行期广告位 ID，但类型关联证据不足",
        }]

    def test_does_not_scan_runtime_ids_when_attribution_is_missing(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: admob聚合",
            "09-21 12:00:01 E Host: [AdmobInterstitialAdProvider] preload",
            "09-21 12:00:02 E Host: onActivityCreated:com.google.android.gms.ads.AdActivity@1",
            "09-21 12:00:03 E FA: endAdUnitExposure unknown ad unit id: ca-app-pub-0000000000000001/0000000002",
        ])

        assert fields["插屏聚合id"] == ""
        assert "AdMob运行时候选ID" not in fields
        assert "_runtime_ad_id_scan_applied" not in fields

    def test_scans_for_max_but_does_not_ingest_admob_only_evidence(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: max聚合",
            "09-21 12:00:00 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-21 12:00:01 E Host: [AdmobInterstitialAdProvider] preload",
            "09-21 12:00:02 E Host: onActivityCreated:com.google.android.gms.ads.AdActivity@1",
            "09-21 12:00:03 E FA: endAdUnitExposure unknown ad unit id: ca-app-pub-0000000000000001/0000000002",
        ])

        assert fields["插屏聚合id"] == ""
        assert "AdMob运行时候选ID" not in fields
        assert fields["_runtime_ad_id_scan_applied"] is True
        assert fields["_runtime_ad_id_scan_platform"] == "max"

    def test_does_not_scan_when_only_one_id_is_missing(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: admob聚合",
            "09-21 12:00:00 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-21 12:00:00 I ZGSDK.AutoDetector: AdMob:",
            "09-21 12:00:00 I ZGSDK.AutoDetector:   插屏聚合id: [known-id]",
            "09-21 12:00:01 E Host: [AdmobRewardedAdProvider] preload",
            "09-21 12:00:02 E Host: onActivityCreated:com.google.android.gms.ads.AdActivity@1",
            "09-21 12:00:03 E FA: endAdUnitExposure unknown ad unit id: ca-app-pub-0000000000000001/0000000002",
        ])

        assert fields["插屏聚合id"] == "known-id"
        assert fields["激励视频聚合id"] == ""
        assert "运行时候选广告ID" not in fields
        assert "_runtime_ad_id_scan_applied" not in fields

    def test_recovers_max_id_from_explicit_platform_type_and_ad_unit_fields(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: AppLovin MAX聚合",
            "09-21 12:00:00 I ZGSDK.AutoDetector: 归因平台: Adjust",
            '09-21 12:00:03 I ZGSDK.mediationEvent: {"platform":"MAX",'
            '"adUnitId":"0123456789abcdef","adType":"INTERSTITIAL",'
            '"status":"load_success"}',
        ])

        assert fields["插屏聚合id"] == "0123456789abcdef"
        assert fields["激励视频聚合id"] == ""
        assert fields["广告ID识别来源"] == "max_runtime_log_explicit"
        assert fields["广告ID识别置信度"] == "高"
        assert fields["运行时候选广告ID"] == ["0123456789abcdef"]

    def test_does_not_scan_appsflyer_case_until_af_key_is_available(self):
        from adb_pusher import parse_autodetector_fields

        fields = parse_autodetector_fields([
            "09-21 12:00:00 I ZGSDK.AutoDetector: 最终判断: MAX聚合",
            "09-21 12:00:00 I ZGSDK.AutoDetector: 归因平台: AppsFlyer",
            "09-21 12:00:03 I AppLovin MAX adUnitId=0123456789abcdef adType=INTERSTITIAL",
        ])

        assert fields["插屏聚合id"] == ""
        assert "运行时候选广告ID" not in fields
        assert "_runtime_ad_id_scan_applied" not in fields


class TestExtractLogcatFields:
    def test_decodes_logcat_with_replacement_for_invalid_bytes(self):
        from adb_pusher import extract_logcat_fields

        def fake_run(cmd, **kwargs):
            if cmd[-2:] == ["logcat", "-d"] and kwargs.get("errors") != "replace":
                raise UnicodeDecodeError("utf-8", b"\xc0", 0, 1, "invalid start byte")
            return MagicMock(
                returncode=0,
                stdout=(
                    "07-01 18:58:58.314 I ZGSDK.AutoDetector: "
                    "最终判断: max聚合（自动化检测确认）\n"
                ),
                stderr="",
            )

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch("adb_pusher.subprocess.run", side_effect=fake_run):
            fields = extract_logcat_fields()

        assert fields["ok"] is True
        assert fields["最终判断"] == "max聚合（自动化检测确认）"

    def test_forwards_autodetector_adb_lines_to_automation_log(self):
        from adb_pusher import extract_logcat_fields

        output = (
            "I OtherTag: ignore me\n"
            "I ZGSDK.AutoDetector: 最终判断: max聚合\n"
        )
        received = []
        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch(
                 "adb_pusher.subprocess.run",
                 return_value=MagicMock(returncode=0, stdout=output, stderr=""),
             ):
            extract_logcat_fields(on_line=received.append)

        assert received == ["I ZGSDK.AutoDetector: 最终判断: max聚合"]

    def test_forwards_admob_runtime_id_evidence_to_automation_log(self):
        from adb_pusher import extract_logcat_fields

        evidence = (
            "09-21 12:10:53.752 E FA: endAdUnitExposure unknown ad unit id: "
            "ca-app-pub-6289051987561348/2495281954"
        )
        output = "\n".join([
            "09-21 12:10:39.253 I ZGSDK.AutoDetector: 最终判断: admob聚合",
            "09-21 12:10:40.000 I ZGSDK.AutoDetector: 归因平台: Adjust",
            "09-21 12:10:48.000 E Host: [AdmobInterstitialAdProvider] preload",
            "09-21 12:10:49.923 E Host: onActivityCreated:com.google.android.gms.ads.AdActivity@1",
            evidence,
        ])
        received = []
        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch(
                 "adb_pusher.subprocess.run",
                 return_value=MagicMock(returncode=0, stdout=output, stderr=""),
             ):
            extract_logcat_fields(on_line=received.append)

        assert evidence in received

    def test_does_not_forward_runtime_evidence_when_base_fields_are_incomplete(self):
        from adb_pusher import extract_logcat_fields

        evidence = (
            "09-21 12:10:53.752 E FA: endAdUnitExposure unknown ad unit id: "
            "ca-app-pub-6289051987561348/2495281954"
        )
        received = []
        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch(
                 "adb_pusher.subprocess.run",
                 return_value=MagicMock(returncode=0, stdout=evidence, stderr=""),
             ):
            extract_logcat_fields(on_line=received.append)

        assert received == []

    def test_retries_one_online_logcat_timeout_then_recovers(self):
        from adb_pusher import extract_logcat_fields

        recovered = MagicMock(
            returncode=0,
            stdout="I ZGSDK.AutoDetector: 最终判断: IronSource聚合\n",
            stderr="",
        )
        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch("adb_pusher.get_adb_connection_state", return_value="device"), \
             patch(
                 "adb_pusher.subprocess.run",
                 side_effect=[
                     subprocess.TimeoutExpired("adb logcat", 1),
                     recovered,
                 ],
             ):
            fields = extract_logcat_fields(
                attempts=2, timeout_seconds=1, retry_delay_seconds=0
            )

        assert fields["ok"] is True
        assert fields["最终判断"] == "IronSource聚合"
        assert fields["_logcat_attempts"] == 2

    def test_persistent_online_timeout_is_marked_transient_not_empty_detection(self):
        from adb_pusher import extract_logcat_fields

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch("adb_pusher.get_adb_connection_state", return_value="device"), \
             patch(
                 "adb_pusher.subprocess.run",
                 side_effect=subprocess.TimeoutExpired("adb logcat", 1),
             ):
            fields = extract_logcat_fields(
                attempts=2, timeout_seconds=1, retry_delay_seconds=0
            )

        assert fields["ok"] is False
        assert fields["_runtime_code"] == "LOGCAT_READ_TIMEOUT"
        assert fields["_adb_state"] == "device"
        assert fields["_transient"] is True
        assert "设备在线" in fields["error"]

    def test_unauthorized_device_is_reported_without_empty_parameter_misclassification(self):
        from adb_pusher import extract_logcat_fields

        with patch("adb_pusher.get_adb_path", return_value="/usr/bin/adb"), \
             patch("adb_pusher.get_adb_connection_state", return_value="unauthorized"), \
             patch(
                 "adb_pusher.subprocess.run",
                 side_effect=subprocess.TimeoutExpired("adb logcat", 1),
             ):
            fields = extract_logcat_fields(
                attempts=2, timeout_seconds=1, retry_delay_seconds=0
            )

        assert fields["ok"] is False
        assert fields["_runtime_code"] == "ADB_UNAUTHORIZED"
        assert fields["_transient"] is False
        assert fields["_logcat_attempts"] == 1


class TestRunStreamProcessCleanup:
    """run_stream 的 on_line 回调抛异常时，子进程必须被回收。"""

    def _run_with_raising_callback(self, cmd):
        import threading
        import time as _time

        from adb_pusher import run_stream

        procs = []
        produced_line = threading.Event()
        done = threading.Event()
        results = {}

        def on_proc(proc):
            procs.append(proc)

        def on_line(line):
            produced_line.set()
            raise RuntimeError("回调故意抛异常")

        def on_done(rc):
            results["rc"] = rc
            done.set()

        run_stream(cmd, on_line, on_done, on_proc=on_proc)

        assert produced_line.wait(10), "命令未产生任何输出"
        assert done.wait(10), "on_done 未被调用"
        return procs[0]

    def test_process_is_killed_when_on_line_raises(self):
        # 先输出一行再挂 30 秒，保证 on_line 被调用且进程仍在运行
        proc = self._run_with_raising_callback(
            ["sh", "-c", "echo line1; sleep 30"]
        )

        # 回调抛异常后进程必须被杀掉，不能残留 30 秒
        import time as _time

        deadline = _time.monotonic() + 5
        while _time.monotonic() < deadline and proc.poll() is None:
            _time.sleep(0.05)
        assert proc.poll() is not None, "子进程未被回收，发生泄漏"

    def test_on_done_still_fires_when_command_not_found(self):
        # 命令不存在时线程必须正常走完 on_done，不能因回调抛异常而丢失
        import threading

        from adb_pusher import run_stream

        done = threading.Event()
        return_codes = []

        def on_line(line):
            raise RuntimeError("回调故意抛异常")

        def on_done(rc):
            return_codes.append(rc)
            done.set()

        run_stream(["apk_tool_no_such_cmd_xyz"], on_line, on_done)

        assert done.wait(10), "on_done 未被调用"
        assert return_codes == [-1]


class TestManifestAttributionFallback:
    def test_selects_base_apk_from_split_package_paths(self):
        from adb_pusher import parse_pm_package_paths, select_base_apk_path

        output = (
            "package:/data/app/~~token/com.example/base.apk\n"
            "package:/data/app/~~token/com.example/split_config.arm64_v8a.apk\n"
            "package:/data/app/~~token/com.example/split_config.en.apk\n"
        )

        paths = parse_pm_package_paths(output)

        assert len(paths) == 3
        assert select_base_apk_path(paths).endswith("/base.apk")

    def test_detects_known_attribution_sdks_without_android_false_positive(self):
        from adb_pusher import detect_manifest_attribution_platforms

        manifest = """
        A: android:name="com.google.android.gms.permission.AD_ID"
        A: android:name="android.permission.ACCESS_ADSERVICES_ATTRIBUTION"
        A: android:name="com.appsflyer.SingleInstallBroadcastReceiver"
        A: android:name="com.adjust.sdk.AdjustReferrerReceiver"
        A: android:name="io.appmetrica.analytics.push.provider.FirebasePushServiceControllerProvider"
        """

        result = detect_manifest_attribution_platforms(manifest)

        assert result["platforms"] == ["AppsFlyer", "Adjust", "AppMetrica"]
        assert not any("Firebase" in item for item in result["platforms"])

    def test_empty_manifest_is_unknown_instead_of_guessing(self):
        from adb_pusher import detect_manifest_attribution_platforms

        result = detect_manifest_attribution_platforms(
            'A: android:name="com.google.firebase.provider.FirebaseInitProvider"'
        )

        assert result == {"platforms": [], "evidence": []}


def test_tradplus_fullwidth_app_id_and_sdk_version_are_preserved():
    from adb_pusher import parse_autodetector_fields
    text = """最终判断: TradPlus聚合（日志与配置综合分析确认）
初始页面Activity: com.demo.EntryLaunchPage
归因平台: Adjust
IronSource:
  激励视频聚合id: video
  插屏聚合id: inter
TradPlus:
  SDK版本：16.3.0.1
  APP ID：8A52FE0EF90E9109088F111CE218EC11
  激励视频聚合id: 未找到
  插屏聚合id: 未找到"""
    fields = parse_autodetector_fields(["10-13 10:10:02.248 4233 4265 I [ZG:I] : ZGSDK.AutoDetector: " + line for line in text.splitlines()])
    assert fields["TradPlus APP ID"] == "8A52FE0EF90E9109088F111CE218EC11"
    assert fields["TradPlus SDK版本"] == "16.3.0.1"
    assert fields["SDK列表"][-1]["app_id"] == fields["TradPlus APP ID"]
    assert fields["激励视频聚合id"] == fields["插屏聚合id"] == ""


def test_tradplus_runtime_ids_require_platform_and_ad_type_evidence():
    from adb_pusher import parse_autodetector_fields
    prefix = ["ZGSDK.AutoDetector: 最终判断: TradPlus聚合", "ZGSDK.AutoDetector: 归因平台: Adjust", "ZGSDK.AutoDetector: TradPlus:"]
    unrelated = ["AppLovin: interstitial adUnitId=max-other", "TradPlus: adUnitId=untyped"]
    fields = parse_autodetector_fields(prefix + unrelated)
    assert fields["插屏聚合id"] == fields["激励视频聚合id"] == ""
    fields = parse_autodetector_fields(prefix + unrelated + ["TradPlus: interstitial adUnitId=tp-inter", "TradPlus: rewarded adUnitId=tp-reward"])
    assert fields["插屏聚合id"] == "tp-inter"
    assert fields["激励视频聚合id"] == "tp-reward"
