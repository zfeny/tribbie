# Tribbie（缇宝）

[English](README.md) | **简体中文**

极薄、**零外部依赖**、**自然聊天优先（Chat-first）** 的 Telegram 本地 AI CLI 通讯桥，在一个聊天窗口里聚合使用 `agy`、`claude`、`codex`、`dsh` 与 Gemini 直连 API。

市面上大多数 Telegram 桥都试图把手机聊天框改造成迷你 IDE——满屏审批按钮、反复刷屏编辑的 "Thinking..." 占位符、机械生硬的工单交互。**Tribbie** 反其道而行之：让你在手机上像真人发 IM 一样顺手地和本地 CLI 对话，同时完整保留各家原生 CLI 的本地文件、工具链与会话能力。

## 核心特点

- **零外部依赖，10 分钟可读完源码**：纯 Python 3.12+ 标准库（约 1900 行），自带 IPv4 + TCP keepalive 长轮询客户端与平衡标签的 Markdown→Telegram HTML 渲染器。无需公网 IP 或 Webhook。
- **单聊聚合多 CLI，随时热切**：用 `/use <agy|claude|codex|dsh|gemini>` 随手切换后端，各自保留独立会话：
  - `agy` — 常驻官方 `agy acp`（Agent Client Protocol JSON-RPC 2.0 over stdio），启动后台预热消冷启动，管道断开自动回收重拉。
  - `claude` — 原生 Claude Code CLI（`claude -p --output-format json --resume`）。
  - `codex` — 原生 OpenAI Codex CLI（`codex exec [resume] --json`）。
  - `dsh` — 原生 DeepSeek Harness（`dsh --profile headless --json --session-id`）。
  - `gemini` — 纯标准库 HTTPS 直连 Gemini Developer API，支持 Google Search Grounding。
- **真人聊天节奏**：
  - **0s 即时响应 + 思考中打断合并（Interrupt-and-Merge）**：发第一句立刻开跑；如果还没发出回复你又补发了第二句，自动取消在途任务并合并成一轮完整输入。也支持用 `/debounce <秒>` 实时开启滑动防抖。
  - **自然多气泡切分**：日常闲聊自动按句/段拆成多条气泡并穿插原生 `typing` 状态；遇到代码块、列表、标题、表格、引用等结构化内容自动保持完整不乱切（需要手动分条时可用 `[[SPLIT]]`）。
- **两档缓存感知的会话生命周期**：
  - **轻会话**（`<35k` tokens 且 `<12` 轮）空闲阈值放宽至 `10h`。
  - **重会话**按后端物理 Prompt Cache 寿命自动重开（短缓存后端 `agy`/`claude`/`gemini` `1h`，磁盘/长缓存后端 `codex`/`dsh` `8h`），并自动摘取本地 transcript 最近 3 轮做轻交接，不冷场、不白烧冷缓存。
  - 单会话达到 `40` 轮或 `120k` input tokens 自动原地 `/compact`（也可随时手动 `/compact`）。
- **主动推送与对话闭环（`tribbie send`）**：
  - 任意 cron、监控告警或后台脚本都可以通过 `tribbie send "..."` 主动给你发消息。
  - 发出的消息会自动记入 `pending_context.json`；你顺手回复一句时，Tribbie 自动把刚才推的内容垫进上下文，彻底打通“单向通知 Bot”与“双向聊天 Bot”。
- **中英双语交互**：通过 `TRIBBIE_LANG=en|zh` 配置，或在 Telegram 里随时 `/lang en` / `/lang zh` 热切并刷新命令菜单。

## 快速开始

### 1. 安装

```bash
uv tool install tribbie-brige
# 或直接从 GitHub 安装：
uv tool install git+https://github.com/zfeny/tribbie.git
# 或从本地源码安装：
uv tool install --editable /path/to/tribbie
```

### 2. 配置

创建 `~/.config/tribbie/env`（严格 `0600` 权限，绝不提交到 Git）：

```bash
mkdir -p ~/.config/tribbie && chmod 700 ~/.config/tribbie
cat <<'EOF' > ~/.config/tribbie/env
TRIBBIE_TG_BOT_TOKEN=<你的 Bot Token>
TRIBBIE_TG_ALLOWED_USERS=<你的 Telegram 数字 User ID>
TRIBBIE_RUNNER=agy
TRIBBIE_LANG=zh
TRIBBIE_DEBOUNCE_SEC=0
# 可选：专属工作区目录（默认 $HOME）
# TRIBBIE_WORKDIR=~/.local/share/tribbie/workspace
# 可选：仅在使用 `/use gemini` 时需要
# GEMINI_API_KEY=<你的 Gemini API Key>
EOF
chmod 600 ~/.config/tribbie/env
```

> **默认闭合白名单（Fail-closed）**：必须配置 `TRIBBIE_TG_ALLOWED_USERS`，白名单以外的任何用户消息都会被静默丢弃。

### 3. 启动

```bash
tribbie run
```

Tribbie 会自动读取 `~/.config/tribbie/env`，无需手动 `source`。

### 4. 从脚本 / Cron 主动推送消息

```bash
tribbie send "今晚备份已完成，0 条告警。"
echo "node-2 磁盘占用已达 88%" | tribbie send --source cron/disk --silent -
```

你之后在 Telegram 里顺手追问一句，Tribbie 会自动把刚才推的消息拼进下一轮对话上下文。

