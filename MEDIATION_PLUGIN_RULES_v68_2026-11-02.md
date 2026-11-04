# 聚合参数识别规则与插件优化对照

日期：2026-11-02。核对版本：`2026-11-02-mediation-config-recovery-v68`。

本文整理当前 Python 工具已经处理的规则，供注入插件开发参考。“插件建议”是后续工作，不表示插件已实现；当前工程没有注入插件源码。规则针对当前支持和已验证的结构，不应解释为所有 SDK 版本的通用协议。

## 一、共同规则

| 编号 | 当前处理规则 | 插件侧需要保留的原则 |
|---|---|---|
| G01 | SDK 类、适配器、Key 或 App ID 的存在，不能单独确认主聚合 | 采集实际初始化和广告对象调用；区分主聚合与下游广告源 |
| G02 | 补查配置前核对目标设备、包名、独占 UID 和检测归属；日志按本轮、进程等证据隔离 | 事件输出包名、UID、PID、进程启动标识、ClassLoader、对象及会话关联信息 |
| G03 | App ID、SDK Key、聚合广告位、广告源 placement、AF Key 分开处理 | 各字段独立输出，不用一个字符串字段承载不同含义 |
| G04 | 插屏、激励、开屏、Banner、原生广告分别识别 | 从真实格式 API/对象与回调取得类型；后台指定类型不是类型证据 |
| G05 | 主聚合、参数来源、AF Key、回放结果分别评估 | “主聚合高置信度”不能自动提升其他字段可信度 |
| G06 | 配置/静态候选、加载成功、真实展示分层记录 | 不把配置存在、SDK初始化或加载成功写成展示成功 |
| G07 | 类型、归属、平台冲突保留证据，不猜测；通常只补缺失类型 | 不能用旧缓存、另一进程或下游广告源覆盖当前可靠结果 |
| G08 | 有相关线索且参数缺失才有界补查；读取失败、超时、保护结构不支持与“没有参数”分开 | 输出未命中/未完成原因，不能统一输出空字符串后判无广告 |
| G09 | ID 列表单独保留，回放按格式逐个测试 | 不能把逗号连接的多个 ID 当成一个广告位；一个格式成功不代表另一个成功 |

“允许补齐”只说明该模块可以补入结果；后台自动提交仍须通过整体平台、参数、归属及运行状态检查。

## 二、TopOn / ThinkUp

### T01：SDK 集成线索

- 核对 Manifest Provider 与 DEX SDK 类的组合，例如 `com.secmtp.sdk.core.api.ATInitializationProvider` + `ATSDK`，或 `com.thinkup.core.api.TUInitializationProvider` + `TUSDK`。
- 单独命中类名仅作为集成线索，不能确认当前初始化成功或取得真实广告位。
- 当前私有配置补查覆盖 `secmtp`、`thinkup` 两个系列的已支持结构；不能据此声称支持所有 AnyThink 数据库版本。

### T02：当前应用的已保存策略

1. 从 `databases/{secmtp|thinkup}.db` 的 `sdkconfig` 中读取 `type=AP_SY`，确定当前 App ID。
2. 读取 `files/tktp/{family}_place_data_tkv.kva/.kvb` 及其引用的外部值文件。
3. 校验 FastKV 长度、校验和、有效且未删除的记录；加密/未知结构不强行解释。
4. 使用 `{AppID}{placementID}_PL_SY` 关联当前应用的根广告位，读取根 `format`：**3 为插屏、1 为激励**。
5. 要求 `ug_list`、`hb_list`、`s2shb_list`、`adx_list` 至少一项有真实策略。
6. 不取内部网络 `unit_id` 或 UnityAds 等广告源名称充当 TopOn 根广告位。同 ID 多类型冲突时停止采用；不能用旧备份绕开语义冲突。

**结果：**符合归属和策略要求时补齐缺失类型；主平台原为空时，只有完整的应用绑定及有效策略才可恢复平台结论。策略存在仍不等于已经展示。读取预算为总计8秒、单次最多2秒。

### T03：APK 预置配置

- 读取 `assets/localTt/h*.json` 的应用配置和 `n*.json` 的广告位配置，按支持结构解码。
- 核对 `pl_id` 与文件名、根 `pl_data.format` 及非空瀑布策略。
- **仅作为预置候选，禁止仅凭该结果自动提交。**预置配置不证明当前远端策略仍在使用。

### T04：APK 初始化及显式类型映射（v68）

