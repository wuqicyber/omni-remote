# AGENTS.md

`herdr-remote` 是一个多端远程监控与审批 [herdr](https://herdr.dev) AI Agent 的系统，由 WebSocket Relay（`relay/herdr_relay.py`）桥接 Web/PWA、macOS、iOS、Windows、Telegram 与 TUI 客户端。

> 单一真源（`CLAUDE.md` / `GEMINI.md` 仅作薄指针）；通用工程与安全红线（实证为准、`TZ=Asia/Singapore`、不可逆操作授权）见全局规则。深度模块说明已拆分至 `docs/`，按需加载、不要全量预读。

## 架构与核心不变量

```text
Clients (web / mac / ios / win / telegram / tui)
        │ WebSocket (wss:// via Cloudflare tunnel or ws://127.0.0.1:8375)
        ▼
   relay/herdr_relay.py  ──▶  herdr CLI (local or SSH to HERDR_REMOTES)
```

- **自动读取必带 `--source visible`**：`recent` 超出视口会触发 herdr 滚动采集并移动用户终端（且仅在空闲时有效）；直连模式未传 `--format` 时会落入采集路径，必须显式传 `--source visible`。
- **Web 端无构建步骤、非 ES Module**：`web/index.html` + `app.css` + `web/js/*.js` 共享全局作用域且依赖 `<script src>` 相对路径与加载顺序（供 77 处内联 `on*` 与 `file://` 浏览器测试使用）；跨文件禁止同名函数冲突（由 `tests/run.sh` 9c 门禁拦截）。
- **Windows 多 Relay 源隔离**：`Agent.Id` 格式为 `<relay url>|<pane id>`（只发后半段上线），快照清理按源隔离；禁止在持久化 URL 中保存 `?token=`（由 `SettingsStore.SplitToken` 剥离）。
- **单线程 Relay 约束**：Relay 事件循环为单线程，调用 `herdr` / SSH 与慢 IO 须遵守 `docs/relay-internals.md` 并发与超时边界。
- **可选多机发版同步**：经用户授权将通过测试的改动推送到 `origin/main` 后，若本机已安装 `~/.local/bin/fleet-sync`，由当前改动的机器执行 `fleet-sync publish herdr-remote --title "..." --changelog "..." --notes "..." --mark-installed` 同步发布元数据（严禁包含任何 token、`secrets.env` 内容、域名或私密路径）。

## 组件索引

| 路径 | 职责 | 语言 / 工具 |
| --- | --- | --- |
| `relay/herdr_relay.py` | WebSocket + HTTP/UDP 中继核心 | Python（PEP 723 / `uv run`） |
| `relay/transcript.py` / `uploads.py` | `get_history` 历史读取与客户端上传清理 | Python stdlib |
| `relay/herdr_telegram.py` / `herdr_tui.py` | Telegram Bot 与终端 TUI 客户端 | Python（`uv run`） |
| `web/` | 移动端/桌面端 Web App 与 PWA（无构建） | HTML / CSS / JS |
| `herdi-mac/` / `herdi-ios/` / `herdi-win/` | macOS（SPM）、iOS（XcodeGen）、Windows（.NET 8）客户端 | Swift / C# |
| `demo-worker/` | Cloudflare Worker 演示中继 | JS（`wrangler`） |

## 校验与运行门禁对照表

| 校验项 | 命令 |
| --- | --- |
| 全套回归（Relay/Telegram/TUI 语法与单测、Web 资产/重名函数/Playwright、Swift 解析、安装器与 Herdi 扫描器） | `sh tests/run.sh` |
| macOS 客户端编译与 prompt scanner 单测 | `cd herdi-mac && swift build && ./test.sh` |
| 本地运行 Relay（`uv run` 自动处理 PEP 723 依赖） | `uv run relay/herdr_relay.py`（全套隧道：`relay/start.sh`） |
| 演示 Worker 本地调试 / iOS 工程生成 | `cd demo-worker && npx wrangler dev` / `cd herdi-ios && xcodegen generate` |

## 按任务展开（不要预读）

| 修改范围 | 先读 |
| --- | --- |
| `web/` 页面、主题、PWA、气泡、选区、移动端键盘或 `test_web_*.py` | [docs/web-app.md](./docs/web-app.md) |
| WebSocket 帧结构、消息类型、状态快照与客户端协议 | [docs/websocket-protocol.md](./docs/websocket-protocol.md) |
| `relay/` 并发、pane 活跃度、上传、环境变量、herdr 读取语义与 transcript 解析 | [docs/relay-internals.md](./docs/relay-internals.md) |
| 暴露面、Shell Pane、上传与鉴权安全边界 / 远端隧道 | [SECURITY.md](./SECURITY.md)、[REMOTE_ACCESS.md](./REMOTE_ACCESS.md) |
| 配套集群并发监控服务（同机关联仓） | `../herdr-hub/AGENTS.md` |
