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

## 5. 模块执行、配置与删除的一致性

- 同一进程内，只要同一键的锁仍被持有、等待或借用，其他调用方取得的必须是同一个实例。空闲缓存达到上限不能打断锁的移交。取消、异常和后台任务退出都释放原实例。（Contract ID: `module-operation-lock-identity`）
- 删除与执行启动互斥。需要多把锁时，依次取执行分组锁、模块锁和参数写锁。手动执行、测试、重试和删除均在模块锁内复核已读取的模块身份（key、创建时间、物理目录）。重试和删除还要复核执行分组归属。执行结果仅能更新原模块当前这次运行中的记录，日志和模块的开始时间均须吻合。（Contract ID: `module-attempt-ownership`）
- 删除事务包括执行历史、同步开关、重试、计划、分组关系和推送池关联。提交失败时恢复暂存目录，保留原调度和缓存。提交过程中收到取消请求时，等待提交结果，再决定恢复目录或清理已删除模块的任务及缓存。
- 普通保存、模块同步和全局同步共用参数写锁，锁内刷新数据并完成提交。同步开启时，普通保存只对支持同步的单账号模块强制使用当前全局 Chrome 版本。关闭后恢复手动编辑。旧密文升级仅在原密文仍匹配时写回。（Contract ID: `chrome-synced-parameter`）
- 清理历史时先固定目标执行 ID 并排空日志写入，再在同一事务内分批删除对应正文和元数据。回滚后两者都保留，清理过程中刚结束的其他执行不受影响。SQLite 新分配的执行 ID 必须超过现存记录、旧序列与历史正文引用的上界，删除后不回用。（Contract ID: `execution-history-atomic-delete`）
- 实时日志延时清理绑定具体执行流实例。替换实例后旧回调失效，即使回调已经进入事件队列也不能关闭新流。（Contract ID: `execution-stream-cleanup`）

## 6. 模块扫描、暂停与执行分组归属

- 扫描在写事务外读取目录，提交前在目录变更锁内核对代次。删除和安装完成或回滚后都使旧快照失效。删除按执行分组锁、模块锁、参数写锁、目录变更锁的顺序加锁。物理目录按 `directory_name or key` 认定，存在其他所有者时只允许明确保留文件的记录删除，禁止覆盖。（Contract ID: `module-directory-ownership`）
- 上传先在隐藏目录内解压，在目录变更锁内复核目标并暂存旧目录。目标身份和加载结果通过校验后，安装标记与扫描结果一同提交。取消必须等正在进行的文件替换或提交结束。重启或发生异常时，未提交的安装恢复原目录，已提交的安装保留新目录并完成清理。（Contract ID: `module-upload-commit`）
- 扫描按实际物理目录匹配记录。只有原目录已消失、原记录尚未绑定其他目录时，才允许通过显式 `legacy_key` 迁移。同一目录有多条记录时报告冲突并停止调度，保留全部记录。重复扫描保持 ID、API key、密文、启用意愿和用户计划。并发插入失败只回滚本次插入的保存点。（Contract ID: `module-scan-identity`）
- 文件缺失或配置损坏时保留启用意愿，写入 `load_error` 并撤下定时任务和重试任务。修复并重扫后只恢复仍启用模块的有效计划。主动暂停无需加载文件，禁用、取消待执行计划和清除重试在同一事务中完成。异常未清除时拒绝启用。（Contract ID: `module-scan-availability`）
- 任何模块可同时属于多个普通分组，至多属于一个执行分组。变更成员先锁分组，再锁模块，锁内复核归属。SQLite 同时约束成员写入和分组类型变更。旧库已有重复归属时停止升级并报告冲突，保留所有成员供核对。（Contract ID: `module-execution-group-owner`）

## 7. 执行结果、到期认领和分组业务日

