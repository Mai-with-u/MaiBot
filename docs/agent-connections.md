# DSH / ACP 连接

独立 Agent 和实验性外接 Planner 共用 `[agent]` 的连接设置。模型、凭据及 ACP 会话由外部 Agent 管理。外部程序需要支持 ACP v1；远程连接（配置了 `acp_remote_cwd`）要求对端支持 HTTP MCP，本机连接在未声明 HTTP MCP 时会自动回退到内置 stdio↔HTTP 桥接。恢复已保存的会话优先使用 `session/resume`，当对端仅声明 `loadSession` 或 `session/resume` 返回未实现时，独立 Agent 与外接 Planner 均会自动回退通过 `session/load` 恢复（具体恢复能力取决于连接方式与使用场景）。

## 本机 dsh CLI

CLI 模式不需要 `dsh-maibot-bridge`。先在运行麦麦的同一用户环境中确认 `dsh --profile acp` 可以启动，再配置：

```toml
[agent]
enabled = true
connection = "dsh"
acp_command = "dsh"
```

Windows 可将 `acp_command` 设置为 `dsh.cmd` 或实际程序的绝对路径。启动程序字段只填程序，参数放在 `acp_args`；该参数列表仅用于 `custom` 模式。`acp_env` 会覆盖子进程环境，程序查找也使用覆盖后的 `PATH`。

## 通过 SSH 连接远程 dsh CLI

麦麦运行在 A，dsh 运行在 B 时，需要同时建立两个方向的连接：

- A 通过 SSH 的标准输入输出调用 B 的 ACP。
- B 通过 SSH 反向转发访问 A 的 MCP 工具服务。

先为运行麦麦的用户配置 SSH 密钥和已确认的主机密钥，并在 B 上创建会话目录。以下示例假设 B 为 Linux，`dsh` 位于 `/usr/local/bin/dsh`：

```toml
[agent]
enabled = true
connection = "custom"
acp_command = "ssh"
acp_args = [
    "-T",
    "-o", "BatchMode=yes",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=15",
    "-o", "ServerAliveCountMax=3",
    "-R", "127.0.0.1:{mcp_port}:127.0.0.1:{mcp_port}",
    "user@server-b",
    "/usr/local/bin/dsh", "--profile", "acp",
]
acp_cwd = ""
acp_remote_cwd = "/srv/maibot-agent"
mcp_port = 0
```

`acp_cwd` 是 A 上启动 SSH 的目录，留空由麦麦创建本机工作目录。`acp_remote_cwd` 是 B 上已存在的绝对目录，原样传入 ACP 的 `session/new` / `session/resume`，不会在 A 上创建或解析；不要填写 `~` 或相对路径。SSH 命令自身如需先切换目录，应在远端命令中显式处理。

麦麦先启动工具服务，再将 `acp_args` 中的 `{mcp_port}` 替换为本次实际端口。两侧端口必须相同，才能让传给 dsh 的 `http://127.0.0.1:<port>/mcp` 通过隧道回到麦麦。其他花括号保持原样。SSH 服务端需允许 TCP 转发；远端端口占用时连接直接失败并报告原因，不会重试任务。

外接 Planner 每个连接都会创建工具服务，保留 `mcp_port = 0` 可避免本机固定端口冲突。切换远程工作目录后不能继续恢复原会话；Planner 可通过清空对应聊天建立新会话。跨主机切换前，应使用独立麦麦实例保存各自会话状态，不能将一个 Agent 的会话 ID 用于另一个 Host。

远程 dsh 的文件系统与麦麦的文件系统彼此独立。工具在麦麦主机执行，`agent_talk` 附图路径也必须在麦麦本机允许的工作目录内；需要传文件时应先显式同步，不能把 B 上的文件路径直接当作 A 上的路径。

## dsh Desktop

Desktop 模式需要在 Desktop 侧安装 `dsh-maibot-bridge`，启动后生成 `~/.dsh/maibot-desktop.json`。麦麦选择 `connection = "dsh_desktop"`，`desktop_manifest` 留空使用上述默认文件，也可指定绝对路径。

