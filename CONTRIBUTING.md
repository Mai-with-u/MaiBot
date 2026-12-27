# MaiBot 贡献指南

感谢你对 MaiBot（MaiSaka）的关注与支持！为了保持代码库健康、提交历史清晰以及审稿高效，请在提交 Issue 或 Pull Request 前阅读以下规范。

---

## 1. 分支模型与 Git 规范

- **`main`**：正式稳定分支，**禁止直接推送**，仅接受通过发布校验的 `release/*` 发版 PR。
- **`dev`**：日常开发集成主分支，**所有 Bug 修复与新功能 PR 均应以 `dev` 为目标分支**。
- **线性提交历史**：`dev` 与 `main` 均强制线性历史（`Require linear history`），禁止产生 `Merge branch 'dev' into dev` 之类的无意义合并节点。
- **PR 合并方式**：仓库仅启用 **Squash and merge**，合并后自动删除源分支，提交标题采用 PR Title。

### 开发者本地一次性 Git 配置（必做）

```bash
git config --global pull.rebase true
git config --global rebase.autoStash true
```

如在 `git pull` 时遇到代码冲突：解决冲突后执行 `git add . && git rebase --continue`；若想放弃本次同步，执行 `git rebase --abort`。

### PR 标题与 Commit 规范

采用 [Conventional Commits](https://www.conventionalcommits.org/)：

```text
<type>(<scope>): <简明描述>
```

常用 `type`：`feat`、`fix`、`perf`、`refactor`、`docs`、`style`、`test`、`chore`、`ci`、`build`、`revert`。

---

## 2. AI 辅助贡献政策（严格执行）

我们欢迎开发者合理借助 AI 工具提高效率，但**严格禁止无人值守的全自动 AI 扫单 / 批量刷 PR / 批量刷 Issue 行为**（例如自动扫描仓库 Issue 直接生成补丁的 Bot 账号或 `contribot/*`、`auto/issue-*` 等全自动提交）。

提交任何 PR 必须满足以下要求：

1. **如实披露 AI 使用程度**：必须在 PR 模板中单选勾选 `未使用 AI`、`AI 辅助` 或 `AI 主导` 之一；勾选使用 AI 时，须填写所用工具与人工核验/实测方式。
2. **人工完全理解与审查**：你必须能解释改动中每一行代码的意图，不得提交自己未读懂或未验证的 AI 输出。
3. **本地真实验证**：必须运行对应的单元测试或在本地实际复现并验证修复效果，并在 PR 中提供验证命令或结果。
4. **并发限制**：外部首次贡献者同时打开的 Open PR 上限为 **2** 个，其余外部贡献者上限为 **5** 个，维护者不限。

不符合上述规则的 PR 将由 `PR Guard` 标红提示或自动关闭。

---

## 3. 提交 Issue 前的准备

- **使用咨询 / 部署求助 / 玩法交流**：请前往 [GitHub Discussions](https://github.com/Mai-with-u/MaiBot/discussions) 或查阅 [官方文档](https://docs.maibot.chat)，不要直接开 Bug Issue。
- **Bug 反馈 / 新功能建议**：必须通过 [Issue 模板选择页](https://github.com/Mai-with-u/MaiBot/issues/new/choose) 提交，并如实提供分支、版本号、安装方式、完整报错日志与复现步骤。空白或缺乏实质内容的 Issue 会被自动标记或关闭。
- **安全漏洞**：**切勿公开提交 Issue**，请按照 [SECURITY.md](SECURITY.md) 通过私密渠道上报。

---

### 修复合入 dev 后的 Issue 状态

修复 PR 的正文可写 `Fixes #123`、`Closes #123` 或 `Resolves #123`。合入 `dev` 后，机器人在本仓库仍打开的 Issue 中记录 PR，并添加已有的 `在下个版本修复` 标签。正式发布前保留 Issue，便于用户跟进修复版本。

使用 Projects v2 的维护者可配置仓库变量 `MAIBOT_PROJECT_URL` 和具有目标看板读写权限的密钥 `MAIBOT_PROJECT_TOKEN`。同步使用看板的 `Status` 单选字段，默认把待发布的 Issue 放入 `In Progress`，已合并的 PR 放入 `Done`。如看板使用其他选项名，将 `MAIBOT_PROJECT_ISSUE_STATUS` 和 `MAIBOT_PROJECT_PR_STATUS` 分别设为实际名称。

---

## 4. 本地开发与验证流程

### 环境要求

- Python `>= 3.12`（推荐 `3.13`）+ [`uv`](https://docs.astral.sh/uv/)
- 前端（修改 `dashboard/` 时）：[Bun](https://bun.sh/) `1.2.1+`

### 后端常用命令

```bash
# 安装运行与开发依赖
uv sync --group dev

# 仅拉取最新 dev 版 WebUI 静态资源包（非 Docker 源码运行 dev 分支时；若国内镜像尚未同步可加 --default-index https://pypi.org/simple）
uv sync --upgrade-package maibot-dashboard

# 运行 Python 单测（可指定具体测试文件加快反馈）
uv run pytest -q pytests/

# 代码检查与格式化
uv run ruff check .
uv run ruff format --check .

# 依赖同步校验（修改 pyproject.toml 后须同步 requirements.txt）
uv run python .github/scripts/check_dependencies_sync.py

# 静态类型检查（与 CI 保持同一 Pyright 版本）
npx --yes pyright@1.1.410
```

> **关于 `uv.lock` 与 `maibot-dashboard`**：`dev` 分支通过 PEP 440 浮动下界（`maibot-dashboard>=...dev0`）自动解析最新前端开发包（CI 仅发布 PyPI 包，不向 `dev` 回写机器人提交），Docker 镜像则直接在构建阶段从 `dashboard/` 源码编译前端；`uv.lock` 保留在 `.gitignore` 中，依赖一致性与安全版本下限由 `pyproject.toml`、`requirements.txt` 以及 CI 中的 `check_dependencies_sync.py` 强制校验。

### 前端（Dashboard）常用命令

```bash
cd dashboard
bun install
bun run typecheck
bun run lint
bun run test:run
```

### 可选：安装本地 Pre-commit 钩子

```bash
uvx pre-commit install
```

---

## 5. 特殊目录修改约束

- **`src/A_memorix/`**：该目录为上游 `A_memorix` 同步子树。修改前必须先阅读 [src/A_memorix/MODIFICATION_POLICY.md](src/A_memorix/MODIFICATION_POLICY.md)，核心逻辑优先向上游提交。
- **`src/config/legacy_migration.py`**：历史迁移文件已固定，禁止修改。
- **`prompts/` 与 `locales/`**：涉及 `zh-CN` 提示词模板改动请在同一 PR 内同步英文与日文；`locales/` 等界面文案的常规翻译以 Crowdin -> `l10n_dev` PR 回流为准，详见 [docs/i18n.md](docs/i18n.md)。
- **插件开发**：独立插件请在 `/plugins` 下以独立仓库形式开发，参考 [maibot-plugin-sdk 指南](https://github.com/Mai-with-u/maibot-plugin-sdk/blob/main/docs/guide.md)。

---

## 6. 许可声明

向本仓库提交的代码与文档，即视为您确认拥有相应权利并同意按本项目的 [GPL-3.0](LICENSE) 开源协议发布。
