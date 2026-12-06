# MaiBot 正式发版与回滚操作手册（SOP）

本文档记录 MaiBot 主程序、WebUI（`maibot-dashboard`）、Docker 镜像与桌宠客户端的标准发布流程及异常处理方法。

---

## 1. 发版前准备（在 `dev` 分支完成）

在触发自动发版工作流前，请在 `dev` 上确认以下四项已更新并推送：

1. **主程序版本号**：[pyproject.toml](../pyproject.toml) 中的 `[project].version` 已更新为目标正式版 `x.y.z`（例如 `1.4.10`）。
2. **WebUI 正式版本号**：[dashboard/package.json](../dashboard/package.json) 中的 `version` 已更新为对应正式版本（如 `1.10.10`，不能带预发布后缀）。
3. **更新日志**：[changelogs/changelog.md](../changelogs/changelog.md) 顶部已写好 `# [x.y.z] - YYYY-MM-DD` 章节（分为“主要功能”和“细节与修复”两部分）。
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
   - **创建 GitHub Release & 同步 CNB**：自动创建正式 Tag 与 Release、清理已合并的 `release/x.y.z` 分支，并由 `Sync Releases to CNB` 同步镜像与附件。

---

## 4. 桌宠客户端附件（可选）

若本次版本包含桌宠更新：
1. 在正式 GitHub Release 创建完成后，手动触发 **Build Pet Clients (Manual)**（[.github/workflows/publish-pet-clients.yml](../.github/workflows/publish-pet-clients.yml)）。
2. 构建完成后会自动将 Windows 安装包与已签名 Android APK 挂载到最新 Release 并触发 CNB 附件同步。

---

## 5. 发版后收尾与 `main -> dev` 对齐

- 若在 `release/x.y.z` 分支上追加了仅针对发布的紧急修复（Hotfix），发版完成后需通过 cherry-pick 或 PR 将该热修同步回 `dev`，避免下次发版丢失修复。

---

## 6. 失败重试与应急回滚

### 场景 A：PyPI 上传后、Docker 或 GitHub Release 阶段失败
- **禁止重新构建覆盖同版本号产物！**
- 打开 **Publish MaiBot** 的 **Run workflow**，填写原版本号 `version`、`ref`（`main`）、勾选 `publish: true`，并在 **`resume_run_id`** 中填入此前已通过校验的 Actions Run ID，复用同一份经 SHA256 校验的产物补齐后续步骤。

### 场景 B：正式版上线后发现严重 Bug
1. **PyPI**：PyPI 不允许覆盖已发布版本；如需阻止新用户装到问题版本，可在 PyPI 后台 **Yank** 对应版本，再走标准流程快速发布 `x.y.(z+1)` 补丁版。
2. **Docker**：重新将上一个健康版本的镜像 digest 指向 `latest` / `main`，或尽快发布 `x.y.(z+1)` 覆盖。
3. **GitHub Release**：在问题版本 Release 说明顶部追加醒目提示，引导用户升级至修复版本或暂退回上一稳定版本。
