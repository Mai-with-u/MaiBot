# MaiBot Tauri 2 桌宠客户端

独立的 Tauri 2 桌宠，连接本机或远端 MaiBot 宿主，使用 Rust 处理桌面能力、系统 WebView 显示共用桌宠界面。安装包不包含完整浏览器运行时，使用时不需要安装 Python、Node.js、Rust 或完整 MaiBot，但需要对应系统的 WebView。

1.0.1 支持上滚分页读取主人聊天历史、未读橙点及四种可选消息提示音；须配合包含历史请求通道的新版宿主。Windows 消息音跟随服务器桌宠设置，默认小木敲。

## 连接 MaiBot

1. 启动 MaiBot 宿主和要使用的机器人。
2. 在该机器人的 WebUI「桌宠」设置中启用桌宠，将 `desktop_pet.mode` 设为 `remote`。
3. 启动客户端，填写宿主 WebUI 地址，按需勾选「允许读取本机屏幕」，点击「通过 WebUI 连接」。
4. Windows 上可在首次连接前展开「登录凭据」，填写 WebUI 密码及 Nginx 用户名和密码（如使用）。没有填写凭据或需要完成宿主首次设置时，仍可通过 WebUI 登录；只有多个机器人时才需要按名称选择目标，再点击「启动桌宠」。

本机连接也使用宿主地址，例如 `http://127.0.0.1:8001`，端口以实际 WebUI 地址为准。`remote` 表示使用独立客户端，并不要求 MaiBot 部署在另一台电脑。公网连接使用 `https://` 地址，客户端使用相应的 HTTPS/WSS 通道。一个 Bot 同时连接一个桌宠客户端。

Windows 登录凭据仅在认证成功后保存，使用当前 Windows 用户的 DPAPI 加密，不写入明文配置。凭据按完整服务器地址隔离。HTTPS 地址支持保存；HTTP 地址仅在主机为 `localhost`、`127.0.0.1` 或 `[::1]` 时支持保存。其他 HTTP 地址的凭据只用于本次连接，不自动保存，公网应使用 HTTPS。下次连接可留空，密码更改后重新填写即可覆盖。「忘记此服务器的凭据」删除保存的凭据，不会注销尚有效的 WebUI 会话。macOS 和 Linux 仍使用原生 WebView 登录。

连接页「登录凭据」旁显示当前服务器在本机已加密保存的凭据类型，不回填密码。Windows、Linux 和 macOS 14 及以上为各服务器使用独立 WebView 数据存储；macOS 10.15～13 使用默认 WebKit 数据存储。有效的宿主会话可复用，与另外打开的浏览器不自动共享。已保存的 Windows WebUI 凭据可在新一次连接时恢复失效的会话。

认证完成后，客户端切换到同源的独立轻量连接页，维持桌宠通信，不持续加载完整 WebUI。服务器也必须更新到提供 `/api/host/desktop-pet/session` 的版本；该页面仍要求有效宿主会话，反向代理的认证规则同样适用。

若 Nginx 等反向代理启用了 HTTP Basic Auth，Windows 上未填写凭据或凭据被拒绝时，桌宠在连接页展开「登录凭据」并提示，不会反复弹出原生认证对话框。可只填写 Nginx 凭据，随后在 WebUI 页面手动输入 WebUI 密码。

远端皮肤按服务器、Bot 和图片内容存入本地磁盘。重新连接时先显示上次成功加载的皮肤，之后以服务器当前选择为准。支持按需取图的服务器只在缓存未命中时传图，首帧就绪后切换，其余图片在后台预加载；旧服务器仍会发送整包，客户端也会缓存。等待时保留旧形象，并在角色下方显示「加载皮肤…」。支持加载通知的服务器会在准备资源前显示提示。图片缓存超过 256 MiB 时优先清理较旧的图片。

聊天、待办、探索等数据保存在对应 Bot 的服务器端，窗口位置等本地设置保存在客户端。连接中断时显示离线状态并尝试重连，未确认的写入操作不会自动重复提交。

需要更换服务器、机器人或屏幕授权时，右键系统托盘中的桌宠图标，选择「更换连接 / 屏幕授权」。也可以从托盘显示桌宠、打开 WebUI 登录页或退出。屏幕授权仅对本次连接有效。

主程序原有的 Python 内嵌桌宠仍可通过 `desktop_pet.mode = "local"` 使用；这一模式运行于 Windows 本机，由主程序负责启动和回收窗口。

## Windows 本地设置与游戏模式

右键托盘图标打开「桌宠设置」，无需连接服务器。开启「游戏模式」后，角色和发言气泡仍显示，但鼠标可直接操作下方的无边框全屏游戏；关闭后恢复点击和拖动。隐藏桌宠不会退出游戏模式。真正的独占全屏不保证覆盖显示。

| 默认快捷键 | 动作 |
| --- | --- |
| `Ctrl+Alt+G` | 切换游戏模式 |
| `Ctrl+Alt+H` | 隐藏或显示桌宠 |
| `Ctrl+Alt+F6` | 打开聊天并输入 |
| `Ctrl+Alt+F7` | 打开待办并输入新事项 |
| `Ctrl+Alt+F8` | 展开新探索并输入目标 |
| `Ctrl+Alt+F9` | 打开桌宠设置 |

这些是全局快捷键。点击动作旁的编辑图标，同时按住 1 到 3 个键，松开后确认。支持单个功能键、多个普通键和含修饰键的组合，也可以清除绑定。快捷键不会阻止游戏收到这些按键，请避开与游戏操作冲突的组合。设置只保存在本机。

