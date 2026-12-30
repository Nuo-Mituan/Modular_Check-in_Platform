# API 契约清单

版本：`1.1.3`

> 请求和响应字段以当前服务的 OpenAPI 定义为准。`scripts/openapi_base.json` 用于发布兼容性对比。

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| `POST` | `/api/auth/change-password` | 修改密码 |
| `POST` | `/api/auth/login` | 账号密码登录 |
| `POST` | `/api/auth/logout` | 退出当前会话 |
| `POST` | `/api/auth/logout-all` | 注销全部会话 |
| `GET` | `/api/auth/me` | 当前登录用户 |
| `GET` | `/api/auth/session` | 校验并续期当前会话 |
| `PUT` | `/api/auth/username` | 修改用户名 |
| `GET` | `/api/dashboard` | 仪表盘统计与最近执行（支持 `recent_status`） |
| `GET` | `/api/groups` | 模块分组列表 |
| `POST` | `/api/groups` | 创建分组 |
| `GET` | `/api/groups/{group_id}` | 分组详情 |
| `PUT` | `/api/groups/{group_id}` | 更新分组 |
| `DELETE` | `/api/groups/{group_id}` | 删除分组 |
| `POST` | `/api/groups/{group_id}/modules` | 添加模块到分组 |
| `DELETE` | `/api/groups/{group_id}/modules/{module_id}` | 从分组移除模块 |
| `PUT` | `/api/groups/{group_id}/order` | 调整组内模块顺序 |
| `POST` | `/api/groups/{group_id}/run` | 手动执行分组，可选后台运行 |
| `GET` | `/api/groups/{group_id}/run` | 按 `run_id` 查询后台手动执行进度 |
| `POST` | `/api/groups/{group_id}/schedule/regenerate` | 重新生成分组本期执行时间 |
| `GET` | `/api/health` | 健康检查 |
| `DELETE` | `/api/logs` | 清空执行记录 |
| `GET` | `/api/logs` | 分页查询执行记录 |
| `GET` | `/api/logs/{log_id}` | 执行详情 |
| `GET` | `/api/logs/{log_id}/stream` | 实时日志流（SSE，支持 last_seq 断点续读） |
| `GET` | `/api/meta` | 系统信息 |
| `GET` | `/api/modules` | 模块列表 |
| `GET` | `/api/modules/icon` | 读取签到模块本地图标 |
| `POST` | `/api/modules/scan` | 扫描模块目录并热加载 |
| `POST` | `/api/modules/schedule/preview` | 预览周期子选项与下一次执行日期 |
| `POST` | `/api/modules/upload` | 上传 ZIP 模块并热安装 |
| `DELETE` | `/api/modules/{module_id}` | 彻底删除模块 |
| `GET` | `/api/modules/{module_id}` | 模块详情、账号与执行时间 |
| `PUT` | `/api/modules/{module_id}` | 保存账号、随机时间与推送开关 |
| `GET` | `/api/modules/{module_id}/chrome-sync` | 读取模块 Chrome 同步状态 |
| `PUT` | `/api/modules/{module_id}/chrome-sync` | 设置模块 Chrome 同步开关 |
| `PATCH` | `/api/modules/{module_id}/enabled` | 启用或禁用模块 |
| `GET` | `/api/modules/{module_id}/icon` | 代理远程模块图标 |
| `POST` | `/api/modules/{module_id}/reveal-sensitive` | 二次密码校验后显示敏感参数明文 |
| `POST` | `/api/modules/{module_id}/run` | 立即执行一次 |
| `POST` | `/api/modules/{module_id}/schedule/regenerate` | 手动重新生成本期随机时间 |
| `POST` | `/api/modules/{module_id}/test` | 开发者模式下执行一次测试 |
| `GET` | `/api/push/batches` | 统一推送批次摘要 |
| `GET` | `/api/push/config` | 读取全局推送配置 |
| `PUT` | `/api/push/config` | 保存全局推送配置 |
| `GET` | `/api/push/drivers` | 推送驱动列表 |
| `POST` | `/api/push/drivers/upload` | 上传并热加载自定义推送驱动 |
| `DELETE` | `/api/push/drivers/{key}` | 删除自定义推送驱动 |
| `POST` | `/api/push/drivers/{key}/rollback` | 回滚自定义驱动 |
| `GET` | `/api/push/records` | 推送历史记录 |
| `POST` | `/api/push/reveal` | 二次密码校验后显示推送凭据明文 |
| `POST` | `/api/push/test` | 发送推送测试消息 |
| `GET` | `/api/push/unified-settings` | 读取统一推送兜底设置 |
| `PUT` | `/api/push/unified-settings` | 保存统一推送兜底设置 |
| `GET` | `/api/settings/chrome` | 读取全局 Chrome 版本 |
| `PUT` | `/api/settings/chrome` | 保存全局 Chrome 版本 |
| `GET` | `/api/settings/developer` | 读取开发者模式 |
| `PUT` | `/api/settings/developer` | 开启或关闭开发者模式 |
| `GET` | `/api/settings/logs` | 读取日志保留设置 |
| `PUT` | `/api/settings/logs` | 修改日志保留天数并立即裁剪 |
| `GET` | `/api/system/logs` | 只读系统/应用日志 |
| `GET` | `/api/system/metrics` | 只读运行时指标 |
| `GET` | `/api/version` | 版本与更新判定信息 |
| `GET` | `/metrics` | Prometheus Metrics |

