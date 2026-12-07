# Tribbie

**English** | [简体中文](README.zh-CN.md)

Ultra-thin, **zero-dependency**, **chat-first** Telegram bridge for local AI CLIs (`agy`, `claude`, `codex`, `dsh`) and the Gemini API.

Most Telegram bridges try to cram a miniature IDE into your chat window—spamming approval buttons, flickering "Thinking..." placeholders, and editing messages dozens of times. **Tribbie** is built for the opposite: talking to your local AI CLIs on your phone like an actual IM conversation, while keeping every native tool, session, and local file capability intact.

## Highlights

- **Zero dependencies, auditable in 10 minutes**: Pure Python 3.12+ standard library (~1,900 LOC), including an IPv4 TCP-keepalive Telegram long-polling client and a balanced Markdown-to-Telegram HTML renderer. No public IP or webhook server required.
- **Aggregate local AI CLIs behind one chat**: Switch runners on the fly with `/use <agy|claude|codex|dsh|gemini>`, each keeping its own independent session:
  - `agy` — Persistent official `agy acp` (Agent Client Protocol JSON-RPC 2.0 over stdio) with background warmup on startup and automatic pipe recovery.
  - `claude` — Native Claude Code CLI (`claude -p --output-format json --resume`).
  - `codex` — Native OpenAI Codex CLI (`codex exec [resume] --json`).
  - `dsh` — Native DeepSeek Harness (`dsh --profile headless --json --session-id`).
  - `gemini` — Direct Gemini Developer API over stdlib HTTPS with Google Search grounding.
- **Chat-first pacing**:
  - **0s instant reply + interrupt-and-merge**: Starts immediately on your first message; if you send a follow-up before a reply goes out, Tribbie cancels the in-flight run and merges your messages into one coherent turn. Optional sliding-window debounce is tunable live via `/debounce <sec>`.
  - **Natural multi-bubble replies**: Automatically splits casual multi-line chat into separate Telegram bubbles with native `typing` indicators, while keeping structured Markdown (code fences, lists, headings, tables, blockquotes) intact unless `[[SPLIT]]` is used.
- **Cache-aware two-tier session lifecycle**:
  - Light sessions (`<35k` tokens & `<12` turns) stay alive for up to `10h`.
  - Heavy sessions automatically roll over along backend prompt-cache lifetimes (`1h` for short-cache runners `agy`/`claude`/`gemini`, `8h` for disk/extended-cache runners `codex`/`dsh`), carrying a concise handoff snippet from recent local transcripts.
  - Long sessions auto-compact in place at `40` turns or `120k` input tokens (or on demand via `/compact`).
- **Proactive push-to-chat relay (`tribbie send`)**:
  - Any cron job, alert script, or background agent can push a message to your chat via `tribbie send "..."`.
  - Outbound messages are saved to `pending_context.json` and automatically folded into the next turn when you reply—bridging one-way notifications and two-way chat seamlessly.
- **Bilingual UI (`en` / `zh`)**: Configure `TRIBBIE_LANG=en|zh` or switch live inside Telegram with `/lang en` / `/lang zh`.

## Quick Start

### 1. Install

```bash
uv tool install tribbie-brige
# Or directly from GitHub:
uv tool install git+https://github.com/zfeny/tribbie.git
# Or from a local clone:
uv tool install --editable /path/to/tribbie
```

### 2. Configure

Create `~/.config/tribbie/env` (strictly `0600`, never commit to Git):

```bash
mkdir -p ~/.config/tribbie && chmod 700 ~/.config/tribbie
cat <<'EOF' > ~/.config/tribbie/env
TRIBBIE_TG_BOT_TOKEN=<your-bot-token>
TRIBBIE_TG_ALLOWED_USERS=<your-telegram-user-id>
TRIBBIE_RUNNER=agy
TRIBBIE_LANG=en
TRIBBIE_DEBOUNCE_SEC=0
# Optional: dedicated workspace directory (defaults to $HOME)
# TRIBBIE_WORKDIR=~/.local/share/tribbie/workspace
# Optional: only needed if using `/use gemini`
# GEMINI_API_KEY=<your-gemini-api-key>
EOF
chmod 600 ~/.config/tribbie/env
```

> **Fail-closed allowlist**: `TRIBBIE_TG_ALLOWED_USERS` is mandatory. Messages from any other Telegram user ID are silently dropped.

### 3. Run

```bash
tribbie run
```

Tribbie automatically loads `~/.config/tribbie/env` (you do not need to `source` it manually).

### 4. Send proactive messages from scripts / cron

```bash
tribbie send "Nightly backup finished with 0 warnings."
echo "Disk usage on node-2 hit 88%." | tribbie send --source cron/disk --silent -
```

When you reply to that message in Telegram, Tribbie automatically includes the proactive message context on your next turn.

## Telegram Commands

