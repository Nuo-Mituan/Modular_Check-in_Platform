# Changelog

## [Unreleased]

### Fixed

- 登录成功仅重置该用户的失败计数，未知用户名对应的独立 IP 限流不受影响；调度器改为通过 APScheduler 执行器扩展点跟踪在途任务，关闭时可安全等待而不依赖私有 Future 集合。
- 日报提交时一并登记发送期间到达的定时结果。模块和分组补发按原业务日去重，重启后核对原渠道和目标配置再发送，保留已发摘要和统计。

- 自定义推送驱动在活动文件原子替换后切换内存版本，发布失败可重装。列表、删除预检、配置读写和首次加载不会在事件循环中等待驱动锁或扫描磁盘。

- 提前规划凌晨开始的分组随机窗口，兜底不会推迟到窗口外。加入执行分组时同步取消原独立计划，托管期间不能重新生成独立计划。
- 日报使用同一批计划、成员和模块计算预期数与串行预算。仍待规划的当日执行分组会阻止提前汇总，投递认领时再次核对。

- 同步账号超时或取消后等待工作线程退出再卸载与放行。启动提交中断时核实原执行并恢复重试认领，已接管的任务继续负责收尾。
- 分组依据已提交的成员结果继续执行，清理历史不影响成功数。分组错误由路由统一映射，原有状态码和提示保持不变。

