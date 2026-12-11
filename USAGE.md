# APK Tool 使用与维护指南

## 配置与运行

从[项目首页](README.md)选择启动入口。先运行 `adb devices` 确认设备在线并已授权，再在工具内选择目标设备。桌面端可以手动选择 ADB 路径；支持本地 APK、XAPK 和拆分 APK 目录安装。

聚合适配需要已有的适配工作目录，包含 `config.json`、`zygote_build.sh` 和 `zygotehole.apk`。页面预检、下载和自动适配会检查当前设备的网络环境；首次 VPN 授权需要在设备上确认。Google Play 无法安装时，按工具中选择的第三方下载策略尝试。

启用 Google Sheets 或 Asana 同步时，先安装 `auto_asana/requirements.txt`，再配置目标表格和任务、工作区及适配后台。相关凭证可从界面填写，或按用途使用下列环境变量。

| 环境变量 | 用途 |
| --- | --- |
| `APK_TOOL_WORK_DIR`、`APK_TOOL_CONFIG_PATH` | 本地适配目录和配置文件路径，可在界面配置 |
| `ASANA_PAT` | Asana Personal Access Token |
| `CP_ADAPT_TOKEN` | 适配后台固定 Token |
| `CP_ADAPT_LIST_URL` | 适配后台列表接口，可在界面配置 |
| `CP_ADAPT_WEB_ORIGIN` | 适配后台网页地址，用于后台跳转和请求来源 |
| `CP_ADAPT_CACHE_CLEAR_URL` | A2 包缓存刷新接口，写入适配后台前需要配置 |
| `APK_TOOL_SHEET_ID`、`APK_TOOL_SHEET_NAME` | Google Sheets 文件和工作表名称 |
| `APK_TOOL_PROJECT_GID`、`APK_TOOL_WORKSPACE_GID`、`APK_TOOL_PARENT_TASK_GID` | Asana 项目、工作区和父任务标识 |
| `APK_TOOL_SA_FILE` | Google Service Account JSON 文件路径 |

请将部署参数和凭证保存在本地。修改环境变量后需重启对应进程。

## 适配与复检

1. 在「页面预检」读取指定日期的 Asana 任务，可单条检查，也可批量预检并自动适配。
2. 在「自动化适配」查看参数来源、后台回读以及插屏和激励视频的展示结果。证据不足的候选参数会保留待复检状态。
3. 有下载异常时使用「重试下载并适配」。需要重新检查业务状态时，按任务当前结论使用重置或历史批次恢复入口。
4. 手动试播可在 ADB 页查看 Logcat 和本轮展示核验。需要 AdMob 单包兼容回放时，参见[操作与恢复说明](ADMOB_COMPATIBILITY.md)。

## Web 接口与本地代理

Web 控制台由 `main_web.py` 启动，页面位于 `static/index.html`。该入口默认以开发模式监听 8000 端口并绑定所有网卡，供本机或受控局域网使用。服务支持 IP 白名单配置。

| 功能 | 接口 |
| --- | --- |
| 版本与设备 | `GET /api/version`、`GET /api/device`、`POST /api/get-uid` |
| 配置与 ADB | `GET /api/config`、`POST /api/config`、`POST /api/adb-path` |
| 白名单与安装文件 | `GET /api/whitelist`、`POST /api/whitelist`、`POST /api/upload-apk` |
| 设备命令和实时日志 | WebSocket `/ws` |

独立本地代理监听 `ws://localhost:9527`，回填接口为 `POST http://localhost:9528/fill` 和 `GET http://localhost:9528/fill/latest`。

## 日志与异常诊断

逐包报告位于 `automation_reports/YYYY-MM-DD/`，原始 Logcat 位于 `automation_logs/`。在桌面端选择「查看近7天异常」，或运行：

```bash
python3 automation_diagnostics.py --days 7
python3 automation_diagnostics.py --days 7 --json
```

诊断读取本地报告，列出批量中断、回放异常、历史结果变化和提交回执不一致等线索。归档和后台回执可用于复核。跨设备收集日志时，参见[局域网日志共享](LOG_SHARING.md)；区分应用崩溃与进程退出时，参见[进程监控说明](PROCESS_MONITOR.md)。

## 测试与打包

首次构建时先运行 `./android/share-receiver/build.sh`，在本地生成 MAX Share 接收器 APK。脚本使用 Android SDK 和 JDK，可通过 `ANDROID_SDK_ROOT`、`ANDROID_BUILD_TOOLS`、`ANDROID_PLATFORM_JAR` 与 `JAVA_HOME` 指定安装位置。生成的 APK 和签名材料由 Git 忽略。

```bash
python3 -m pytest tests auto_asana/test_sync.py -q
python3 release_check.py
```

macOS 窗口测试需要可用的图形会话。可以运行 `python3 offline_regression.py -- tests auto_asana/test_sync.py -q`，在临时源码副本中隔离外部网络和真实 ADB，测试日志保存在 `diagnostics/`。发布预检检查版本清单、打包入口和 MAX Share 接收器等构建输入。

| 目标 | 打包入口 |
| --- | --- |
| 普通桌面版、Web 版、本地代理 | `APK Tool.spec`、`APK Tool Web.spec`、`ADB Proxy.spec` |
| 标准版与内部版 | `./build_editions.sh` |
| macOS 分发版 | `./build_distribution.sh` |
| 带 ADB 的 macOS 本地代理 | `./build_proxy.sh` |

PyInstaller 目标可通过 `pyinstaller "APK Tool.spec"` 等命令构建。打包输出位于 `build/` 和 `dist/`。内部功能的授权与版本说明见[权限控制](PERMISSION_CONTROL.md)。
