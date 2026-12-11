"""Prepare the recorded action task for replay on one selected device."""

import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from adb_pusher import (build_clear_cache_cmd, build_force_stop_cmd,
                        build_push_config_cmd, build_zygote_build_cmd, get_adb_path)


def prepare_action_script_replay(package, app_id, config_path, work_dir, *, run, progress):
    step = "检查包名、配置和设备"
    try:
        if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package) or not app_id:
            raise ValueError("请在 ADB 指令页填写有效包名和 AppId")
        path = Path(config_path).resolve()
        work = Path(work_dir).resolve()
        if not config_path or not path.is_file():
            raise ValueError("请选择已有的 config.json")
        if not work_dir or not (work / "zygote_build.sh").is_file():
            raise ValueError("工作目录缺少 zygote_build.sh")
        if (work / "config.json").resolve() != path:
            raise ValueError("所选配置必须是 zygote_build 工作目录使用的 config.json")
        original = path.read_bytes()
        config = json.loads(original.decode("utf-8"))
        if not isinstance(config, dict):
            raise ValueError("config.json 根节点必须为对象")
        rows = config.setdefault("data", [])
        if not isinstance(rows, list) or (rows and not isinstance(rows[0], dict)):
            raise ValueError("config.json 的 data 必须是对象列表")
        if not rows:
            rows.append({})
        adb = get_adb_path()
        if not adb:
            raise ValueError("未找到 ADB")
        serial = run([adb, "get-serialno"], timeout=5).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", serial) or serial in {"unknown", "offline"}:
            raise ValueError("无法确认当前 ADB 设备")
        env = {**os.environ, "ANDROID_SERIAL": serial,
               "PATH": os.pathsep.join((str(Path(adb).parent), os.environ.get("PATH", os.defpath)))}
        installed = run([adb, "-s", serial, "shell", "pm", "path", package], timeout=8)
        if not any(line.startswith("package:") for line in installed.splitlines()):
            raise ValueError(f"当前设备未安装 {package}")

        step = "1/6 强制停止应用"
        progress(step)
        run(build_force_stop_cmd(package), timeout=8, env=env)

        step = "2/6 清除应用数据并停止"
        progress(step)
        output = run(build_clear_cache_cmd(package), timeout=8, env=env)
        if "Success" not in output.splitlines():
            raise RuntimeError(output or "设备未确认已清除应用数据")

        step = "3/6 写入配置"
        progress(step)
        if path.read_bytes() != original:
            raise ValueError("配置文件在执行期间发生变化，请重新核对后再试")
        expected = {"packageName": package, "appId": app_id, "taskUUID": "test_snow"}
        rows[0].update(expected)
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                    prefix=".action-config-", delete=False) as stream:
                tmp = Path(stream.name)
                os.chmod(tmp, path.stat().st_mode & 0o777)
                json.dump(config, stream, indent=2, ensure_ascii=False)
            tmp.replace(path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

        step = "4/6 读取并校验配置"
        progress(step)
        saved = json.loads(path.read_text(encoding="utf-8"))["data"][0]
        if any(saved.get(key) != value for key, value in expected.items()):
            raise ValueError("保存的包名、AppId 或 taskUUID 与当前任务不一致")

        step = "5/6 推送 Config"
        progress(step)
        run(build_push_config_cmd(str(work / "config.json")), timeout=45, env=env)

        step = "6/6 执行 zygote_build"
        progress(step)
        run(build_zygote_build_cmd(str(work), fail_fast=True), cwd=str(work), timeout=180, env=env)
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError,
            subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{step}失败：{exc}") from exc