- 修复日志队列满时普通输出阻塞事件循环的问题。写线程遇到临时故障后会自动探测恢复，无需等待推送审计。
- 执行日志暂时不可读时，详情提示重试，实时日志从最后收到的片段续传，避免提前显示执行结束。执行记录支持按“测试执行”筛选。
- 过期清理按已结束的执行编号一起删除记录和正文，失败时一并回滚。运行中任务的早期输出不会因保留期清理而丢失。
- 扫描遇到并发删除、覆盖安装或安装回滚时会重新读取目录。多个模块共用同一物理目录时，拒绝覆盖和带文件删除，仍可指定 `delete_files=false` 仅移除记录。
- ZIP 上传按表单标识、顶层目录或文件名确定目标，提交前检查目录声明和加载结果。提交失败时恢复原代码，提交成功后只重试收尾。服务重启时先恢复中断的安装，再扫描和调度。
- 在模块详情页切换模块或离开页面时，自动关闭该模块的删除和清空记录确认框。旧请求返回后不会跳转或刷新新页面。清空提示明确说明会删除已完成记录和日志正文，保留运行中的任务。
- 升级旧格式推送配置时保留并发保存的新值，不会提交调用方的其他修改。首次同时保存推送渠道和统一推送兜底时间时，两组设置均可保存。
- 手动执行分组可在后台运行。页面刷新后继续显示进度，重复点击复用当前任务。原有同步调用继续可用。
- 推送中心可筛选分组独立推送和等待补发的记录。刷新后显示实际补发结果，未知状态保留原值。
- 模块 ZIP 上传提示和大小校验使用服务端配置。旧服务缺少上限信息时，页面交由上传接口判断。
- 统一单账号导入和执行的超时预算，保留网络超时重试、取消和截止处理。分组详情和模块目录共用执行归属与计划查询，按批读取成员和计划。
- 按确认时间分批清理过期的推送审计回执。去重记录至少保留 30 天，日志保留期更长时随之延长。未确认和认领中的事件继续保留。
- 日志回放中断、请求取消和发送异常都会释放订阅。慢客户端的队列溢出后，服务端按游标补读环形日志中仍保留的片段，避免漏行和重复显示。
- 实时日志断线后从最后收到的片段重连。只有服务端确认成功或失败才结束显示。关闭抽屉或切换记录后，旧请求和重连任务不会覆盖新日志。
- 短任务在首次读取日志前结束时也会刷新运行状态。执行完成只更新模块摘要与日志列表，保留未保存的参数、账号顺序和时间设置。
- 统一推送的完成审计在正文落库后才确认。写入失败可重试，并发消费和确认前重启不再重复写入。保留审计级别和批次关联。
- 日报主发送和兜底共用投递租约，过期的发送者无法覆盖新结果。兜底失败后当日保留失败状态和明细，已送达、失败及无需发送分别统计。
- 日报按实际账号数、账号间隔上限和串行分组成员计算时间。预期项和状态计数同步更新，清理明细后保留已发送的摘要。
- 改期、启停、重生成、扫描和分组变更后刷新日报。启动时先恢复执行计划，旧回调不会提前汇总。设置已保存但刷新失败时页面提示待刷新，调度器自动重试。
- 执行结果和下次重试一起提交。提交未确认时关闭实时日志流，保留可恢复的重试，避免误发成功通知。内存调度注册失败后按数据库中的时间恢复。
- 在工作线程读取执行配置和导入模块，隔离同名辅助文件。账号超时和重试截止时间覆盖导入阶段，迟到的入口不会执行。
- 修复午夜模块和 00:05 及以前固定分组可能漏跑的问题。定时回调只认领原计划，改期、重新生成、重复派发和服务重启都不会重放已执行的计划。
- 手动分组按手动来源记日志，成员和重试保持静默。长时间执行的分组保留日报位置，跨午夜完成和迟到补发都归入原计划业务日。
- 修复并发扫描时的保存点回滚和 SQLite 写锁竞争。目录改名后重复扫描保留原模块、参数和计划，目录归属冲突会明确报错。
- 修复模块文件损坏后仍显示待执行、无法暂停的问题。扫描异常时停止调度，修复重扫后恢复有效计划。列表和详情页均可主动暂停异常模块并取消重试。
- 限制空闲分组锁的缓存数量。成员变更与模块执行、删除共用锁，SQLite 保证模块至多属于一个执行分组。旧库存在重复归属时保留成员并提示核对，普通分组仍支持多重归属。
- 切换分组时清空原分组的表单和选择，加载完成前禁用写操作。旧请求和确认框不会覆盖新分组、继续添加成员或触发跳转。
- 首次开启 Chrome 同步时返回已保存的开关状态。模块切换和全局版本保存后，迟到的响应不会回退开关、版本输入框或缓存。
- 修复锁缓存满时同一业务键可能取得不同锁的问题。删除与执行启动互斥，旧任务无法回写到同编号的新模块。
- 删除模块时一并清理 Chrome 同步开关和执行日志正文。目录移动或数据库提交失败时保留原计划和重试任务。
- 清空日志时在同一事务中删除已完成记录及正文。SQLite 执行编号不再回用，旧清理定时器也不会关闭新日志流。
- 后端运行与开发环境统一使用 Pillow 官方修复提交，修复 ImageMath 整数计算可能导致进程异常退出的问题（CVE-2026-137940）。Docker 和 CI 已补齐源码编译依赖。
- 前端将 Axios 升级到 1.23.0，限制请求使用配置的 API 基址，修复请求可能指向其他主机的问题（CVE-2026-144616）。移除仍锁定旧版 Axios 的 pnpm 锁文件。
- 补齐 Vite 与 Vitest 共用的 Element Plus 自动导入配置，修复组件测试启动失败和重复运行 Node 日志测试的问题。
- Chrome 同步测试改用临时配置，消除对可选模块的依赖，并验证移除版本参数后平台能识别模块已不支持同步。
- 隔离统一推送测试产生的跨日批次、审计记录和损坏配置，消除日期与执行顺序对补发测试的影响。
- 补齐超时重试成功后清理历史记录的契约标识，恢复 GitHub Actions 质量检查工作流。

## [1.1.3] - 2026-12-15

### Added

- 模块因连接或请求超时失败时，从每次执行结束起等待 1 小时，只重试仍超时的账号，直到成功或出现其他失败原因。开启统一推送时，重试受原执行日的兜底时间限制。
- 执行日志新增“超时重试”筛选项。自动重试全部成功后，本轮只保留最终成功记录，清理此前的超时失败记录及正文。

### Changed

