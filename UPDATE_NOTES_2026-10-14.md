# 2026-10-14 聚合识别、广告位补查与疑似白包修复

本期继续优化聚合判定、目标广告位来源及历史包重新适配。此前下载兜底、后台数据保护、TradPlus 和指定阶段重试见 [10 月 9–13 日迭代记录](UPDATE_NOTES_2026-10-09_TO_2026-10-13.md)；近期汇总见 [迭代总结](ITERATION_SUMMARY.md)。同一规则以较新记录为准。

## 问题与行为

检测库先给出 IronSource、后给出 LevelPlay 时，旧符号值与广告源 placementId 可能被当作聚合广告位。现在禁止提交 video/inter 等固定文本；保留诊断标记，历史推断结果重新校验。

同轮出现多平台最终判断，或 IronSource 最终判断与 LevelPlay 专属 API 冲突时，使用 AGGREGATION_RESULT_INCOMPLETE 暂缓提交并复检。最新 LevelPlay 最终判断配合专属运行证据可解除仅 IronSource/LevelPlay 间的冲突；其他冲突、Demand Only/外部聚合控制关系仍需复核。不会仅凭 SDK 存在或类名改判。日报将平台冲突列入待复检。

## 广告位补查

IronSource/LevelPlay 缺少一个或两个广告位时，从带平台和广告类型的运行日志 adUnitId/ad_unit_id 提取，排除广告源 placementId。广告位提取独立于归因字段，提交时仍完整校验归因和 Activity。

日志仍缺失时，按当前 Logcat UID 唯一匹配包名，先 run-as、后兼容两种 su 方式，只读目标包 Mediation_Shared_Preferences.xml。先 XML 解码再解析 last_response JSON，读取 response.providerOrder.rewarded/interstitial 的对象键，排除 external 和固定文本；不借用 SDK Key/App ID。仅补缺失格式，不覆盖已取得的真实 ID，记录来源路径及包名，仍要求广告回放验证。

共享 UID、配置缺失、权限不足或读取失败时保留日志路径；读取总预算 4 秒。不改变手机配置、应用数据、后台记录和 Asana 状态。

## 验证

使用用户提供的 com.truck.transport.manager 日志离线验证：最终 LevelPlay，激励 3j1gzpw8gjkriqhm，插屏 qtlnavopjgc7dh5c，排除广告源 ID。该日志缺少归因和 Activity，不能单独用于完整自动提交。

实际设备只读尝试中目标配置路径不存在，未验证该包的配置读取成功；解析、UID 隔离、root 兼容、超时、固定文本阻断、冲突复检和日报通过自动测试验证。

验证结果：909 项非 GUI 测试、222 项 GUI 测试通过（合计 1131 项）；Web JavaScript 语法检查与 release_check.py 通过。GUI 正常回放测试隔离真实设备清理，避免依赖连接状态。

## TopOn/Thinkup 广告位补查

### 触发与行为

`com.piggywallet.spinfun.pro` 被明确判为 TopOn，但检测库详细段落没有输出 TopOn 广告位；通用日志补查只发现另一条 CloudX 链路的候选 ID。目标包实际上已保存两项 TopOn 策略，因此属于工具未覆盖该缓存格式。

现在 TopOn/AnyThink 缺少任意一种广告位时，通过现有 Logcat 字段提取入口自动补查：

1. 使用当前 Logcat UID 唯一确定包名及 Android 用户目录，共享 UID 跳过。
2. 只读复制 `databases/thinkup.db`，在本机临时目录以 immutable/只读方式查询 `sdkconfig` 的 AP_SY App ID，退出后清理本机临时文件。
3. 读取 `files/tktp/thinkup_place_data_tkv.kva`，校验长度、校验和和记录边界；损坏时尝试 kvb 备份，拒绝加密及未知格式。跳过 DELETE 标记的历史记录，仅解析有效字符串键。
4. 通过 App ID 精确匹配 `*_PL_SY`，读取内嵌 JSON 或严格限定为 32 位十六进制文件名的外部策略。仅使用策略顶层 format（1 激励、3 插屏），不取瀑布流里的广告源 unit_id。
5. 仅补缺失广告类型，保存来源、包名和置信度。不同策略给同一广告位标出不同类型时拒绝自动填充。
6. 继续执行原有归因、Activity、后台保护及回读校验，再以 TopOn 目标 ID 回放。下游 Unity 广告源展示不直接判作聚合回放成功。

