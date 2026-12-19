# AGENTS.md — MoviePilot-Plugins 工程架构与运维约定

本文件为 `eitelkeit0708/MoviePilot-Plugins` 仓库的架构事实与工程工作约定。改动任何插件、清单或测试前，先核对对应插件目录内的 `README.md`、`ACCEPTANCE.md` 与现行契约测试。

## 1. 项目定位与架构演进背景

本仓库同时维护 MoviePilot V2（`plugins.v2/` + `package.v2.json`）与 MoviePilot V3（`plugins.v3/` + `package.v3.json`；fnOS 线上宿主运行版本为 `MoviePilot v3.3.3` / Python `3.14.7`，市场最低契约基线 `>=3.2.4,<4`）。

### `subscriBetter` 单体止损与现行架构准则

- **冻结原型资产**：`.worktrees/subscribetter-v3/plugins.v3/subscribetter/`（39+ 模块、独立 SQLite 15+ 表、95 个接口）与 `docs/subscribetter/`、`.archify/` 记录了早期重型一体化方案的完整设计与 200 场景验证基线。**禁止修改 `docs/subscribetter/design-v1.2-20260917/` 内原始解包文件**（以免破坏 SHA256 基线校验），也**禁止重启单体“第二宿主”路线**。
- **核心教训**：`subscriBetter` 曾试图将原生订阅强置 `state="S"` 当配置壳、绕开原生 `RuleParser` / `DownloadChain` 自建词典序评分与文件清单直控、热补丁宿主内部 Meta 函数（`_build_python_meta_info` / `_meta_from_rust`），并把 115/CD2/STRM/Emby 全部耦合到同一套跨库状态机中，导致“在 MP 内重造第二宿主”，跨库无联合事务且对外部懒读超时与宿主升级极脆。
- **现行演进准则**：**顺应 MoviePilot V3 原生架构**（原生 `SubscribeChain`、分类与优先级规则组、公开 `ChainEventType` / `EventType` 钩子），把需求拆分为单一职责的薄增强插件，与社区成熟 V3 插件协同运作。

## 2. fnOS 线上业务链路与插件分工矩阵

线上（fnOS `moviepilot-v3`）共运行 13 个启用插件（`ImdbSource`、`DouBanWatching` 及 5 个国内平台探索插件已按官方两步流程停用，消除 403 抢跑与 `dispatcher.py` 广播日志风暴），形成“上游发现 -> 原生规则选源与洗版治理 -> 本地硬链接缓冲 -> 115/CD2 移交 Symedia -> Emby 入库反哺”的三段式闭环：

```text
[自建 RSSHub / 榜单] ──> DoubanRankPlusOptimized (2.4.7, local_only) ──> 基线回填 + 创建原生洗版订阅
                                  │                                             │
[ChatGPTPlusUltra 1.4.4] ──(NameRecognize 兜底)──> [MP V3 原生规则组 + 下载整理] <──┘ (ResourceSelection 防错配+同组亲和)
        (仅 name/year)            │                      ▲
                                  ▼                      │ (SubscribeCompletionCheck + 巡检)
[SubscribeAssistantEnhanced 0.7.14] ──(best_version_type=no，专注死种超时/暂停/扩集/纠错)
                                  │
                                  ▼ (link 硬链接到 2 条本地缓冲目录：入库 / 涂佩)
[SymediaBatchBridge 2.1.8, local_only] ──(ffprobe残片拦截+防降级/防重复闸门 -> SHA1 -> 60m延迟 -> 24次秒传/OSS续传 -> 防降级/防重复闸门 -> CD2 整目录移交)
                                  │
                                  ▼ (/transfer/*)
[Symedia (normal+always)] ──> [Emby] ──(mediaserver_sync 入库季集 + MediaServerMsg 通知)──> 反哺洗版完结核验
```

