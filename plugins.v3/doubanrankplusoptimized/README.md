# 豆瓣榜单订阅Plus优化版 2.4.7 (V3)

V3-only port of `DoubanRankPlusOptimized` 1.0.11. Preserves the accepted V2
workflow: RSS parsing/filtering, year/rating checks, movie wash with
`best_version=1`, per-episode TV wash with `best_version_full=0`, all-season
loops with season dedup, failure retry schedule, and history dedup.

## V3 changes
- Imports from stable `app.sdk`; subscribes with explicit
  `media_source`/`media_id` (never `tmdbid`/`doubanid` kwargs).
- Persisted identity uses a source-aware pair; TV season behavior remains
  deliberately TMDB-only. RSS subject IDs/URLs remain source-specific protocol.
- On init, history identities and success targets are migrated idempotently.
  The original history is backed up under `history_legacy_backup` before any
  replacement; a migration summary is stored under `history_migration`.
  Existing valid pairs win, conflicting legacy data is retained with an explicit
  marker, and invalid/unidentifiable rows are preserved.
  Only recognized legacy TMDB IDs backfill the primary pair. An RSS Douban subject
  ID stays RSS metadata, so an old unrecognized item can still be recognized and retried.
- JSON plugin APIs declare response models. Migration endpoints return the V3
  envelope; HTTP migration input unwraps an envelope only at the boundary and
  still accepts legacy raw V2 payloads.
- Class/plugin ID, config/data keys, auth modes (`bear`/`apikey`) and clone IDs
  are unchanged.
- Movie-only rolling year window (`movie_recent_years`) and future-year filter
  (`movie_skip_future`, automatically unlocking when the release year arrives
  and the movie re-enters RSS) filter old/unreleased movies without affecting
  returning TV seasons.
- Strips invisible Unicode format characters (`Cf`) from RSS titles, resolves
  Douban TV sequel/subtitle entries to the exact TMDB season by release year
  (single-season target only, with sibling episode-count disambiguation), and
  supports `require_tmdb` across all paths (including legacy `SEASON_UNKNOWN`
  history retries with smooth Douban-to-TMDB upgrade and a final subscription
  invariant) to prevent `media_source="douban"` orphan subscriptions.

Minimum considered host: MoviePilot 3.2.4 (`dist/mpv3-audit-20261106/host-v3`).
No production deployment or network validation is performed here.

## 历史页面

- 默认每页显示 20 条，按处理时间倒序，可改为 50 或 100 条并翻页。
- 可按指定日期或日期范围筛选。日期使用插件记录的 MoviePilot 时区，范围包含起止两天。
- 卡片统一尺寸，逐季结果及重试安排可在「处理详情」中查看。海报地址来自 MP 识别结果，豆瓣 CDN 海报由 MP 缓存代理加载。
- 缺少正式季信息或有效集数时，快速重试结束后每天在榜单任务中复查，兼容旧版已耗尽重试次数的历史。留在配置中的来源即使已不再列出该条目，也可依据原记录继续复查。
- 前端源码在 `frontend/`，运行 `npm ci` 和 `npm run build` 生成 `dist/assets/`。

## 洗版管理

- 新订阅仍由 MoviePilot 创建和执行。电影默认洗版，剧集默认分集洗版。
- 按 MoviePilot 保存的创建者识别本插件已有订阅，并兼容纳管旧版“豆瓣榜单Plus优化版”署名历史订阅（含普通与洗版订阅的完结核验、到期清理与完结收尾），以及可选纳管空/无署名活跃洗版订阅（分身保持隔离，仅主实例以受控超管作用域处理无主行）。
- 库内质量基线回填与完结跳过：建订前与巡检期依据本地 STRM 文件名（自动归一化非 Remux BluRay 的 H.265/H.264 编码标识及无动态范围标签的 4K UHD Remux HDR 标识；未直命规则时保留原文件名并以空格追加通用官组探针，使 MP 原生 `GeneralFilter` 黑名单组与 720p/劣质源继续判 `1`，而合规非白名单组与无组名老归档直接拿真实规格分、不扣减 `pri-1` 也不伪造 `VCB-Studio`）调用 MP 原生规则组评估现有版本优先级，单调回填 `current_priority`/`episode_priority` 与 `note`；建订前若媒体库已 100% 齐套且确认完结，达到最高优先级（100 分）或完结日期已超配置洗版期且全部集数均为合规画质（`> 1`）时直接跳过冗余洗版建订（缺季、缺集或含低清/黑名单源的老季仍照常建订补齐/洗版）。
- 追更/完结双池智能路由：针对电视剧按分季物理池归属及完结态自动分流主库与追更池保存路径，避免已完结季度被二次投入追更池引发跨池重复。
- 同名老片/老剧防错配护栏（`guard_tv_remake_mismatch`）：监听 `ChainEventType.ResourceSelection`，对电影与剧集启用三层防错配过滤（显式跨类型拦截、发布时间物理因果下限、副标题版本年份冲突过滤且自动豁免修复/重映/奖项/生卒年、以及锁定 `media_source=TMDB` 的无年份别名/副标题独立消歧），拦截同名老片/老剧串台而不误杀新片与老片洗版。
- 同档制作组亲和：监听 `ChainEventType.ResourceSelection`，在不降低优先级也不丢失缺集覆盖的前提下，同档内优先保留本季已下载历史中的主流制作组，减少同季混组重下。
- 洗版巡检识别启用 24 小时实例级媒体缓存并默认复用宿主识别缓存，仅在电影已入库但上映日期尚未达标时按需强制刷新，避免对第三方探索插件高频重复广播。
- 电影已发行且入库，或目标季已确认完结且完整入库后，才允许自动完成。当前季须有明确完结状态，已有后续季播出的旧季也须核对官方集数和播出日期。媒体库条目还须匹配来源和 ID。
- 订阅时限从创建时起算，默认电影 360 天、全集 180 天、分集 90 天。到期仍未确认达成时，只移除活动订阅，保留已有历史、下载任务和媒体文件。
- 洗版时限从确认完结且完整入库起算，后续下载会延长计时。默认电影 180 天、全集 90 天、分集 45 天。已有配置与计时保留，任何期限设为 0 表示不限。到期和最高优先级自动完成均重新核验完结与入库。
- 暂时查不到媒体时保留洗版起算记录。季中停播标记会阻止自动完成。下载任务已确认缺失、未整理成功且媒体库缺少对应内容时，恢复对应的候选搜索。

## Test

```powershell
python -m unittest discover -s tests/v3/doubanrankplusoptimized -p '*_regression.py' -v
python -m unittest discover -s tests/doubanrankplusoptimized -p '*_regression.py' -v
```

The V3 workflow suite uses offline host fakes. The controller also verified the
real MP 3.2.4 SDK, initialization, native subscription-create argument boundary,
and legacy failed-history recovery in an isolated network-disabled container.
No real RSS refresh, media-provider request or subscription database write was performed.
