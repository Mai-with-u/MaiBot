# MaiBot 正式发版与回滚操作手册（SOP）

本文档记录 MaiBot 主程序、WebUI（`maibot-dashboard`）、Docker 镜像与桌宠客户端的**一键幂等发版流程**与异常处理方法。

---

## 1. 一键全自动幂等发版（推荐）

在 `dev` 分支工作区干净且已通过 `gh auth login` 登录仓库管理员账号的前提下，直接运行：

```bash
uv run release            # 自动补全并递增小版本（例如 1.4.9 -> v1.4.10；中途失败重跑自动沿用未完成版本）
uv run release v1.4.10    # 或显式指定目标版本号
```

> 常用可选参数：
> - `--dry-run`：只跑全部护栏校验并打印执行计划，不改文件、不推送、不触发 CI。
> - `--status`：只读查询指定版本的发版进度。
> - `--webui 1.11.0`：显式指定 WebUI 正式版本号（不传时若 `dashboard/package.json` 已领先于 PyPI 最新正式版则沿用，否则在有前端改动时自动 patch + 1）。
> - `--pet-desktop 1.0.2 --pet-android 1.0.3`：可选同步结构化升级桌宠客户端版本号。
> - `--attach path/to/file.zip`：可重复指定额外本地附件，按 SHA256 幂等挂载到对应 GitHub Release。
> - `--no-merge`：等待 Release PR 的 `Release validation` 和 `Dependency Review` 通过后暂停。
> - `--no-auto-approve`：在 `maibot` 环境等待人工审批。
> - `--allow-large-jump`：显式允许跨大版本或异常跨度版本号（默认拦截防手滑）。

### 执行流程与内置护栏

1. **前置只读护栏（发生任何修改前拦截）**：
   - **规范版本校验（零正则）**：基于 `packaging.version.Version` 严格校验三段式 `x.y.z`（拦截前导零、多余前缀、非标准后缀、空输入或恶意字符）。
   - **版本号只升不降**：对照 `origin/main`、当前 `dev`、全部 Git Tag 与 PyPI 实时版本，禁止降级、禁止覆盖已发布版本，并拦截异常大跨度误输。
   - **WebUI 不可覆盖护栏**：若 `dashboard/` 相比 `main` 有新改动但目标 `maibot-dashboard` 正式版已在 PyPI 存在，立即报错提示推进 WebUI 版本号。
   - **工作区与权限校验**：强制位于 `dev` 分支且工作区干净，自动 fast-forward 同步 `origin/dev`，校验 `pyproject.toml` / `requirements.txt` 依赖同步、`gh` 登录态与仓库写权限，以及附件存在性与重名/冲突检查。
2. **结构化 Bump & Changelog（幂等）**：
   - 通过 `tomlkit` 更新 [pyproject.toml](../pyproject.toml)、通过 `json` 更新 [dashboard/package.json](../dashboard/package.json)（绝不用正则替换）。
   - 若 [changelogs/changelog.md](../changelogs/changelog.md) 尚无 `# [x.y.z]` 章节，自动从最近正式 Tag 的提交历史生成并插入顶部；若已有人工润色章节则保留原样。
   - 本地先跑 `uv run ruff check` 快速排错，提交并推送到 `dev`。
3. **云端预发与门禁（[prepare-main-release.yml](../.github/workflows/prepare-main-release.yml)）**：
   - 自动触发 `--ref dev` 的 **Prepare Main Release**（若同提交已存在绿灯 Release PR 或运行中任务则直接复用）：
   - **Preflight Gate**（[release_preflight.py](../.github/scripts/release_preflight.py)）：在上传任何 PyPI 包前完成版本单调性、重复 Tag/PyPI 拦截、WebUI 树一致性、依赖同步、主程序 wheel/sdist 预构建审计与 `twine check --strict`，再跑 Ruff、Pyright、全量 `pytest` 与 WebUI `typecheck + lint + test + build`。
   - **幂等发布分支 `release/x.y.z`**：同一 `dev` 提交重试直接沿用原分支；若中途在 `dev` 推入了 lint/缺陷修复，自动基于最新 `dev` 用 `--force-with-lease` 刷新未合并的 Release PR。
   - 构建并上传 `maibot-dashboard` 正式版到 PyPI（`uv build` 构建，`uvx twine check --strict` 校验，通过 `webui` 环境的 PyPI Trusted Publisher 上传），锁定 `release/x.y.z` 依赖并在发布 PR 的提交上回报 `Dependency Review` 和 `Release validation`（含 `maibot init` 烟雾测试）。