总读取预算 8 秒，单次命令最多 2 秒，数据库最多 4 MiB、索引最多 2 MiB、单策略最多 1 MiB、广告位最多 16 项；普通平台和完整参数跳过。权限不足、文件缺失、字段不支持或超时只记复核原因，不改变手机数据。兼容 ADB exec-out 对远端权限错误返回 exit=0 的情况，必须校验内容，不能误用错误文本作为配置。

当前实现覆盖本次实际设备的 Thinkup 缓存布局，不宣称支持所有 TopOn SDK 缓存版本。FastKV 格式依据：[DataType](https://github.com/BillyWei01/FastKV/blob/main/fastkv/src/main/java/io/fastkv/DataType.java)、[DataParser](https://github.com/BillyWei01/FastKV/blob/main/fastkv/src/main/java/io/fastkv/DataParser.java)、[FastBuffer](https://github.com/BillyWei01/FastKV/blob/main/fastkv/src/main/java/io/fastkv/FastBuffer.java)。

### 实机结果与边界

通过新自动入口只读取得：插屏 `n1hb96qs9lv47j`，激励 `n1hb96qs9lusc4`，与人工核对一致，一次读取约 0.65 秒。策略里的 Unity 广告源分别对应 int_bid_topon2、rv_bid_topon2，验证类型没有颠倒。

本次不修改后台参数、备注、Asana 状态或正在运行的自动化；需要重启工具后再检测。数据库/策略解析和提交参数传递已自动测试，真实后台提交后的设备回放仍需后续实际任务验证。

### 本轮验证

新增 27 项 TopOn 测试，覆盖有效/删除记录、内嵌及外部策略、归属隔离、类型冲突、不以旧备份绕过冲突、权限错误、超时与总预算、备份恢复、缺失格式补齐、标准参数提交映射、目标 ID 严格回放及策略读取数量限制。936 项非 GUI 测试与 222 项 GUI 测试通过（合计 1158 项），release_check.py 通过。

## 固定文本不再阻止低下载量疑似白包判定

`video/inter` 被拒绝为广告位后，仅保留诊断标记，不再作为有效聚合线索。没有确认聚合平台、有效广告位或 SDK Key，且 Google Play 下载量低于 18 万时，按“疑似白包，暂不适配”处理；不凭固定文本或 SDK 名称推断 IronSource。有效参数或平台证据冲突仍转复检，下载量未知或达到 18 万不按此规则判白包。

### 问题样本与修复结果

`com.wise.rare.fly.crane` 在 12:45–12:49 的自动执行中，下载量为 1K+，最终判断为“未检测到主要聚合平台”，两类真实广告位与聚合 SDK Key 均未取得。IronSource 段只有 video/inter。旧规则将 `_symbolic_ad_ids_rejected` 当成部分聚合证据，导致两次检测后仍输出 AGGREGATION_RESULT_INCOMPLETE。

现在从 `has_partial_aggregation_evidence()` 中移除该标记的证据作用，保留固定文本拒绝、真实参数及平台冲突保护。无需先临时提交 IronSource 或执行占位值回放，下载量核验后即可进入既有疑似白包终态流程。SDK 名称只说明包内可能存在相应组件，不能单独确认 IronSource 聚合。

### 本次验证与生效范围

- 检测规则、广告位优先级及无界面 GUI 白包规则测试：`python3 -m pytest tests/test_automation_adaptation.py tests/test_ad_unit_priority.py tests/test_gui.py::TestSuspectedWhitePackageRule -q`，181 项通过。
- 新增覆盖低下载量占位值、18 万边界、下载量未知、真实广告位、有效 Key 和平台证据冲突；同步更新旧占位值测试预期。下载量未知时保持聚合类型为空，不误写成已检测到有效参数。
- 使用上述包的真实保存报告离线复算，结果为 SUSPECTED_WHITE_PACKAGE，未推断为 IronSource。
- 本次完整 GUI 测试因当前环境 Tk 初始化失败中断；181 项为专项结果，不能替代前述 TopOn 版本的全量验证记录。`git diff --check` 通过。
- 源码 GUI 重启后加载规则。此修复未直接改写已存在的后台参数、Asana 描述或 Sheet 结论，也未重新执行真实广告适配。

## 历史暂不适配包纳入今日重新适配

文档范围补充（2026-10-20核对）：用户当天分两批提供首批8个、后补7个，共15个去重包名。下文的建任务、Sheet写入与56个单元格回读描述属于首批8个，不将这些首批回读数量扩展成全部15个。

后补7个包名为：`com.kjck.fivefold`、`com.pyramid.relicguardian.game`、`com.gungamefire.WorldCupSandPop`、`com.oqcsb.glimastrokesycqtz`、`com.xzpmo.cross`、`com.hillcli.x5qmm.lyhillc`、`com.blockwise.puzzle.game`。这是任务名单补录，逐包执行与各系统写入结果以原始记录为准；名单数量不等于适配成功数量。

首批按用户要求安排以下 8 个包重新适配：

- `com.dorvexian.whelkslabatrium`
- `com.glimbosketchfzqxj.artde`
- `com.mysticgrove.reversi`
- `com.ncxlix.numclay`
- `com.qabgyfgx.wisp`
- `com.venusgreenhousepipe.connect`
- `com.wise.rare.fly.crane`
- `com.solitaire.cozy.nest.quilt.memory`

已核对后台存在记录；Asana 新建 8 个任务，归入“10.14执行”和当期父表，负责人 Rain，截止 2026-10-14。保留包名、UP2 appid、GP 链接及历史任务链接，要求重新检测，以本次校验通过的结果覆盖对应包的聚合参数，再经后台提交、清缓存、回读及回放验证。

Google Sheets“26年9-10月”沿用对应包名原行，更新负责人、聚合适配状态、日期及新任务链接，清除旧广告结论并标明重新检测安排；动作适配列保持原样。8 行共 56 个单元格写入后逐项回读，并核对其他单元格没有变化，原行已在本地留备份。

已按明确授权在本地登记精确旧备注，供正常校验提交时移除旧暂不适配结论；登记本身不修改后台。这是一次业务任务安排，不是新增导入或自动重跑功能，也不代表 8 个包均已重新适配成功。后续实际执行结果以各任务、报告及后台回读为准。

## 聚合类型为空时统一带下载量的终态回填

复检及下载量核验后，没有确认聚合类型、有效广告位、SDK Key 或平台冲突，且下载量达到 18 万时，不再仅写“聚合类型识别为空”并停留参数待确认。Unity 等游戏也进入备注提交流程，统一使用 `聚合类型识别为空（下载量已经超过100w），暂不适配` 格式；数值取自本次核实的 Google Play 下载量下限，以 w 换算，1M+ 为 100w，5M+ 为 500w。该文字遵循业务要求，不代表取得了精确下载总数。

Asana 描述终态结论、后台备注和 Sheet 原因使用同一句。后台继续走现有精确包名预读、快照、备注保护、清缓存和回读校验；只有后台成功后才写入 AGGREGATION_TYPE_EMPTY_NOT_ADAPTED 结构化终态评论，刷新列表恢复为暂不适配，跳过广告回放。后台失败保留失败状态，不误报提交成功。

下载量未核实、真实参数尚存或平台冲突时不据此终结；低于 18 万且无线索仍按疑似白包规则处理。该更新用于重启工具后的新执行，不自动覆盖历史任务或后台数据。

验证：检测规则、广告位优先级、无界面 GUI 回填/终态处理、Asana 状态恢复、Sheet 同步及日报相关测试共 419 项通过；release_check.py 与差异格式检查通过。使用 `com.solitaire.cozy.nest.quilt.memory` 保存报告复算，Asana 结论和后台备注均生成上述 100w 格式。未用测试向生产后台写入。

## 聚合类型为空时根据本轮 TopOn 配置线索触发补查

`com.piggywallet.spinfun.pro` 在 14:49 的目标包日志中同时出现“TopOn: 0（有TopOn配置: true）”和“未检测到主要聚合平台”。旧入口只有最终判断明确为 TopOn 时才读策略，因而漏掉本轮配置线索。现在从本轮最后一条 mDetector TopOn 配置提示提取候选标记；新一轮检测开始后不复用上一轮提示，后续 false 提示覆盖早先 true。仅有 TopOn SDK 名称或静态类扫描仍不触发恢复。

聚合未知且存在明确配置提示时，使用原有 UID 隔离和限时只读入口补查。恢复类型要求目标 UID 唯一对应包名、数据库只有一个可用 AP_SY App ID、FastKV 有效 PL_SY 策略与该 App ID 匹配，且具有有效广告类型和非空瀑布流/竞价策略。通过后填入实际广告位，保留原始判断，标明“TopOn聚合（目标包有效策略配置确认，待回放验证）”；置信度说明使用配置补查来源，不冒充 AutoDetector 原始明确判断。

其他明确平台、平台冲突、运行异常或已有未归属的有效广告位/Key 不被此分支覆盖。共享 UID、App ID 缺失/不唯一、配置不可读、策略为空、损坏或类型冲突时不恢复平台；明确的 TopOn 配置线索仍保留待复检，避免落入疑似白包或高下载量空聚合终态。复检文字明确指出有效策略补查未完成。

验证：TopOn、providerOrder、日志解析、聚合校验、无界面 GUI 规则、Asana 同步与日报相关测试 651 项通过，release_check.py 及差异格式检查通过。实机只读验证确认上述本轮日志可触发新版入口，但当时读取的配置未能唯一确定 App ID，故保护性保留待复检，未用上午的缓存 ID 强行覆盖。未提交后台或改写任务，尚未完成本轮真实回放；运行中的源码 GUI 需重启后加载更新。

## ThinkUp/TopOn 真实初始化调用识别

包体及 15:14 运行日志交叉核对后，新增 `TUFlutterBridge: initThinkUpSDK: <App ID>, <Key>` 真实调用识别。仅接受本轮检测范围内、与目标 AutoDetector 相同 PID 的调用；SDK 类名、通用“SDK init TopOn”、空参数及失败文字不单独建立此证据。

存在调用但尚无有效配置和广告位时，显示“检测到 ThinkUp/TopOn 初始化调用，参数待验证”。自动化字段、Asana 检测证据、手动提取弹窗和复制文本均保留该说明；最终平台不凭调用改为 TopOn，低置信度且禁止参数提交，不按低下载量白包或高下载量空聚合终态处理。新增日志摘要省略初始化 App ID/Key，不将其复制为广告位或其他平台 Key。

真实调用也可触发原有 UID 范围的只读配置补查，仍须唯一 App ID、有效策略及广告位类型校验才恢复平台，后续要求真实回放；已有明确平台、证据冲突或未归属有效参数的保护保持不变。仅调用不代表初始化成功，更不代表已适配成功。

验证：相关日志、TopOn 配置、聚合判定、手动复制、无界面 GUI、Asana 同步和日报测试 662 项通过，发布及差异格式检查通过。用 `com.piggywallet.spinfun.pro` 保存的真实日志复算已取得初始化调用标记及上述待验证结论，自动提交仍被阻止。未改写后台或任务；需重启工具后生效。

展示补充：15:34–15:35 最新日志已正常取得初始化调用标记，且确认运行工具已加载上一版源码。继续修复最终判断行仍照抄检测库“未检测到主要聚合平台”、掩盖已提取线索的问题。手动弹窗、复制、提取完成日志和自动化描述现统一展示“待确认（检测到 ThinkUp/TopOn 初始化调用，参数待验证）”。此为显示文本，内部平台值保持原有校验语义，不因此获得提交权限；展示函数不修改传入数据。相关专项测试 237 项通过，差异格式检查通过。此展示补充需再次重启工具加载。

## AdMob 包内广告配置候选补查

`com.cem.ranking.filter` 的运行期检测曾判断 AdMob、后续又变为空，且两类广告 ID 未输出；包内 `assets/ads_config.json` 实际包含启用的插屏和激励配置。新增 admob_assets.py，在聚合未知或明确 AdMob、参数缺失且本轮日志包含有效 AdMob App ID 时，补查当前安装的 base.apk。其他明确平台、TopOn 配置/初始化线索、平台冲突或运行故障不进入该分支。

按 UID 唯一确定包名，通过当前安装路径复制 base.apk，解码 Manifest 核验实际包名及 APPLICATION_ID，再与本轮日志、配置 configs.app_id 三方匹配。只读取固定资源路径 ads_config.json，不使用 test 文件、任意文件名或其他包的导出。要求全局及条目 enable=true、network=admob、明确 ads_type，广告位发布者与 App ID 一致；排除 Google 测试发布者、App ID 冒充广告位、native 类型、禁用条目和同 ID 类型冲突。仅补缺失格式，不覆盖运行期已有 ID。

APK 上限 256 MiB、配置上限 1 MiB、候选上限 32 项；读取总预算 30 秒，APK 复制最多 20 秒。临时 APK 自动删除；仅在内存按设备序列号、UID、当前安装路径、大小及 App ID 缓存解析结果 60 秒，最多 8 项，避免轮询反复传输大包。资源缺失、工具不可用、共享 UID、Manifest/配置不匹配或超时均保留原结果并记录补查状态。

补查结果明确标为“AdMob聚合（包内配置候选，待验证）”，中置信度；手动弹窗、复制、自动化描述与复检证据展示来源。静态默认配置可能被远程覆盖，因此结构化结果保持 AGGREGATION_RESULT_INCOMPLETE，禁止自动提交与自动回放，需要人工确认实际配置后使用现有参数确认流程。后续独立运行检测取得真实完整参数时，可按正常规则执行，不继承旧候选的待验证标记。

手动提取在已填写包名时重新查询对应 UID，确保补查和日志都限定目标包；无法取得 UID 时保留原日志提取，不做包内配置补查。

验证：相关检测、配置、日志、无界面 GUI、Asana 与日报测试 679 项通过，发布及差异格式检查通过。对当前设备已安装的 com.cem.ranking.filter 只读验证，取得插屏 `ca-app-pub-5179928085266214/6152005682`、激励 `ca-app-pub-5179928085266214/1587997225`，自动提交为 false。未修改设备或生产后台；需重启源码 GUI 后生效。

## 新版 TopOn 与 TradPlus 漏识别补查

### 回放调用兼容错误归类补充

对目标广告位的 ZGSDK mediation_call_failed 事件新增处理：结束对应在途请求，记录真实调用错误，错误文本里引用的回调名称不算展示成功。只有结构化事件、目标类型/ID、匹配平台且错误明确指向 com.zygote 注入类的 VerifyError 等链接错误时，立即返回 APP_RUNTIME_INJECTION_FAILED，并沿现有流程保留“回放环境待复检”；不因此判无填充、白包或适配失败，不切换广告位反复等待。普通类加载警告、其他广告位、检测器转述和非注入类错误不触发立即终止。

相关回放、日志、适配判定与日报测试 437 项通过，发布检查和差异格式检查通过。本次改善错误识别与等待行为，未修复 zygotehole.apk 内的 AdMob Java 类型兼容问题：本地只有编译 APK，仍需要对应源码及重新构建的模块才能验证底层修复。没有向设备部署或修改后台。

今日空聚合任务排查发现新版 TopOn 命名空间 `com.secmtp.sdk`、secmtp 缓存布局，以及 Base64 编码的 localTt 预置策略。新增 apk_mediation_probe.py，按 UID 唯一限定当前已安装包，通过 Manifest 初始化组件与 DEX API 描述符交叉识别新版 TopOn，允许触发严格的同系列 secmtp 数据库/FastKV 策略校验。原 thinkup 布局保留，不跨系列拼接 App ID 与广告位。

预置策略仅从固定 assets/localTt 路径读取，要求唯一 h 开头的 App 配置、n 开头文件名与根 pl_id 一致、pl_data.format 为插屏或激励且策略非空；不使用下游广告源 unit_id，也不混入原生、横幅或开屏。结果明确标为“TopOn聚合（APK预置策略候选，待验证）”，保留来源、中置信度并阻止自动提交。当前有效策略优先；没有本轮最终检测结果时不恢复已确认平台，防止日志为空时因归因信息缺失而错误提交终态。

TradPlus 专属 Manifest 组件和 DEX 命中后，只读目标包 tradplus_sdk.xml 的 AdSourceFrenquency_ 状态，显示集成与配置待验证；不能凭频次哈希推导广告位或宣称主聚合已确认。两类明确线索均进入待复检，阻止误判白包或高下载量空聚合终态，手动提取、复制及任务检测证据统一展示。

新 APK 补查单次预算 30 秒、传输最多 20 秒、APK 上限 256 MiB、单 DEX 上限 32 MiB、单预置文件 1 MiB/最多 32 个；临时文件自动清理，按设备、UID、包名、安装路径和大小内存缓存 60 秒/最多 8 项。配置缓存补查另沿用 8 秒预算。共享 UID、格式冲突、异常或超时均保护性保留原结果。

验证：相关检测、APK 配置、日志、无界面 GUI 规则、Asana 同步与日报测试 699 项通过。实机只读验证翻译包取得 4 插屏、2 激励预置候选；与当前有效缓存一致的为 3 插屏、2 激励，因此额外预置位仍需核验。WorldCupSandPop 检出新版 TopOn 集成但未取得有效广告位；StepWinner 检出 TradPlus 配置线索。三者自动提交均为 false，未执行广告回放或后台写入。源码 GUI 重启后加载本次更新。
