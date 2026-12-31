# API 契约与前端路由

> 本文以 `backend/app/routers/`、`main.py` 与 `schemas.py` 的实际实现为准。
> 除特别标注外，`/api` 下的接口都需要 Cookie 会话；非 `GET/HEAD/OPTIONS` 还需 `X-CSRF-Token`。
> `POST /api/auth/login` 是唯一免 CSRF 的写接口。

## 认证体系
| 机制 | 实现 |
|---|---|
| 会话载体 | HttpOnly Cookie（checkin_session），SameSite=Strict |
| 会话存储 | 服务端 auth_sessions 白名单 + SHA256 哈希 |
| CSRF | 写方法需 X-CSRF-Token 头（登录接口除外） |
| 续期 | 每 session_renew_interval_seconds（默认300s）自动续期 |
| 强制改密 | password_must_change=true 时仅允许 /auth/session、/auth/me、/auth/logout、/auth/logout-all、/auth/change-password |

## 公开端点

| 方法 | 路径 | 认证 | 参数 | 响应模型 | 用途 |
|---|---|---|---|---|---|
| GET | /api/health | 否 | - | HealthOut | 健康检查 |
| GET | /api/modules/icon | 否 | Query: key, path | 二进制 Response | 模块本地图标 |
| GET | /metrics | 否 | - | text/plain | Prometheus 指标（根路径，不在 /api 下） |

> `GET /docs` 公开；`GET /api`（`include_in_schema=False`）返回名称、版本、文档与健康检查路径。

## 认证

| 方法 | 路径 | 认证 | 参数 | 响应模型 | 用途 |
|---|---|---|---|---|---|
| POST | /api/auth/login | 否 | Body: LoginRequest | LoginResponse | 登录并设置 Cookie |
| GET | /api/auth/session | 是 | - | SessionResponse | 校验并续期；未登录返回 401 |
| GET | /api/auth/me | 是 | - | UserOut | 当前登录用户 |
| POST | /api/auth/logout | 是 | - | MessageResponse | 登出当前会话 |
| POST | /api/auth/logout-all | 是 | - | MessageResponse | 注销全部会话 |
| PUT | /api/auth/username | 是 | Body: UsernameUpdateRequest | UserOut | 修改用户名 |
| POST | /api/auth/change-password | 是 | Body: ChangePasswordRequest | MessageResponse | 修改密码 |

## 模块

| 方法 | 路径 | 认证 | 参数 | 响应模型 | 用途 |
|---|---|---|---|---|---|
| GET | /api/modules | 是 | - | list[ModuleOut] | 模块列表 |
| POST | /api/modules/scan | 是 | - | ScanResponse | 扫描磁盘并热加载 |
| POST | /api/modules/upload | 是 | Multipart: file；Form: name；Query: overwrite；无独立 icon 字段 | UploadResponse | 上传 ZIP |
| POST | /api/modules/schedule/preview | 是 | Body: SchedulePreviewRequest | SchedulePreviewResponse | 预览周期与下次日期 |
| POST | /api/modules/schedule-preview | 是 | Body: SchedulePreviewRequest | SchedulePreviewResponse | 隐藏别名（include_in_schema=False） |
| GET | /api/modules/{module_id} | 是 | Path: module_id (int) | ModuleDetail | 模块详情 |
| PUT | /api/modules/{module_id} | 是 | Body: ModuleUpdateRequest | ModuleDetail | 更新配置 |
| GET | /api/modules/{module_id}/chrome-sync | 是 | Path: module_id (int) | ChromeSyncOut | 读取模块 Chrome 同步状态 |
| PUT | /api/modules/{module_id}/chrome-sync | 是 | Body: ChromeSyncUpdate | ChromeSyncOut | 设置模块 Chrome 同步开关 |
| PATCH | /api/modules/{module_id}/enabled | 是 | Body: ToggleRequest | ModuleOut | 启用/禁用 |
| POST | /api/modules/{module_id}/reveal-sensitive | 是 | Body: RevealSensitiveRequest | RevealSensitiveResponse | 二次验证查看敏感参数 |
| POST | /api/modules/{module_id}/run | 是 | - | RunResponse | 手动执行 |
| POST | /api/modules/{module_id}/test | 是（开发者模式） | - | RunResponse | 测试执行；非开发者返回 403 |
| POST | /api/modules/{module_id}/schedule/regenerate | 是 | - | RegenerateScheduleResponse | 重新生成本期时间 |
| DELETE | /api/modules/{module_id} | 是 | Path: module_id (int 或 key)；Query: delete_files、expected_key、expected_created_at | MessageResponse | 删除模块 |

