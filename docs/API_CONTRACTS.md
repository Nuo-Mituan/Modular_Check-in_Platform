# API 契约清单

版本：`1.1.3`

> 由 `scripts/openapi_base.json` 生成；请求/响应字段以 OpenAPI schema 为准。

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
| `POST` | `/api/groups/{group_id}/run` | 立即执行执行分组 |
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

## 统一推送设置响应

`GET/PUT /api/push/unified-settings` 返回：

- `timeout_enabled`：是否发送超时兜底推送。
- `timeout_time`：参与统一推送任务的网络超时重试截止时间；开启兜底发送后同时作为兜底时间。
- `plan_refresh_pending`：保存设置后批次计划刷新失败时为 `true`；设置已保存，但需重试/刷新计划。

## 错误响应

项目统一使用 FastAPI 标准格式：

```json
{"detail": "错误信息"}
```

## 模块分组

- `POST/PUT /api/groups` 支持 `start_time`、`end_time`、`repeat_cycle`、`repeat_sub_value` 及 `push_unified`、`push_independent`。
- 执行分组按组内 `position` 严格顺序执行；任一模块失败后停止后续模块。
- 模块加入执行分组后不参与自身调度与自身推送；组级统一推送在 `push_pool` 中以 `group_id` 单行记录，组级独立推送写入 `push_records`（`kind=group_independent`）。

### 分组展示字段

- 分组对象新增 `description`、`module_ids`、`next_scheduled_at`。
- 分组对象新增 `executed_today`：执行分组当天已执行过时为 true，前端“下次执行”在暂无下一期计划时显示“已执行”。
- 模块目录一级列表在前端排除 `module_ids` 中已归组的模块。

### 模块分组归属字段

- `ModuleOut` / `ModuleDetail` 新增 `execution_group_id`、`execution_group_name`；仅执行分组归属有值，用于模块详情页禁用自身调度/推送控件。