| 插件 / 模块 | 位置与版本 | 线上状态 | 核心职责与真实协同边界 |
| :--- | :--- | :--- | :--- |
| `DoubanRankPlusOptimized`（豆瓣榜单订阅Plus优化版） | `plugins.v3/doubanrankplusoptimized/` (`2.4.7`)<br>`plugins.v2/doubanrankplusoptimized/` (`1.0.11`) | 线上 V3 启用（`local_only`） | 自建 RSSHub 榜单解析（`URL@@TYPE`）、数字片名保留与隐形控制符清理、来源感知 `(media_source, media_id)` 建订；支持电影独立滚动年份窗口与未来画饼片屏蔽（不影响老剧追新季）、豆瓣剧集续季/副标题按年份季精准映射 TMDB 与全路径 `require_tmdb` 禁建 `douban` 孤儿门禁（含历史等待重试平滑升级至 TMDB 与建订终极不变量）；按 `_subscription_owners` 兼容接管现名、旧署名 `"豆瓣榜单Plus优化版"` 及主实例无署名活跃洗版订阅；内置四维洗版治理（Emby 核验 + STRM 真规格基线单调回填：保留原名语义空格追加通用官组探针，使 `GeneralFilter` 黑名单组/720p 继续判 1，合规非白名单组与无组名老归档拿真实规则规格分不扣 `pri-1` 也不伪造 `VCB-Studio`；建订入口与洗版退出统一生命周期：缺季/缺集必补齐，对 Emby 齐套且已播完超洗版期且全部合规的历史老季/老剧跳过不复活；按电影/剧集池隔离同名 TMDB ID、线上已切单池入库并关闭双池路由、`ResourceSelection` 同名老片/老剧三层防错配护栏（显式锁定 `media_source=TMDB`）与同档制作组亲和）；拦截 `SubscribeCompletionCheck` 确保完结且 Emby 齐套前不提前完成，执行订阅时限（`360/180/90` 天）、洗版时限（`180/90/45` 天，锚定 `wash_ready_since`）与缺失失败下载恢复（`recovery.py`），巡检识别启用 24h 实例缓存并复用宿主缓存。V3 含 Vue 3 前端。 |
| `SubscribeAssistantEnhanced`（订阅助手增强版） | 第三方 V3（InfinityPacer, `0.7.14`） | 线上 V3 启用（`bound`） | 通用订阅运维守卫：线上**显式关闭自身自动洗版（`best_version_type="no"`）**避让豆瓣插件；负责下载超时/死种监控删种重搜（保护 `H&R`）、待定与播出间隔暂停、无下载超期清理（`365/180` 天）、平衡完结守卫与站点扩集证据、识别守卫审计与 12h 自动纠错。 |
| `SymediaBatchBridge`（115秒传助手） | `plugins.v3/symediabatchbridge/` (`2.1.8`)<br>`plugins.v2/symediabatchbridge/` (`1.10.0`) | 线上 V3 启用（`local_only`） | 接管 2 条 MP `link` 整理缓冲路线（`入库` / `涂佩`；原 `追更`/`115upload`/`updatingshows` 链路已整体退役并合入主池）；按作品/季/集齐套视频与外挂字幕（含电影同种子站点外挂字幕放行）并持久化 `batches.sqlite3`（V3 启用 WAL 及终态孤儿 `content-proof`/超期高频活动零丢失清理与受锁 `VACUUM`）；内置轻量化 `ffprobe` 物理时长残片拦截（按文件签名缓存每文件仅探 1 次，正常正片零外部查询，可疑短片走 MP 缓存 TMDB → Emby `RunTimeTicks`（跳 Season 0 与 5s 短超时）二级核验，拒绝试看残片上传与覆盖、按库内基线恢复或回退 MP 订阅并内置 24h 单集熔断防镜像风暴、即时清理残片硬链接并按文件推送告警）与上传前/移交前双向单调防降级及完全重复件防卡滞闸门（对齐 MP 原生规则真规格打分：保留原名语义空格追加通用官组探针，使 `GeneralFilter` 黑名单组/720p 继续判 1，合规非白名单组与无组名老归档直接拿真实规格分不扣 `pri-1` 也不伪造 `VCB-Studio`；按电影/剧集池隔离同名 TMDB ID、隔离涂佩等专属路线、容错 CD2 FUSE 抖动，跳过媒体库已存活的同字节完全重复已归档件防止 Symedia 源路径历史去重死锁）；首次 HASH 后延迟 60m，115 秒传按小时重试 24 次，未命中转原生 115 OSS 分片续传；齐套后通过 CloudDrive2 整目录（含 `{tmdb-id}`）移交 Symedia 输入目录（Symedia 采用 `normal+always` 同级直覆自动删旧），确认后清理本地整理硬链接副本并回收云端退役空目录及批次外层空壳。含 Vue 3 前端。 |
| `ChatGPTPlusUltra` | `plugins.v2/chatgptplusultra/` (`1.4.4`) | 线上 V3 兼容加载（`bound`） | **禁止**创建 `plugins.v3/chatgptplusultra/` 副本；仅监听 `NameRecognize`（MP 主程序未识别时触发），调用 `deepseek-flash` 返回严格文本证据校验的 `name/year`（原生季集解析前剥离尾部内联 `[副标题]` 防电影编号污染，清理末尾独立“第X季/Season X”标记）；分层缓存（传输失败 `30s`、格式异常 `negative_ttl` 默认 `600s`、确定性语义拒绝/放弃 `rejection_ttl` 默认 `21600s`）；内置聊天已关闭（由 MP V3 原生 Agent 覆盖）。 |
| MP V3 原生规则与整理链 | 宿主原生（`UserFilterRuleGroups` / `CustomFilterRules` / `Directories`） | 线上核心 | 承担选源与洗版过滤（`前置过滤` + 14 个影视分类规则组（含拆分后的`国产综艺`/`外语综艺`） + 23 条自定义规则（含 `MultiSub` 与区分真无损音轨 `TrueLosslessAudio` / `LosslessAudio`））与下载整理硬链接输出，不再由插件硬改订阅 `include` 锁死画质。 |
| 其他社区协同插件 | 第三方 V3（`bound`） | 线上启用 | `TvdbDiscover`（2.1.1）、`BangumiDailyDiscover`（3.0.0）、`MediaServerMsg`（2.1.4）、`AutoSignIn`（3.0.10）、`SiteRefresh`（1.2）、`DownloadTorrent`（3.0.0）、`TrackerEditor`（2.0）、`PluginAutoUpdate`（2.0.3）、`PluginManagerVue`（3.0.0）；`ImdbSource`（2.1.5）、`DouBanWatching`（1.9.9）及 5 个国内平台探索插件（`CCTV`/`咪咕`/`芒果`/`B站`/`腾讯`）已停用。 |
| `SubscribeAutofill` / `ShortPlayMonitorMod` | `plugins.v2/subscribeautofill/` (`3.18`)<br>`plugins.v2/shortplaymonitormod/` (`1.9`) | 仅 V2，线上未启用 | `SubscribeAutofill`（3.18 后仅在下载后复检规则并回填制作组/站点）；`ShortPlayMonitorMod`（独立短剧刮削整理）。两者当前均未迁 V3。 |