### 扫描、暂停与分组归属

- 扫描写入前核对目录是否发生变更。若读盘期间发生删除、安装或回滚，扫描会重新读盘。物理目录取 `directory_name`，空值或空字符串回退到 `key`。
- 已识别模块的扫描错误以 API key 报告，并同步写入 `load_error`。扫描异常时保留 `enabled` 并撤销任务，修复重扫后仅恢复仍启用模块的有效计划。列表和详情不展示被挂起的待执行时间。
- 列表与详情允许暂停加载异常的已启用模块。PATCH 暂停无需读取磁盘配置，禁用、取消待执行计划和删除重试一起提交。异常模块暂停后不能再次启用，直到文件修复并重扫成功。
- `POST /api/groups/{group_id}/modules` 重复加到同组返回原组详情，已有其他执行分组时返回 HTTP 400。普通分组可多选。成员增删及分组删除遇到分组或模块锁忙时返回 HTTP 409。详见[分组契约](../API_CONTRACTS.md#模块分组)。

- 执行分组成员请求单独重新生成计划时返回 HTTP 409，退出执行分组后恢复独立规划。

### ZIP 安装

- `POST /api/modules/upload` 优先使用表单 `name` 作为 API key，省略时依次从配置所在的一级目录、ZIP 文件名推导。已有记录始终沿用其物理目录。上传前后目录归属或目标身份变化、目录有其他所有者时返回 HTTP 409，`overwrite=true` 也不能覆盖其他模块。
- 声明的 `directory_name` 与目标不符、目标扫描异常或 `load_error` 非空时返回 HTTP 400。无关模块的扫描错误不影响目标安装。确认提交后返回原有 `UploadResponse`，包含 `message` 和 `module`。提交结果暂时无法确认时返回 HTTP 503，并保留恢复所需的文件。

### 模块删除与执行

- `POST /api/groups/{group_id}/run` 默认同步返回 200。`?background=true` 返回 202 和 `GroupRunOut`，重复请求复用正在运行的任务。刷新从详情的 `active_run` 恢复，按 `GET /api/groups/{group_id}/run?run_id=…` 查询。只有 `completed` 才能用返回的统计更新页面。详见[手动执行与进度查询](../API_CONTRACTS.md#手动执行与进度查询)。
- 模块目录和两类分组详情统一使用 `module_query_service` 的输出。计划按模块和本期执行日配对，普通分组也显示模块的实际执行分组归属。
- 删除和执行启动互斥。模块正在执行、所属执行分组忙，或删除前复核发现模块身份或执行分组已经改变时，删除返回 HTTP 409。重复启动运行中的模块也返回 HTTP 409。
- 删除时列表和详情页同时提交打开确认框时的 `expected_key`、`expected_created_at`。服务端在操作锁内复核，任一不匹配返回 409。旧客户端可省略两项。SQLite 新分配的模块和分组编号在删除后不再复用。
- 默认 `delete_files=true`。物理目录还有其他所有者时返回 HTTP 409 并保留所有记录及文件。显式传入 `delete_files=false` 可仅删除当前模块及其关联记录。
- 删除事务同时清理执行记录和对应正文、计划、重试、分组关系及 `chrome_sync:{module_id}`。提交后才撤销调度并清理同步缓存。删除回滚时保留原记录和调度，重建同编号的模块默认关闭同步。

### Chrome 同步

- 模块开关 PUT 的请求体为 `{"enabled":true}` 或 `{"enabled":false}`。PUT 和 GET 都返回 `supported`、`enabled` 和可为空的 `chrome_version`。无历史设置时默认关闭，首次开启成功即返回 `enabled=true` 和写入的版本。
- 支持同步的单账号模块开启后，普通保存沿用当前全局版本，其他参数按表单保存。关闭同步保留当前版本，允许手动编辑。开关只采用当前模块的已确认响应。
- 全局版本保存成功后，客户端同步更新 `chrome_major_version` 对应的缓存值、`loaded` 和 `degraded`。保存完成前发出的旧读取不能回退缓存或设置页输入框。部分模块同步失败时，HTTP 207 仍表示全局值已保存，受影响模块见 `failed_module_ids`。

### 模块图标契约

- `POST /api/modules/upload` 仅接收 ZIP，没有独立的 multipart `icon` 字段；图标是模块目录内的文件，
  由 `config.json` 的 `icon` 相对路径引用。
- `GET /api/modules/icon?key=<key>&path=icon.jpg` 公开读取模块物理目录内的图标；`key` 1–80 字符，`path` 默认 `icon.ico`、最长 255 字符。
- 允许扩展名：`.ico` / `.png` / `.jpg` / `.jpeg` / `.gif` / `.webp` / `.svg`；SVG Data URI 仍不支持。
- 路径型资源没有 Content-Type 输入；校验方式是“扩展名 + 文件魔数”一致性：
  PNG `89 50 4E 47`、JPEG `FF D8 FF`、GIF `GIF87a/89a`、WebP `RIFF....WEBP`、ICO `00 00 01 00`；
  `.svg` 校验 XML 根节点为 `<svg>`。扩展名与真实格式不一致、或魔数不识别的返回 415。
- SVG 文件必须先用 `defusedxml` 解析（禁止 DTD/实体/外部引用），并拒绝 script、foreignObject、
  事件处理后缀 `on*`、外部 `href/src`、外部 CSS `url()`/`@import` 等；通过 `resvg-py` 栅格化为 PNG。
  上传 ZIP 内的 `.svg` 同样要经过净化校验。
- 后端再通过 Pillow 解码/尺寸校验；不宣称 MIME 白名单，因为该接口不接收 MIME 头。
- 本地文件与上传 SVG 输入上限 64KB（远程图标遵循 `remote_icon_max_bytes`，默认 256KB）、解码像素上限 1024×1024；超限返回 413。
- PNG/JPEG/GIF/WebP/ICO/SVG 输出统一为 `image/png`；不存在 `image/svg+xml` 响应。
- 响应统一带 `X-Content-Type-Options: nosniff`、`ETag` 与
  `Cache-Control: public, max-age=86400, must-revalidate`，支持 `If-None-Match` 304。
- 该接口免鉴权（`<img>` 直接加载），仅暴露模块目录内图标；仍建议在网络层限制
  `/api/modules/icon` 的访问来源，避免图标资源被匿名批量枚举。

### 图标请求三态

| 条件 | 状态码 | body | code |
|---|---|---|---|
| key 语法非法（不满足首字符字母/数字等） | 403 | `{"detail":"模块标识不合法"}`，不含 directory_name/内部正则细节 | 无 |
| 合法 key 但模块或图标文件不存在 | 404 | `{"detail":"图标不存在"}` | 无 |
| 后缀不支持或非法 SVG | 415 | 默认 detail，或 SVG 净化/渲染失败 detail | `icon_format_default` |
| 默认格式/大小错误 | 415/413 | 原 detail | `icon_format_default` / `icon_size_default` |

### 图标错误 code 契约

图标错误响应保持原有 `detail` 与 HTTP 状态码，并新增**可选** `code` 字段：

```json
{"detail": "图标格式不合法", "code": "icon_format_default"}
```

| code | 状态码 | 出现条件 | 前端行为 |
|---|---|---|---|
| `icon_format_default` | 415 | 默认格式错误（后缀/魔数不匹配、解码失败、SVG 净化或栅格化失败） | 回退固定 PNG/JPG/GIF/WebP/ICO/SVG 文案 |
| `icon_size_default` | 413 | 文件超限、SVG 尺寸/像素超限、DecompressionBomb | 回退固定“文件过大”文案 |
| 无 `code` | 415 | 其他带有具体 detail 的迁移/校验错误 | 直接展示后端 `detail` |

- 该字段为向后兼容的新增字段；`code` 为 None 时不输出 `null`，旧响应形态不变。
- 路径型资源没有 Content-Type 输入；这里不涉及 MIME 校验。

## 推送

| 方法 | 路径 | 认证 | 参数 | 响应模型 | 用途 |
|---|---|---|---|---|---|
| GET | /api/push/config | 是 | - | PushConfigOut | 获取推送配置 |
| PUT | /api/push/config | 是 | Body: PushConfigUpdate | PushConfigOut | 保存推送配置 |
| GET | /api/push/unified-settings | 是 | - | PushUnifiedSettingsOut | 统一推送设置 |
| PUT | /api/push/unified-settings | 是 | Body: PushUnifiedSettingsUpdate | PushUnifiedSettingsOut | 更新统一推送设置 |
| POST | /api/push/reveal | 是 | Body: RevealSensitiveRequest | PushRevealResponse | 二次验证查看推送密钥 |
| POST | /api/push/test | 是 | - | PushTestResponse | 测试推送 |
| GET | /api/push/records | 是 | Query: kind, status, page, page_size | PushRecordPage | 推送记录（分页） |
| GET | /api/push/batches | 是 | Query: status, page, page_size | PushBatchPage | 推送批次（分页） |
| GET | /api/push/drivers | 是 | - | list[dict] | 驱动列表 |
| POST | /api/push/drivers/upload | 是 | Multipart: file；Form: key, name, version | dict | 上传自定义驱动 |
| POST | /api/push/drivers/{key}/rollback | 是 | Path: key；Body: DriverRollbackRequest | dict | 回滚驱动 |
| DELETE | /api/push/drivers/{key} | 是 | Path: key | dict | 删除驱动 |

`GET /api/push/records` 的筛选和展示共用同一组取值。`group_independent` 含分组独立推送和分组补发，`supplement` 为模块补发。两类的 `pending` 表示等待补发。渠道或目标已变更时，`error` 给出暂停原因。修订和认领字段仅供内部使用，未知状态显示原值。批次状态单独解释。

`PUT /api/push/unified-settings` 先提交 `timeout_enabled` 和 `timeout_time`，再刷新日报计划。保存成功后返回 HTTP 200。若计算计划、注册主任务或刷新后续检查失败，`plan_refresh_pending=true`，前端提示设置已保存并重新读取配置。调度器在下次检查时重试。正常刷新和当天无任务时返回 `false`。

`GET /api/push/batches` 的 `pending_count` 取未完成明细数。成功清理明细后保留投递时的各项计数和摘要。`status=timeout` 表示兜底已送达。兜底尝试已确认失败时保持 `failed`，`timeout_attempted_at` 保留尝试时间。`details_cleared` 反映明细是否已经清空。审计和投递令牌只用于服务端内部。

## 日志与系统

| 方法 | 路径 | 认证 | 参数 | 响应模型 | 用途 |
|---|---|---|---|---|---|
| GET | /api/logs | 是 | Query: module_id, status, trigger, page, page_size | LogPage | 执行日志列表 |
| DELETE | /api/logs | 是 | Query: module_id | MessageResponse | 清除已完成记录（运行中保留） |
| GET | /api/logs/{log_id} | 是 | Path: log_id (int) | LogDetail | 执行详情与输出 |
| GET | /api/logs/{log_id}/stream | 是 | Query: last_seq；Header: Last-Event-ID | SSE | 实时日志流 |
| GET | /api/dashboard | 是 | Query: recent_limit | DashboardOut | 仪表盘统计 |
| GET | /api/meta | 是 | - | MetaOut | 系统元信息 |
| GET | /api/settings/chrome | 是 | - | ChromeSettingsOut | 读取全局 Chrome 主版本号与降级状态 |
| PUT | /api/settings/chrome | 是 | Body: ChromeSettingsUpdate | ChromeSettingsUpdateOut | 保存全局 Chrome 主版本号并同步模块 |
| GET | /api/settings/logs | 是 | - | LogSettingsOut | 日志设置 |
| PUT | /api/settings/logs | 是 | Body: LogSettingsUpdate | LogSettingsUpdateOut | 更新日志设置 |
| GET | /api/settings/developer | 是 | - | DeveloperModeOut | 开发者模式状态 |
| PUT | /api/settings/developer | 是 | Body: DeveloperModeUpdate | DeveloperModeOut | 切换开发者模式 |
| GET | /api/system/logs | 是 | Query: scope_type, level, page, page_size | SystemLogPage | 系统环形日志 |
| GET | /api/system/metrics | 是 | - | RuntimeMetricsOut | 运行时诊断指标 |

`GET /api/meta` 的 `upload_max_mb` 与模块 ZIP 接口使用同一配置。上限按 `1024 × 1024` 字节换算，等于上限可上传。缺字段时由服务端校验。

`GET /api/logs` 的 `trigger` 按实际来源筛选。手动执行为 `manual`，定时执行为 `schedule`，分组成员沿用分组的触发方式。网络超时重试为 `retry`，开发者测试执行为 `test`。省略该参数时不限制来源，未知值返回 HTTP 422。手动分组及其重试保持静默，不消耗定时计划。分组计划正在执行或已执行时，`POST /api/groups/{group_id}/schedule/regenerate` 返回 HTTP 409。

`GET /api/logs/{log_id}` 在记录不存在时返回 HTTP 404。成功读取到空正文时 `output` 为空字符串，`last_seq` 为 0。环形日志读取失败返回 HTTP 503，`detail` 为“执行日志暂时无法读取，请稍后重试”。首次加载详情遇到 503 时，抽屉依次等待 1、2、3 秒重试，也可手动重新加载。

`DELETE /api/logs` 在清理开始时固定符合条件的已完成执行 ID，排空待写日志后，在同一事务中分批删除这些 ID 对应的正文和元数据。提交失败时两者均保留。开始清理时仍在运行的任务即使随后完成，也不属于本次删除范围。

启动、定时清理及 `PUT /api/settings/logs` 采用同样的清理顺序，只选取 `started_at` 严格早于保留期边界的已完成执行。按片段时间清理时跳过仍有关联执行记录的正文。设置接口的 `removed_ring` 包含按执行 ID 删除的正文和按时间裁剪的片段，`removed_history` 统计删除的执行记录。容量配额仍在写入时生效。

## SSE 实时日志协议

只有确认执行结果已提交后，执行器才发布业务终态 `done`。订阅先于历史回放建立。回放、实时消费或响应发送中断时释放订阅。若执行仍在运行但没有活动的发布者，只复查数据库状态，读取请求不能将任务改为失败。

```http
GET /api/logs/{log_id}/stream?last_seq={seq}
Headers: Accept: text/event-stream, Last-Event-ID: {seq}
```

事件格式：

```text
id: 123
event: chunk
data: {"text":"...","seq":123}
```

心跳是 SSE 注释帧（不是 `ping` 事件）：

```text
: keep-alive

```

结束事件：

```text
event: done
data: {"status":"success|failed","message":"...","duration_ms":123,"last_seq":123}
```

- `chunk` 与 `done` 是实际事件名；不存在 `log` / `ping` 事件；
- `chunk.data` 只有 `text`、`seq`，没有 `level` / `ts`；
- 旧记录无环形日志时，`chunk` 的 `seq` 为 0；
- 断点续读取 `last_seq` 查询参数和 `Last-Event-ID` 请求头中较大的有效值。全局序号跨日志跳号正常。某个订阅的队列丢弃片段后，从该订阅最后发送的位置补读仍保留的正文，按序号去重。发送 `done` 前再补读一次。
- 首次回放、溢出补读或终态补读失败时，服务端释放订阅并关闭本次流，不发送 `done`。客户端从最后收到的序号重连。已完成且确实没有正文的执行仍会收到一次 `done`。
- 抽屉只在接收正文后推进游标。未收到有效终态的断流保持执行中，依次等待 1、2、3 秒重连。收到新序号后重置连续重试次数。连续重连失败后读取详情核对，仍在运行或核对失败时保留手动重连入口。
- 关闭或切换日志会取消本次详情读取、实时连接和重连定时器。跟踪执行时，只对当前日志已确认的 `success` 或 `failed` 发送一次 `finished`，包括首次读取时已结束的短任务。单纯浏览已完成的历史记录不会触发刷新。模块页完成刷新只合并摘要并更新列表，保留表单草稿。

## 前端路由与权限守卫

| 路径 | 视图 | 鉴权要求 | 敏感操作 |
|---|---|---|---|
| / | AppLayout | requiresAuth | 重定向 /dashboard |
| /login | LoginView | guestOnly | - |
| /change-password | ChangePasswordView | requiresAuth | 强制改密 |
| /dashboard | DashboardView | requiresAuth | 统计卡片 |
| /modules | ModulesView | requiresAuth | 卡片网格 |
| /groups/:id | GroupDetailView | requiresAuth | 分组设置、成员增删与排序、执行和删除 |
| /modules/:id | ModuleDetailView | requiresAuth | 参数/账号/调度/推送 |
| /logs | LogsView | requiresAuth | RunLogDrawer |
| /push-center | PushCenterView | requiresAuth | **查看密钥需二次验证(Reveal)** |
| /system-logs | SystemLogsView | requiresAuth | **仅管理员可见** |
| /settings | SettingsView | requiresAuth | 账号/日志/安全 |
| /guide | GuideView | requiresAuth | 模块开发文档 |

路由守卫：父路由 `/` 统一声明 `requiresAuth`，子路由继承；`/login` 仅 `guestOnly`；
未认证→`/login`，强制改密→`/change-password`，未匹配路径→`/dashboard`。

分组详情页切换编号后，需等分组详情和候选模块列表均加载完毕，且详情 ID 与路由一致，才开放写操作。切换或离开页面会使旧确认和未完成的响应失效，并停止发送剩余的批量添加请求。已发往服务端的操作可能仍会完成。