桥接插件仓库及 [v0.1.1 安装包](https://github.com/SengokuCola/dsh-maibot-bridge/releases/download/v0.1.1/dsh-maibot-bridge-0.1.1.tgz) 已公开，无需 GitHub 登录即可下载。主程序不包含该插件；使用 Desktop 自带的 dsh 命令安装后重启 Desktop，也可在 Desktop 的插件安装入口选择本地源码目录。

```powershell
dsh plugin --profile desktop add https://github.com/SengokuCola/dsh-maibot-bridge/releases/download/v0.1.1/dsh-maibot-bridge-0.1.1.tgz
```

Desktop 桥接和麦麦工具服务都仅监听回环地址。远程 Desktop 可以使用 SSH 隧道，无需修改为公网监听：

1. 在麦麦设置 `acp_remote_cwd` 为 Desktop 主机上的绝对目录，并设置 `mcp_port = 48123`（选择空闲端口）。固定端口适用于单个连接，不应与多个外接 Planner 连接共用。
2. 假设 Desktop manifest 中桥接端口为 `51234`，在麦麦主机另行保持以下隧道运行：

   ```sh
   ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -L 127.0.0.1:48124:127.0.0.1:51234 -R 127.0.0.1:48123:127.0.0.1:48123 user@desktop-host
   ```

3. 将 Desktop manifest 安全复制到麦麦主机，保留 `version` 和 `token`，把 `host` 设为 `127.0.0.1`、`port` 设为本地转发端口 `48124`，用 `desktop_manifest` 指向副本。

Desktop 重启后桥接端口和令牌可能改变，需要更新隧道和 manifest 副本。不要分享 manifest 或其中的令牌。关闭麦麦只断开桥接，不关闭 Desktop。

## 排查连接失败

- 日志中的 `ACP stderr:` 实时显示外部进程诊断，连接超时也附带最近 20 行 stderr。先检查 SSH 认证、端口转发、dsh 模型凭据及远端目录。
- ACP stdout 只能包含 JSON-RPC 协议行，启动脚本的调试信息应输出到 stderr；SSH 不要分配伪终端。
- Agent 的单轮错误或单轮超时（`acp_turn_timeout` / `acp_idle_timeout`）会在 WebUI 展示，中止当前回合后通知发起传话的聊天，不暂停全局队列，后续新请求仍可执行。断线、握手/连接超时或连接配置错误会暂停全局队列，修复后可发送新请求或在 WebUI 恢复；不会自动重发执行结果未知的任务。
- MCP 工具服务保留独立 Bearer 认证和 Host 校验。修改 MCP 监听地址不是建立远程连接的必要条件。

## 回复、身份与暂停

外部 Agent 的文本通过 ACP `session/update` 流式通知保存到执行记录，并显示在独立 Agent 的 WebUI 中。`session/prompt` 的最终回执提供停止原因，不承载完整回复正文。向普通聊天传话时，需要显式调用 `agent_talk` 并指定真实会话 ID；直接文本不会被自动转发，传话回执也不等于 IM 已发言。

接入说明将麦麦人格标记为通信对象资料，外部 Agent 的身份仍由其 harness 配置决定。说明内容发生变化后，会在下个有输入的回合同步到已有 ACP 会话。

正常结束原因为 `end_turn`。其他停止原因（如 `refusal`、`max_tokens`），以及 dsh 通过 ACP 返回的模型请求错误，会保留已经收到的输出、清除已结束回合的在途标记，并报告单轮失败，不暂停整个队列。来源聊天会收到包含任务编号及原始错误的内部通知，由其 Planner 向用户说明；这不等于 IM 已发言。通知失败单独记录日志，不覆盖原始错误。

换模型本身不会触发麦麦重试。换好模型后发送“继续”或新请求，会进入同一个外部会话，旧失败任务不会自动重放。执行中的回合失败后，已经到达的后续请求也可继续处理；成功后清除当前错误状态。

重启保留暂停状态。旧版本记录的故障暂停可由新的用户请求或 WebUI 恢复，系统输入不能解除暂停。手动暂停始终需要在 WebUI 恢复，暂停期间传话的回执会明确提示仅入队。MCP 已通过工具 schema 校验参数，未知工具会返回错误。结果不确定时应检查真实错误与外部会话，避免重复执行已完成的操作。

## 多会话隔离、并发调度与任务可观测性

独立 Agent 支持按聊天流隔离外部 ACP 会话并追踪每个任务的实时进度：

- `session_scope`：默认 `per_chat`，为每个真实聊天流维护独立的外部 ACP 会话，避免不同群聊与私聊串味；设为 `shared` 时恢复全局共享单会话。升级后若检测到旧版本顶层共享 `session_id` 但当前处于 `per_chat` 模式，启动日志会打印 `WARNING` 提示，WebUI 也会展示可关闭的升级提示条，提醒用户如需继续沿用原共享上下文可将 `session_scope` 切回 `shared`。`dsh_desktop` 始终使用桌面单会话。
- `max_chat_sessions`：`per_chat` 模式下最多同时保活的外部 ACP 会话数（默认 `8`），超出时按 LRU 自动关闭最旧的空闲会话（对端声明 `session/close` 时先确认远端关闭，失败且无其他并发回合时自动回收连接），不会驱逐正在运行中的会话。
- `max_concurrent_turns`：`per_chat` 模式下允许不同聊天流同时执行的 ACP 回合上限（默认 `1` 保持向后兼容，可按外部 Agent 承载能力调高至 `2`–`16`），消除单个长任务阻塞其他聊天的队头阻塞；同一聊天流内的请求始终严格串行。
- `acp_turn_timeout`：单轮 `session/prompt` 的最长执行时间（默认 `600` 秒，`0` 表示不限制）。等待 WebUI 人工审批期间会自动暂停计时；超时后通过标准 ACP `session/cancel` 请求中止该会话当前回合、向来源聊天回报失败，不暂停全局队列。注意 `session/cancel` 需等待对端确认方可视为远端已停止；若对端忽略取消且因其他并发会话仍在运行而保留了共享连接，麦麦会摘除超时会话绑定但远端旧任务可能仍在继续执行，操作员重试前应先核查远端任务状态。
- `acp_idle_timeout`：单轮执行期间允许连续无真实进展（正文、思考、工具调用、计划变更）的最长静音时间（默认 `0` 关闭，可按需设为 `180`–`300` 秒）；元数据与心跳事件不会重置该计时器，等待 WebUI 人工审批期间同样暂停计时。
- 会话恢复与协议兼容：优先使用 `session/resume`，若外部 Agent 仅声明 `loadSession` 则自动改用 `session/load` 并在加载期屏蔽历史回放；同时支持 ACP `plan` / `plan_update`（条目与 Markdown）/ `plan_removed`、`agent_thought` 实时预览与 `usage_update`，并对落盘工具输出截断及对 stderr 敏感令牌自动脱敏。

任务观测与单点生命周期控制：

- 普通聊天调用 `agent_status` 时仅返回自身聊天的在途任务、本聊天排队序号、已耗时与最近工具活动，不暴露其他聊天信息；`per_chat` 模式下同时返回自身会话的 ACP 计划步骤，`shared` / `dsh_desktop` 模式下共享会话的计划与思考仅在 WebUI Dashboard 展示。
- 聊天侧和 WebUI 均支持按任务或按会话精准取消（`agent_cancel` / `POST /api/webui/agent/cancel`），不影响其他并发聊天的运行。
- 会话重置（`agent_reset_session` / `POST /api/webui/agent/sessions/reset`）属于破坏性操作，**不对群聊开放**（避免群内成员诱导清空全群长期上下文）；仅 WebUI、受信任的 Agent 自身，以及在 `allow_users` 中显式授权的私聊（且处于 `per_chat` 非 `dsh_desktop` 模式）可执行重置。
- WebUI 发送目标与回传隔离：在 WebUI 中选中某个真实聊天会话标签并发送消息时，输入框上方会明确显示目标会话，默认**共用该聊天的外部会话上下文，但结果仅在 WebUI 内显示、不发回原 IM 聊天**，且私下指令触发的待审批卡片不会通过 `agent_status` 暴露给原群聊；仅当操作者显式勾选「允许将回复发回原聊天」（切换标签自动重置为关闭）时才设置 `reply_to_chat=true`，后端会附带目标聊天与 `agent_talk` 回传指令，并允许审批/失败提醒回到原聊天。

## 权限审批、动态会话控制与跨 Agent 协议兼容

独立 Agent 支持纯客户端三档权限治理与传输自适应（绝不暗中猜测或强改外部 Agent 原生模式）：

- `acp_permission_policy`：纯客户端三档审批策略（默认 `full_access`，同时兼容历史别名 `always_allow`/`allow`/`ask`/`auto` 及连字符写法；历史值 `auto` 会打印一次性废弃警告并收敛为 `auto_accept_edits`）：
  - `approval_required`（需审批）：执行命令和修改文件前询问。仅对纯只读工具（`read`/`search`/`think` 且无写/执行证据）自动单次放行（`allow_once`）；写文件、删除、移动、命令执行与其他操作均在 WebUI 弹出实时审批卡片（支持按对端提供的 `optionId` 响应，并通过 `POST /api/webui/agent/permissions/respond` 回传）。审批等待期间暂停单轮执行超时与无进展静音超时，但受独立的 `acp_approval_timeout`（默认 1800s，0 表示不限）约束，超时自动取消本轮并释放队列槽位；由 IM 聊天触发进入人工审批等待时会提醒来源聊天，同批并发审批不重复刷屏，审批全部解决后若同轮后续再次阻塞审批则会重新提醒。
  - `auto_accept_edits`（自动接受编辑）：自动批准本机工作区内编辑，其他操作前询问。除纯只读工具外，对全部变更路径均通过 `realpath` 核验严格位于本机工作区内且无执行/终端证据的文件修改（`edit`/`delete`/`move`）自动单次放行（`allow_once`）；工作区外编辑、远程工作区或不可校验路径、命令执行与其他操作前均询问。
  - `full_access`（完全访问，默认）：当对端提供 `allow_once` 选项时自动以 `allow_once` 放行 `session/request_permission`，免审批且不污染外部 Agent 的持久化授权表；若对端仅提供 `allow_always` 而缺少 `allow_once`，策略不会静默提权，也不会弹出审批卡片，而是直接返回 `cancelled`。仅当用户在非 `full_access` 模式的 WebUI 审批卡片中主动点击「本会话始终允许」时，才向对端返回 `allow_always`。
- 显式原生会话控制：自动读取外部 Agent 声明的 `modes` 与 `configOptions`（并对重复暴露的模式项去重），实时跟踪 `current_mode_update` / `config_option_update`，供用户在 WebUI 通过 `POST /api/webui/agent/sessions/mode` 与 `POST /api/webui/agent/sessions/config` 显式手动切换会话模式、思考深度或布尔开关。
- MCP 传输自动降级与认证提示：当外部 Agent 声明 `mcpCapabilities.http = true` 时直接挂载本机 Streamable HTTP MCP；未声明 HTTP MCP 能力的本机 ACP Agent（如仅支持 stdio MCP 的 CLI）会自动启用内置 stdio↔HTTP 桥接（`python -m src.agent.mcp_stdio_bridge`，经环境变量传递地址与令牌，不暴露在命令行参数中）；配置 `acp_remote_cwd` 的远程连接仍要求对端支持 HTTP MCP。对标准 ACP `-32000`（`auth_required`）错误会自动结合 `authMethods` 输出中文登录指引。