## 3. 已知架构边界与开发约束

### 跨插件与宿主交互边界（线上实测要点）

1. **禁止重造宿主核心链**：新增能力优先依托 MP V3 原生规则组、公开 `ChainEventType`（如 `ResourceSelection`、`SubscribeCompletionCheck`）或 `EventType`（如 `DownloadAdded`、`TransferComplete`）做薄钩子。严禁把原生订阅强置 `state="S"` 自建平行调度器，严禁热补丁宿主内部 Meta 函数，严禁跨插件与宿主 DB 造双写分布式事务。
2. **历史订阅署名兼容性**：线上活跃订阅除现名 `"豆瓣榜单订阅Plus优化版"` 外，还留存早期 V2 插件名 `"豆瓣榜单Plus优化版"` 创建的历史订阅及少量手动/空署名洗版订阅。调整 `DoubanRankPlusOptimized` 的 `_subscription_owner` 匹配、完成核验或时限巡检时，必须考虑历史署名兼容并评估与 `SubscribeAssistantEnhanced` 规则（如 `SubscribeCompletionCheck` 链式拦截、`no_download_actions`）的叠加影响。
3. **`recognize_media` 广播开销控制**：线上已停用 `ImdbSource` 及 5 个国内平台探索插件（`CCTV`/`咪咕`/`芒果`/`B站`/`腾讯`），仅保留 `TvdbDiscover` 与 `BangumiDailyDiscover`，实测 `dispatcher.py` 识别广播已清零；后续若重新启用探索插件，需留意巡检高频 `recognize_media(..., cache=False)` 的广播放大效应。

