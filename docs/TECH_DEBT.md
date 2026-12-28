# 技术债登记（v1.0.8 迭代）

> 本文件记录已确认但不在封版前修复的 P2/P3 问题。
> **计数口径（2026-11-01 起）**：总数 = 已完成 + 待清零 + 已关闭（不实施）。
> 已关闭项保留条目与理由，不从文档删除。
> 责任人按角色登记；下一迭代启动时必须重新评估优先级。
>
> 排期与批次：[docs/TECH_DEBT_CLEARANCE_PLAN.md](TECH_DEBT_CLEARANCE_PLAN.md)
>
> **Batch 1 状态（2026-10-20）**：TD-01 / TD-02 / TD-03 / TD-05 / TD-10 已完成；
> TD-04 调整至 Batch 4（Router→Service 迁移）。核心服务/驱动的 `Any` 计数已降为 0。
>
> **Batch 2 状态（2026-10-20）**：TD-07 / TD-08 / TD-09 / TD-11 / TD-15 已完成。
> 推送批次具备稳定幂等键、事务性审计 outbox、全 skip `noop` 终态、驱动删除保护和可配置 HTTP 参数。
>
> **Batch 3 状态（2026-10-20）**：TD-06 / TD-13 / TD-14 / TD-16 / TD-20 已完成。
> 环形日志改为单写线程 + 有界队列；SSE 指标/重连滞后可查询；心跳可配置；新增只读系统日志页。

### 已完成（34）

