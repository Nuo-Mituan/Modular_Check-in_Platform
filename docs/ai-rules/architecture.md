# 架构分层与数据模型

## 架构分层图

```
┌─────────────────────────────────────────────────────────┐
│                    浏览器 (Vue 3 SPA)                     │
│  Dashboard │ Modules │ Logs │ PushCenter │ SystemLogs    │
│  Settings │ Guide │ Pinia Stores + Axios (http.js+csrf)  │
└──────────────────────┬──────────────────────────────────┘
                       │ Cookie + CSRF Token
                       ▼
┌─────────────────────────────────────────────────────────┐
│              FastAPI 应用层 (backend/app/main.py)         │
│  CORS（可选）→ 路由级 get_current_user / get_auth_context │
│  → CSRF Check（非 GET/HEAD/OPTIONS）                     │
│                                                          │
│  Router: auth│modules│logs│dashboard│push│system│metrics│
│       ↓                                                    │
│  Service Layer: execution│scheduler│push*│ring_log│      │
│               bootstrap│hub(SSE)│capture│maintenance     │
│       ↓                                                    │
│  Data Layer: SQLAlchemy 2.0 ORM → aiosqlite → SQLite    │
│            Ring Buffer (ring_logs + ring_state)           │
│                                                          │
│  Cross-cutting: config│crypto│deps│security│timeutils│  │
│               contracts│module_loader                    │
└─────────────────────────────────────────────────────────┘
```

## 层级职责与边界