### 插件工程与 V2 / V3 SDK 规范

- **命名与分身隔离**：插件子目录名必须为插件类名全小写，主类在 `__init__.py` 中定义，生产运行命名空间为 `app.plugins.<plugin_id>`。支持分身（clone）的插件必须按实例隔离配置、数据目录、定时服务 ID 与 API 路由，不在模块级共享可变业务状态。
- **V2 与 V3 SDK 边界**：
  - `plugins.v2/*`：使用 `app.plugins._PluginBase`、`app.core.*`、`app.utils.*`、`app.log.logger`，第三方依赖声明在 `requirements.txt`。
  - `plugins.v3/*`：优先从稳定 `app.sdk.*`（`app.sdk.plugin`、`app.sdk.events`、`app.sdk.logging`、`app.sdk.config`、`app.sdk.media`、`app.sdk.network`、`app.sdk.queries`）导入；媒体身份与订阅创建必须显式传递来源感知的 `(media_source, media_id)`（严禁向原生订阅接口传旧版裸 `tmdbid` / `doubanid` 关键字参数，禁止合并不同来源的相同数字 ID）。
- **持久化与云端写操作安全**：
  - 升级迁移（如 `batches.sqlite3` 或豆瓣 `history`）必须在锁保护下幂等原地执行，并在首次写变更前自动备份原数据（如 `batches.sqlite3.pre-v3-media-identity.bak`、`history_legacy_backup`）；禁止以新建空库或清空重试/分片回执代替迁移。
  - 对 115 初始化、创建目录、CD2 移动等非幂等云端写请求禁止隐式自动重定向或断线盲目重发；回执不明时先查询核对，限流（429）遵守持久化共享冷却。
- **前端构建（Module Federation）**：
  - 插件前端位于各自 `frontend/`（Vite + `@originjs/vite-plugin-federation`），构建输出至 `../dist`（暴露 `./Page`、`./Config` 等 `remoteEntry.js`）。
  - `vue` 与宿主共享（`generate: false`），**禁止**将 `Vuetify`、`MDI` 或全局主题样式打包进插件产物。修改 `frontend/src/` 后必须在对应 `frontend/` 执行构建更新 `dist/`。

## 4. 发布与市场清单契约（`tests/v3/test_release_contract.py` 门禁）

每次变更插件版本、清单或元数据后，必须满足以下硬约束：

1. `SymediaBatchBridge` 与 `DoubanRankPlusOptimized` 在 `plugins.v3/<id>/__init__.py` 中的 `plugin_version`、`plugin_name`、`plugin_desc`、`plugin_author` 字面量必须与 `package.v3.json` 完全一致。
2. `package.v3.json` 的主版本号必须等于 `package.v2.json` 对应插件主版本号 `+ 1`，且 `package.v2.json` 中这两项必须显式设置 `"v3": false`。
3. `package.v3.json` 的 `system_version` 须包含 `3.2.4` 且排除 V2（如 `">=3.2.4,<4"`）；`history` 首键必须等于当前 `version` 且按版本号严格降序排列。
4. `plugins.v3/<id>/pyproject.toml` 必须设置 `dynamic = ["version"]` 且不写静态 `version`；`plugins.v3/<id>/` 下**禁止存在** `requirements.txt` 或 `uv.lock`。
5. `package.v2.json` 中的 `ChatGPTPlusUltra` 不得设置 `"v3": false`，且 `system_version` 须兼容 `3.2.4`（同时不得存在 `plugins.v3/chatgptplusultra/`）。