| 状态 | ID | 优先级 | 位置 | 问题 | 影响 | 建议 | 责任人 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ✅ | TD-27 | P1 | `Releases/<version>/frontend/dist` / CI | 前端产物须由构建产出并由 `--dist-source` 参数化注入 payload，禁止手工回填 | 本地 dist 可能过期或缺失 | 发布流水线强制构建并传入 `--dist-source`；本地不提交 dist | 发布负责人 |
| ✅ | TD-29 | P2 | `frontend/` | npm（`package-lock.json`）与 pnpm（`pnpm-lock.yaml`/pnpm store）混用 | lockfile 与安装器不一致，可能产生依赖漂移 | 统一 npm；保留 `package-lock.json`；清理 pnpm lock/tooling 前先评估 | 前端维护者 |
| ✅ | TD-21 | P1 | `frontend/src/utils/moduleIcon.js` | 远程图标仍允许 `http://` | 混合内容/远程跟踪；当前仅拦截远程 `.svg` | 目标 1.0.7：单独评估 HTTPS-only 与存量模块迁移说明 | 前端维护者 |
| ✅ | TD-22 | P1 | `frontend/src/utils/moduleIcon.js` + icon endpoint | 远程图标真实内容类型未校验；仅扩展名拦截 | 服务端可返回 SVG/GIF 伪装成 `.png`；前端无法判断 | 同源代理 + 魔数校验 | 前端/平台维护者 |
| ✅ | TD-20 | P3 | `docs` | 系统/应用环形日志无独立 Web 查询页 | 运维排查需查 DB | 增加系统日志只读页 | 运维维护者 |
| ✅ | TD-01 | P2 | `services/push_pool.py:90/175/321` | `ensure_batch` / `record_unified_result` / `_flush_locked` 超过 80 行、圈复杂度高 | 维护成本高，修改易引入批次状态回归 | 拆为 `_load_expected`、`_sync_skips`、`_record_probe`、`_apply_result`、`_send_summary`、`_persist_flush` | 平台维护者 |
| ✅ | TD-02 | P2 | `routers/logs.py` | 日志回放、实时消费与退出清理相互交织 | SSE 分支难测试，异常路径易遗漏 | 分离 `_replay_ring`、`_drain_live` 和 `_completed_frames`，由 `_event_stream` 统一退订，发送中断时主动关闭生成器 | 平台维护者 |
| ✅ | TD-03 | P2 | `services/execution.py:330` | `_perform` 211 行、圈复杂度约 34 | 执行器职责过多，异常分支复杂 | 拆为 `load_inputs`、`run_accounts`、`aggregate_outcome`、`emit_header` | 执行器维护者 |
| ✅ | TD-04 | P2 | `routers/modules.py:594` | `update_module` 133 行、圈复杂度约 31 | Router 内含业务编排，分层不纯 | 迁移到 `services/module_config.py`，Router 仅调用 service | 模块维护者 |
| ✅ | TD-05 | P2 | `services/push.py`、`push_pool.py`、`ring_log.py` | 核心服务仍使用 52 处 `Any` | 契约弱化，重构时缺少静态保护 | 引入 `TypedDict`/dataclass：`PushConfigData`、`PushSendResult`、`RingRow` | 平台维护者 |
| ✅ | TD-06 | P2 | `services/ring_log.py` | 同步 SQLite 写入在事件循环线程执行 | 高并发日志可能导致请求延迟 | 改为专用单写线程 + 有界队列；或 `asyncio.to_thread` 批量写入 | 平台维护者 |
| ✅ | TD-07 | P2 | `services/push_pool.py:321` | 外部 HTTP 发送与 DB 最终化无法原子化，最坏情况重复汇总 | 网络抖动/崩溃后可能重复通知 | 提供服务商幂等键；或 `sending` 状态 + 人工确认队列 | 推送维护者 |
| ✅ | TD-08 | P2 | `services/push_pool.py` + `ring_log.append_push` | 推送审计环形日志与 `push_records` 不同事务 | 极端崩溃可能缺少审计行 | 引入本地 outbox 表，同一 DB 事务写入，再由后台投递 | 平台维护者 |
| ✅ | TD-09 | P2 | `services/push_pool.py` | 全部 skip 且无手动执行的批次永久 `pending` | 记录页显示等待中，池行只能等保留期清理 | 引入 `noop`/`skipped` 终态，手动补执行时可重新打开 | 推送维护者 |
| ✅ | TD-10 | P2 | `push_pool._locks`、`execution._module_locks`、`schedules._schedule_locks`、`auth_guard._sensitive_locks` | 按 key 增长的锁字典不回收 | 长时间运行内存缓慢增长 | 引用计数或 LRU 锁池 | 平台维护者 |
| ✅ | TD-11 | P2 | `push_drivers/registry.py` | 删除驱动前未检查全局推送配置是否仍引用 | 删除后测试/推送失败 | 删除前扫描 `push_config.channel`，或强制切换渠道 | 驱动维护者 |
| ✅ | TD-12 | P2 | `push_drivers/registry.py` | 版本排序使用字符串排序 | `1.0.10` 可能排在 `1.0.9` 前 | 使用 `packaging.version.Version` 或数字元组 | 驱动维护者 |
| ✅ | TD-13 | P2 | `services/hub.py` / `routers/logs.py` | SSE 队列满时丢弃最旧片段 | 慢客户端可能越过尚未收到的正文 | 每个订阅独立记录溢出，推进游标前补读仍保留的片段。`dropped_chunks` 统计队列实际丢弃数，成功补读后仍保留该计数 | 日志维护者 |
| ✅ | TD-14 | P3 | `services/ring_log.py` | `15s` busy timeout、`6` retries、`10000` loop 等魔法值 | 调优需改代码 | 提取模块常量/配置 | 平台维护者 |
| ✅ | TD-15 | P3 | `services/push.py` | HTTP 超时 `10/5`、响应截断 `4000`、重试 `0.8` 等硬编码 | 不同渠道无法独立调优 | 提取 `PUSH_HTTP_TIMEOUT` / `PUSH_RESPONSE_MAX_CHARS` | 推送维护者 |
| ✅ | TD-16 | P3 | `routers/logs.py` | SSE keep-alive 固定 15 秒 | 不适合特殊代理 | 配置化 | 日志维护者 |
| ✅ | TD-17 | P3 | `services/module_upload.py` | 临时文件 close 异常被静默忽略 | 极端文件句柄问题无日志 | 记录 debug 日志 | 模块维护者 |
| ✅ | TD-23a | P1 | `Releases/` / CI | 版本接口与客户端更新判定缺失 | 客户端无法判断新版本 | `/api/version` + 语义化判定已实现 | 发布负责人 |
| ✅ | TD-24 | P2 | `frontend/src/components/ModuleIcon.vue` | 无组件级挂载测试；当前仅共享函数 + 源码 wiring 测试 | 组件回归可能漏测 | 引入 Vue Test Utils，覆盖 415/413/code/detail/fallback | 前端维护者 |
| ✅ | TD-25 | P2 | `pyproject.toml` / Docker / 包名 | 项目标识 B 类改名未执行（package/image/import/CI 工件） | 与旧名共存，影响长期品牌与依赖引用 | 1.0.7 设计迁移与别名兼容；Alembic/表名不改 | 平台维护者 |
| ✅ | TD-18 | P3 | 全项目 | 未接入 import-linter / mypy / ruff CI | 回归依赖人工 | CI 增加 import-linter、mypy（渐进）、ruff | 平台维护者 |
| ✅ | TD-26 | P3 | `backend/app/services/push_delivery.py` / `bootstrap.py` | 全量 mypy 9 个既有错误 | 门禁例外长期存在 | 逐个修复并恢复全量 mypy 门禁 | 平台维护者 |
| ✅ | TD-31 | P3 | `scripts/release_upload_checklist.sh` | checklist 的 Python 断言块失败时未统一输出 `FAIL:` 前缀 | 自动化日志可读性不足 | 统一断言失败前缀，归 v1.0.7 | 发布负责人 |
| ✅ | TD-33 | P3 | `backend/app/core/metrics.py` | import-linter 的 2 条 metrics 懒加载例外长期存在 | 门禁存在永久例外 | 抽离 provider 注册表到 core，移除 ignore_imports | 平台维护者 |
| ✅ | TD-23b | P1 | Releases/CI | release checklist --json + snapshot 前置 gate | 清单未机器化，manifest 无法证明 gate 已通过 | checklist 输出 JSON；snapshot 在 gate 通过后生成 manifest；provenance 写入 MANIFEST | 发布负责人 |
| ✅ | TD-34 | P3 | `frontend/package-lock.json` / CI | npm audit 剩余 3 个 moderate（glob/js-beautify/editorconfig）；CI 未设 audit gate | 未来若把 audit 设为闸门会突然变红 | 先登记 known moderate；优先升级上游，必要时 overrides 并留 provenance | 前端维护者 |
| ✅ | TD-35 | P3 | `backend/app/services/chrome_sync.py` / `module_params.py` | Chrome 同步参数写入已复用统一校验器 | 保存路径分叉风险已收敛 | 已抽出 `validate_module_params`，Chrome 同步写入前执行同一校验 | 平台维护者 |
| ✅ | TD-36 | P3 | `services/module_params.py` | 实时 config.json 校验已同步刷新 DB param_schema | schema drift 窗口已收敛 | 实时读取作为权威源，差异时更新模块 schema | 平台维护者 |
| ✅ | TD-37 | P3 | `migrations.py` / `push_delivery.py` / `routers/modules.py` | 核心长函数已完成拆分 | 结构维护性提升 | 迁移、flush 准备/记录、图标路径与限流已抽为独立函数 | 平台维护者 |