| 层级 | 目录/文件 | 职责 | 禁止越界 |
|---|---|---|---|
| Router | routers/*.py | HTTP 解析、参数校验、简单 DB 查询、调用 Service | 复杂业务编排应下沉 Service；当前 Router 仍直接使用 AsyncSession |
| Service | services/*.py | 业务编排、事务管理、跨模块协调 | 不新增 FastAPI Request/Response 依赖。现有 `auth_sessions.py` 使用 Response |
| Data | models.py, database.py | ORM 定义、连接/初始化 | 不包含业务逻辑 |
| Cross-cutting | config/crypto/deps/security | 配置、加密、依赖注入 | deps 当前依赖 services.auth_sessions |
| Module Loader | module_loader.py | 磁盘扫描、config.json 解析、DB 同步 | 55KB 巨型文件，修改需谨慎 |

> Router 仍直接操作 `AsyncSession`，`deps.py` 依赖 `services.auth_sessions`。模块上传由路由负责关闭文件，`module_upload.py` 通过文件流检查和暂存 ZIP，`module_installation.py` 负责提交确认及恢复。扫描、删除和安装通过 `module_directories.py` 协调同一进程内的目录变更。

### v1.0.6 补充核心文件
| 文件 | 职责 |
|---|---|
| services/legacy_wash.py | 清洗旧版管理员凭据与废弃字段 |
| services/lock_registry.py | 进程内并发锁注册表（防竞态） |
| contracts.py | 跨模块契约定义（PBT 依赖） |

## 推送子系统独立架构

```
push_drivers/
├── base.py            # 驱动协议 PushDriver 与 DriverRecord
├── builtin_specs.py   # 内置驱动规格
├── registry.py        # 驱动注册表（热加载、版本管理、回滚）
├── validation.py      # 上传校验（ZIP Slip、AST 危险调用拦截）
└── custom/            # 用户自定义驱动目录

services/push*.py
├── push.py / push_delivery.py / push_pool.py / push_state.py
├── push_outbox.py / push_plan.py / push_lock.py
└── push_summary.py / push_time.py
```

## 数据库模型关系

```
users (单管理员) ──(N) auth_sessions

modules（全局表，无 user_id）──(N) execution_logs
  ├──(N) module_schedules
  └──(N) push_pool ──(cycle_id 逻辑关联，无 FK)── push_batches
                                                      └──(N) push_records（batch_id FK）

push_config（单例） │ ring_logs │ ring_state（单例） │ app_settings（KV） │ push_outbox
```

> `modules` 没有 `user_id`；单管理员模式下 `owner_user_id()` 取第一个用户作为字段加密 AAD 的 owner。

### 核心表要点
| 表 | 关键字段 | 设计意图 |
|---|---|---|
| users | password_must_change, developer_mode_enabled | 强制改密、开发者模式 |
| auth_sessions | session_hash, expires_at, revoked_at | 服务端白名单会话 |
| modules | key, params_encrypted, accounts_encrypted, push_independent/unified | 加密参数、双推送开关 |
| module_schedules / module_group_schedules | period_start, scheduled_at, generated_at, status | 每个模块或执行分组每个执行日一条计划，回调核对生成时间 |
| module_retries | module_id, cycle_id, retry_group_id, retry_at, accounts | 每个模块至多一条重试，认领时保留原链和账号结果 |
| module_groups / module_group_members | type, group_id, module_id, position | 普通分组可多选，每个模块最多归属一个执行分组。SQLite 触发器约束成员写入与分组类型变更 |
| ring_logs | seq(单调递增), scope_type, scope_key, ref_type, ref_id | 统一环形日志，断点续读 |
| push_pool | cycle_id, module_id, group_id, status | 按业务日关联批次，分组单独占一行 |
| push_batches | cycle_id, idempotency_key, status, trigger_at, timeout_at, delivery_started_at, delivery_claim_token, timeout_attempted_at | 主触发和兜底共用投递租约，按业务日保存摘要与计数 |
| push_records | batch_id, idempotency_key, status, config_revision, supplement_group_id, supplement_pool_id, claim_token, claimed_at, next_attempt_at | 推送记录及补发认领，batch_id → push_batches |
| push_outbox | idempotency_key, status, attempts, level, batch_id, claim_token, claimed_at, audit_seq | 审计事件、认领和正文提交回执 |

## 完整启动流程

```
Docker 容器启动
├─ docker-entrypoint.py: chown/chmod/umask/setgroups/setgid/setuid → exec uvicorn
├─ FastAPI lifespan (main.py):
│   install_redaction（模块导入时已调用，lifespan 再幂等调用）
│   → hub.bind_loop
│   → init_db（create_all + migrate_schema + ring_log.initialize）
│   → patch_schema（仅 users.password_must_change 历史补丁）
│   → ring_log.initialize → install_stdout_router
│   → wash_legacy_admin_credentials → seed_admin
│   → mark_stale_running_logs → discard_interrupted_retries → mark_stale_running_schedules
│   → initialize_modules → purge_old_logs → drain_push_outbox → load_all_modules
│   → scheduler_service.start(paused=True) → scheduler_service.reconcile_groups
│   → scheduler_service.reconcile → refresh_after_schedule_change
│   → scheduler.resume → yield
└─ 请求就绪: /api/health → 200
```

## 调度系统核心逻辑

### 五种合法周期
| 内部值 | 显示 | 子选项 |
|---|---|---|
| daily | 每日 | 无 |
| weekly | 每周 | 星期几（1-7） |
| monthly_15 | 每月15日 | 无 |
| monthly | 每月 | 日期（1-28） |
| yearly | 每年 | 月-日（M-D） |

### 状态机
```
执行记录：running → success / failed（无 pending）
模块计划  pending / fallback → running → executed 或 missed
分组计划  pending → running → executed 或 missed
配置变更  尚未认领的旧计划 → cancelled
后台手动分组  running → completed / failed / cancelled
推送池明细：pending → success / failed / skipped / timeout
统一推送批次：pending → sent / failed / timeout / noop / expired
              主发送 failed 可转 timeout / expired / noop，兜底确认失败保留 failed 至跨日
              noop 有新任务时可重开为 pending
```

模块与分组的定时回调保存归属编号、计划编号、业务日、原定时间和生成时间。认领时复核执行日和 300 秒启动宽限，按上述字段和可执行状态原子更新。只有相同计划的运行记录可以结束。重启后中断的计划转为 `missed`，中点兜底不重放。

通常在模块执行日 00:00、分组执行日 00:05 规划。随机窗口早于规划时刻开始或固定时间不晚于规划时刻时，先为下个执行日生成计划。入组时在同一事务撤销独立待执行计划，托管期间禁止单独重生成。模块执行结果、模块摘要和重试时间在同一事务提交，提交确认后才发布终态、推送或清理重试。

手动、测试、定时和重试共用执行启动事务。提交前记录执行 ID 和模块身份，提交结果不明或接管前取消时，复核原运行记录并恢复匹配的重试认领。同步入口超时后，运行包与模块锁保留到工作线程退出。

后台手动分组启动时先取得原分组锁。成员结果由执行器在提交确认后直接返回，分组计数不依赖可清理的历史记录。工作任务只接收分组身份与进度数据，成员执行和结果写入各自使用短会话。页面刷新按 `active_run` 恢复轮询。进度由单进程保管，完成后只缓存最近 256 条终态，服务重启不重放。分组统计在成员执行完成后写入数据库。`completed` 也可以包含成员失败，`failed` 表示任务本身异常中断。

## 统一推送批次流程

1. 启动时先恢复执行计划，每日 00:05、01:00 及调度变更后重新规划。`configure_daily_batch` 在同一业务日锁和事务中同步预期集合、状态计数、主触发和兜底。SQLite 在读取计划前取得写锁，避免旧计算覆盖并发改期。预期集合与串行预算复用按业务日批量读取的计划和有序成员。当日仍可规划且有成员的执行分组先保留待完成明细，认领投递前再次检查。已投递、兜底确认失败和仍待接管的批次保留原计划。
2. 按每个账号的时限和相邻账号的最大间隔计算预算，串行分组累计各成员预算。零时限取已知预算结束时间与配置截止时间的较晚者。分组跨午夜仍按 `period_start` 入池。详见[统一推送说明](../UNIFIED_PUSH.md)。
3. `plan_unified_batch` 替换当日主任务和动态检查。规划异常传给设置接口，后台检查先重试规划再执行到期任务，空闲时最长间隔 5 分钟。提前汇总和定时回调都要在认领时复核当前批次。
4. 主发送与兜底通过条件更新原子认领。令牌、未完成项和摘要一起提交，随后在锁外发送。每次重试和最终提交均核验令牌。成功时保留投递快照，失败时保留明细。`flush_batch` 的布尔值表示是否完成一次实际尝试，`FlushStats.sent` 只统计已送达的批次。
5. 最终状态、`push_records`、审计事件和明细清理在一个事务内提交。消费者将事件从 `pending` 认领为 `processing`。写线程按事件键和令牌在同一个 SQLite 事务写正文并登记 `audit_seq`，确认回执后才标记 `processed`。超过 5 分钟的认领可接管，已有回执可立即恢复确认，连续失败 10 次进入 `dead`。环形日志滚动保留事件回执，避免重复写正文。
6. `push_pool` 调用 `push_delivery`，由 `push_supplements` 管理补发登记、渠道核对及认领。日报成功提交同时登记发送期间到达的定时结果，按业务日、模块或分组类型和 ID 去重。即时投递与恢复在事务外发送，只有当前令牌可提交回执并清理对应明细。
7. 维护任务按 `processed_at` 清理已确认且无认领的回执。保留窗口取 30 天与日志保留期的较大值，每批最多 500 条。详情见[审计和升级](../UNIFIED_PUSH.md#审计和升级)。
