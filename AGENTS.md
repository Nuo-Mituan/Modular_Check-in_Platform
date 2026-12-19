# AGENTS.md — Modular Check-in Platform AI 协作规则

> 本文件是仓库唯一 AI/IDE 规则权威，已合并并替代旧的 `.cursorrules` 与 `.cursorrules.md`。
> 旧的版本锚点、历史副本和重复规则不再保留；如需新增规则，只修改本文件。

## 项目定位与版本来源

- 项目：自托管每日签到平台；后端 FastAPI + async SQLAlchemy + APScheduler + SQLite/PostgreSQL，
  前端 Vue 3 + Pinia + Axios + Element Plus；单管理员模型。
- 本文件不固定项目版本号。版本以 `backend/app/config.py` 的 `app_version`、`pyproject.toml`、
  `frontend/package.json`、`Dockerfile` / `Dockerfile.dev` 的实际值为准；修改版本时同步检查
  这些位置、`CHANGELOG.md` 与对应 `docs/RELEASE_NOTES_*.md`。
- 模块物理目录以 `directory_name` / `physical_directory` 为准，API `key` 不等于磁盘目录。
- 技术债状态以 `docs/TECH_DEBT.md` 为准，不在本文件中固化具体编号。

## 核心约束（每次修改前必读）

1. **认证**：Cookie 会话 + CSRF；禁止在 localStorage 存储认证信息（仅允许清理旧版遗留 key）。
2. **分层**：Service 层不得新增 FastAPI Request/Response 依赖；现有例外仅限
   `services/auth_sessions.py`（Response）与 `services/module_upload.py`（UploadFile），重构时移除。
3. **加密**：敏感数据必须使用 `crypto.py` v2（AES-256-GCM + HKDF-SHA256）。
4. **日志**：
   - Router/Service 应用级运行日志：使用模块级 `logging.getLogger(__name__)`；禁止自行创建
     `FileHandler` 或绕过根 logger sink 落盘。沿用同文件既有 logger 模式即为合规。
   - 业务/审计/需持久化回放的记录：使用 `ring_log`；`execution_logs.output` 已废弃，
     正常路径不得写入，仅 ring_log 写失败时允许紧急 fallback。
5. **推送**：遵循 `push_drivers/` 注册表模式；自定义驱动不是安全沙箱。
6. **调度**：仅支持 5 种合法周期 daily/weekly/monthly_15/monthly/yearly + 子选项联动。
7. **数据**：既有库 schema 变更通过 `migrations.py` 的 ALTER TABLE；`main.py#patch_schema`
   仅保留 `users.password_must_change` 启动兼容补丁，不再新增变更。
8. **API 兼容**：字段只能新增，不得随意删除/改名/改变类型；错误状态码与响应结构保持稳定。
9. **异步安全**：禁止在 async 路径直接执行同步阻塞 IO；数据库 Session 必须正确关闭。
10. **状态机**：修改核心状态机必须先更新 ADR/Contract ID，并补充
    `backend/tests/property/` PBT；默认测试、PBT 与 benchmark 必须通过。
11. **类型检查**：改动文件必须通过 mypy；不得新增 mypy 错误，存量错误按
    [docs/TECH_DEBT.md](docs/TECH_DEBT.md) 跟踪。

## 必读文档索引

- [docs/ai-rules/architecture.md](docs/ai-rules/architecture.md)
- [docs/ai-rules/api-contracts.md](docs/ai-rules/api-contracts.md)
- [docs/ai-rules/constraints.md](docs/ai-rules/constraints.md)
- [docs/ai-rules/dev-sop.md](docs/ai-rules/dev-sop.md)
- [docs/MODULE_DEVELOPMENT.md](docs/MODULE_DEVELOPMENT.md)
- [docs/PUSH_DRIVERS.md](docs/PUSH_DRIVERS.md)
- [backend/app/DESIGN_DECISIONS.md](backend/app/DESIGN_DECISIONS.md)

## AI 协作原则

- 先读源码和上述文档，再修改；不得凭假设生成不存在的 API、字段、端点或文件。
- 修改前确认影响范围，检查对应索引文档；遵循 dev-sop.md 的闭环流程，不跳步、不过度设计。
- 涉及加密/调度/推送时，严格遵守 constraints.md 的规格定义。
- **版本一致性**：代码、`pyproject.toml`、`frontend/package.json`、Dockerfile、
  CHANGELOG 与 Release Notes 的版本必须一致；发现不一致时先提醒用户，不自行假定目标版本。
- 不修改与本任务无关的前端样式、路由或业务逻辑，除非明确要求并补充测试。
- 修改 `frontend/src/components/ModuleIcon.vue` 的已验证安全路径逻辑时，必须同步补充前端测试。

## 文件上传与图标红线

- 路径型资源校验“扩展名 + 文件魔数”；只有 multipart 上传接口才校验
  `Content-Type + 魔数`；禁止对没有 Content-Type 输入的接口描述 MIME 校验。
- 图标仅来自模块物理目录内文件，支持 ico/png/jpg/jpeg/webp/svg；本地图片
  ≤64KB、解码尺寸 ≤1024×1024，扩展名必须与真实文件头一致。
- SVG 文件必须经 `defusedxml`（禁用 DTD/实体/外部引用，拒绝脚本、事件处理器、
  foreignObject 与外部引用）净化后由 `resvg-py` 栅格化为 PNG；禁止原样返回
  `image/svg+xml`。SVG Data URI 与 `/static/*.svg` 路径仍不支持；上传 ZIP 内的
  `.svg` 也必须通过同一净化校验。
- 图标错误可用稳定 code：`icon_format_default` / `icon_size_default`；无 code 时前端展示具体 detail。
  新增 code 必须保持 detail 与状态码不变，且 default code 不得与具体迁移 detail 共存，
  并同步 api-contracts 测试。
- 免鉴权图标接口不得在错误 detail 中回显物理目录名或内部路径校验细节；完整原因只写日志。
- 图标错误文案判定必须走单一共享函数 `frontend/src/utils/iconErrorMessage.js`，禁止组件内另写 status→文案映射。