- 随机窗口开始早于例行规划时刻时提前规划下一执行日，固定时刻等于规划时刻也提前规划。随机兜底应用最小提前量后仍须位于当日窗口之内，固定时刻保留原定时间和 300 秒启动宽限。（Contract ID: `schedule-planning-window`）
- 独立计划只允许未被执行分组托管的模块生成和认领。变更归属与重生成按模块锁、计划锁的顺序互斥，入组事务撤销独立待执行计划，保留已认领任务及执行历史。（Contract ID: `schedule-independent-owner`）
- 同步入口超时或取消即确定失败，迟到返回值不得覆盖该结果。工作线程退出前保留运行包和模块互斥，下一账号仍须串行。每次加载只卸载一次。（Contract ID: `sync-runner-lifetime`）
- 启动事务在提交前取得执行 ID。若提交结果不明或提交后未接管，先等待事务结束，再按模块身份、执行 ID、开始时间及来源核对并终结仍在运行的原记录。原重试认领按中断规则恢复。接管后只有执行器能写终态。（Contract ID: `execution-start-ownership`）
- 分组只累计按顺序返回的已确认成功结果，首次失败、未能启动或提交未确认时停止。清理执行历史不改变运行结果。（Contract ID: `group-committed-results`）
- 同一执行分组的后台手动请求在运行中复用任务编号，与同步执行、编辑和调度共用分组锁。按成员顺序确认成功数，整组统计提交后才发布 `completed`。未启动即取消、异常和正常退出都释放原锁。进度绑定分组编号、分组创建时间和任务编号，进程仅保留运行中的任务及最近 256 个终态。重启后不自动重放，分组详情以已提交的统计为准。（Contract ID: `group-background-run`）
- 单账号预算同时覆盖导入和执行。先到的账号时限或重试截止时间结束本次调用，取消优先保留取消结果。只有入口加载成功后报告的网络超时可重试，已加载的入口在退出时只卸载一次。（Contract ID: `account-run-budget`）
- 日志、模块摘要和下次重试一起提交。确认提交后才能广播业务终态、发送通知或清理本次重试。提交未确认时中断日志流，保留原重试链及账号结果。恢复时只有仍匹配运行中日志的原重试链可按一小时间隔和截止规则继续，已落库的终态不重放。注册任务失败仅影响内存调度，已提交的记录可按原到期时间恢复。（Contract ID: `execution-commit-before-publish`）
- 执行时在工作线程读取实时配置、导入入口。每次导入使用独立包名，账号超时和重试截止时间覆盖导入阶段。取消或超时不能调用迟到的入口，也不能遗留临时路径和包。（Contract ID: `runner-import-isolation`）
- 分组按成员顺序等待执行，首个失败后停止。手动、定时和超时重试日志依次使用 `manual`、`schedule` 和 `retry`。成员静默，手动分组及其重试没有推送和日报副作用，不消费定时计划。（Contract ID: `group-attempt-source`）
- 固定时刻按业务时区解释。仅在执行日、到期后最多 300 秒内允许开始，保留原定时间。处于规划时刻或更早的固定任务提前生成。普通时间窗、五种周期和闰日含义不变。（Contract ID: `fixed-occurrence-window`）
- 回调绑定归属编号、计划编号、业务日、生成时间和原定时间。模块 `pending/fallback`、分组 `pending` 只能由匹配的到期回调原子改为 `running` 一次。仅原认领者能完成为 `executed` 或 `missed`。重启后遗留的运行中计划标记为 `missed`，不重放。（Contract ID: `schedule-claim-identity`）
- 分组从认领到写入结果始终占用原计划 `period_start` 对应的日报位置。300 秒宽限只限制未开始的计划。清理旧批次时与同一业务日的写入互斥，并跳过仍在执行的分组。已发送或已兜底的迟到结果沿用原日补发规则，已过期批次不重开。（Contract ID: `group-report-business-day`）

## 8. 统一推送审计、投递和规划

