# APK Tool

APK Tool 面向需要批量验证 Android 广告适配的测试团队。它把人工逐包执行的装包、查日志、填后台和试播验收，串成可追溯的流程。通过 **Tkinter 桌面端、FastAPI Web 控制台和本地 ADB WebSocket 代理**，测试人员可以选定设备，批量运行任务，并按包查看配置、展示或待复检结果。

## 一次适配怎么跑

```mermaid
flowchart LR
    A["Asana 待办"] --> B["Google Play 预检与安装"]
    B --> C["识别聚合平台和广告位"]
    C --> D["提交后台并逐字段回读"]
    D --> E["真机试播，核验目标广告位展示"]
    E --> F["更新 Asana 并回填 Google Sheets"]
```

## 工具解决的三个问题

| 测试难点 | 工具如何处理 |
| --- | --- |
| 同一个 APK 里有多个广告 SDK | 交叉核对 APK 配置、同进程 Logcat 和 SDK 回调，判断哪个平台实际负责聚合。覆盖 **AppLovin MAX、Google AdMob、TopOn、TradPlus、Unity LevelPlay** 等平台，分别识别插屏与激励视频广告位，并独立校验 AppsFlyer 归因参数。 |
| 参数提交了，广告却不一定展示 | 逐字段回读后台配置，确认一致后才进入试播。按目标广告位核验实际展示，区分未触发、已请求但未展示、应用或设备运行异常。 |
| 批量执行后难以追查或恢复 | 按包保存执行阶段、原始日志和待复检原因。批次中断后继续未完成项；已验收结果的 Asana 同步失败时，可以单独补同步。 |

## 公开版本与验证

当前公开规则版本为 **v109**。该版本包含设备绑定、AppsFlyer Key 来源补查、MAX 与 TopOn 候选试播，以及回放日志与任务回填修复。发布时全量离线回归 **4,437 项通过，16 项跳过**；脱敏后的专项回归 **84 项通过**。测试范围见[公开更新记录](ITERATION_SUMMARY.md#2026-12-11-v109-公开更新)。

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