4. **自动 Squash 合并 & 全链路发布（[publish-maibot.yml](../.github/workflows/publish-maibot.yml)）**：
   - `Release validation` 与 `Dependency Review` 通过后自动 Squash 合并 `release/x.y.z -> main`。
   - 实时跟踪 `Publish MaiBot`；遇到 `maibot` 环境审批门禁时，若当前登录的 `gh` 账号在审批列表中则自动通过 API 批准部署（否则打印审批链接等待人工放行）。
   - 自动完成 PyPI Trusted Publishing 上传与 SHA256 校验 → Docker Hub 与 `ghcr.io/mai-with-u/maibot` 多架构镜像（AMD64 + ARM64，共用 manifest digest，同步更新 `vX.Y.Z`、`X.Y.Z`、`X.Y`、`X`、`main`、`latest`）→ 创建 GitHub Release → 清理已合并 `release/x.y.z` 分支 → 自动构建并挂载 Windows / Android 桌宠安装包（[publish-pet-clients.yml](../.github/workflows/publish-pet-clients.yml)）→ 触发 CNB 镜像与 Release 同步。
5. **可选额外附件 & 发版后收尾**：
   - 按 SHA256 去重上传 `--attach` 指定的本地附件（已存在且一致则跳过，内容不一致则拒绝覆盖）。
   - 自动检查 `dev` 上的 `dashboard/package.json`，若 `<=` PyPI 最新正式版则自动推进到下一轮 patch 开发号（如 `1.10.11`）并推送 `dev`。

### 首次配置 Dashboard 发布

在 PyPI 的 `maibot-dashboard` 项目登记下面两个 GitHub Trusted Publisher。GitHub 从对应工作流的 `webui` 环境签发短期发布凭据。

| Owner | Repository | Workflow filename | Environment |
| --- | --- | --- | --- |
| Mai-with-u | MaiBot | publish-webui-dist.yml | webui |
| Mai-with-u | MaiBot | prepare-main-release.yml | webui |

### 中途失败如何重跑（完全幂等）

无论失败发生在哪一步（Ruff/Pyright/pytest/WebUI lint 报错、网络波动、Docker 超时、桌宠单平台失败或本地按 `Ctrl+C` 中断）：
- 如果是代码/lint 问题：在 `dev` 上修完提交即可；
- 然后**直接重新执行完全相同的命令**：
  ```bash
  uv run release v1.4.10
  ```
已完成的步骤会自动跳过，`Prepare Main Release` 会自动吸收 `dev` 新修复，`Publish MaiBot` 若检测到 PyPI 已上传该版本会自动检索并复用原已校验产物（无需手动填写 `resume_run_id`）。

---

## 2. 预发布版本（Alpha / Beta / RC）流程

如需在正式发版前发布候选版本（例如 `v1.5.0rc1`）：

1. 确认目标分支上 `pyproject.toml` 与 `requirements.txt` 已使用 `==` 锁定一个已上 PyPI 的 `maibot-dashboard` 版本（允许 `.dev*` 版本）。
2. 运行：
   ```bash
   uv run release v1.5.0rc1 --prerelease
   ```
3. 预发布隔离保护：
   - PyPI 正常发布 `1.5.0rc1`（`pip` / `uv` 默认不安装预发布版）；
   - Docker 仅推送 `v1.5.0rc1` 与 `1.5.0rc1` 标签，**绝不覆盖** `latest`、`main`、`X.Y`、`X`；
   - GitHub Release 自动标记为 **Pre-release**，**不会**触发桌宠正式附件构建。

---

## 3. 手动网页触发与回滚

### 手动在 GitHub Actions 触发
如果不使用本地 CLI，仍可按传统三步手动在网页操作：
1. 在 `dev` 更新 `pyproject.toml`、`dashboard/package.json`、`changelogs/changelog.md` 并推送。
2. 手动运行 **Prepare Main Release**（首次切换新工作流前请选择 `Use workflow from: dev`，合入 `main` 后默认 `main` 即可）。
3. 确认 Release PR 的 `Release validation` 和 `Dependency Review` 通过后 Squash 合并，并在 **Publish MaiBot** 的 `maibot` 环境点击 **Approve and deploy**。

### 应急回滚
1. **PyPI**：PyPI 不允许覆盖已发布版本；如需阻止新用户装到问题版本，可在 PyPI 后台 **Yank** 对应版本，再通过 `uv run release vX.Y.(Z+1)` 快速发布补丁版。
2. **Docker**：在 Docker Hub 和 GHCR 将 `latest` / `main` 指回上一个健康版本的镜像 digest，或尽快发布 `x.y.(z+1)` 覆盖。
3. **GitHub Release**：在问题版本 Release 说明顶部追加醒目提示，引导用户升级至修复版本或暂退回上一稳定版本。
4. **热修回流检查**：每次 `main` 变更都会由 [main-dev-sync-check.yml](../.github/workflows/main-dev-sync-check.yml) 自动检查是否存在未同步回 `dev` 的代码热修，未回流时会自动创建提醒 Issue。