- 补发仅使用登记时的渠道和目标配置。修订标识从存储的密文计算，不保存凭据副本。旧记录有明确渠道时只核对渠道，无渠道、渠道改变、目标改变或回执渠道不符都不能标记成功。修改兜底或模板不改变投递目标。（Contract ID: `supplement-destination`）
- 发送日报时到达的定时结果，随日报送达终态按业务日及原模块或分组身份登记补发。即时发送和恢复共用持久化认领，只有持有当前令牌的投递者能确认并清理对应明细。中断接管复用业务键。重试结果和关闭补发模式不创建发件任务，审计回执不作为发送凭证，迟到结果不覆盖已发摘要。（Contract ID: `supplement-delivery-owner`）
- 日报预期集合和串行预算复用同一事务中的业务日计划与有序成员。可执行且仍待规划的分组保留待完成位置，未齐时提前和主触发都须等待。非执行日、无成员、明确取消及过期的未执行分组不阻塞，已认领任务保留原业务日。认领投递时重新核对，兜底和中断接管沿用原规则。（Contract ID: `push-daily-plan-readiness`）
- 从 `processed_at` 起完整保留至少 30 天的审计回执，日志保留期更长时跟随日志保留期。边界时刻仍可去重。仅分批删除严格早于窗口、状态为 `processed`、有正文回执且无认领的事件。窗口外已清理的键不再承诺去重。未确认和处理中事件继续走恢复流程，死信沿用独立策略。（Contract ID: `push-audit-retention`）
- 审计事件与批次结果一起提交。消费者原子认领待处理或过期的事件。写线程在同一个 SQLite 事务中按唯一事件键登记 `audit_seq` 并写入正文，提交后才确认。失败保留重试或进入既有死信流程。确认中断时重放沿用回执，日志滚动不重写已送达的审计。（Contract ID: `push-audit-commit-once`）
- 同一业务日的主触发和兜底共用一份投递租约。准备摘要、标记未完成项与取得令牌在同一事务内完成。网络请求在业务日锁外执行，每次重试和最终提交都必须仍持有原令牌。过期接管后旧令牌失效。（Contract ID: `push-delivery-owner`）
- 主发送成功进入 `sent`，失败进入 `failed`，可在有效兜底时刻再尝试。兜底成功进入 `timeout`，已确认的兜底失败保留 `failed` 和明细，当日不再投递。仅成功、无需投递或跨日结束时清理对应明细。扫描按真实结果计数，租约竞争不算失败。（Contract ID: `push-fallback-terminal`）
- 批次存续期间，预期数和各状态计数取同一事务内刷新后的明细。已发送批次保留投递快照，清理和迟到补发不覆盖历史摘要。（Contract ID: `push-pool-counts`）
- 有时限的账号按各自时限累加，同一模块的相邻账号之间加等待上界。分组按串行成员累加。零时限至少等到配置截止和已知预算的较晚者。全部完成仍可提前汇总，待重试仍受原业务日截止约束。（Contract ID: `push-serial-budget`）
- 先生成执行计划，再按业务日同步预期集合、主触发和兜底，随后更新内存任务。失效的回调不能提前投递。刷新不得改写活动投递、已确认的兜底失败或已送达的批次。设置已提交但刷新失败时向调用方报告待刷新。（Contract ID: `push-plan-refresh`）

## 9. 日志写入、订阅和断点回放

