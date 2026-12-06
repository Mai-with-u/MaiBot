# MaiBot 正式发版与回滚操作手册（SOP）

本文档记录 MaiBot 主程序、WebUI（`maibot-dashboard`）、Docker 镜像与桌宠客户端的标准发布流程及异常处理方法。

---

## 1. 发版前准备（在 `dev` 分支完成）

在触发自动发版工作流前，请在 `dev` 上确认以下四项已更新并推送：

1. **主程序版本号**：[pyproject.toml](../pyproject.toml) 中的 `[project].version` 已更新为目标正式版 `x.y.z`（例如 `1.4.10`）。
2. **WebUI 正式版本号**：确认 [dashboard/package.json](../dashboard/package.json) 中的 `version` 为本次要发布的正式版本（例如 `1.10.10`，不能带预发布后缀）。
3. **更新日志**：[changelogs/changelog.md](../changelogs/changelog.md) 顶部已写好 `# [x.y.z] - YYYY-MM-DD` 章节（分为“主要功能”和“细节与修复”两部分）。可先运行脚本自动生成草稿再人工润色：
   ```bash
   uv run python .github/scripts/generate_changelog_draft.py --version 1.4.10
   ```
4. **依赖同步与测试全绿**：`dev` 最新提交的 `Python CI`（依赖同步、Ruff、Pyright、全量 `pytest`）与 `Check WebUI` 均为绿灯。

---

## 2. 触发预发与创建 Release PR

1. 在 GitHub Actions 页面打开 **Prepare Main Release**（[.github/workflows/prepare-main-release.yml](../.github/workflows/prepare-main-release.yml)），点击 **Run workflow**。
2. 工作流会自动按以下顺序执行：
   - **Preflight Gate**：先校验版本号、Changelog 格式、依赖同步，并完整跑一遍 Ruff、Pyright、全量 `pytest` 及 WebUI `typecheck + lint + test + build`；任一环节失败会立即中止，不会上传任何包到 PyPI。
   - **准备 `release/x.y.z` 分支**：构建并上传 `maibot-dashboard` 正式版到 PyPI，并将 `release/x.y.z` 上的依赖固定为该正式版。
   - **创建 / 更新发布 PR**：自动向 `main` 提起 `feat: 发布 x.y.z 与 WebUI a.b.c` PR，并自动触发 **Publish MaiBot** 的打包审计 + `maibot init` 烟雾测试（上报 `Release validation` 状态）。

---

## 3. 审核、合并与自动发布

1. 检查发布 PR 中的 Changelog 摘要与 `Release validation` 绿灯状态。
2. 使用 **Squash and merge** 合并发布 PR 到 `main`（仓库已锁定仅允许 Squash 合并）。
3. 合并后 **Publish MaiBot**（[.github/workflows/publish-maibot.yml](../.github/workflows/publish-maibot.yml)）自动串联执行：
   - **人工审批**：在 `maibot` Environment 处等待审批（4 名仓库管理员中任意 1 人点 **Approve and deploy** 即放行）。
   - **上传 PyPI**：通过 Trusted Publishing 上传已验证字节一致的 wheel 与 sdist，并轮询 PyPI 校验 SHA256。
   - **推送多架构 Docker 镜像**：PyPI 验证通过后调用 [docker-image-main.yml](../.github/workflows/docker-image-main.yml)，单次构建 AMD64 + ARM64 镜像并原子更新 `vX.Y.Z`、`X.Y.Z`、`X.Y`、`X`、`main` 与 `latest` 标签。
   - **创建 GitHub Release & 同步 CNB**：自动创建正式 Tag 与 Release、清理已合并的 `release/x.y.z` 分支、自动触发桌宠客户端构建与附件挂载，并在流程完成后由 `Sync Releases to CNB` 同步镜像与附件。

---

## 4. 桌宠客户端附件（自动触发 / 手动补跑）

- **正式发版自动执行**：`Publish MaiBot` 创建正式 Release 后会自动调用 [publish-pet-clients.yml](../.github/workflows/publish-pet-clients.yml)，构建 Windows 安装包与已签名 Android APK，校验 SHA256 后挂载到对应 Release（且不会覆盖已有同名附件）。
- **人工发布 Release / 失败补跑**：若在 GitHub 页面手工发布了非预发布 Release，也会自动触发构建；若单平台构建失败需要单独重试，可在 Actions 页面手动触发 **Build Pet Clients (Manual)**（支持仅验证 Android APK 不挂载）。