- 项目许可证由 MIT 改为 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE)，Docker 镜像随附许可全文。
- 运行概览“最近执行”调整为“最近失败”，仅展示最近执行失败的记录。
- 运行概览的待执行计划与“即将执行”列表按执行分组聚合展示；组内模块不再单独显示，执行分组不重复出现。
- 恢复模块本地 `.svg` 图标支持：`defusedxml` 净化 + `resvg-py` 栅格化为 PNG，远程 SVG 代理同样转 PNG；SVG Data URI 仍不支持。
- 执行分组下期计划改为执行日 00:05 生成（与普通模块计划刷新节奏一致）；执行结束后不再立即刷新下一期时间。
- 执行分组增加整点调度补偿与计划任务异常重试，避免 00:05 计划丢失后下期时间长期为空。
- 执行分组当天执行完成后，“下次执行”在下一期计划尚未生成前显示“已执行”，不再显示“未安排”。
- 模块目录新增普通分组与执行分组；执行分组支持每日执行时间、严格顺序、失败停止与组内模块执行时间屏蔽。
- 执行分组支持与模块一致的随机时间窗/重复周期，以及组级统一推送、独立推送；组内模块自身推送被屏蔽。
- 分组支持自定义简介；已归入分组的模块从模块目录一级列表隐藏；执行分组支持重新生成执行时间。
- 执行分组详情显式展示本期执行时间，重新生成按钮移入分组设置；执行分组内模块的执行时间/推送控件在模块详情页置灰。
- Dashboard API 增加可选 recent_status 过滤参数，保持默认响应兼容。

### Fixed

- 修复 `.dockerignore` 排除 `LICENSE` 导致 GitHub Actions 中 Docker Buildx 构建失败的问题。

## [1.1.2] - 2026-11-28

### Changed

- Python 运行时、Docker 构建、CI、ruff/mypy 目标迁移到 Python 3.13。
- 开发依赖升级为 pytest 9.2.0 + pytest-asyncio 1.5.0，修复安装冲突。
- Pillow/redis/hypothesis 下限提升到具备 cp313 wheel 的版本。

### Tests

- 固定长链路 API 集成测试时钟，消除跨午夜偶发失败；新增 freezegun。

### Backend

- FastAPI 0.165.0、Uvicorn 0.55.0、SQLAlchemy 2.1.9、aiosqlite 0.22.1。
- APScheduler 3.11.3、cryptography 50.0.2、pydantic-settings 2.16.3。
- httpx 0.29.0、python-multipart 0.0.34、Pillow 13.0.0、redis 8.2.0。
- ruff 0.17.6、mypy 2.4.1。
- 显式保持 SQLite NullPool，避免 SQLAlchemy 2.1 默认 QueuePool 改变连接语义。

### Frontend

- 升级 overrides：minimatch 11.0.10、glob 14.0.6，npm audit 0。

- Vue 3.5.46、Element Plus 2.14.9、Pinia 4.1.0、Vue Router 5.5.3。
- Vite 8.4.0、@vitejs/plugin-vue 6.0.11、Vitest 5.1.2、jsdom 31.0.1。
- 适配 Vite 8/Rolldown 的 manualChunks 配置，Node 要求 >=22.22.2。
- Element Plus 按需组件导入并移除全量图标注册，vendor JS 体积约减半。
- 抽取共享 Vite 插件配置，Vitest 与生产构建共用 Element Plus 自动解析。

### Docs

- `.cursorrules` / `.cursorrules.md` 合并迁移为 `AGENTS.md`。

### Fixed

- 模块预期执行时间日志按模块/日期/时间点去重，避免整点补偿每小时刷屏。
- 拆分 module_loader 的 validate_config 与参数归一化函数，全部后端函数低于 80 行。
- 拆分 Settings.prepare 与 schedules._ensure_current_locked，降低配置和调度生成耦合。
- 统一设置响应新增 plan_refresh_pending；刷新失败不再静默返回成功。
- 拆分 module_upload 安装流程与 migrate_modules 迁移流程。
- 保存统一推送超时设置后立即重算当天批次时间并刷新调度，避免新设置当天不生效。
- 统一推送增加“全部模块已完成立即触发”，同时保留 execution_timeout 主触发/兜底条件。
- 定时执行完成结果由执行器直接写入 push_pool，与通知渲染解耦，不依赖 sweep 采集。
- 提前发送成功后进入 sent 终态，阻止主触发/超时兜底重复推送。
- 修复 ruff F/E9 与 Python 3.13 目标下的 mypy 类型问题。
- 修复 import-linter CI 无效安装步骤。


