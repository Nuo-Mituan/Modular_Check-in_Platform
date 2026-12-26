## 后端构建

Docker 构建和质量检查工作流已包含下列编译依赖。直接在本机运行后端时，请先安装 C/C++ 编译器、Python 开发头文件以及 JPEG、zlib 和 WebP 开发库。

Debian 或 Ubuntu 使用系统 Python 时可执行以下命令。若使用其他 Python 发行版，请确认开发头文件与所用解释器匹配。

```bash
sudo apt-get update
sudo apt-get install -y build-essential python3-dev libjpeg-dev zlib1g-dev libwebp-dev
```

macOS 请先安装 Xcode Command Line Tools，再用 Homebrew 安装图像库。

```bash
brew install jpeg-turbo webp
```

在项目根目录激活虚拟环境后，安装开发依赖并检查图标所需的编解码器。

```bash
python -m pip install -r backend/requirements-dev.txt
python -m pip check
python -c "from PIL import features; assert all(features.check(c) for c in ('jpg', 'zlib', 'webp'))"
```

为修复 CVE-2026-137940，`backend/requirements.txt` 暂时锁定 [Pillow 官方修复提交](https://github.com/python-pillow/Pillow/commit/f1d7ae17507a9131ee5f7599dd045a6ef4d40e08)，由 pip 校验源码包的 SHA-256。开发依赖通过 `-r requirements.txt` 复用同一份声明。首次安装需要访问 GitHub 和 Python 包索引。待 PyPI 发布包含修复的正式版后，可改回固定发行版并重新验证图标处理。

## 包管理器约定（TD-29）

本项目唯一受支持的包管理器是 **npm**，lockfile 为 `frontend/package-lock.json`。

```bash
cd frontend
npm ci --include=optional     # CI / 发布环境，严格按 lock 安装
npm install                   # 本地开发，会更新 lock（需随 commit 提交）
npm run build                 # 产出 frontend/dist
```

### 版本升级

`npm version <newver>` 只修改 `package.json` 与 `package-lock.json`（npm 侧内部同步）。
后端版本需另行同步 `backend/app/__init__.py` 与 `pyproject.toml`；
发布脚本会做跨侧等值断言，不等即拒绝打包。

### 不支持

pnpm / yarn：未验证，不提供排障支持。`pnpm-lock.yaml` / `yarn.lock` 若出现在工作区，
发布门禁将直接拒绝（TD-29）。
