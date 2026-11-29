# v1.1.2 变更说明

- 版本：`1.1.2`
- 状态：开发/验证中

## Python 3.13 迁移

- 运行时、Dockerfile、CI、ruff/mypy 目标统一升级到 Python 3.13；Docker 使用 `python:3.13-slim`，跟随 3.13 最新补丁版。
- 开发依赖升级为 pytest 9.2.0 + pytest-asyncio 1.5.0，修复 pytest 9 与 pytest-asyncio 0.25 的安装冲突。
- Pillow/redis/hypothesis 下限提升到具备 cp313 wheel 的版本。
- 清理 ruff F/E9 问题，后端在 Python 3.13 下 329 项测试通过。

- 修复 import-linter CI 的无效 `pip install -e .` 步骤；import-linter 在 Python 3.13 下 3 项契约全部通过。

## 前端依赖升级

- Vue 3.5.46、Element Plus 2.14.9、Pinia 4.1.0、Vue Router 5.5.3。
- Vite 8.4.0、@vitejs/plugin-vue 6.0.11、Vitest 5.1.2、jsdom 31.0.1。
- 适配 Vite 8/Rolldown 的 manualChunks 函数式配置；Node 引擎要求提升到 >=22.22.2。
- Element Plus 改为按需组件解析并移除全量图标注册；Element Plus vendor JS 从约 1.14 MB（gzip 358 KB）降至约 547 KB（gzip 186 KB）。
- npm audit 0，前端单测 37 + 组件 8 全部通过。

## 后端依赖升级

- FastAPI 0.165.0、Uvicorn 0.55.0、SQLAlchemy 2.1.9、aiosqlite 0.22.1。
- APScheduler 3.11.3、cryptography 50.0.2、pydantic-settings 2.16.3。
- python-multipart 0.0.34、httpx 0.29.0、tzdata 2026.6。
- Pillow 13.0.0、redis 8.2.0、hypothesis 6.170.23。
- 开发工具升级到 ruff 0.17.6、mypy 2.4.1。
- SQLAlchemy 2.1 默认异步 SQLite 连接池会变为 QueuePool；显式保持 SQLite NullPool，并对 pool 指标做非负钳制。

- 抽取 `vite.shared.js`，生产构建与 Vitest 共用 Element Plus 自动解析；新增自动导入冒烟测试。

## 测试稳定性

- `test_cookie_auth_security_and_modules` 固定到午间时间运行，避免跨午夜日期切换导致偶发失败；新增 freezegun 测试依赖。

## 统一推送提前触发

- 保留模块执行超时条件与主触发时间计算。
- 新增：全部预期模块完成并写入终态结果后立即触发统一推送，不再等到模块 execution_timeout 截止。
- 主触发前仍有 pending 模块时，继续按原触发/兜底逻辑等待。

## 统一推送结果入池链路

- 定时模块执行完成后由执行器事件直接调用 `record_unified_result` 写入 `push_pool`，不依赖每分钟 sweep 收集结果。
- 结果入池与通知模板渲染解耦；通知配置/模板失败不会阻止池行提交。
- sweep 继续只负责时间触发、超时兜底和跨日清理，不作为结果采集路径。

- 提前发送成功后批次进入 `sent` 终态，原主触发和超时兜底均不会再次发送；新增回归测试覆盖。

## 定时 sweep 资源优化

- 空闲且无事件、无批次时不再执行第二次 outbox drain。
- 仅对 `trigger_at` 或 `timeout_at` 已到达的批次加载统一推送设置；未来批次直接跳过。

## 动态 sweep 调度

- 统一推送 sweep 从固定每分钟改为 `DateTrigger` 一次性调度：按下一个 trigger_at/timeout_at/跨日节点唤醒。
- 计划、执行完成提前推送、主触发和兜底完成后都会重新计算下一次活动时间。
- 无活动时保留 5 分钟最大空闲安全间隔。

## 调度与设置一致性

- 保存统一推送超时设置后立即重新计算当天批次 trigger_at/timeout_at，并刷新动态 sweep 与主触发任务。
- 拆分 `scheduler.refresh_module`：模块校验、计划 job、执行 job、兜底 job 分别下沉为私有方法。

## 设置刷新反馈与结构收尾

- 统一设置响应新增 `plan_refresh_pending`；计划刷新失败时接口明确标记，前端提示设置已保存但计划未刷新。
- 拆分 `_install_zip_sync`：解压、路径校验、目标解析、配置校验分别独立，保留统一回滚。
- 拆分 `migrate_modules`：显式映射、自动匹配、单条迁移和报告分离。

## 结构收尾（配置与调度）

- 拆分 `Settings.prepare`：目录/密钥/运行限制/推送限制分别独立。
- 拆分 `_ensure_current_locked`：现有 schedule 收口、候选生成、持久化分别独立，锁粒度与提交顺序保持不变。

## module_loader 结构收尾

- 拆分 `ModuleConfig.validate_config`：参数、标识、图标、旧 cron、周期校验分别独立。
- 拆分 `validate_and_normalize_params`：switch/number/select/text 四类参数分别归一化，主函数只遍历汇总。

## 调度日志降噪

- 模块“已安排本次执行”日志按模块、日期和 scheduled_at 去重；每进程生命周期内同一模块同一执行时间每天只输出一次，重启后可能再次输出一次。
- 手动修改执行时间导致 scheduled_at 变化时重新输出一次。
- 进程重启后首次调度仍会记录一次。