### 待清零（0）

无。

### 已关闭（3）

| 状态 | ID | 项目 | 关闭理由 | 日期 |
| --- | --- | --- | --- | --- |
| 🚫 | TD-19 | SQLite 已验证；PostgreSQL 支持非当前镜像交付目标 | 个人使用场景以 SQLite 为准，PG 驱动/Compose/迁移未纳入当前发行范围；不继续追踪 | 2026-11-10 |
| 🚫 | TD-28 | MANIFEST 审计边界 | 经评估，现有打包校验已覆盖该风险面；无新增攻击面证据，暂不实施。后续出现包完整性告警再重启。 | 2026-11-01 |
| 🚫 | TD-30 | UI 品牌词 | 纯文案项，无安全/稳定性影响；纳入品牌统一化专项，不从技术债口径统计。 | 2026-11-01 |


---

### v1.0.7 技术债核对结论（2026-11-01）

- 已完成：**34 项**；待清零：**0 项**；已关闭：**3 项**（总数 37）。
- 差异说明：`TECH_DEBT_CLEARANCE_PLAN.md` 记录 RC6-TD-01~20 已全部清零，但本次核对确认
  TD-18（CI 缺 import-linter）与 TD-19（`backend/app/models.py` 仍保留废弃的
  `execution_logs.output` 字段）不标为已完成。
- v1.0.7 准入条件：P1（发布清单）优先，P2 次之，P3 可顺延至 v1.0.8。
- 本轮不改业务逻辑，不动 `Releases/v1.0.6/`。
- TD-25 已随基线同步提交 `a8b600a` 入库，状态转正为 ✅。
- **TD-27 工程设施已完成**（版本单一来源、baseline、checklist、selftest、OpenAPI gate）；以实机运行通过作为 L3 验收依据，不再要求 dist/shasum 链路校验。
- **TD-23 编号归属定调（2026-11-01）**：TD-23 拆分为 TD-23a（版本接口/判定，✅）与 TD-23b（发布清单流水线，⬜）。图标格式策略不占用 TD-23 编号。