- 先有完整检测、SDK线索、唯一包/UID，以及当前 `AP_SY` 的唯一 App ID。
- 从真实 Application、继承链、`onCreate` 及有界启动辅助方法追踪初始化字符串实参。
- 关联根字段 `tpAdUnitId` 的读取、相等比较、分支跳转和枚举返回，取得 `INTERSTITIAL` / `REWARD_VIDEO` 的显式映射。
- 初始化实参、应用绑定及映射需要相互一致；不硬编码业务包名、辅助类名或广告位。
- **仅候选，不自动提交。**这是静态映射，不能证明本次执行用了该 ID。
- 补查总预算20秒，其中静态分析10秒；不执行 APK 或 native 代码。

**插件建议：**优先记录宿主真实 ATSDK/TUSDK 初始化、对应版本的插屏/激励对象创建及加载实参，覆盖延迟类加载；关联对象后的真实回调。这样比在插件中照搬 DEX 静态分析更直接。API 应按实际 SDK 版本核对，不能只匹配旧包名前缀。

源码：`topon_config.py`、`topon_apk.py`、`apk_mediation_probe.py`。

## 三、TradPlus

### P01：原生日志候选与格式关联

- `AutoLoad close. unitId`、`IsReady Action.`、`Load Start.` 等只证明有根广告位候选，单独不能区分插屏/激励。
- `tpInterludeSlotId`、`tpBountySlotId` 作为显式字段线索保留，仍需归属及来源验证。
- 原生 `Show Ad Success` 中的根 ID，与同 PID/TID、1秒内唯一的真实格式回调关联；附近多个 ID 或多个格式不能强行配对。
- `AdmobInterstitial` 对应插屏；`AdmobRewarded` / `AdmobRewardVideo` 对应激励；`AdmobSplash` / `AdmobAppOpen` 及 `OpenAd_onAdDisplayed` 属于开屏。
- AppsFlyer 上报里的通用 `bannerAd` 不覆盖实际 SDK 格式。
- `cache is not interstitial` / `cache is not rewarded` 排除被拒绝的类型，但不能反推它一定属于另一类型。
- 请求时自己指定的 `adType` 不能成为“该 ID 类型正确”的证据。

### P02：APK 精确构造及使用链

- 精确匹配 `TPInterstitial(Context, String)` 和 `TPReward(Context, String)` 的广告位实参。
- 关联真实 Application 初始化/辅助调用、字段流、同一广告对象的 `loadAd()`。
- 已识别的一些 AArch64 保护 JNI 结构可按初始化实参、VM数据结构及构造/加载关系恢复；未知保护结构保留“未完成”，不宣称通用脱壳。
- 仅在可靠 TradPlus 平台、完整检测及参数缺失等条件满足时补齐；与开屏或运行时拒绝类型冲突的不采用。
- **静态类型证据不等于实际展示。**

### P03：带类型数据库策略（v68）

1. 读取目标私有 `databases/tradplus.db`，从 `AdUnitConfig` 的主键 `id` 取根广告位。
2. 当前只接受已验证的根 **`adType=interstitial` 且 `adTypeNumber=2`**，ID为32位十六进制，瀑布配置非空，且不是空策略/失败策略。
3. 开屏、原生、未验证的格式编号不填插屏或激励。**该数据库路径尚未实现激励格式提取。**
4. 不把内层 `configMap.placementId` 等广告源 ID 当成 TradPlus 根 ID。
5. 同步主库、WAL及回滚日志并二次校验稳定性；校验WAL盐、页大小及累计校验和，只接受已提交帧。热日志、损坏或并发变化均保留未完成，不悄悄使用过期主库。
6. 只在本地临时副本打开SQLite；总计8秒、单次最多2秒。

**结果：**已有可靠 TradPlus 平台时补缺失插屏；主平台为空时只补缓存候选，禁止自动提交，仍需当前初始化或真实回调确认。

**插件建议：**优先采集真实 SDK 构造/工厂和加载入口，建立对象到根 ID、格式的注册表；缓存解析作为后备且标注版本。解决开屏混入插屏、下游 AdMob ID 混入根 ID，以及业务统计标签误导类型的问题。

源码：`tradplus_fields.py`、`tradplus_runtime.py`、`tradplus_apk.py`、`tradplus_native.py`、`tradplus_config.py`。已有专项说明：`TRADPLUS_PLUGIN_ID_RULES_2026-10-30.md`。

## 四、AdMob

