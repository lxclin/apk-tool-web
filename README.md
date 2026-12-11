# APK Tool

Android 广告聚合适配与真机验证工具。把 **Asana 任务读取、Google Play 预检与安装、广告参数识别、后台配置核验、真机试播和结果回填** 串成可批量执行的流程。提供 Tkinter 桌面端、FastAPI Web 控制台和本地 ADB WebSocket 代理。

## 核心能力

| 能力 | 工具如何处理 |
| --- | --- |
| 批量适配 | 从 Asana 读取待办，通过 ADB 执行设备预检、APK 安装和启动检查。执行过程中记录逐包进度，支持暂停、重试和续跑。 |
| 多平台参数识别 | 结合 APK、Logcat 和 SDK 回调区分主聚合和下游广告源，识别 AppLovin MAX、Google AdMob、TopOn、TradPlus、Unity LevelPlay 等平台的插屏和激励视频广告位，并核验 AppsFlyer 等归因参数。 |
| 后台提交与真机验收 | 提交后逐字段回读后台配置，再用目标广告位的实际展示证据完成验收。对未触发、请求后未展示和运行异常分别记录原因。 |
| 结果回填与排查 | 更新 Asana 任务及 Google Sheets 记录，按包保留执行阶段、日志和复检原因。 |

## 快速开始

准备 Python 3、Android Platform Tools（`adb`）和已开启 USB 调试的 Android 设备。桌面端及 macOS 打包以 macOS 为主。

```bash
python3 -m pip install -r requirements.txt
adb devices
python3 main.py
```

| 入口 | 启动命令 | 用途 |
| --- | --- | --- |
| 桌面端 | `python3 main.py` | APK 安装、批量适配、ADB 工具、日志与结果同步 |
| Web 控制台 | `python3 main_web.py` | 在浏览器访问 `http://localhost:8000` |
| 本地 ADB 代理 | `python3 adb_proxy.py` | 为浏览器提供本机 ADB，监听 `ws://localhost:9527` |
| 数据同步脚本 | `python3 -m auto_asana.main` | 同步适配后台、Google Sheets 和 Asana，需先安装 `auto_asana/requirements.txt` |

自动化适配使用环境中的 `config.json`、`zygote_build.sh` 和 `zygotehole.apk`。启用同步时需要配置适配后台、Google Service Account 和 Asana 凭证。具体步骤见[使用与维护指南](USAGE.md)。

## 工程结构

| 模块 | 主要职责 |
| --- | --- |
| `gui.py`、`server.py`、`static/` | 桌面端和 Web 控制台 |
| `adb_pusher.py`、`adb_proxy.py` | 设备操作、安装、日志采集与本地代理 |
| `batch_queue.py`、`automation_checkpoint.py` | 批次调度、进度和恢复 |
| `automation_adaptation.py`、`ad_replay.py` | 适配参数校验、后台提交与广告回放 |
| `auto_asana/`、`daily_summary.py` | 数据同步和日报 |
| `tests/` | 识别、回放、队列、同步及界面回归测试 |

## 文档

- [使用与维护指南](USAGE.md)，包含配置、API、日志诊断、测试和打包。
- [工程结构](PROJECT_ARCHITECTURE.md)与[适配流程详解](AUTO_ADAPTATION_FLOW_v63_2026-10-30.md)。
- [聚合平台识别规则](MEDIATION_PLUGIN_RULES_v68_2026-11-02.md)与[后台字段映射](CpAdaptEditFieldMapping.md)。
- [迭代记录与验证结果](ITERATION_SUMMARY.md)。
