# 签到云台 · Modular Check-in Platform

签到云台是一个自托管的自动签到平台，由一名管理员管理。每个站点的签到逻辑由独立的 Python 模块实现。你可以在网页上管理多个账号，设置固定时间或随机时间窗，查看实时日志，并选择逐项接收通知或每天收一份汇总。

[快速开始](#快速开始) · [配置签到任务](#配置签到任务) · [推送与重试](#推送与重试) · [运行与备份](#运行与备份) · [模块开发](#模块开发) · [本地开发](#本地开发) · [常见问题](#常见问题) · [许可证](#许可证)

## 快速开始

安装并启动 Docker 后，在项目根目录用 Bash 或 Zsh 执行以下命令。[Dockerfile](Dockerfile) 会将前后端打包到同一镜像。平台默认使用 SQLite，无需单独部署数据库。

### 构建镜像并准备数据目录

```bash
docker build --tag modular-checkin .
mkdir -p "$HOME/checkin"/{data,modules,logs,down,drivers}
touch "$HOME/checkin/.env"
chmod 600 "$HOME/checkin/.env"
```

示例将运行数据放在 `$HOME/checkin`。容器启动时会递归调整挂载目录的所有者，再以 `PUID` 和 `PGID` 指定的身份运行服务。请使用专用目录。如果希望宿主机上的普通用户能直接管理这些文件，请在首次启动前把该用户的 `id -u` 和 `id -g` 输出分别填入 `$HOME/checkin/.env` 的 `PUID` 和 `PGID`。

镜像构建会排除 `modules/` 下的内容。首次试用可以在启动前复制[演示签到](modules/demo_checkin/)，它只在本地模拟签到，不访问外部站点。

```bash
cp -R modules/demo_checkin "$HOME/checkin/modules/"
```

### 启动服务

```bash
docker run --detach --name checkin-platform \
  --restart unless-stopped \
  --publish 127.0.0.1:5000:5000 \
  --env-file "$HOME/checkin/.env" \
  --volume "$HOME/checkin/data:/app/data" \
  --volume "$HOME/checkin/modules:/app/modules" \
  --volume "$HOME/checkin/logs:/app/logs" \
  --volume "$HOME/checkin/down:/app/down" \
  --volume "$HOME/checkin/drivers:/app/app/push_drivers/custom" \
  modular-checkin

docker logs --follow checkin-platform
```

看到启动完成后按 `Ctrl+C` 退出日志查看，容器会继续运行。在运行 Docker 的主机上打开[健康检查](http://127.0.0.1:5000/api/health)，确认 `status` 为 `ok`、`scheduler_running` 为 `true`。示例端口仅对本机开放。

### 登录并试跑

首次创建管理员时，若 `ADMIN_PASS` 留空或设为 `admin123`，平台会在启动日志的 `Generated admin password` 行输出一次随机密码。请勿分享包含密码的日志。

1. 打开[签到云台](http://127.0.0.1:5000/)，使用默认用户名 `admin` 和初始密码登录。如果使用随机密码，请按提示改密后重新登录。
2. 进入「模块目录 → 演示签到」，填写虚构的账号和密码，选择服务器，保留「正常签到（成功）」并点击「保存配置」。
3. 点击「立即执行」，在日志抽屉查看模拟结果。手动试跑无需启用定时任务。需要自动签到时，先设置执行时间和周期，再打开模块开关。

如果跳过了复制示例的步骤，模块目录初始为空。可以直接[安装自己的模块](#安装模块)。

## 配置签到任务

### 安装模块

**只安装可信代码。** 签到模块和自定义推送驱动与服务进程共享权限，可以访问服务可读的文件和环境变量。

- **网页上传**　在「模块目录」点击「上传模块」。一个 ZIP 只放一个模块，`config.json` 和 `main.py` 必须同在压缩包根目录或同一个一级子目录。选择「覆盖同名模块」会替换代码，保留已保存的账号和调度配置。
- **目录扫描**　将模块文件夹放入宿主机的 `$HOME/checkin/modules/`，点击「扫描目录」。平台启动时也会扫描。新模块默认禁用，先填写必填参数并保存。

### 设置账号和时间

模块配置页根据 `config.json` 生成表单。账号参数使用 AES-256-GCM 加密保存，查看敏感值时需验证当前密码。支持 Chrome 参数同步的模块可以跟随「用户设置」中的全局值，关闭同步会保留当前值。

多账号模块最多可添加 50 个账号，拖动账号卡片即可调整执行顺序。平台逐个执行，默认在相邻账号之间随机等待 2–5 分钟。任一账号失败，模块的整体结果就记为失败。

| 设置 | 用法 |
| --- | --- |
| 执行时间 | 开始与结束都填 `09:00` 即固定在此时执行。填 `09:00` 到 `11:00` 则在这段时间内随机执行一次。时间窗不能跨午夜。 |
| 重复周期 | 每日、每周指定星期、每月 15 日、每月指定日期（1–28 日）或每年指定月日。2 月 29 日只在闰年执行。 |
| 执行超时时间 | 在模块配置页设置，每个账号单独计时。默认 300 秒，可填 10–86400 秒。填 `0` 表示不限制单次执行时长。环境变量 `MODULE_TIMEOUT` 不控制实际执行时限。 |

调度按 `TIMEZONE` 计算。普通模块在执行日 00:00 生成计划，执行分组在执行日 00:05 生成计划。启用模块或修改时间窗、周期时，平台也会检查本期可用时间。需要换一个随机时间时，点击「重新生成」。

### 使用分组

在「模块目录」点击「新建分组」，创建后进入分组点击「添加模块」。归入分组的模块只在分组内展示，移出所有分组后会重新出现在目录首页。

| 类型 | 执行与通知规则 |
| --- | --- |
| 普通分组 | 用于整理模块。成员保留各自的调度和推送设置。 |
| 执行分组 | 在「分组设置」统一安排时间、周期和推送。成员按顺序执行，遇到失败、禁用或无法启动的成员就停止。组内未执行的成员也计入本次分组的失败数。 |

一个模块最多加入一个执行分组。加入后，模块配置页会禁用执行时间、重新生成、执行超时和推送选项。请先配置并启用各成员，再用分组的「立即执行」检查顺序。此操作会实际运行组内模块。

## 推送与重试

在「用户设置 → 全局推送通知」中选择 Bark、Server 酱、PushPlus、钉钉或飞书，填写凭据，点击「发送测试」验证渠道。然后在模块配置或执行分组的「分组设置」中选择通知方式。

- **独立推送**按任务发送结果。多账号模块汇总为一条，执行分组在整组结束后汇总一次。
- **统一推送**把当天的结果合并为一份日报。两种方式同时开启时，统一推送优先。执行分组的成员不再单独发送通知。
- **立即执行**用于手动运行模块或分组，不发送通知，也不加入日报。

### 网络超时后如何重试

已启用的模块因「连接超时」或「请求超时」失败时，平台从每次执行结束起等待 **1 小时**再试。多账号模块只重试仍超时的账号，并读取当前保存的配置。账号成功或出现其他错误后停止重试。单纯超过模块的「执行超时时间」不会触发这项重试。

- 重试后**所有账号都成功**，本轮只保留最终成功记录，此前的超时失败记录和日志正文会一并清理。只要还有账号失败，就保留失败记录。其他轮次的历史不受影响。
- 在执行分组中，只有超时成员会重试。重试成功也不会继续执行本次已跳过的成员，组级通知仍以当次整组结果为准。
- 服务重启后，平台会恢复等待中的重试。禁用或删除模块、开始新的手动或定时执行，都会取消该模块等待中的重试。

### 日报何时发送

统一推送会根据计划执行时间和执行超时计算汇总时间。预期结果已收齐且没有需要等待的重试时，日报可以提前发送。单独参与日报的模块仍在等重试时，平台最多等到当日截止时间。日报发出后，重试结果不会触发补发。

在「推送中心 → 统一批次 → 超时推送兜底」设置「重试截止时间」，默认 `23:30`。只要模块或所属执行分组开启统一推送，即使关闭兜底发送，重试也必须在原执行日的截止时间之前开始。例如，`22:30` 超时结束，下一次重试恰好是 `23:30`，本轮就不再重试。

兜底发送默认关闭。开启后，如果设置的时间晚于计划汇总时间，且到时日报仍未发送成功，平台会尝试兜底发送。详见[统一推送说明](docs/UNIFIED_PUSH.md)。

## 运行与备份

### 查看结果

| 页面 | 可以查看的内容 |
| --- | --- |
| 运行概览 | 今日统计、调度器状态、最近失败和即将执行的任务。执行分组按组显示一次。 |
| 执行记录 | 按模块、状态或触发方式筛选。选择「超时重试」可查自动重试记录，点击记录可看实时输出或回放。 |
| 推送中心 | 查询推送记录、统一批次和兜底结果，在「驱动管理」上传、回滚或删除[自定义驱动](docs/PUSH_DRIVERS.md)。 |
| 系统日志 | 按来源和级别查看系统、模块与推送日志。日志正文写入数据库的环形日志，达到保留天数或容量上限时会清理最早的内容。 |

### 常用设置

容器读取启动时通过 `--env-file` 传入的配置。本地直接运行后端时，从当前工作目录读取 `.env`。可参考[环境变量示例](.env.example)和[后端配置](backend/app/config.py)。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `ADMIN_USER` / `ADMIN_PASS` | `admin` / 留空 | 只在创建管理员时生效。显式设置强密码后可直接登录，修改已有密码请到「用户设置」。 |
| `SECRET_KEY` | 自动生成 | 用于会话签名和参数加密。留空时保存在 `data/.secret_key`。 |
| `TIMEZONE` / `TZ` | `Asia/Shanghai` | 前者用于调度和日报，后者用于容器系统时间。 |
| `PUID` / `PGID` | `10001` / `10001` | 容器内服务进程的用户和组 ID。 |
| `ACCOUNT_INTERVAL_MIN_SECONDS` / `ACCOUNT_INTERVAL_MAX_SECONDS` | `120` / `300` | 多账号之间的最短和最长等待秒数。 |
| `UPLOAD_MAX_MB` | `10` | 模块 ZIP 上传大小上限，单位为 MB。 |
| `LOG_RETENTION_DAYS` | `31` | 初始日志保留天数，可在「用户设置 → 日志设置」调整为 1–365 天。 |
| `COOKIE_SECURE` | `false` | 通过 HTTPS 访问时设为 `true`。 |
| `TRUSTED_PROXY_IPS` | `127.0.0.1` | 容器只信任这些来源发送的代理转发头。 |

使用上述 `docker run` 命令时，宿主机地址、端口和目录由 `--publish` 与 `--volume` 决定。修改环境文件或映射后，需要重建容器才能生效。请先确认数据已持久化并备份，再停止并移除旧容器，重新执行[启动命令](#启动服务)。

### 保护和恢复数据

- **保持单实例运行。** 调度器和实时日志服务都在应用进程内运行。请只启动一个后端进程，避免重复调度。默认镜像使用 SQLite，未包含 PostgreSQL 异步驱动。
- **限制访问。** 远程使用时建议通过受控网络或 HTTPS 反向代理访问。为实时日志流关闭代理缓冲，限制 `/metrics` 和接口文档的访问范围。详见[生产安全清单](docs/PRODUCTION_SECURITY.md)。
- **先停服务再备份。** 使用上面的目录布局时，运行 `docker stop checkin-platform`，备份整个 `$HOME/checkin/`（含隐藏文件），再运行 `docker start checkin-platform`。备份时需要有权读取容器用户拥有的文件，请加密保管备份。
- **恢复时保留原密钥。** `data/` 包含数据库和自动生成的密钥。若自行指定 `SECRET_KEY`，需同时恢复原值，否则已保存的账号参数和推送凭据无法解密。还应恢复 `modules/` 和 `drivers/`，按需保留 `logs/` 和 `down/`。详见[备份与迁移指南](docs/BACKUP_AND_MIGRATION.md)。

## 模块开发

在模块目录下新建 `hello_checkin/`，放入下面两个文件。这个最小示例只验证模块能否加载、执行并返回结果。

**`config.json`** 定义模块名称、默认时间窗和参数表单。

```json
{
  "name": "本地试跑",
  "default_start_time": "09:00",
  "default_end_time": "10:00",
  "default_repeat_cycle": "daily",
  "params": [
    {"key": "note", "label": "备注", "type": "text", "default": "本地测试"}
  ]
}
```

**`main.py`** 每次接收一个账号的参数，返回成功标记和结果说明。

```python
async def run(params: dict) -> dict:
    note = params.get("note") or "本地测试"
    return {"success": True, "message": f"{note}执行成功"}
```

点击「扫描目录」，进入「本地试跑」保存配置并立即执行。开发真实模块时，账号遍历、等待、调度和通知由平台处理。请勿在输出或返回值中包含密码、Cookie 或令牌。

- **目录与标识**　API 的 `key` 是模块标识。实际文件目录以 `physical_directory` 为准，取 `directory_name` 或回退到 `key`。声明 `directory_name` 时要与实际目录名一致。下载文件建议放到 `DOWN_DIR/<module_key>/` 下。
- **模块图标**　`icon` 可使用 Emoji、模块目录内的相对路径、栅格图片 Data URI 或 HTTPS 图片地址。本地文件支持 PNG、JPG/JPEG、GIF、WebP、ICO 和 SVG，文件不超过 64 KB，像素总数不超过 1024 × 1024，扩展名须与文件头一致。SVG 经净化后转成 PNG，不能使用 SVG Data URI 或 `/static/*.svg`。
- **示例与规范**　参考[单账号演示](modules/demo_checkin/)、[多账号演示](modules/moyu_energy/)、[进阶模板](templates/advanced_checkin/README.md)和[模块开发指南](docs/MODULE_DEVELOPMENT.md)。

## 本地开发

后端使用 FastAPI、异步 SQLAlchemy 和 APScheduler，前端使用 Vue、Pinia、Element Plus 和 Vite。准备符合 [`pyproject.toml`](pyproject.toml) 中 `requires-python` 和 [`frontend/package.json`](frontend/package.json) 中 `engines` 要求的 Python、Node.js 和 npm。前端使用 npm 和仓库中的锁文件，详见[构建说明](docs/BUILD.md)。

本地安装会从源码编译 Pillow。请先按[后端构建说明](docs/BUILD.md#后端构建)准备编译器和图像处理库，再在项目根目录创建虚拟环境并启动后端。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements-dev.txt
python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 5000
```

另开一个终端，从项目根目录启动前端。

```bash
cd frontend
npm ci --include=optional
npm run dev -- --host 127.0.0.1
```

打开 [开发页面](http://127.0.0.1:5173/)。Vite 将 `/api`、`/docs` 和 `/openapi.json` 转发到本机的 `5000` 端口，可用 `VITE_PROXY_TARGET` 修改目标。在 `frontend/` 执行 `npm run build` 后重启后端，也可以直接从后端访问构建好的网页。

### 接口与测试

运行后端后可打开[交互式 API 文档](http://127.0.0.1:5000/docs)，也可以直接查阅[接口清单](docs/API_CONTRACTS.md)。管理接口使用 HttpOnly Cookie 会话，登录后的写请求默认需携带 `X-CSRF-Token`。常用查询包括 `GET /api/groups`、`GET /api/dashboard?recent_status=failed` 和 `GET /api/logs?trigger=retry`。

按上面的步骤安装前后端依赖后，在已激活虚拟环境的终端中进入项目根目录运行测试。请使用独立的测试数据，避免连接生产数据库。

```bash
python -m pytest backend/tests
python -m pytest backend/tests -m property
npm --prefix frontend run test:unit
```

## 常见问题

**本机端口已被占用怎么办？**

将启动命令中的 `--publish 127.0.0.1:5000:5000` 改为 `--publish 127.0.0.1:5001:5000`，然后访问 [本机的 5001 端口](http://127.0.0.1:5001/)。容器内仍使用 `5000`。

**为什么任务没有下次执行时间？**

先检查模块是否启用、是否加载异常，以及今天是否为执行日。当天时间窗已过时，请等待下一执行日。执行分组的计划在「分组设置」里查看，当天完成后会显示「已执行」。

**为什么只看到「尚未找到前端构建产物」？**

源码运行时，后端启动时会查找 `frontend/dist/index.html`。可以访问 Vite 开发页面，也可以先构建前端再重启后端。

## 许可证

本项目采用 [MIT + NO CLAUDE License](LICENSE)。第 2 条排除了 Anthropic, PBC 及条款列明的其他主体。分发副本或实质性部分时须保留版权声明、许可声明及第 2 条。再分发、再许可和衍生作品也须遵守第 2 条。镜像内的许可全文位于 `/app/LICENSE`。