| 编号 | 数据源及采用条件 | 结果边界 |
|---|---|---|
| A01 | `shared_prefs/admob.xml` 的 `app_settings_json`：有效 App ID；`ad_unit_id_settings` 根广告位需 `is_mediation=true`、非空 `mediation_config.ad_networks`、明确 interstitial/rewarded 格式，且发布者一致 | 配置候选，禁止仅凭缓存自动提交 |
| A02 | `assets/ads_config.json`：Manifest、当前日志 App ID 和配置 App ID 一致；总开关与广告位开关启用、`network=admob`、明确 inter/interstitial/rewarded 格式 | 静态候选，不证明配置已生效 |
| A03 | 当前宿主明确的同 ID/类型加载开始与加载成功，且目标进程归属一致 | 加载证据，不是展示证据；其他主聚合线索存在时不能把下游AdMob改判为主聚合 |
| A04 | App ID 使用 `ca-app-pub-16位数字~10位数字`；广告位使用 `ca-app-pub-16位数字/10位数字`；核对发布者，排除 Google 样例发布者 `3940256099942544` 和类型冲突 | 格式检查只筛错，不能独立证明主聚合及真实可用性 |

**插件建议：**分别采集 App ID、插屏/激励加载 API 实参及同请求回调，保留“宿主直接调用/其他聚合适配器调用”的来源。避免把开屏 ID、测试 ID、App ID 当作插屏或激励 ID。

源码：`admob_preferences.py`、`admob_assets.py`、`host_admob_evidence.py`。

## 五、MAX、LevelPlay / IronSource、远端配置

| 编号 | 当前处理规则 | 结果边界与插件建议 |
|---|---|---|
| M01 | 可靠 MAX 主平台下，读 `com.applovin.sdk.preferences*.xml`；按 SDK 最近启动时间/mtime 选唯一最新配置，不能因新文件无ID而回退旧文件 | 只补配置候选，不自动提交；插件优先从实际MAX对象取根广告位 |
| M02 | 需有效聚合策略；排除 `mediation_provider` 非max及 non-MAX 环境；根 `ad_unit_id` 为16位十六进制，`ad_format/ad_size` 确认格式；排除内层 credentials/waterfall 等广告源参数 | MAX Key 单独存在不能确认主MAX；INTER等归插屏，REWARDED等归激励，细分原格式应同时保留 |
| L01 | 已确认 LevelPlay/IronSource 时，读 `Mediation_Shared_Preferences.xml` 的 `last_response.response.providerOrder`，按 interstitial/rewarded 分组补具体ID | 排除video/inter/reward/external等泛化标签；配置不证明展示；插件应核对具体SDK版本的App Key、广告位ID/placement语义 |
| F01 | 目标包Firebase `frc_*_activate.json` 与对应默认配置，核对namespace、有效时间及显式启用开关；activated覆盖defaults | 只保留候选，不从其他namespace借值；插件优先记录真实生效值及其实际SDK使用 |
| F02 | 支持明确的AdMob广告位/启用字段及MAX interstitial/rewarded ID映射；排除开屏、Banner、原生、业务UUID及广告源参数 | 不根据任意JSON字符串猜广告位；仍经过平台、ID格式和类型冲突检查 |

源码：`max_preferences.py`、`mediation_config.py`、`firebase_ad_config.py`。

## 六、AppsFlyer Key：独立校验

- K01：字符范围 `[A-Za-z0-9_-]{8,128}` 只作格式筛查；排除字段名、占位值、纯数字时间戳、UUID及明确设备序列号。不一刀切拒绝纯字母 Key。
- K02：`currentLangCode`、`devKey` 等字段名不能作为 Key。插件只输出 `Appsflyer SDK Key:` 标签时，工具仍视为来源未验证候选。
- K03：从真实 AppsFlyer 初始化参数的APK静态使用链、或明确 AppsFlyer 私有配置取得可追溯证据，才提升为已验证来源；多个可信来源值冲突时禁止自动回填。
- K04：通过格式及来源校验，不表示已向 AppsFlyer 服务端验证账号有效性。AF Key 不能证明聚合类型，也不能填入聚合 Key/广告位字段。

**插件建议：**采集宿主实际 `AppsFlyerLib.init` 的真实参数并记录来源，避免把反编译字段名、变量名当实参。不要在普通诊断日志中无差别复制所有凭证。

源码：`af_key_validation.py`、`appsflyer_dex.py`、`appsflyer_supplement.py`。

## 七、回放结果及故障分流