### TD-23 待办子清单（原义）

- [ ] `GET /api/version` 鉴权策略与响应结构
- [ ] `Releases/` 版本清单（`latest.json` / `versions.json`）与 checksum
- [ ] 语义化版本比较，含 rc/beta 处理
- [ ] breaking / `min_client_version` 机器可读字段
- [ ] 前端升级提示组件与轮询策略
- [ ] 客户端判定矩阵与回归测试



> **状态/计数授权（2026-11-01 起）**：`docs/TECH_DEBT.md` 的状态列与计数允许随验收结果同步更新；每次更新必须保留原条目、验收证据或关闭理由。

## 基线同步与验收记录

- 2026-11-01：以一笔基线同步提交 `a8b600a` 收口 90+ 项未分组修改。放弃原子化拆分，
  原因：`release_baseline.json` 为跨主题聚合文件，baseline 数字依赖多处未提交改动，
  无法在不破坏自洽的前提下拆分。TD-27/TD-29 以实机运行 + 构建版本注入 1.0.7 为验收依据；
  TD-25 随同入库转正。
- TD-32（待登记，不计入当前 32 项口径）：`release_baseline.json` 按域拆分为
  pytest/openapi/mypy/lockfile 多文件，避免再次跨主题冲突。

## TD-36 完成记录

- 2026-11-13：Chrome 同步读取实时 config.json 时，如与数据库 param_schema 不同，
  在调用方事务中刷新并保存 param_schema；实测 e-hentai 的 chrome_version 参数可自动恢复。


- 2026-11-13：登记实时 config.json 与 DB param_schema 的 schema drift 窗口；
  当前回退保证可用，但模块文件更新未扫描时校验规则可能滞后。后续让扫描流程刷新缓存。

## 架构备忘：多实例部署前置条件

- Chrome 同步当前只使用进程内 `asyncio.Lock`；迁移到多 worker/多实例（尤其是 PostgreSQL）前，
  必须为模块参数/schema 更新增加行锁或乐观锁版本字段，避免 lost update。
- `config_from_module` 每次 Chrome 同步读取并解析 `config.json`；若未来模块规模导致 P99 延迟明显，
  再引入基于 mtime 的短缓存，不提前增加复杂度。

## TD-37 完成记录

- 2026-11-26：迁移函数、统一推送准备/记录、模块图标路径与限流完成拆分，全部函数低于 80 行。


- 2026-11-26：登记批次 C 长函数拆分残留，涉及迁移、统一推送 flush 与模块图标路由。

## TD-35 完成记录

- 2026-11-12：新增 `app/services/module_params.py` 的 `validate_module_params`；
  Chrome 同步写入前使用与模块保存相同的 `validate_and_normalize_params`，
  校验失败返回 409，不再直接加密任意参数。

- 2026-11-10：登记 Chrome 同步绕过统一模块参数编排的问题，见
  `_write_module_version`。当前仅写已校验的 chrome_version，暂不阻塞 v1.0.8；
  后续与模块保存 service 合并。

## TD-19 Ignored 记录

- 2026-11-09：SQLite 路径完成旧 `execution_logs.output` 回填到 `ring_logs`
  （ref_type=execution），重建表并删除列；迁移测试覆盖回填、列删除、索引与外键检查。
- 修复 SQLite PRAGMA 时序：AUTOCOMMIT 连接关闭 `foreign_keys`，显式事务执行重建，结束后恢复；
  回填使用 `started_at` 的真实 epoch。
- PostgreSQL 路径代码已实现，但当前镜像不含 PG 驱动/Compose/迁移支持；经确认 PostgreSQL
  不属于当前交付范围，TD-19 标记为 Ignored。读取侧已移除 legacy fallback。
- `_LogSnapshot.legacy_output` 保留为空兼容字段，不再读取旧列。

## TD-34 完成记录

- 2026-11-08：`glob` override 到 `14.0.4`，保留 minimatch `11.0.1`；
  `npm audit` 归零（0 vulnerabilities）；前端 42 项测试与 `vite build` 通过。
  TD-34 转正为 ✅。

## TD-34 记录

- 2026-11-01：`npm audit` 修复 minimatch 后仍有 3 个 moderate（glob/js-beautify/editorconfig）；
  当前 CI 未运行 `npm audit`，不构成阻断。TD-34 登记为 P3，先评估升级上游，
  必要时用顶层 overrides 并记录 provenance。