## [1.1.1] - 2026-11-26

### Fixed

- 管理员强密码不再在重启时被重置为必须改密。
- 统一推送兜底失败不再触发 failed→failed 非法跃迁或重复发送。
- 账号返回消息在敏感上下文中完成精确脱敏。
- 发布脚本恢复 git_commit 溯源。

### Security / Async

- PBKDF2 校验移出事件循环；自定义驱动同步 send 移入线程。
- 可信代理默认仅 127.0.0.1，支持 TRUSTED_PROXY_IPS。
- 多账号模块拒绝 Chrome 同步。
- SQLite WAL/权限/ring 路径按 DATABASE_URL 解析。
- 模块导入临时 sys.path，导入后立即移除。

### Unified Push

- noop 批次重开时重置触发时间。
- 移除模块的池明细置为 skipped。
- outbox 达到最大尝试次数进入 dead 终态。


## [1.0.6] - 2026-10-31

### Removed

- **BREAKING (module authors only)**: removed module SVG icon support. `.svg` now returns
  HTTP 415 with detail `SVG 图标已停止支持，请改用 PNG 格式`; Base64 Data URI no longer
  accepts `image/svg+xml`. Decision: a hand-written SVG sanitizer as the sole defense has an
  unacceptable risk/benefit ratio, while rasterizing requires cairosvg/svglib plus system
  dependencies that are not being introduced in this release.

### Changed

- Unified the module icon format set to ico/png/jpg/jpeg/webp across backend suffix↔magic
  checks, frontend extension detection, rules, and documentation.
- Raster icons are always returned as `image/png`; icon responses now include an ETag,
  `Cache-Control: public, max-age=86400, must-revalidate`, and support `304 Not Modified`.
- Icon error responses may include an optional stable `code` field
  (`icon_format_default` / `icon_size_default`); status codes and detail text are unchanged
  (backward-compatible additive field).
- Frontend 413/415 icon messages remain scoped to `/modules/icon`; fallback is code-driven,
  while concrete backend detail (e.g. the SVG deprecation message) is shown when no generic
  code is present.
- `.cursorrules` and `.cursorrules.md` were merged into one authority; the latter is now a
  deprecated stub.
- Icon endpoint 403 detail no longer echoes internal directory names or regex details;
  status code remains 403 and full reason remains in logs.
- Remote icon URLs must use an extension in ico/png/jpg/jpeg/webp; `.svg` and other
  unsupported extensions are now blocked at the frontend and fall back without a
  network request.
- Unified frontend icon error handling in one shared function used by both Axios and
  ModuleIcon fetch paths (generic codes fall back to fixed copy; concrete details win).

### Migration

- Replace `config.json` `icon` references ending in `.svg` with PNG (recommended), JPG/JPEG,
  WebP, or ICO. The repository scan found no existing module SVG icons.
- Site favicons (`frontend/public/favicon.svg`) and inline UI `<svg>` brand graphics are not
  module icons and are unaffected.
- Remote icons with previously-renderable but unsupported extensions (e.g. GIF) now fall
  back; switch them to PNG/JPG/JPEG/WebP.

## Unreleased

### Changed
- Decoupled ADR from test function names via stable Contract IDs with bidirectional validation
- Segregated PBT tests into `tests/property/` with `@pytest.mark.property` for CI performance isolation
- Decoupled `db_logs_suppressed_total` from overflow count; overflow now exposed as independent metric `db_log_overflow_count`
- [BREAKING] Removed the internal `is_new` parameter from `_module_field_values`; create/update both use `_module_field_values(config)` and set `directory_name` explicitly at the create call site. This internal helper has no external callers.