## 执行日志与断点续读

- `GET /api/logs` 的 `trigger` 支持 `manual`、`schedule`、`retry` 和 `test`。省略时查询全部触发方式，其他值返回 HTTP 422。
- `GET /api/logs/{log_id}` 返回执行状态、环形日志保留的正文 `output` 及其最后一个序号 `last_seq`。成功读取到空正文时返回空字符串和 0。正文暂时不可读时返回 HTTP 503。首次查询不存在的记录时，详情和流接口均返回 HTTP 404。
- `GET /api/logs/{log_id}/stream` 取 `last_seq` 和 `Last-Event-ID` 中较大的有效值，只回放该执行在游标之后仍保留的片段。序号全局分配，同一执行的序号可以不连续。订阅队列溢出时，服务端先补读再继续推送。
- `done` 只表示已确认的 `success` 或 `failed`。连接结束时若未收到 `done`，客户端可从最后实际接收的片段重连，或读取同一条执行详情核对状态。断线和读取日志均不改变执行结果。详见 [SSE 实时日志协议](ai-rules/api-contracts.md#sse-实时日志协议)。
- `PUT /api/settings/logs` 保存保留天数后立即清理。过期的已完成执行按开始时间选取，正文与记录一起删除。`removed_ring` 包含随执行删除的正文和按时间清理的其他片段，`removed_history` 只统计已删除的执行记录。

## 版本检查响应

`GET /api/version` 额外返回：

- `latest_version`
- `has_update`
- `html_url`
- `check_failed`

## 运行概览最近记录

`GET /api/dashboard`：

- `recent_limit`：返回条数，默认 8，范围 1–30；
- `recent_status`：可选，`success` 或 `failed`；不传时保持原有最近执行行为；
- 运行概览页面当前使用 `recent_status=failed`，仅展示最近失败记录。

## 推送记录

`GET /api/push/records` 支持按 `kind` 和 `status` 组合筛选。类型包括模块独立推送 `independent`、分组独立推送 `group_independent`、统一汇总 `unified` 和单条补发 `supplement`。状态包括等待中 `pending`、成功 `success` 和失败 `failed`。补发恢复后同一条记录会更新状态，重新读取即可看到结果。客户端遇到未知值时显示原值。

## 统一推送设置响应

`GET /api/push/unified-settings` 和 `PUT /api/push/unified-settings` 使用相同的响应模型。

- `timeout_enabled` 控制是否启用兜底发送。
- `timeout_time` 是网络超时重试的截止时间。开启兜底且该时间晚于主触发时间时，也用它安排兜底投递。
- `plan_refresh_pending` 表示本次保存后的刷新是否需要重试。若设置已提交但规划或任务注册失败，PUT 返回 HTTP 200 和 `true`，后台在下次检查时重试。刷新成功或当天无任务时返回 `false`。GET 返回已保存的设置，该标志默认为 `false`，不能据此判断后台重试进度。

`GET /api/push/batches` 中的 `pending_count` 表示当前未完成数。`sent` 和 `timeout` 分别表示主发送和兜底送达。兜底确认失败后保留 `failed` 和 `timeout_attempted_at`，当日不再发送。`details_cleared` 表示明细是否已清空，历史摘要保留送达时的计数。详见[统一推送说明](UNIFIED_PUSH.md)。

## 错误响应

项目统一使用 FastAPI 标准格式：

```json
{"detail": "错误信息"}
```

## 模块扫描和暂停

- `POST /api/modules/scan` 优先匹配实际物理目录。已匹配记录的 `invalid[].key` 使用稳定的 API key，`invalid[].error` 与列表和详情中的 `load_error` 一致。无法匹配的无效目录按目录名报告。
- 扫描报错保留 `enabled`。暂停派发的待执行计划在列表和详情中显示 `schedule_status="none"`、`current_schedule_at=null`。修复重扫后，仍启用的模块恢复有效计划。
- `PATCH /api/modules/{module_id}/enabled` 传入 `{"enabled":false}` 时无需读取配置，提交后撤销计划和重试。启用时，配置无法解析返回 HTTP 409，配置已可读但扫描错误仍存在时返回 HTTP 400。

## 模块 ZIP 上传限制

`GET /api/meta` 返回正整数 `upload_max_mb`，取自 `UPLOAD_MAX_MB`。`POST /api/modules/upload` 按 ZIP 文件的字节数判断，允许等于 `upload_max_mb × 1024 × 1024`。元数据不可用或旧服务未返回此字段时，页面不预设大小上限，由上传接口校验。解压后的文件限制另行生效。

上传目标按表单 `name`、模块所在的一级目录名、ZIP 文件名的顺序确定。更新已改名的模块时，填写原 API key 并传 `overwrite=true`。声明目录与物理目录不一致或目标加载异常时返回 HTTP 400。物理目录已有其他所有者时，覆盖上传和默认删除都返回 HTTP 409。仅删除记录可用 `DELETE /api/modules/{module_id}?delete_files=false`。详见[安装与删除示例](MODULE_DEVELOPMENT.md#10-打包上传与更新)。

## 模块分组

- `POST/PUT /api/groups` 支持 `start_time`、`end_time`、`repeat_cycle`、`repeat_sub_value` 及 `push_unified`、`push_independent`。
- 执行分组按组内 `position` 严格顺序执行，任一模块失败后停止后续模块。手动执行不消费定时计划，不发送通知，也不写入日报。成员日志的 `trigger` 按来源分别为 `manual`、`schedule` 或 `retry`。
- 分组运行中或本期已执行时，重新生成计划返回 HTTP 409。每个定时回调只认领匹配的到期计划。`last_run_at` 和 `last_scheduled_run_at` 记录开始时间，跨午夜完成的定时分组仍属于原计划业务日。
- 同一模块最多加入一个执行分组，可同时加入多个普通分组。重复加入同组返回该组详情，加入另一执行分组返回 HTTP 400。分组或相关模块正在执行或变更时，成员操作返回 HTTP 409。移出执行分组或删除该组后可重新加入其他执行分组。
- 模块加入执行分组后不参与自身调度与自身推送；组级统一推送在 `push_pool` 中以 `group_id` 单行记录，组级独立推送写入 `push_records`（`kind=group_independent`）。

### 手动执行与进度查询

- `POST /api/groups/{group_id}/run` 默认等待执行结束，仍返回 HTTP 200 和 `ok`、`success`、`failed`。传入 `?background=true` 时，HTTP 202 返回 `GroupRunOut`。同组后台任务运行时重复提交返回同一个 `run_id`。普通分组返回 400，不存在的分组返回 404，同步执行、定时执行或编辑持锁时返回 409。
- `GET /api/groups/{group_id}/run?run_id=…` 返回 `group_id`、`run_id`、`status`、`total`、`success` 和 `failed`。`running` 表示执行中。`completed` 表示已取得整组结果，首个失败及后续未运行成员均计入 `failed`。`failed` 和 `cancelled` 分别表示任务异常中断和取消，此时以已提交的分组统计为准。
- `GET /api/groups/{group_id}` 的 `active_run` 返回当前后台任务，空闲时为 `null`。页面重新打开后按原编号继续查询，断线时只重试读取。单进程保留所有运行中任务及最近 256 个终态。编号与分组不符、进程重启或终态已淘汰时查询返回 404，客户端重新读取详情。重启不重放手动任务，已提交的整组统计仍保存在数据库中。

### 分组展示字段

- 分组对象新增 `description`、`module_ids`、`next_scheduled_at`。
- 分组对象新增 `executed_today`：执行分组当天已执行过时为 true，前端“下次执行”在暂无下一期计划时显示“已执行”。
- 模块目录一级列表在前端排除 `module_ids` 中已归组的模块。

### 模块分组归属字段

- `ModuleOut` 和 `ModuleDetail` 的 `execution_group_id`、`execution_group_name` 表示实际执行归属。同一模块在普通分组、执行分组和模块目录中使用相同的归属与计划字段。未加入执行分组时两个归属字段均为空。