## 5. 测试与构建命令

- **进程隔离要求**：各离线测试套件会在 `sys.modules` 中注入不同的宿主 SDK 替身（fake `app.*`），**必须按套件分独立进程执行**，切勿在单次 `pytest` 命令中混跑不同插件目录。

```powershell
# 1. V3 发布清单与源码元数据门禁（本地 Python 3.12）
python -m pytest tests/v3/test_release_contract.py -q

# 2. V3 115秒传助手离线契约测试
python -m pytest tests/v3/symediabatchbridge -q

# 3. V3 / V2 豆瓣榜单订阅离线回归
python -m unittest discover -s tests/v3/doubanrankplusoptimized -p '*_regression.py' -v
python -m unittest discover -s tests/doubanrankplusoptimized -p '*_regression.py' -v

# 4. V2 ChatGPTPlusUltra 与 SubscribeAutofill 离线回归
python -m pytest tests/chatgptplusultra -q
python -m pytest tests/test_subscribeautofill.py -q

# 5. V2 SymediaBatchBridge 离线套件（依赖 apscheduler / clouddrive2-client 等，使用专用测试虚拟环境）
& 'dist\sbb-tests-20261016\Scripts\python.exe' -m pytest tests/symediabatchbridge -q
```

- **官方 V3 宿主容器测试**（仅在关闭网络、不挂载生产目录与凭据的隔离 `jxxghp/moviepilot-v3:3.2.4` 容器内执行）：

```sh
MP_V3_TEST_HOST=1 python -m pytest --rootdir=tests/v3 --confcutdir=tests/v3 tests/v3/test_native_plugins.py tests/v3/chatgptplusultra -q
```

- **前端测试与构建**（进入对应插件 `frontend/` 目录）：

```powershell
npm ci --ignore-scripts
npm test        # 仅含 test 脚本的前端（如 plugins.v3/symediabatchbridge/frontend）
npm run build
```

## 6. 仓库已知坑点与安全红线

- **`.gitignore` 全局忽略 `test_*.py`**：根 `.gitignore` 配置了全局 `test_*.py` 忽略，仅通过 `!tests/v3/...` 等白名单放行部分路径。新增任何 `test_*.py` 文件时，务必执行 `git check-ignore -v <file>` 核查，并在 `.gitignore` 补充 `!` 白名单后再提交，防止测试被静默忽略。
- **本地凭据与日志脱敏**：本仓原本地凭据（`/fnos.txt`、`/docs/subscribetter/deployment/runtime.env`）已迁入只读 1Password Vault `Agent-Ops`（`~/.config/agent-ops/media.env.op` / `fnos.env.op`），远程提权走 `fnos-sudo`、凭据注入走 `op-agent run`，禁止在仓库内重新落盘明文凭据；插件日志及文档严禁输出密码、API Key、Authorization/Bearer、Cookie 原文或私密连接串。
- **双宿主互斥、基线同步与验收边界**：V2 与 V3 宿主（或测试容器与生产容器）严禁同时挂载或消费同一份队列、115/CD2 目录及通知渠道（V3 安全模式仍会初始化通知模块）。线上自有插件为 `local_only` 部署，改动或部署前须核对线上 `/app/app/plugins/<id>` 与本地 Git 状态；留意线上 `PluginAutoUpdate` 对非本地绑定插件的更新范围。离线单测与无网容器测试不代表真实 115 上传、CD2 移交或 Symedia 归档验收。
- **工作区路径拼写**：本机仓库父目录真实名称为 `d:\projetcs\MoviePilot-Plugins`（注意 `projetcs` 拼写），引用绝对路径时保持原样，切勿擅自改成 `projects`。