### Added
- Added `/app/down` (`DOWN_DIR`) shared download directory for download-capable modules, with 700 permissions, a persistent Compose volume (`DOWN_DIR_HOST`), and a resolved absolute path exposed via `DOWN_DIR`.
- Created pbt_bootstrap.py CLI tool for standardized PBT contract scaffolding
- Released State Machine Refactoring Playbook v2.0 with integration hardening patterns from R54-R55
- Published team enablement materials for State Machine Refactoring Playbook
- Team enablement slide deck for State Machine Refactoring Playbook adoption
- Canary validation runbook for DB log rate limiter refactoring with explicit rollback triggers
- Codified alerting rules for DB log rate limiter pressure metrics with metric-name validation test
- CI now automatically blocks merges with >20% hot path performance regression vs main branch
- Exposed DB log rate limiter pressure metrics (active types, suppressed total, overflow evictions) for production observability
- Established micro-benchmarks for rate limiter and pool snapshot hot paths using pytest-benchmark
- Published State Machine Refactoring Playbook documenting R41-R51 methodology
- CI pipeline enforces dual-track testing: fast unit tests + required PBT contract verification
- Exposed suppressed DB log counts in metrics endpoint to prevent silent failure blind spots
- Instrumented connection pool `error` and `invalidate` events to track connection failure rates
- Implemented adaptive decay interval that accelerates cooldown during extreme contention spikes