---

## 5. 预发布版本（Alpha / Beta / RC）流程

如需在正式发版前发布候选版本（例如 `1.5.0rc1` 或 `1.5.0b1`）供测试：

1. 在目标分支（如 `dev` 或临时预发分支）将 `pyproject.toml` 的 `version` 更新为符合 PEP 440 的预发布号（`x.y.z(a|b|rc)N`），并在 `changelogs/changelog.md` 顶部补充对应 `# [1.5.0rc1]` 章节（预发布允许依赖已上 PyPI 的 `maibot-dashboard` dev/预发布版本，但仍需使用 `==` 固定）。
2. 在 GitHub Actions 页面打开 **Publish MaiBot**，选择 **Use workflow from: `main`**（`maibot` 发布环境仅允许受保护分支上的工作流部署）：
   - `version`：填写目标预发布号（如 `1.5.0rc1`）；
   - `ref`：填写目标分支名或提交 SHA（如 `dev`）；
   - `prerelease`：勾选 `true`；
   - `publish`：首次建议先 `false` 仅做构建与 `maibot init` 烟雾验证，确认绿灯后再勾选 `true` 审批发布。
3. 预发布隔离保护：
   - PyPI 正常发布 `1.5.0rc1`（`pip` / `uv` 默认不安装预发布版）；
   - Docker 仅推送 `v1.5.0rc1` 与 `1.5.0rc1` 标签，**绝不覆盖** `latest`、`main`、`X.Y`、`X`；
   - GitHub Release 自动标记为 **Pre-release**，**不会**自动触发桌宠正式附件构建。

---

## 6. 发版后收尾与 `main -> dev` 对齐

- **推进 `dev` 下一轮 WebUI 开发版本号（必做）**：在 **Prepare Main Release** 将本次正式版 `maibot-dashboard==1.10.x` 上传到 PyPI 后（建议立即在 `dev` 上执行，不必等到 PR 合入完成），请将 `dev` 分支上的 [dashboard/package.json](../dashboard/package.json) `version` 推进到下一个未发布版本号（如 `1.10.11`）。`Publish WebUI Dist` 会在发布前自动校验目标版本号严格高于 PyPI 上所有已发布的正式版，并仅上传 `1.10.11.dev*` 开发包而**不再向 `dev` 回写任何机器人提交**；`dev` 依赖保持 `maibot-dashboard>=...dev0` 浮动下界即可自动解析到最新开发包，Docker 镜像则直接在多阶段构建中从当前提交的 `dashboard/` 源码编译并离线打入 `.venv`。
- **热修回流检查**：每次 `main` 发生变更时，**Main-to-Dev Sync Check**（[.github/workflows/main-dev-sync-check.yml](../.github/workflows/main-dev-sync-check.yml)）会自动检查是否存在未同步回 `dev` 的直接热修提交或 `release/*` 分支上的额外代码热修；若检测到未回流热修，会自动创建/更新带 `triage` 标签的提醒 Issue。
- 请及时通过 `git cherry-pick` 或向 `dev` 提 PR 同步热修，同步后在 Actions 手动跑一次该检查即可自动关闭提醒 Issue。

---

## 7. 失败重试与应急回滚

### 场景 A：PyPI 上传后、Docker 或 GitHub Release 阶段失败
- **禁止重新构建覆盖同版本号产物！**
- 打开 **Publish MaiBot** 的 **Run workflow**，填写原版本号 `version`、`ref`（`main`）、勾选 `publish: true`，并在 **`resume_run_id`** 中填入此前已通过校验的 Actions Run ID，复用同一份经 SHA256 校验的产物补齐后续步骤。

### 场景 B：正式版上线后发现严重 Bug
1. **PyPI**：PyPI 不允许覆盖已发布版本；如需阻止新用户装到问题版本，可在 PyPI 后台 **Yank** 对应版本，再走标准流程快速发布 `x.y.(z+1)` 补丁版。
2. **Docker**：重新将上一个健康版本的镜像 digest 指向 `latest` / `main`，或尽快发布 `x.y.(z+1)` 覆盖。
3. **GitHub Release**：在问题版本 Release 说明顶部追加醒目提示，引导用户升级至修复版本或暂退回上一稳定版本。
