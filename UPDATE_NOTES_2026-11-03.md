# 2026-11-03 更新记录

当前源码规则：`2026-11-03-applovin-key-static-v78`。

## v78：MAX+Adjust 闸门缺 SDK Key 时从安装包 dex 静态兜底

当日复盘发现 com.devboutart.oceanblockrush 同日两轮矛盾：11:24 轮 ZG AutoDetector 打出 SDK Key 并回放部分成功，11:52 轮 ZG 未打该行（应用自身仍在初始化 AppLovin、且检出与上轮完全相同的插屏 ID），工具直接终态 `APPLOVIN_SDK_KEY_EMPTY`。根因：运行时 key 依赖 ZG 日志输出，ZG 不打则无 key 来源；设备补查链又因 ID 已齐被整体跳过。

- 新增 `supplement_applovin_sdk_key_static`（max_preferences.py）：显式 MAX 聚合判定（排除推断/候选/待验证）且无 runtime_code/冲突且现有字段无 key 时，只读拉取已安装 base.apk（≤256MiB，临时目录，串号/UID/路径/大小入缓存 60 秒），解析 classes*.dex 字符串表提取 key。
- key 指纹：86 字符 base64url（URL-safe 无填充）且解码恰为 64 字节，含小写与数字，无 ≥10 连续同类字符、'_' ≤4（protobuf/safedk 标识符被排除）。当天 11 个已知 key 全部通过指纹、无误杀；真机 oceanblock/arrowflow 样本唯一命中，Unity IL2CPP 包（key 在 global-metadata 字面量 blob，无可靠边界）正确返回无候选并 fail closed——这类包运行时 FusionAds/ZG 日志通常已提供 key，不在本兜底范围。
- 唯一命中才回填 `AppLovin SDK Key` 并记录来源详情（包名、APK 路径、dex 指纹来源、静态候选需回放验证）；无候选、候选不唯一、APK 不可读或超时一律不改变原判定，仅记 `_applovin_key_static_read` 说明，闸门行为与之前一致。
- 接入点在 adb_pusher 设备补查链之后独立成步（不受"ID 已齐跳过补查链"限制），耗时与设备命令数记入 `_device_supplement_timings`。

新增 13 项离线回归（指纹正反例、dex 唯一/多候选/无候选/无 AppLovin 引用、补充命中、60 秒缓存、闸门不满足时不操作设备、拉取失败 fail closed、与 applovin_key_gate_issue/get_applovin_sdk_key 联动）；真机 oceanblock 样本端到端提取与当日运行时 key 完全一致。新增用例 13 项全部通过；非窗口全量 3068 项通过、2 项跳过（22.38 秒）。验证记录见 `diagnostics/applovin_key_static_v78_20261103/verification.json`。

本轮仅修改 max_preferences.py、adb_pusher.py 接入、对应测试、规则版本号与文档；APK 样本来自真机只读拉取，未操作手机其它数据、未回写历史 Asana/后台/表格、未重启运行中的工具、未打包。需空闲重启加载 v78。

## v77：admob.xml 不可读时兜底 datastore pb，pb 只认非空 adapter_settings

聚合参数为空时的 AdMob 配置补查原来只读 `shared_prefs/admob.xml`；本次在两个权限副本都读不到时，新增对 `files/datastore/google_mobile_ads_app_settings.pb` 的只读兜底（run-as 优先、su 兜底，二进制读取，上限与 xml 相同 1 MiB）。pb 为 protobuf 线格式，内置最小解码器只取 field 1 的 app settings JSON 及 field 2/3 的拉取时间戳、cache_ttl_sec，不做完整 schema 解析。

- pb 判据与 admob.xml 分开：每个广告位条目必须自带 `is_mediation=true` 且非空 `adapter_settings`（列表内含字典项）才作为聚合证据。其他聚合（如 MAX）把 AdMob 当网络时 GMA 照常初始化并写 pb，但条目没有非空 adapter_settings，不产生候选；pb 里仅有 `mediation_config.ad_networks` 不作为证据。pb 未初始化前不存在，与 xml 不可读同样归“补查未完成”，不单独报错、不触发空参数回填或白包判定。
- admob.xml 行为不变：可读即以 xml 为准，可读但无效仍 fail closed（不切换 pb，也不在 run-as/su 副本间切换）；只有“读不到”才触发 pb 兜底，pb 两个副本同样 fail closed。
- pb 候选与 xml 候选同路：`_admob_prefs_pending_validation` 置位，来源详情记录 pb 路径、`google_mobile_ads_app_settings.pb` 来源及 cache_ttl_sec/fetched_at_ms，仍为“配置候选，需确认当前生效策略并回放验证”，禁止自动提交。“pb 配置 + logcat 实际请求该账号广告位”缺一不可，行为佐证仍由回放验证承担。
- pb 有缓存有效期（真机样本 259200 秒 = 3 天）：对方刚改配置时本地可能滞后最多 3 天，来源详情中的 fetched_at_ms/cache_ttl_sec 供人工核对时效。pb 只覆盖 AdMob 体系，TopOn 包（files/tktp/*.kvb + thinkup.db）不走本兜底，仍由既有 TopOn/TradPlus 补查分支处理；TopOn 与 AdMob 是并行分支不是单条链路。

字段号经真机只读样本核验：field 1 = app settings JSON（结构同 admob.xml 的 app_settings_json），field 2 ≈ 拉取时间戳（ms），field 3 = cache_ttl_sec。样本取自当前连接手机已安装包的只读拉取，未修改设备任何数据。

新增 15 项离线回归（pb 往返与元数据、marker 布尔闸门、adapter 列表形态、仅 mediation_config 不作证据、App ID 冲突、坏线格式/超限/截断、xml 不可读兜底、可读但无效 xml 不切 pb、su 兜底、pb 无广告位不改判定），tests/test_admob_preferences.py 76 项全部通过；非窗口全量 3056 项通过、1 项跳过（25.82 秒）。验证记录见 `diagnostics/admob_pb_fallback_v77_20261103/verification.json`。

本轮仅修改 `admob_preferences.py`、对应测试、规则版本号与文档；未操作手机（除只读拉取 pb 样本）、未回写历史 Asana/后台/表格、未重置任务、未重启运行中的工具、未打包。当前运行窗口可能仍为 v76，需空闲重启加载 v77。