快捷键仅在本机匹配，不上传按键数据。默认已绑定以上六个动作。清除全部绑定后，桌宠仅在录制时接收后台按键；录制出候选组合、取消录制或关闭设置窗口后停止接收。确认新绑定后恢复后台匹配。若快捷键初始化失败，设置页会显示原因，桌宠数据目录的 `shortcuts.log` 会记录最近一次初始化错误。仍可用托盘打开设置、切换游戏模式。

三个面板快捷键可以唤起隐藏或锁定的桌宠，切换面板会保留草稿。游戏模式下临时接收输入，按 `Esc` 或切到其他窗口即收起面板并恢复鼠标穿透。探索需要先在 WebUI 开启。若新增的默认组合已被其他桌宠动作使用，新动作会保持未绑定。

聊天、待办、探索或插件面板展开时，只有 `Ctrl+Alt+动作键` 形式的桌宠快捷键生效，方便继续切换面板。单键、普通字母组合和 `Ctrl+C` 等编辑组合不会触发桌宠动作。收起面板后自动恢复全部绑定。

拖动角色时，面板、菜单和发言气泡会避开当前显示器工作区边缘。上方空间不足时向下展开，内容过长时在面板内滚动。

## 从源码运行

安装 Node.js 22 或更高版本、npm、Rust stable 工具链及对应平台的编译依赖。当前 Rust 依赖至少需要 1.90，建议使用最新 stable：

- Windows：Visual Studio Build Tools 的「使用 C++ 的桌面开发」、Windows SDK、MSVC Rust 工具链及 WebView2 Runtime。
- macOS：Xcode Command Line Tools；使用系统 WKWebView。
- Linux：C/C++ 编译工具、pkg-config、WebKitGTK 4.1、GTK、托盘库及其开发包；截图依赖还需要 XCB/XRandR、D-Bus、PipeWire、Clang 等开发包。按发行版安装 [Tauri 前置依赖](https://v2.tauri.app/start/prerequisites/) 和 [xcap Linux 依赖](https://github.com/nashaofu/xcap#linux-system-requirements)。

在仓库根目录执行：

```sh
cd pet-clients/desktop
npm ci
npm start
```

Windows 也可以在准备好上述工具链并完成 `npm ci` 后双击 `start.cmd`。启动器会检查 npm 和 Tauri CLI 是否存在；首次启动会编译 Rust 原生程序。

## 构建分发包

在 `pet-clients/desktop` 目录执行对应平台的命令：

```sh
npm run dist:win
npm run dist:mac
npm run dist:linux
```

原始安装包位于 `src-tauri/target/release/bundle/`，构建脚本同时收集到仓库的 `dist/desktop-pet-client/`。Windows 产物为 NSIS 安装器 `*-setup.exe`，macOS 为 DMG，Linux 为 DEB、RPM 和 AppImage。默认构建当前工具链的单一架构，请在目标操作系统和架构上构建、验证；macOS 签名、公证需要对应环境。只编译原生程序可运行 `npm run pack`，产物位于 `src-tauri/target/release/`。

Windows 安装器使用 LZMA 压缩，安装到当前用户目录；检测到缺少 WebView2 Runtime 时通过引导程序在线安装，因此首次安装可能需要联网。构建复用桌宠网页、字体和皮肤资源，不打包 Bot 配置、密码、聊天数据库或模型依赖。JavaScript 依赖由 `package-lock.json` 管理，Rust 依赖由 `src-tauri/Cargo.lock` 管理。

本次 Windows x64 构建的安装包约 2.04 MiB，程序本体约 5.36 MiB，不包含共享 WebView2 运行时及使用过程中产生的浏览器缓存；后续构建大小以实际产物为准。

## 桌面权限与平台差异

截图和持续阅读需要同时开启客户端的本地授权及服务器「允许读取桌面」。实际读取的是客户端电脑的主屏，截图最长边为 1920 像素；无法确定主屏时会报错。断开连接或关闭读取后停止后续采集。

- **Windows**：使用 WebView2 Runtime；应用条件可匹配进程名和窗口标题。鼠标穿透使用原生窗口区域，随桌宠、气泡和面板更新，避免鼠标移入、移出时切换透明窗口样式导致画面消失。
- **macOS**：读取屏幕还需要系统的「屏幕录制」权限；拒绝后无法截图，调整权限后可能需要重新启动客户端。应用条件当前只匹配进程名。
- **Linux**：使用 WebKitGTK 4.1 和 X11 窗口模式；Wayland 会话需要可用的 XWayland。xcap 在 Wayland 上可能使用桌面截图门户，系统可能每次要求确认，不能保证无人值守连续读屏。GNOME/门户路径可能生成系统临时 PNG，xcap 在读取后执行清理；纯 X11、Windows 和 macOS 的截图路径在内存中处理。应用条件当前只匹配进程名，透明窗口、置顶、位置控制和鼠标穿透需要在目标桌面实测。

目前在 Windows 上进行运行验证；macOS/Linux 提供构建配置，尚未完成实机验证。macOS 最低配置版本为 10.15；Linux 运行依赖以发行版包管理器及实际桌面环境为准。截图平台支持范围参见 [xcap 文档](https://github.com/nashaofu/xcap#implementation-status)。

Windows 冒烟检查运行 `npm run test:smoke`；设置 `PET_EXECUTABLE` 可指定待测程序。测试覆盖 Nginx 缺失凭据、输错后重试和进程重启；设置 `PET_SMOKE_BROWSER_LOGIN=1` 可改测 Nginx 通过后，在 WebUI 页面手动登录。检查鼠标穿透和透明窗口时，同时设置 `PET_INSPECT_WINDOW=1`，脚本会在连接测试机器人后暂停，供实际鼠标移入、移出、打开菜单和拖动，再在终端按 Enter 继续。CDP 的鼠标事件不移动系统指针，不能替代这项检查。