### Fixed
- Diagnostic endpoint offloads sync pool reads to thread pool to avoid event loop blocking
- Pool metric cache reset is now atomic under concurrent access
- DB log active_event_types now decays correctly when errors stop occurring
- Pool event probes now re-register after Pool recreation instead of silently stalling
- Changed overflow alert from cumulative to rate-based to avoid permanent firing
- Invalidated all metric caches on Pool ID change to prevent stale data leakage
- Added lazy retry for pool event registration on metric read after partial failure
- Corrected Canary Runbook API paths and replaced unavailable p99 with mean latency
- Added /metrics Prometheus text endpoint for alert rule compatibility
- Exposed pool metrics and stripe contention stats via /api/system/metrics diagnostic endpoint
- Added verification status annotations to DESIGN_DECISIONS.md linking each invariant to its PBT test
- Upgraded DB log eviction desync detection from assert to logger.error for production safety under -O flag
- Refactored pool metrics snapshot to iterate over contract keys, ensuring strict output schema and ignoring internal dirty data
- Enforced strict key set equality in DB log rate limiter by explicitly initializing suppressed counts to 0
- Added Property-Based Testing (PBT) using Hypothesis to mathematically verify state machine invariants for rate limiter, pool metrics, and shutdown hooks.
- Added idempotency guard to shutdown decay flush to prevent concurrent file corruption
- Documented pool counter atomicity contract for future free-threaded Python compatibility
- Unified DB log event type eviction into atomic helper to prevent suppressed count desync
- Documented pool metrics snapshot contract and defined metric key constants for export stability
- Wrapped all pool event callbacks in exception handlers to prevent probe failures from disrupting database operations
- Ensured suppressed count consistency with LRU updates in DB log rate limiter to prevent counter drift
- Unified pool metrics namespace with `pool_` prefix in snapshots to prevent key collisions and align with Prometheus conventions
- Replaced `ThreadPoolExecutor` with daemon `threading.Thread` in shutdown flush to prevent `atexit` thread leakage and blocking
- Fixed DB log expiration logic by enforcing LRU order on timestamp updates to prevent stale keys from blocking cleanup
- Wrapped shutdown decay state flush with 2s timeout to prevent blocking on unresponsive filesystems
- Added runtime type validation in pool metrics snapshot to prevent serialization failures
- Decoupled DB log expiration cleanup from capacity check to ensure timely removal of inactive event types
- Added forced decay state flush during graceful shutdown to prevent rate-limiter memory loss on restart
- Isolated pool metrics exposure by returning thread-safe snapshots under lock
- Optimized DB log expiration cleanup with short-circuit iteration to minimize lock hold time
- Removed futile retry of writing fuse marker on read-only directories to clarify persistence failure semantics
- Added Pool ID validation in connection pool event callbacks to ignore stale callbacks from disposed pools
- Ensured atomic FIFO eviction for DB log event types under lock and unified overflow counter to monotonically increasing
- Ensured `PermissionError` during atomic write correctly triggers decay state persistence fuse
- Reset connection pool metrics upon pool recreation to prevent stale data inheritance
- Added max capacity limit and FIFO eviction for DB log event types to prevent memory leaks from dynamic event strings
- Added automatic parent directory creation in atomic JSON writer to handle runtime directory deletion gracefully
- Optimized pool registration lock with double-checked locking to avoid serialization on hot path
- Made `db_logs_suppressed_total` monotonically increasing to support accurate rate() queries; expiration now only affects active type count
- Extracted atomic JSON write helper and applied to decay fuse marker to prevent state file truncation on crash
- Added threading lock around pool event registration to prevent race conditions during concurrent stats access
- Used safe snapshot iteration for DB log cleanup to prevent RuntimeError under concurrent writes and ensure no-GIL compatibility
- Persisted `decay_state_writable` flag in state file to prevent restart loops after persistence failure
- Added retry mechanism for partially failed pool event registrations instead of permanent skip
- Restored atomic cleanup-and-snapshot in DB log stats with lock-free candidate pre-filtering to prevent count loss
- Exposed `decay_state_writable` boolean in contention stats for persistence health monitoring
- Replaced `sa_event.contains()` with application-level registration tracking for robust idempotency
- Split DB log expiration cleanup from stats snapshot to minimize lock contention on hot path
- Implemented auto-fuse mechanism for decay state persistence to stop IO attempts after directory deletion or permission loss
- Added pool object ID tracking to re-register event listeners if the connection pool is recreated
- Added lazy expiration cleanup in DB log stats to ensure active event type metric accuracy
- Added writability pre-check for decay state directory to fail fast with clear error instead of silent IO failures
- Added 5-second sampling cache for instantaneous pool metrics to reduce high-frequency scrape overhead
- Made `db_log_overflow_count` window-based to align with suppression metrics and support direct rate() queries
- Added automatic parent directory creation for decay state file to prevent silent persistence failure
- Replaced cached pool metrics with direct SQLAlchemy Pool API calls for authoritative instantaneous values
- Implemented atomic file replacement for decay state persistence to prevent corruption in multi-worker setups
- Exposed instantaneous pool utilization and checked-out counts for connection leak detection
- Tracked hard-dropped DB logs in overflow counter to eliminate monitoring blind spots
- Added minimum write interval throttling for decay state persistence to reduce IO pressure
- Isolated connection pool event registration to prevent single-event failures from blocking core metrics
- Fixed decay state persistence to use wall-clock time for safe cross-restart monotonic conversion
- Added best-effort file persistence for stripe decay state to survive process restarts
- Improved connection pool event listener compatibility across SQLAlchemy versions with graceful degradation
- Ensured atomic snapshot consistency for DB log suppression metrics
- Replaced hard-cutoff adaptive decay with smooth linear interpolation to prevent metric oscillation
- Prevented duplicate registration of connection pool event listeners during module reloads
- Added memory leak protection to DB log rate limiter by evicting expired event types
- Implemented adaptive stripe decay factor that accelerates cooldown for highly contended locks
- Instrumented connection pool with event listeners to track cumulative connect/checkout/checkin/disconnect rates
- Added time-window rate limiting for DB error logs to prevent log storms during outages
- Exposed decay config version number in contention stats for runtime configuration observability
- Added callback hook for pool metrics cache refresh to support async orchestration workflows
- Reordered log field truncation before credential masking to prevent partial mask tokens and ensure UTF-8 safety
- Unified stripe decay parameter hot-reload into atomic read to prevent transient config inconsistency
- Exposed `invalidate_pool_metrics_cache()` for immediate pool metrics refresh after critical operations
- Added safe truncation to structured DB error log fields to prevent oversized log records
- Stripe decay parameters now support runtime hot-reload via environment variables without restart
- Added 5-second TTL cache for connection pool metrics to reduce sync overhead in event loop
- Ensured all structured log extra fields are JSON-serializable primitives to prevent log loss
- Stripe decay threshold and interval are now configurable via STRIPE_DECAY_* environment variables
- Stripe contention stats endpoint now exposes connection pool health metrics (size, checked-in/out, overflow)
- DB error logs now emit structured extra fields for reliable log aggregation and alerting
- Added zero-clamp threshold to stripe contention decay to eliminate floating-point residue accumulation
- Added conditional DEBUG-level logging for full DB error tracebacks while keeping ERROR logs sanitized
- Hardened DB credential sanitization regex with URL boundary anchors to prevent cross-field false positives
- Smoothed stripe lock contention decay using exponential float reduction to eliminate monitoring jaggedness
- Sanitized database credentials from global OperationalError logs to prevent password leakage
- Enabled `pool_pre_ping` on database engine to transparently recover from stale connections
- Stripe decay timestamp access is now fully thread-safe via _STRIPE_GUARD
- Upload session-rebuild integration test now verifies fresh session identity and connectivity
- TestClient test for 500 error now uses isolated FastAPI instance to prevent global route pollution
- Documented concurrency assumptions for stripe decay timestamp read
- Completed upload session-rebuild integration test with minimal auth context mock
- Added end-to-end TestClient test verifying non-connection OperationalError returns proper 500 JSON response
- Added integration tests for session-rebuild paths to verify real DB interactions
- Stripe contention stats returns zeros when data is stale to prevent misleading monitoring alerts
- Global 503 handler now explicitly raises HTTPException(500) for non-connection errors instead of relying on None fallthrough
- Added direct unit tests for session-rebuild helper functions
- Stripe contention stats getter is now a pure function without side effects
- Global 503 handler now inspects underlying cause to distinguish connection failures from transient DB errors
- Global exception handler now catches SQLAlchemy connection errors and returns 503 instead of 500
- Stripe lock contention metrics now use time-based decay to reflect current system load
- Replaced `type: ignore` in route session rebuild with early-return pattern to restore static type safety
- 503 response for database unavailability now conforms to OpenAPI schema
- Routes now explicitly close the original DB session after module sync retry to prevent use-after-corruption
- Double session failure during sync raises 503 instead of leaking internal errors
- Per-key sync locks now use striped hashing to prevent unbounded memory growth
- Module sync retry adds defensive explicit commit on fresh session to guard against future internal refactoring
- Module sync lock granularity reduced from global to per-key; different modules now process concurrently within the same worker
- `_create_or_get_module` now uses SAVEPOINT for conflict isolation; outer transaction is never rolled back on retry failure
- Icon decode pool now tracks submitted decode events instead of reading CPython private `_threads` attributes.
- Icon pool environment variables are validated lazily on first icon request, so importing the module never raises on invalid environment values.
- Tracked icon decode events are set during shutdown, including forced timeout paths.

