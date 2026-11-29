"""Bilingual (en / zh) copy, command menus, and prompt templates for Tribbie."""

from __future__ import annotations

SUPPORTED_LANGS: tuple[str, ...] = ("en", "zh")


def normalize_lang(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if val in ("zh", "zh-cn", "zh_cn", "cn"):
        return "zh"
    if val in ("en", "en-us", "en_us"):
        return "en"
    raise ValueError(f"Unsupported language: {raw!r} (expected 'en' or 'zh').")


def bot_commands(lang: str) -> list[dict[str, str]]:
    if lang == "zh":
        return [
            {"command": "status", "description": "查看当前后端、语言、防抖与会话状态"},
            {"command": "use", "description": "切换后端：/use agy | claude | codex | dsh | gemini"},
            {"command": "new", "description": "开启新会话"},
            {"command": "compact", "description": "下一轮先压缩上下文再接着聊"},
            {"command": "debounce", "description": "调整防抖秒数（0 = 即时 + 思考打断）：/debounce 0"},
            {"command": "lang", "description": "切换交互语言：/lang en | zh"},
            {"command": "stop", "description": "停掉当前正在跑的任务"},
        ]
    return [
        {"command": "status", "description": "Show current runner, language, debounce, and session"},
        {"command": "use", "description": "Switch runner: /use agy | claude | codex | dsh | gemini"},
        {"command": "new", "description": "Start a fresh session"},
        {"command": "compact", "description": "Compact context before replying on the next turn"},
        {"command": "debounce", "description": "Set debounce window in seconds (0 = instant + interrupt)"},
        {"command": "lang", "description": "Switch interface language: /lang en | zh"},
        {"command": "stop", "description": "Cancel the current in-flight run"},
    ]


def chat_style_hint(lang: str) -> str:
    if lang == "zh":
        return (
            "你正在通过 Telegram（Tribbie）和用户在手机上聊天，不是在写代码终端里。"
            "日常聊天像真人发 IM 一样自然分条：每条气泡简短轻快（一两句话就够，别把两三段糊在一条里），"
            "用空行（或单独一行的 `[[SPLIT]]`）隔开不同气泡；含代码/列表的结构化回复需要分段时用 `[[SPLIT]]`。"
        )
    return (
        "You are chatting with the user on Telegram (via Tribbie) on mobile, not inside a code terminal. "
        "Keep casual conversation crisp and natural like real IM bubbles (one or two short sentences per bubble; "
        "separate bubbles with blank lines or a standalone `[[SPLIT]]` line). "
        "Keep structured/code/list replies intact unless explicitly separated with `[[SPLIT]]`."
    )


def agy_compact_prefix(lang: str) -> str:
    if lang == "zh":
        return (
            "/compact 请保留我们目前聊的核心脉络、关键结论、未完成的事以及最近几轮的自然语境，"
            "压缩后再直接回复用户下面的消息：\n\n"
        )
    return (
        "/compact Preserve the core thread, key decisions, open items, and recent conversational tone, "
        "then reply directly to the user's message below:\n\n"
    )


def gemini_compact_prompt(lang: str) -> str:
    if lang == "zh":
        return "请把上面这段对话压缩成一份简明中文交接摘要（保留核心脉络、关键结论、未完成的事与重要细节，不超过 400 字）。"
    return (
        "Compress the conversation above into a concise handoff summary (preserve the main thread, key conclusions, "
        "open tasks, and important details, under 300 words)."
    )


def gemini_compact_header(lang: str) -> str:
    return "[前情压缩交接摘要]" if lang == "zh" else "[Compacted Conversation Summary]"


def gemini_compact_ack(lang: str) -> str:
    return "明白，前情我已记住，继续聊。" if lang == "zh" else "Got it, I have the prior context. Let's continue."


def quote_reply(lang: str, quoted: str, text: str) -> str:
    if lang == "zh":
        return f"[用户引用了这条历史消息]\n{quoted}\n\n[用户的回复]\n{text}"
    return f"[User quoted an earlier message]\n{quoted}\n\n[User's reply]\n{text}"


def handoff_context(lang: str, recent_entries: list[tuple[str, str]], prompt: str) -> str:
    if not recent_entries:
        return prompt
    if lang == "zh":
        lines = ["[上次聊到这里的轻交接（空闲超过阈值，已自动开启新会话）]"]
        for tag, body in recent_entries:
            who = "用户" if tag.startswith("user") else "助手"
            lines.append(f"- {who}：{body}")
    else:
        lines = ["[Light handoff from previous session (idle threshold reached; started a fresh session)]"]
        for tag, body in recent_entries:
            who = "User" if tag.startswith("user") else "Assistant"
            lines.append(f"- {who}: {body}")
    return "\n".join(lines) + f"\n\n---\n\n{prompt}"


def pending_context(lang: str, items: list[dict[str, str]], user_prompt: str) -> str:
    if not items:
        return user_prompt
    blocks: list[str] = []
    for item in items:
        meta_parts = [item.get("sent_at", "")]
        if item.get("source"):
            meta_parts.append(item["source"])
        header = " · ".join(p for p in meta_parts if p)
        if lang == "zh":
            block = f"[你刚才通过 Telegram 主动发给用户的消息（{header}）]\n{item['text']}"
            if item.get("note_path"):
                block += f"\n（相关笔记，可按需读取细节：{item['note_path']}）"
        else:
            block = f"[Proactive Telegram message sent to the user earlier ({header})]\n{item['text']}"
            if item.get("note_path"):
                block += f"\n(Related note path for details if needed: {item['note_path']})"
        blocks.append(block)
    user_label = "[用户的消息]" if lang == "zh" else "[User's message]"
    return "\n\n".join(blocks) + f"\n\n---\n\n{user_label}\n{user_prompt}"


_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "runner_error": "[{runner} error] {error}",
        "runner_exception": "[{runner} exception] {exc_type}: {error}",
        "new_ok": "Started a fresh session for {runner}.",
        "compact_not_needed": "Already on a fresh session; nothing to compact yet.",
        "compact_queued": "Got it. I'll compact the context before replying on your next message.",
        "use_choices": "Available runners: {runners}",
        "use_ok": "Switched runner to {runner}.",
        "debounce_current": "Current debounce window: {sec}s{note} (usage: /debounce 0)",
        "debounce_instant_note": " (instant + interrupt-and-merge)",
        "debounce_invalid": "Please enter a number between 0 and 30, e.g. /debounce 0",
        "debounce_ok": "Debounce window set to {sec}s{note}.",
        "lang_usage": "Current language: {lang}. Usage: /lang en | zh",
        "lang_ok": "Language switched to English (en).",
        "stop_cancelled": "Stopped the current run.",
        "stop_idle": "Nothing is running right now.",
        "status_new_session": "(new session)",
        "status_tier_heavy": "heavy · cache-aware",
        "status_tier_light": "light",
        "status_debounce_zero": "0s (instant + interrupt-and-merge)",
        "status_body": (
            "Runner: {runner}\n"
            "Language: {lang}\n"
            "Debounce: {debounce}\n"
            "Session: {sid}\n"
            "Turns: {turns}/{compact_turns} (compact at {compact_k}k tokens, idle rollover {idle_h:g}h · {tier})"
        ),
        "status_tokens": "\nLast input: {tokens} tokens",
        "help": "Commands: /use <{runners}>, /new, /compact, /debounce <sec>, /lang <en|zh>, /stop, /status",
        "gemini_missing_key": "GEMINI_API_KEY is not set (add GEMINI_API_KEY=... to ~/.config/tribbie/env and retry).",
        "agy_unauth": "agy acp is not authenticated. Run `agy acp --login` in your terminal and retry.",
    },
    "zh": {
        "runner_error": "[{runner} 出错了] {error}",
        "runner_exception": "[{runner} 异常] {exc_type}: {error}",
        "new_ok": "好，已为 {runner} 开启新会话。",
        "compact_not_needed": "当前还是新会话，暂时不需要压缩。",
        "compact_queued": "好，下一轮发言时我会先压缩上下文（compact + 轻交接）再接着聊。",
        "use_choices": "可选后端：{runners}",
        "use_ok": "已切到 {runner}。",
        "debounce_current": "当前防抖窗口：{sec}s{note}（用法：/debounce 0）",
        "debounce_instant_note": "（即时响应，思考中可打断合并）",
        "debounce_invalid": "请输入 0 到 30 之间的秒数，比如 /debounce 0",
        "debounce_ok": "防抖窗口已调为 {sec}s{note}。",
        "lang_usage": "当前语言：{lang}。用法：/lang en | zh",
        "lang_ok": "交互语言已切换为简体中文（zh）。",
        "stop_cancelled": "已停掉当前这轮。",
        "stop_idle": "现在没在跑任务。",
        "status_new_session": "（新会话）",
        "status_tier_heavy": "重会话·按缓存",
        "status_tier_light": "轻会话",
        "status_debounce_zero": "0s（即时 + 思考打断）",
        "status_body": (
            "后端：{runner}\n"
            "语言：{lang}\n"
            "防抖：{debounce}\n"
            "会话：{sid}\n"
            "轮次：{turns}/{compact_turns}（压缩阈值 {compact_k}k，空闲 {idle_h:g}h 重开·{tier}）"
        ),
        "status_tokens": "\n上轮输入：{tokens} tokens",
        "help": "可用命令：/use <{runners}>、/new、/compact、/debounce <秒>、/lang <en|zh>、/stop、/status",
        "gemini_missing_key": "未配置 GEMINI_API_KEY（请在 ~/.config/tribbie/env 中添加 GEMINI_API_KEY=... 后重试）",
        "agy_unauth": "agy acp 未登录，请在终端运行 `agy acp --login` 登录账号后再试。",
    },
}


def t(lang: str, key: str, /, **kwargs: object) -> str:
    table = _STRINGS[lang]
    return table[key].format(**kwargs)