| 编号 | 当前规则 | 插件优化方向 |
|---|---|---|
| R01 | 回放按本轮目标、平台、格式和ID匹配实际展示/曝光证据；排除检测器转述、错误消息引用回调名、外包/旧进程记录 | 输出直接事件，明确事件发生源；不要转述旧日志制造成功 |
| R02 | 目前接受匹配的结构化展示回调及严格有类型的真实回调；符合要求的 `onAdRevenuePaid` 仍沿用曝光成功规则。并非所有成功路径都强制完整四事件链 | 建议统一输出load_start、load_success、display_start、display_success，并保留revenue/reward/closed各自事实；不能把建议说成现有通用门槛 |
| R03 | 加载成功、初始化成功或只有配置，不直接判回放成功；插屏和激励独立统计 | 同对象/请求回调关联，明确根ID、实际格式及真实展示阶段 |
| R04 | 本轮同包/PID的 `startTask → startShowAd → adMediation=null`，观察5秒且核对主PID；新调度、真实请求或展示会使旧失败失效 | 工厂创建失败应输出所选平台/SDK系列、类加载信息、异常原因、是否可重试，而非只返回null |
| R05 | 确认聚合对象未创建时保留参数、停止无意义ID轮换，进入环境复检；不能据此说广告位错误/无广告/闪退 | 修复插件内部创建失败；工具已识别该错误不等于插件已修复 |
| R06 | TopOn Auto-load禁手动load警告，需结合当前PID、同根ID/类型/会话的实际调用和失败后才判兼容问题；单条警告不够 | 按SDK自动加载模式使用对应接口，避免继续手动load或不断换ID |
| R07 | 实际调用链上的NoSuchMethodError、VerifyError、NoClassDefFoundError等分流SDK兼容/环境问题；不把所有应用异常归咎插件 | 核对SDK版本和ClassLoader；不能把兼容错误当普通超时反复等 |
| R08 | LevelPlay初始化时序、AdMob动态模块/隔离问题结合当前进程及新请求判断；No Fill只说明本次未填充 | 输出初始化完成、请求和失败原因；一次设备成功不代表其他设备必然成功 |

源码：`ad_replay.py`、`replay_callbacks.py`、`mediation_events.py`、`sdk_runtime_guard.py`、`replay_setup_guard.py`、`replay_progress_guard.py`。

## 八、建议插件统一输出的事件（尚未实施）

```json
{
  "schema_version": 1,
  "package": "example.target.app",
  "uid": 10001,
  "pid": 12345,
  "process_start": "本次进程启动标识",
  "session_id": "本次加载或展示会话",
  "platform": "tradplus",
  "sdk_family": "实际SDK系列",
  "sdk_version": "实际版本",
  "class_loader_id": "宿主实际类加载器",
  "ad_object_id": "广告对象关联标识",
  "root_placement_id": "真实SDK实参",
  "ad_type": "interstitial",
  "source": "runtime_sdk_constructor",
  "event": "constructor_observed",
  "network": "下游广告源，可空",
  "network_placement_id": "下游广告位，可空",
  "timestamp": "事件时间",
  "error_code": null,
  "cause": null
}
```

构造、初始化、加载、展示、收入、奖励和关闭分别记录；`ad_type` 建议同时保留SDK原始格式值。后台要求使用的ID/格式应另设配置字段，不能伪装成观测到的实际值。不能可靠关联的字段留空并说明原因。

## 九、实施优先级与验收

1. **真实调用采集优先。**先覆盖TopOn/ThinkUp实际初始化与类型入口、TradPlus精确构造/加载及延迟类加载；对支持版本建表，避免大量依赖静态字符串搜索。
2. **统一对象、会话及格式。**根ID与广告源ID分开，开屏与插屏分开，配置与运行时事件分开；修复遗漏和回放误判的共同根源。
3. **输出并修复明确的插件失败。**优先排查 `adMediation=null`、Auto-load调用不匹配、SDK版本/ClassLoader问题。补出参数不能解决对象创建失败。
4. **保留有界配置后备。**SDK缓存和远端配置按版本解析；不支持时输出未完成，让工具保留候选并安排补查。

验收按同一批保存样本做前后对照：新增可靠参数数、格式误判数、候选误提交数、展示误报/漏报数、失败原因覆盖率及耗时。增加以下反例：只有字符串无构造、开屏ID、下游网络ID、后台错误指定类型、跨包/旧PID/旧会话、冲突缓存、损坏/写入中数据库、仅加载成功、错误消息引用成功文字、插件先失败后真实恢复。

历史样本不能当成v68新实机验证：Storage曾恢复TopOn/ThinkUp策略；AidPDF数据库补出插屏并在历史单ID实测出现真实插屏展示，未验证激励；Boost补出APK候选但插件报 `adMediation=null`，仍未因此回放成功。

当前v68验证记录为61项新增针对性用例、2980项非窗口回归通过；不是识别率提升百分比，也不是插件已实现上述建议的证明。证据索引：`UPDATE_NOTES_2026-11-02.md`、`diagnostics/mediation_recovery_v68_20261030/validation_summary.json`。