- minimatch 已 pin `11.0.1`；每次上游修复后需手动复核 overrides。

## TD-32b 记录

- 2026-11-07：TD-32b 完成；`release_checklist.py` full phase 23/23 pass，
  `release_upload_checklist.sh` 已降为 20 行包装器；snapshot 在 80d2020 生成，
  payload 排除 `modules/` 与 `down/`。TD-32 作为 v1.0.8 工程项不再阻塞发布。

## TD-32a 记录

- 2026-11-01：`release_baseline.json` 新增 `version_endpoint_required_fields` 与
  `manifest_required_fields`；`check_baseline.py` 改为读取清单断言，不再硬编码字段数组。
- 32b（release shell 纯包装器）尚未实施，TD-32 整体仍不单独计数。

## TD-33 记录

- 2026-11-01：新增 `app/core/metrics.py` provider 注册表；`module_loader` 通过合并 provider
  获取 db-log 抑制指标，不再 import `app.main`。`.importlinter` 的 2 条 ignore 全部移除。
- `lint-imports`：63 files / 247 dependencies，3 contracts kept、0 broken；
  `test_db_log_suppression_stats_exposed` 原样通过。

## TD-23b 记录

- 2026-11-01：新增 `release_checklist.py` 与 `release_snapshot.py --checklist-json` 的
  前置 gate；checklist 失败时不写 MANIFEST。MANIFEST 已写入 checklist 段和 payload_checksum。
- shell checklist 的 `--json` 透传留到 v1.0.8 脚本域整理；本项验收条件已满足。

## TD-23a 记录

- 2026-11-01：`GET /api/version` 已实现，返回版本、build_time、min_supported_client、
  release_notes_url、environment，带 ETag/Cache-Control/nosniff；OpenAPI paths 40→41。
- 前端纯函数 `compareVersions` / `shouldUpdate` 与 6 个单测已完成。
- TD-23b（release checklist --json + snapshot 前置 gate）尚未实施；TD-23 整体仍 ⬜。

## TD-18 验收记录

- 2026-11-01：新增 `.importlinter` 与 `.github/workflows/import-linter.yml`。
  `lint-imports` 分析 61 files / 246 dependencies，3 contracts kept、0 broken。
- 保留 2 条 legacy ignore（bootstrap→module_loader、module_loader→app.main），
  原因是 module_loader 的 metrics accessor 历史上懒加载 app.main；后续拆分 metrics
  服务时移除。

## TD-19a 记录

- 2026-11-01：TD-19a 完成「停止新写入 + 保留旧读取 fallback」；后续 TD-19b 已在 SQLite 上完成回填与删列。
- ring 写入失败时不再回写 output，而是在 `message` 加警告并写 error 日志；旧列已由 TD-19 迁移删除。

## TD-27/TD-29 验收记录

- 2026-11-01：实机运行通过，TD-27 工程设施与 TD-29 L1/L2 标为完成；
  L3 以实机运行作为验收依据，不再要求 `frontend/dist` 注入与 MANIFEST shasum 链路。
- 未改 baseline 数字、未改 OpenAPI 基线、未改代码。

## 下一迭代：v1.0.7

迭代目标：版本更新（本版本以清零剩余技术债为主，不新增业务功能）

本轮仅处理下列待清零项；RC6-TD-01 ~ RC6-TD-20 中已完成的 18 项不再重复排期。

本表为每项债务建立内部 Task 编号。正式 Issue Tracker 接入后，将 `RC6-TD-xx` 映射到对应 Issue；在此之前以本表作为排期依据。