| Command | Description |
| :--- | :--- |
| `/status` | Show current runner, language, debounce window, session ID, turns, and cache tier |
| `/use <runner>` | Switch runner (`agy`, `claude`, `codex`, `dsh`, `gemini`) |
| `/new` | Start a fresh session for the active runner |
| `/compact` | Compact context in place before answering your next message |
| `/debounce <sec>` | Set sliding-window debounce (`0` = instant + interrupt-and-merge; `0`–`30`) |
| `/lang <en\|zh>` | Switch interface language (`en` or `zh`) and refresh bot command menu |
| `/stop` | Cancel the current in-flight run |

## Customization & Prompt Boundaries

- **Thin-client boundary for `agy`**: Tribbie forwards raw user messages to `agy acp` without wrapping an outer system prompt. Put your agent instructions in standard `~/.gemini/AGENTS.md` or `<TRIBBIE_WORKDIR>/AGENTS.md`.
- **Hot-reloaded overrides for `claude`, `codex`, `dsh`, `gemini`**:
  - `~/.config/tribbie/system.md` — Optional system prompt override.
  - `~/.config/tribbie/style.md` — Optional mobile chat pacing/style override.
- **Optional Cyrene integration**: If the `cyrene` long-term memory CLI is present on `PATH`, `dsh` and `gemini` runners automatically hook into it; if not installed, Tribbie runs completely standalone with zero overhead.

## Configuration Reference

All settings can be set via environment variables, `~/.config/tribbie/env`, or `~/.config/tribbie/config.json`:

| Env Variable | Default | Description |
| :--- | :--- | :--- |
| `TRIBBIE_TG_BOT_TOKEN` | *(required)* | Telegram Bot API token from `@BotFather` |
| `TRIBBIE_TG_ALLOWED_USERS` | *(required)* | Comma-separated Telegram numeric user IDs |
| `TRIBBIE_RUNNER` | `claude` | Default runner (`agy`, `claude`, `codex`, `dsh`, `gemini`) |
| `TRIBBIE_LANG` | `en` | Interface language (`en` or `zh`) |
| `TRIBBIE_WORKDIR` | `$HOME` | Working directory passed to CLI runners |
| `TRIBBIE_DEBOUNCE_SEC` | `0` | Sliding-window debounce seconds (`0` = instant + interrupt-and-merge) |
| `TRIBBIE_CLI_TIMEOUT_SEC` | `300` | Per-turn CLI execution timeout in seconds |
| `TRIBBIE_CLAUDE_PERMISSION_MODE` | `bypassPermissions` | Permission mode passed to `claude --permission-mode` |
| `TRIBBIE_IDLE_RESET_SEC` | `36000` (10h) | Idle rollover threshold for light sessions |
| `TRIBBIE_HEAVY_SESSION_TOKENS` | `35000` | Input token threshold classifying a session as heavy |
| `TRIBBIE_HEAVY_SESSION_TURNS` | `12` | Turn threshold classifying a session as heavy |
| `TRIBBIE_HEAVY_SHORT_CACHE_SEC` | `3600` (1h) | Heavy-session rollover for short-cache runners (`agy`, `claude`, `gemini`) |
| `TRIBBIE_HEAVY_LONG_CACHE_SEC` | `28800` (8h) | Heavy-session rollover for long-cache runners (`codex`, `dsh`) |
| `TRIBBIE_COMPACT_TURNS` | `40` | Auto-compact threshold in turns |
| `TRIBBIE_COMPACT_INPUT_TOKENS` | `120000` | Auto-compact threshold in input tokens |
| `TRIBBIE_HANDOFF_TURNS` | `3` | Recent transcript turns included on idle rollover |
| `GEMINI_API_KEY` | `""` | API key for the `gemini` direct API runner |
| `TRIBBIE_GEMINI_MODEL` | `gemini-3.8-flash` | Model for the `gemini` direct API runner |

## Security Notes

Because Tribbie drives headless local CLIs from mobile (e.g., `agy acp --dangerously-skip-permissions`, `claude --permission-mode bypassPermissions`, `dsh --approval-policy never`):

- Run it only for **yourself** on a machine you control, with your own numeric user ID in `TRIBBIE_TG_ALLOWED_USERS`.
- Point `TRIBBIE_WORKDIR` to a dedicated workspace directory if you want clean instruction isolation.
- Never share your bot token or commit `~/.config/tribbie/env`.

## Non-Goals & Scope

- **Zero external runtime dependencies**: Pure Python 3.12+ standard library only — no heavyweight bot frameworks, databases, or Web UI dashboards.
- **Linux / macOS first (no native Windows support)**: Built for POSIX servers/workstations running local AI CLIs; on Windows, use WSL2.
- **Personal single-owner bridge**: Designed for talking to your own local CLIs over Telegram — not a multi-tenant hosted SaaS or IDE-in-chat approval panel.
- **Personal-first maintenance**: Shared as-is under MIT without a feature wishlist, native Windows support, or per-environment setup troubleshooting. Minimal, stdlib-only bugfix PRs are welcome.

## Development

```bash
uv run python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