- 队列取得空位后才在队列锁内分配序号，等待容量期间释放锁。非阻塞写入遇到满队列时计数并返回 0，不消耗序号。序号按入队顺序递增，审计回执仍须等待对应事务提交。（Contract ID: `ring-queue-order`）
- 写线程在存储故障后按有上限的指数退避验证可写性。即使没有新审计也能恢复。空探测不生成正文、不消耗序号，只有成功提交才能解除降级。（Contract ID: `ring-writer-recovery`）
- 过期清理以开始时间和清理开始时已结束的执行 ID 为准，沿用手动清理的排空和事务规则。按片段时间裁剪只处理没有对应执行记录的正文及其他范围的日志，容量配额仍在写入时执行。（Contract ID: `execution-retention-snapshot`）
- 读取执行正文失败时，详情返回 503，已开始的流停止且不发送 `done`。重连从最后实际交付的序号继续。成功读取到零条正文仍允许发送终态。（Contract ID: `execution-stream-read-failure`）
- 运行中的日志先订阅，再回放，最后消费实时事件。关闭、取消、异常和正常结束都释放本次订阅一次。延迟清理和迟到的片段不能覆盖已排队的终态。没有活动订阅时只复查持久化状态，仍在运行或已被清理时断开，不由日志读取请求写入失败结果。中断执行的恢复仍由启动流程负责。（Contract ID: `execution-stream-lifetime`）
- 仅当本订阅实际丢弃片段时，才在发送后续实时片段前从最后已发送的游标补读。回放期间再次溢出仍须补读。结束时再核对一次环形日志，在保留范围内按递增序号交付正文且不重复，最后只交付一次 `done`。全局 `seq` 跨执行跳号属于正常情况。（Contract ID: `execution-stream-replay`）

## 10. 推送驱动发布

- 安装和回滚在同一注册表锁中校验候选、原子替换活动文件、切换发送模块及元数据。发布失败保留原活动版本，只清理本次安装尚未发布的新目录。列表和首次加载在工作线程取得快照，发送不持有注册表锁。（Contract ID: `push-driver-publication`）

## 11. 跨事务与并发操作补充约束

- SQLite 自动分配的模块和分组编号在删除后不回用。删除请求可附带确认时的标识和创建时间，锁内复核原实例。删除、覆盖安装与同模块执行互斥，删除还与计划生成互斥。目录变更前先取模块锁，删除时依次取分组、模块、参数、计划、目录锁。删除暂存记录与数据库确认标记按操作编号配对，多次取消也要等待移动或提交完成。提交状态未明时保留现场，在扫描前核实后再清理或恢复。（Contract ID: `module-deletion-recovery`）
- 配置保存与启停共用参数写锁，按提交顺序协调调度。随机时间回退仍限于原窗口，固定时间规则不变。定时分组成员的首次重试和后续重试都沿用原计划业务日。仪表盘只统计正在执行的模块。（Contract ID: `module-timeout-retry-window`，Contract ID: `schedule-planning-window`）
- 驱动标识不与内置渠道重名。卸载必须先移出活动目录，配置确认与驱动变更互斥。只有明确的布尔成功及匹配的渠道才表示送达，回执附加内容转成有限文本，不能阻止成功状态提交。（Contract ID: `driver-receipt-contract`）
- 跨日清理保留仍在有效预算内的独立计划，原日待发批次在到期后仍能被接管。补发键区分原安装实例，已登记任务保留原业务键，旧实例不能确认新实例的结果。（Contract ID: `push-daily-plan-readiness`，Contract ID: `supplement-delivery-owner`）
- 同一执行的正文与截断提示按入队顺序发布。SSE 请求依赖在开始传输前释放数据库连接，后续按需短读。初始化异常和关停均按资源依赖逆序释放，阻塞等待放入工作线程。图标同键合并、异键有界并发，不复用已关闭的线程池。（Contract ID: `execution-stream-replay`，Contract ID: `shutdown-flush-idempotency`）

## CI Enforcement
- Fast unit tests (`pytest backend/tests`) provide <30s feedback on every push
- PBT contract tests (`pytest -m property`) run as required check before merge
- Both tracks are mandatory; bypassing PBT requires explicit architect approval
- Performance regression check (`benchmark-regression`) blocks merge if hot path mean latency degrades >20% vs main branch baseline

## Production Readiness
- Canary validation checklist: [canary-validation-db-log-rate-limiter.md](../../docs/runbooks/canary-validation-db-log-rate-limiter.md)
- Rollback triggers and healthy indicators are maintained in the runbook and reviewed after every canary.