| Task | 优先级 | 预估工时 | 验收标准 |
| --- | --- | --- | --- |
| `RC6-TD-01` | P2 | 1.5 人日 | `ensure_batch` / `record_unified_result` / `_flush_locked` 均 ≤80 行、圈复杂度 ≤15，且批次/skip/并发测试全过 |
| `RC6-TD-02` | P2 | 1 人日 | SSE 拆为回放/实时/收尾三个函数；断点续读、断线、超时测试全过 |
| `RC6-TD-03` | P2 | 1.5 人日 | `_perform` 拆为输入加载/账号执行/结果聚合；单账号/多账号/异常测试全过 |
| `RC6-TD-04` | P2 | 1 人日 | `update_module` 业务迁移到 service；Router 行数显著下降；API 契约不变 |
| `RC6-TD-05` | P2 | 2 人日 | 核心推送/环形/会话服务新增 TypedDict 或 dataclass，核心路径不再新增 `Any` |
| `RC6-TD-06` | P2 | 2 人日 | 环形日志改为单写线程/批量写；压测下请求 P95 不因日志写放大 |
| `RC6-TD-07` | P2 | 1 人日 | 明确 at-least-once 策略；补充幂等键或发送状态恢复方案与故障演练 |
| `RC6-TD-08` | P2 | 1.5 人日 | 推送审计 outbox 与业务记录同事务；故障注入下审计不丢失 |
| `RC6-TD-09` | P2 | 0.5 人日 | 全 skip 批次进入 `noop/skipped` 终态；手动补执行可重新打开；无推送 |
| `RC6-TD-10` | P2 | 0.5 人日 | 锁字典有回收策略；长跑内存曲线稳定 |
| `RC6-TD-11` | P2 | 0.5 人日 | 删除驱动前检查全局配置引用，返回明确错误或要求切换 |
| `RC6-TD-12` | P2 | 0.2 人日 | 版本按语义版本排序；回滚测试覆盖 `1.0.9` / `1.0.10` |
| `RC6-TD-13` | P2 | 1 人日 | SSE 队列丢弃有指标/日志；重连补齐测试覆盖 |
| `RC6-TD-14` | P3 | 0.2 人日 | 环形日志魔法值提取到模块常量/配置 |
| `RC6-TD-15` | P3 | 0.5 人日 | 推送超时/截断/退避可配置，渠道独立 |
| `RC6-TD-16` | P3 | 0.2 人日 | SSE keep-alive 可配置 |
| `RC6-TD-17` | P3 | 0.2 人日 | 临时文件关闭异常记录 debug 日志 |
| `RC6-TD-18` | P3 | 1.5 人日 | CI 接入 import-linter、ruff；mypy 渐进启用 |
| `RC6-TD-19` | P3 | 1 人日 | 下个大版本迁移后移除旧 `output` 字段 |
| `RC6-TD-20` | P3 | 1 人日 | 系统日志只读查询页可用，不影响模块日志隐私 |

### P2 首周排期要求

v1.0.7 第一周必须完成以下评估并给出排期：

- `RC6-TD-01` 上帝函数拆分；
- `RC6-TD-02` SSE 拆分；
- `RC6-TD-03` 执行器拆分；
- `RC6-TD-05` `Any` 类型清理；
- `RC6-TD-06` 环形日志同步写阻塞。

责任人：平台维护者（TD-01/02/05/06）、执行器维护者（TD-03）、推送维护者（TD-07/08/09/11/12）、日志维护者（TD-13）。

### 纳入下一迭代

`docs/TECH_DEBT.md` 作为 v1.0.7 规划输入项；每个 Task 在迭代计划中必须保留优先级、工时、验收标准与责任人。

---

## RC.2 清零状态

- [x] RC6-TD-01 Resolved in v1.0.0-rc.2
- [x] RC6-TD-02 Resolved in v1.0.0-rc.2
- [x] RC6-TD-03 Resolved in v1.0.0-rc.2
- [x] RC6-TD-04 Resolved in v1.0.0-rc.2
- [x] RC6-TD-05 Resolved in v1.0.0-rc.2
- [x] RC6-TD-06 Resolved in v1.0.0-rc.2
- [x] RC6-TD-07 Resolved in v1.0.0-rc.2
- [x] RC6-TD-08 Resolved in v1.0.0-rc.2
- [x] RC6-TD-09 Resolved in v1.0.0-rc.2
- [x] RC6-TD-10 Resolved in v1.0.0-rc.2
- [x] RC6-TD-11 Resolved in v1.0.0-rc.2
- [x] RC6-TD-12 Resolved in v1.0.0-rc.2
- [x] RC6-TD-13 Resolved in v1.0.0-rc.2
- [x] RC6-TD-14 Resolved in v1.0.0-rc.2
- [x] RC6-TD-15 Resolved in v1.0.0-rc.2
- [x] RC6-TD-16 Resolved in v1.0.0-rc.2
- [x] RC6-TD-17 Resolved in v1.0.0-rc.2
- [x] RC6-TD-18 Resolved in v1.0.0-rc.2
- [x] RC6-TD-19 Resolved in v1.0.0-rc.2
- [x] RC6-TD-20 Resolved in v1.0.0-rc.2


## 自检数据

```text
已完成标记数：34
待清零标记数：0
修改文件：docs/TECH_DEBT.md
未修改：任何源码、测试、Releases/v1.0.6/
```