### Verification

```bash
# Backend only; frontend is intentionally excluded from this search.
grep -RIn "is_new\|_module_field_values" backend/app
```

### Configuration

- `ICON_DECODE_POOL_SIZE` (default 4)
- `ICON_DECODE_POOL_MAX` (default 16)
- `ICON_DECODE_TIMEOUT` (default 10.0 seconds)
- `CONCURRENT_RETRY_DELAY` (default 0.05 seconds) — delay before retrying after concurrent create conflict

### Notes
- R41-R51 refactoring cycle officially closed; core state machine modules are now contract-guarded
- All future changes to rate limiter, pool metrics, or shutdown hooks must follow playbook phases
- Published State Machine Refactoring Playbook at `docs/playbooks/state-machine-refactoring.md`

### Notes
- R52 shifts focus from logical correctness (R41-R51) to performance baselines and production monitoring

### Notes
- R53 completes the observability loop: metrics exposed (R52) → alerts defined (R53) → CI enforces performance (R53)
- Alert thresholds (100/sec suppression, any overflow) are initial baselines; tune after 1 week of production data

### Notes
- R54 prepares R41-R53 work for production deployment and organizational knowledge transfer
- Next step: Execute canary validation during next maintenance window

### Notes
- R56 transitions R41-R55 learnings into reusable organizational assets
- Teams adopting PBT should use pbt_bootstrap.py + Playbook v2 as starting point

### Notes
- R57 addresses state machine boundary conditions and async safety gaps found in R55 post-fix audit
- Playbook v2.1 updated with "State Transition Boundary Testing" pattern
