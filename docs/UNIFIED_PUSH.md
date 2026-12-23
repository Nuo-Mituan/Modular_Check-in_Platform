# 统一推送：主触发与超时兜底

> v1.0.5 行为变更。`PUSH_MAX_WAIT_MINUTES` 已废弃，统一推送不再按“最大等待时间”自动汇总。

## 1. 主触发（唯一正常路径）

每天 **01:00**：

1. 读取所有 `enabled=true` 且 `push_unified=true` 的模块；
2. 读取每个模块当天的实际随机签到时间 `ModuleSchedule.scheduled_at`；
3. 按现有规则取最晚执行截止时间（含模块 `execution_timeout_seconds`），写入 `push_batches.trigger_at`；
4. 主触发与兜底由动态 sweep 在下一个活动时间检查，空闲时最长 5 分钟唤醒一次；
5. 若主触发前全部预期模块都已写入终态结果且没有尚可执行的网络超时重试，系统会立即提前触发汇总，不再等待 `execution_timeout_seconds` 截止时间。

若主触发发送成功：

- `push_batches.status = sent`；
- `push_pool` 明细立即清理；
- 当天后续任何超时任务都直接跳过。

主触发到达时仍未完成的模块标记为普通失败（不是 `timeout`）。

## 1.1 结果入池

定时模块执行完成后，执行器通过 `record_unified_result` **立即写入** `push_pool`；
该写入与通知模板/渠道渲染解耦。动态 sweep 只负责时间触发、超时兜底和跨日清理，
不负责收集模块执行结果。

## 2. 超时兜底（仅异常补偿）

`push_config.unified_timeout_enabled` / `unified_timeout_time`：

- 默认关闭；
- 开启后，仅当主触发**未成功**（`pending` 或 `failed`）且到达配置时间才执行；
- 兜底触发时，未完成模块标记为 `push_pool.status = timeout`；
- `push_batches.status = timeout`，`timeout_count` 记录数量；
- 消息标题/摘要包含「⚠️ 部分模块推送超时（兜底触发）」；
- 主触发已 `sent` 时，兜底任务不会发送任何消息。

超时时间必须晚于当天计算出的主触发时间，否则不生成兜底计划。

### 2.1 模块网络超时重试截止

- 失败原因为「连接超时」或「请求超时」的账号，每隔一小时重试一次；每轮只重试仍超时的账号。
- 模块（或所属执行分组）启用统一推送时，重试不得开始于本周期配置的兜底时间或其之后；未开启兜底发送也使用该配置作为截止时间。
- 仍有单独入池的模块等待重试时，统一批次会延后汇总，最迟等到兜底时间。已发送的批次不会为重试补发通知。执行分组的汇总仍以当次分组执行结果为准。

## 3. API

```http
GET /api/push/unified-settings
PUT /api/push/unified-settings

{"timeout_enabled": true, "timeout_time": "23:30"}
```

统一配置仍通过：

```http
GET /api/push/config
PUT /api/push/config
```

## 4. 状态机

```text
pending
  ├─ 主触发成功 ──> sent          （终态，禁止兜底）
  ├─ 主触发失败 ──> failed
  │                   └─ 到达超时 ──> timeout（兜底成功，终态）
  │                                    failed（兜底发送失败，不再重试）
  └─ 全部 skip ──> noop
```

`timeout` 只在兜底执行时产生；主触发成功永不进入 `timeout`。

## 5. 调度注册

| 任务 | 时间 | 作用 |
| --- | --- | --- |
| `system:unified-batch-plan` | 每日 01:00 | 计算并持久化主触发时间 |
| `system:unified-batch-sweep` | 动态一次性 | 下一次 trigger/timeout/跨日节点，最长 5 分钟安全间隔 |
| `system:unified-batch-init` | 每日 00:05 | 创建当天预期批次 |

应用启动时也会调用一次 `plan_unified_batch()`，兼容错过 01:00 的进程重启。

## 6. 回滚

见 [MIGRATION_ROLLBACK_v1.0.2.md](MIGRATION_ROLLBACK_v1.0.2.md)。
