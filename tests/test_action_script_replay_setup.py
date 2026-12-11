import json
from unittest.mock import Mock

import pytest

from action_script_replay_setup import prepare_action_script_replay


def test_replay_setup_preserves_other_config_and_pins_device(tmp_path, monkeypatch):
    monkeypatch.setattr("adb_pusher.get_adb_path", lambda: "/tools/adb")
    monkeypatch.setattr("action_script_replay_setup.get_adb_path", lambda: "/tools/adb")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"data": [{"other": 1}, {"packageName": "com.other.app"}]}))
    (tmp_path / "zygote_build.sh").touch()
    steps = []
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if len(calls) == 1:
            return "serial-one"
        if len(calls) == 2:
            return "package:/data/app/base.apk"
        if len(calls) == 4:
            assert json.loads(path.read_text())["data"][0] == {"other": 1}
            return "Success"
        if cmd[1] == "push":
            assert steps[-2] == "4/6 读取并校验配置"
            assert json.loads(path.read_text())["data"][0]["taskUUID"] == "test_snow"
        return ""

    prepare_action_script_replay("com.example.app", "id", str(path), str(tmp_path),
                                 run=run, progress=steps.append)
    assert [step.split()[0] for step in steps] == [f"{i}/6" for i in range(1, 7)]
    assert calls[2][0][-3:] == ["am", "force-stop", "com.example.app"]
    assert "pm clear com.example.app" in calls[3][0][-1]
    assert calls[4][0][1:3] == ["push", str(path)]
    assert "sh -e" in calls[5][0][-1] and "zygote_build.sh" in calls[5][0][-1]
    assert all(options["env"]["ANDROID_SERIAL"] == "serial-one" for _, options in calls[2:])
    assert json.loads(path.read_text())["data"] == [
        {"other": 1, "packageName": "com.example.app", "appId": "id", "taskUUID": "test_snow"},
        {"packageName": "com.other.app"},
    ]


def test_replay_setup_stops_if_clear_is_not_confirmed(tmp_path, monkeypatch):
    monkeypatch.setattr("adb_pusher.get_adb_path", lambda: "/tools/adb")
    monkeypatch.setattr("action_script_replay_setup.get_adb_path", lambda: "/tools/adb")
    path = tmp_path / "config.json"
    original = '{"data":[{"taskUUID":"rec_window_test_snow"}]}'
    path.write_text(original)
    (tmp_path / "zygote_build.sh").touch()
    run = Mock(side_effect=["serial-one", "package:/data/app/base.apk", "", "Failed"])
    with pytest.raises(RuntimeError, match="2/6 清除应用数据并停止失败"):
        prepare_action_script_replay("com.example.app", "id", str(path), str(tmp_path),
                                     run=run, progress=Mock())
    assert run.call_count == 4
    assert path.read_text() == original


@pytest.fixture
def script_app():
    from gui import APKToolApp

    app = object.__new__(APKToolApp)
    app.action_script_text = Mock()
    app.following_action_delay_var = Mock()
    app.following_action_delay_var.get.return_value = "5"
    app.action_script_status = Mock()
    app.status_label = Mock()
    app.task_uuid_var = Mock()
    app.task_uuid_var.get.return_value = "rec_window_test_snow"
    app._start_action_script_replay_setup = Mock()
    app.root = Mock()
    return app


@pytest.mark.parametrize(("uuid", "script", "starts"), [
    ("rec_window_test_snow", '[{"delay":1}]', True),
    ("test_snow", '[{"delay":1}]', False),
    ("rec_window_test_snow", "{", False),
])
def test_adjust_delay_triggers_preparation_only_after_valid_recording(script_app, uuid, script, starts):
    app = script_app
    app.action_script_text.get.return_value = script
    app.task_uuid_var.get.return_value = uuid
    app._on_normalize_action_delays()
    assert app._start_action_script_replay_setup.called is starts
    if script != "{":
        assert json.loads(app.action_script_text.insert.call_args.args[1]) == [{"delay": 15000}]


def test_copy_normalizes_current_editor_text_without_preparing_replay(script_app):
    app = script_app
    app.action_script_text.get.return_value = '[{"MainActivity":[{"delay":2568},{"delay":1588},{"delay":5162}]}]'

    app._on_copy_action_script()

    copied = app.root.clipboard_append.call_args.args[0]
    assert json.loads(copied) == [{"MainActivity": [{"delay": 15000}, {"delay": 5000}, {"delay": 5162}]}]
    assert app.action_script_text.insert.call_args.args[1] == copied
    app._start_action_script_replay_setup.assert_not_called()


@pytest.mark.parametrize(("text", "seconds", "error"), [
    ("{", "5", "JSON 格式错误"),
    ('[{"delay":1}]', "abc", "必须是数字"),
])
def test_copy_keeps_clipboard_on_invalid_input(script_app, text, seconds, error):
    app = script_app
    app.action_script_text.get.return_value = text
    app.following_action_delay_var.get.return_value = seconds

    app._on_copy_action_script()

    assert error in app.status_label.config.call_args.kwargs["text"]
    app.root.clipboard_clear.assert_not_called()
    app.root.clipboard_append.assert_not_called()