## Telegram 命令

| 命令 | 说明 |
| :--- | :--- |
| `/status` | 查看当前后端、语言、防抖窗口、会话 ID、轮次与缓存档位 |
| `/use <runner>` | 切换后端（`agy`、`claude`、`codex`、`dsh`、`gemini`） |
| `/new` | 为当前后端开启新会话 |
| `/compact` | 下一轮发言前先原地压缩上下文 |
| `/debounce <秒>` | 调整连发防抖窗口（`0` = 即时响应 + 思考打断合并，范围 `0`–`30`） |
| `/lang <en\|zh>` | 切换交互语言（`en` / `zh`）并同步刷新命令菜单 |
| `/stop` | 取消当前正在运行的任务 |

## 提示词边界与可选集成

- **`agy` 瘦客户端边界**：Tribbie 向 `agy acp` 原样转发用户消息，不套外层系统提示词；个人规则放在官方 `~/.gemini/AGENTS.md` 或 `<TRIBBIE_WORKDIR>/AGENTS.md`。
- **`claude` / `codex` / `dsh` / `gemini` 热加载覆盖**：
  - `~/.config/tribbie/system.md` — 可选系统提示词。
  - `~/.config/tribbie/style.md` — 可选手机端聊天风格提示词。
- **可选 Cyrene 记忆引擎**：若 `PATH` 中存在 `cyrene`，`dsh` 与 `gemini` 后端会自动挂载对接；未安装时完全独立运行、零开销跳过。

## 环境变量一览

所有配置项均支持通过环境变量、`~/.config/tribbie/env` 或 `~/.config/tribbie/config.json` 设置：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TRIBBIE_TG_BOT_TOKEN` | *（必填）* | 从 `@BotFather` 获取的 Bot Token |
| `TRIBBIE_TG_ALLOWED_USERS` | *（必填）* | 逗号分隔的 Telegram 数字用户 ID |
| `TRIBBIE_RUNNER` | `claude` | 默认后端（`agy`、`claude`、`codex`、`dsh`、`gemini`） |
| `TRIBBIE_LANG` | `en` | 交互语言（`en` 或 `zh`） |
| `TRIBBIE_WORKDIR` | `$HOME` | 传给本地 CLI 的工作目录 |
| `TRIBBIE_DEBOUNCE_SEC` | `0` | 滑动防抖秒数（`0` = 即时 + 思考中打断合并） |
| `TRIBBIE_CLI_TIMEOUT_SEC` | `300` | 单轮 CLI 超时秒数 |
| `TRIBBIE_CLAUDE_PERMISSION_MODE` | `bypassPermissions` | 传给 `claude --permission-mode` 的模式 |
| `TRIBBIE_IDLE_RESET_SEC` | `36000`（10h） | 轻会话空闲重开阈值 |
| `TRIBBIE_HEAVY_SESSION_TOKENS` | `35000` | 判定重会话的输入 token 阈值 |
| `TRIBBIE_HEAVY_SESSION_TURNS` | `12` | 判定重会话的轮次阈值 |
| `TRIBBIE_HEAVY_SHORT_CACHE_SEC` | `3600`（1h） | 短缓存后端重会话重开阈值（`agy`、`claude`、`gemini`） |
| `TRIBBIE_HEAVY_LONG_CACHE_SEC` | `28800`（8h） | 长缓存后端重会话重开阈值（`codex`、`dsh`） |
| `TRIBBIE_COMPACT_TURNS` | `40` | 自动原地压缩的轮次阈值 |
| `TRIBBIE_COMPACT_INPUT_TOKENS` | `120000` | 自动原地压缩的输入 token 阈值 |
| `TRIBBIE_HANDOFF_TURNS` | `3` | 超时重开时附带的最近对话轮数 |
| `GEMINI_API_KEY` | `""` | `gemini` 直连后端的 API Key |
| `TRIBBIE_GEMINI_MODEL` | `gemini-3.8-flash` | `gemini` 直连后端使用的模型 |

## 安全说明

由于 Tribbie 在无头环境下驱动本地 CLI（如 `agy acp --dangerously-skip-permissions`、`claude --permission-mode bypassPermissions`、`dsh --approval-policy never`）：

- 请仅在**个人可控的机器**上自用，并把白名单严格限定为你自己的 Telegram 数字 ID。
- 建议将 `TRIBBIE_WORKDIR` 指向独立工作区目录。
- 切勿泄露 Bot Token 或将 `~/.config/tribbie/env` 提交至 Git。

## 非目标与边界

- **坚持零外部运行依赖**：仅使用 Python 3.12+ 标准库，不引入重型 Bot 框架、数据库或 Web UI 控制台。
- **Linux / macOS 优先（不做原生 Windows 兼容）**：面向运行本地 AI CLI 的 POSIX 主机/工作站；Windows 环境请直接使用 WSL2。
- **个人单主聊天桥**：专注在 Telegram 里像正常聊天一样连接自己的本地 CLI，不做多租户托管服务，也不做满屏按钮的聊天内微型 IDE。
- **自用优先的维护边界**：按 MIT 协议原样开源，不接大而全的 Feature 许愿池，也不提供原生 Windows 适配或一对一配环境排障；欢迎符合零依赖红线的精简 Bug 修复 PR。

## 开发测试

```bash
uv run python -m unittest discover -s tests -v
```

## 许可证

[MIT](LICENSE)
