# Architecture Decision Records (ADR)

本文档记录了本项目的核心架构决策、设计约束与状态机不变量（Invariants）。
所有涉及这些模块的重构、修复或新功能开发，**必须**严格遵守以下契约，并使用 Property-Based Testing (PBT) 验证不变量。

## 1. DB 日志限流器 (`main.py` - `_should_emit_db_log`)

### 决策
采用 **基于 OrderedDict 语义的 LRU + 滑动窗口限流**，而非简单的 TTL 或固定时间窗口。

### 核心不变量 (Invariants)
在 `_db_log_lock` 保护下，以下状态必须永远成立：
1. **键集合一致性**：`set(_db_log_last_emit.keys()) == set(_db_log_suppressed_count.keys())`。任何驱逐（过期、FIFO淘汰）必须同时移除两个字典中的键（通过 `_evict_event_type`）。
2. **容量硬上限**：`len(_db_log_last_emit) <= _DB_LOG_MAX_EVENT_TYPES`。
3. **LRU 顺序单调性**：字典的迭代顺序必须严格等同于 `_db_log_last_emit` 中时间戳的递增顺序。更新已存在键的时间戳时，必须先 `pop` 再重新赋值，将其移至尾部。
4. **头部短路清理有效性**：由于 LRU 顺序单调性，从字典头部开始遍历时，一旦遇到未过期的键，即可 `break` 停止清理。

### Trade-off
- 牺牲了固定窗口的“到期立即放行”特性，换取了滑动窗口的“持续高频持续抑制”特性，更适合日志风暴防护。

### Observability
### Alerting Rules (Code-defined)
- `DbLogSuppressionStorm`: Fires when suppression rate > 100/sec for 2min → [alerts/db_log_rate_limiter.yml](../observability/alerts/db_log_rate_limiter.yml)
- `DbLogCapacityOverflow`: Fires on any overflow eviction → Same file, critical severity
- `db_log_active_event_types`: Tracks memory footprint of the rate limiter
- `db_log_suppressed_total`: High growth rate indicates log storm; trigger alert if derivative > threshold
- `db_log_overflow_evictions`: Non-zero value means MAX_EVENT_TYPES is too low for current traffic diversity

### Verification Status
- ✅ Key set equality invariant verified by PBT (Contract ID: `db-log-key-set-equality`)
- ✅ LRU monotonicity verified by PBT (Contract ID: `db-log-lru-and-capacity`)
- ⚠️ Desync detection uses `logger.error` + best-effort cleanup (not exception) to preserve availability

## 2. 连接池指标探针 (`module_loader.py`)

### 决策
采用 **全局字典 + 显式互斥锁 + 防御性快照** 模式，而非无锁计数器或 `ThreadPoolExecutor`。

### 核心不变量 (Invariants)
1. **探针绝对隔离**：所有 `_on_*` SQLAlchemy 事件回调必须包含顶层 `try...except Exception`。探针失败绝不能抛出异常或中断数据库主流程。
2. **快照契约**：`get_pool_metrics_snapshot()` 返回的字典键集合必须**严格等于** `POOL_METRIC_KEYS`。
3. **类型安全降级**：快照中的值必须是 `int`。任何非法类型（如被外部意外注入的字符串）必须降级为 `0` 并记录 warning。
4. **并发原子性**：所有对 `_POOL_EVENT_COUNTERS` 的读写（包括 `+=`）必须在 `_POOL_EVENT_LOCK` 内完成，以兼容未来无 GIL 的 Python 版本。

### Verification Status
- ✅ Strict snapshot key contract verified by PBT (Contract ID: `pool-snapshot-strict-contract`)
- ✅ Counter atomicity under concurrency verified by PBT (Contract ID: `pool-counter-atomicity`)
- ℹ️ Snapshot iterates over `POOL_METRIC_KEYS`, not internal dict; new events require updating the constant

## 3. 优雅关闭与状态持久化 (`module_loader.py` - `flush_decay_state_on_shutdown`)

### 决策
采用 **Daemon Thread + `join(timeout)` + 幂等标志位**，而非 `ThreadPoolExecutor` 或同步阻塞。

### 核心不变量 (Invariants)
1. **进程退出不阻塞**：执行刷盘的线程必须是 `daemon=True`，确保主线程退出时该线程被立即杀死。
2. **超时熔断**：主线程等待刷盘的时间绝对不能超过 2.0 秒。
3. **幂等与不可逆**：`_DECAY_FLUSH_IN_PROGRESS` 标志一旦置为 `True`，在进程生命周期内**绝不重置**。关闭过程是单向的，防止信号重试导致并发写文件损坏。
### Verification Status
- ✅ Idempotency under retry verified by PBT (Contract ID: `shutdown-flush-idempotency`)
- ⚠️ `_DECAY_FLUSH_IN_PROGRESS` is never reset; this is intentional for shutdown-only semantics

## 4. 模块网络超时重试 (`services/module_retries.py`)

### 决策与不变量

- 每个模块最多有一条待重试记录。执行结束与下次重试时间一起提交，调度器可在重启后恢复等待中的任务。开始重试和建立执行日志在同一事务内完成；服务中断正在执行的重试时，沿用运行中任务的中断规则。
- 每次从执行结束时刻起等待一小时。参与统一推送的模块使用原执行日的业务时区兜底时间作为严格上限，开始重试前重新读取设置。（Contract ID: `module-timeout-retry-window`）
- 重试只运行原执行中仍因网络超时失败的账号，使用当前配置并保留其它账号的结果。禁用、删除或开始新的正式执行可结束等待中的重试。开发者测试不改变重试状态。
- 统一推送批次等待可执行的模块重试至多到兜底时间。已发送的批次不补发重试结果。
- 只有重试完全成功时，才清理同一模块、同一重试链中更早的失败记录及对应的环形日志正文。其他记录保留，外层事务回滚时恢复原有历史。（Contract ID: `module-timeout-retry-history`）

## CI Enforcement
- Fast unit tests (`pytest backend/tests`) provide <30s feedback on every push
- PBT contract tests (`pytest -m property`) run as required check before merge
- Both tracks are mandatory; bypassing PBT requires explicit architect approval
- Performance regression check (`benchmark-regression`) blocks merge if hot path mean latency degrades >20% vs main branch baseline

## Production Readiness
- Canary validation checklist: [canary-validation-db-log-rate-limiter.md](../../docs/runbooks/canary-validation-db-log-rate-limiter.md)
- Rollback triggers and healthy indicators are maintained in the runbook and reviewed after every canary.
