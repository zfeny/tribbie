"""Conversation router: sliding-window debounce, interrupt-and-merge, and natural bubble replies."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import TribbieConfig
from .i18n import (
    bot_commands,
    handoff_context,
    normalize_lang,
    pending_context,
    quote_reply,
    t,
)
from .runners import RUNNERS, RunResult, RunnerFn
from .telegram_api import TelegramClient

BUBBLE_SEP = "[[SPLIT]]"
_MAX_AUTO_BUBBLES = 6
_STRUCTURED_LINE_RE = re.compile(r"^\s*(?:```|#{1,6}\s+|(?:[-*+]|\d+[.)])\s+|>\s?|\|.+\|\s*$)")


def _is_structured_reply(text: str, lines: list[str]) -> bool:
    if "```" in text:
        return True
    for line in lines:
        if _STRUCTURED_LINE_RE.match(line) or line.endswith((":", "：")):
            return True
    return False


def split_bubbles(text: str) -> list[str]:
    """Split replies into Telegram bubbles.

    1. Explicit `[[SPLIT]]` markers always win.
    2. Structured/technical replies (code fences, headings, lists, quotes, tables, colon lead-ins) stay intact.
    3. Casual multi-line / multi-paragraph chat splits naturally into separate bubbles.
    """
    cleaned = text.strip()
    if not cleaned:
        return []
    if BUBBLE_SEP in cleaned:
        parts = [p.strip() for p in cleaned.split(BUBBLE_SEP)]
        return [p for p in parts if p]

    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) <= 1 or _is_structured_reply(cleaned, lines):
        return [cleaned]
    if len(lines) <= _MAX_AUTO_BUBBLES:
        return lines

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", cleaned) if p.strip()]
    if 2 <= len(paragraphs) <= _MAX_AUTO_BUBBLES:
        return paragraphs
    return [cleaned]


@dataclass
class ChatState:
    runner: str
    debounce_sec: float
    lang: str = "en"
    sessions: dict[str, str] = field(default_factory=dict)  # runner -> session_id
    turns: dict[str, int] = field(default_factory=dict)  # runner -> turns since start/compact
    last_input_tokens: dict[str, int] = field(default_factory=dict)  # runner -> last input_tokens
    last_activity_at: float = 0.0
    pending_compact: bool = False
    pending_texts: list[str] = field(default_factory=list)
    inflight_texts: list[str] = field(default_factory=list)
    debounce_task: asyncio.Task[None] | None = None
    run_task: asyncio.Task[None] | None = None
    reply_sent: bool = False


class SessionStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


class TranscriptLog:
    """Append-only monthly Markdown transcript under state_dir/transcripts/ for local search."""

    def __init__(self, directory: Path):
        self.directory = directory

    def append(self, chat_id: int, role: str, text: str, *, meta: str = "") -> Path:
        now = datetime.now(timezone.utc)
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{now.strftime('%Y-%m')}.md"
        stamp = now.strftime("%Y-%m-%d %H:%M:%S UTC")
        tag = f"{role} ({meta})" if meta else role
        entry = f"### {stamp} · chat:{chat_id} · {tag}\n\n{text.strip()}\n\n"
        new_file = not path.exists()
        with path.open("a", encoding="utf-8") as f:
            f.write(entry)
        if new_file:
            os.chmod(path, 0o600)
        return path

    def recent_for_chat(
        self,
        chat_id: int,
        max_entries: int = 6,
        max_chars_each: int = 280,
        *,
        skip_trailing_proactive: int = 0,
    ) -> list[tuple[str, str]]:
        """Read the last `max_entries` (role_tag, body) entries for `chat_id` for light handoff."""
        if not self.directory.is_dir() or max_entries <= 0:
            return []
        files = sorted(self.directory.glob("*.md"))
        if not files:
            return []
        marker = f" · chat:{chat_id} · "
        collected: list[tuple[str, str]] = []
        for path in files[-2:]:
            cur_tag: str | None = None
            buf: list[str] = []
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                if raw_line.startswith("### "):
                    if cur_tag is not None:
                        body = "\n".join(buf).strip()
                        if body:
                            if len(body) > max_chars_each:
                                body = body[:max_chars_each].rstrip() + "…"
                            collected.append((cur_tag, body))
                    cur_tag = raw_line.split(marker, 1)[1].strip() if marker in raw_line else None
                    buf = []
                elif cur_tag is not None:
                    buf.append(raw_line)
            if cur_tag is not None:
                body = "\n".join(buf).strip()
                if body:
                    if len(body) > max_chars_each:
                        body = body[:max_chars_each].rstrip() + "…"
                    collected.append((cur_tag, body))
        drop_budget = max(skip_trailing_proactive, 0)
        while drop_budget > 0 and collected and collected[-1][0].startswith("proactive"):
            collected.pop()
            drop_budget -= 1
        return collected[-max_entries:]


LONG_CACHE_RUNNERS: frozenset[str] = frozenset({"codex", "dsh"})


def _parse_iso_ts(raw: str) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def is_heavy_session(config: TribbieConfig, turns: int, last_input_tokens: int) -> bool:
    if config.heavy_session_tokens > 0 and last_input_tokens >= config.heavy_session_tokens:
        return True
    if config.heavy_session_turns > 0 and turns >= config.heavy_session_turns:
        return True
    return False


def effective_idle_limit_sec(config: TribbieConfig, runner: str, turns: int, last_input_tokens: int) -> int:
    if config.idle_reset_sec <= 0:
        return 0
    if not is_heavy_session(config, turns, last_input_tokens):
        return config.idle_reset_sec
    cache_ttl = config.heavy_long_cache_sec if runner in LONG_CACHE_RUNNERS else config.heavy_short_cache_sec
    return min(config.idle_reset_sec, cache_ttl) if cache_ttl > 0 else config.idle_reset_sec


def effective_last_activity_at(
    last_activity_at: float,
    proactive_items: list[dict[str, str]],
    *,
    idle_limit_sec: int,
    allow_proactive_bridge: bool,
) -> float:
    """Extend light-session activity anchor once if a proactive message arrived before expiry."""
    if last_activity_at <= 0 or idle_limit_sec <= 0 or not allow_proactive_bridge or not proactive_items:
        return last_activity_at
    bridged = last_activity_at
    expiry = last_activity_at + idle_limit_sec
    for item in proactive_items:
        ts = _parse_iso_ts(item.get("sent_at", ""))
        if ts is not None and last_activity_at < ts < expiry and ts > bridged:
            bridged = ts
    return bridged


class PendingContextStore:
    """Stores proactive outbound messages per chat until consumed on the user's next turn."""

    def __init__(self, path: Path, max_per_chat: int = 5):
        self.path = path
        self.max_per_chat = max_per_chat

    def _load(self) -> dict[str, list[dict[str, str]]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: dict[str, list[dict[str, str]]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def append(self, chat_id: int, text: str, *, source: str = "", note_path: str = "") -> None:
        data = self._load()
        key = str(chat_id)
        items = data.get(key)
        entry_list = list(items) if isinstance(items, list) else []
        entry: dict[str, str] = {
            "sent_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "text": text.strip(),
        }
        if source:
            entry["source"] = source
        if note_path:
            entry["note_path"] = note_path
        entry_list.append(entry)
        data[key] = entry_list[-self.max_per_chat :]
        self._save(data)

    def peek_for_chat(self, chat_id: int) -> list[dict[str, str]]:
        data = self._load()
        items = data.get(str(chat_id))
        if not isinstance(items, list):
            return []
        return [x for x in items if isinstance(x, dict) and x.get("text")]

    def clear_for_chat(self, chat_id: int) -> None:
        data = self._load()
        if str(chat_id) in data:
            del data[str(chat_id)]
            self._save(data)


class TribbieRouter:
    def __init__(
        self,
        config: TribbieConfig,
        tg: TelegramClient,
        runners: dict[str, RunnerFn] | None = None,
        bubble_delay_sec: float = 0.5,
    ):
        self.config = config
        self.tg = tg
        self.runners = runners if runners is not None else RUNNERS
        self.bubble_delay_sec = bubble_delay_sec
        self.store = SessionStore(config.sessions_path)
        self.pending_ctx = PendingContextStore(config.pending_context_path)
        self.transcripts = TranscriptLog(config.transcripts_dir)
        self.chats: dict[int, ChatState] = {}
        self._load_persisted()

    def _load_persisted(self) -> None:
        raw = self.store.load()
        for chat_key, info in raw.items():
            if not isinstance(info, dict):
                continue
            try:
                cid = int(chat_key)
            except ValueError:
                continue
            runner = str(info.get("runner") or self.config.default_runner)
            if runner not in self.runners:
                runner = self.config.default_runner
            raw_debounce = info.get("debounce_sec")
            debounce = float(raw_debounce) if raw_debounce is not None else self.config.debounce_sec
            raw_lang = info.get("lang")
            try:
                lang = normalize_lang(str(raw_lang)) if raw_lang else self.config.lang
            except ValueError:
                lang = self.config.lang
            sessions = info.get("sessions") if isinstance(info.get("sessions"), dict) else {}
            turns = info.get("turns") if isinstance(info.get("turns"), dict) else {}
            in_toks = info.get("last_input_tokens") if isinstance(info.get("last_input_tokens"), dict) else {}
            last_act = float(info.get("last_activity_at") or 0.0)
            self.chats[cid] = ChatState(
                runner=runner,
                debounce_sec=debounce,
                lang=lang,
                sessions={str(k): str(v) for k, v in sessions.items() if v},
                turns={str(k): int(v) for k, v in turns.items() if isinstance(v, (int, float))},
                last_input_tokens={str(k): int(v) for k, v in in_toks.items() if isinstance(v, (int, float))},
                last_activity_at=last_act,
            )

    def _persist(self) -> None:
        out: dict[str, dict[str, Any]] = {}
        for cid, st in self.chats.items():
            out[str(cid)] = {
                "runner": st.runner,
                "debounce_sec": st.debounce_sec,
                "lang": st.lang,
                "sessions": st.sessions,
                "turns": st.turns,
                "last_input_tokens": st.last_input_tokens,
                "last_activity_at": st.last_activity_at,
            }
        self.store.save(out)

    def _get_chat(self, chat_id: int) -> ChatState:
        st = self.chats.get(chat_id)
        if st is None:
            st = ChatState(
                runner=self.config.default_runner,
                debounce_sec=self.config.debounce_sec,
                lang=self.config.lang,
            )
            self.chats[chat_id] = st
        return st

    def is_allowed(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.config.allowed_user_ids

    async def handle_update(self, update: dict[str, Any]) -> None:
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        sender = msg.get("from") or {}
        user_id = sender.get("id")
        if not self.is_allowed(int(user_id) if user_id is not None else None):
            return
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        text = str(msg.get("text") or "").strip()
        if chat_id is None or not text:
            return
        cid = int(chat_id)
        st = self._get_chat(cid)
        reply_to = msg.get("reply_to_message")
        if isinstance(reply_to, dict) and not text.startswith("/"):
            quoted = str(reply_to.get("text") or reply_to.get("caption") or "").strip()
            if quoted:
                text = quote_reply(st.lang, quoted, text)
        await self.handle_message(cid, text)

    async def handle_message(self, chat_id: int, text: str) -> None:
        st = self._get_chat(chat_id)
        if text.startswith("/"):
            await self._handle_command(chat_id, st, text)
            return

        # Interrupt-and-merge: if a run is in-flight and has NOT sent any reply yet,
        # cancel it cleanly and merge its prompt with the new message.
        if st.run_task and not st.run_task.done() and not st.reply_sent:
            st.run_task.cancel()
            try:
                await st.run_task
            except asyncio.CancelledError:
                pass
            if st.inflight_texts:
                st.pending_texts = st.inflight_texts + st.pending_texts
                st.inflight_texts = []

        st.pending_texts.append(text)
        self._schedule_debounce(chat_id, st, last_text=text)

    def _schedule_debounce(self, chat_id: int, st: ChatState, last_text: str) -> None:
        if st.debounce_task and not st.debounce_task.done():
            st.debounce_task.cancel()
        delay = st.debounce_sec
        if delay > 0 and len(st.pending_texts) == 1 and len(last_text) <= self.config.short_msg_max_chars:
            delay += self.config.short_msg_extra_sec

        async def _wait_and_flush() -> None:
            try:
                await asyncio.sleep(max(delay, 0.0))
            except asyncio.CancelledError:
                return
            await self._flush_chat(chat_id)

        st.debounce_task = asyncio.create_task(_wait_and_flush())

    async def _flush_chat(self, chat_id: int) -> None:
        st = self._get_chat(chat_id)
        if not st.pending_texts:
            return
        if st.run_task and not st.run_task.done():
            return

        batch = list(st.pending_texts)
        st.pending_texts.clear()
        st.inflight_texts = batch
        st.reply_sent = False
        proactive_items = self.pending_ctx.peek_for_chat(chat_id)

        async def _execute() -> None:
            typing_task = asyncio.create_task(self._typing_loop(chat_id))
            try:
                now = time.time()
                runner_name = st.runner
                lang = st.lang
                sid = st.sessions.get(runner_name)
                handoff_entries: list[tuple[str, str]] = []
                do_compact = False

                cur_turns = st.turns.get(runner_name, 0)
                cur_tokens = st.last_input_tokens.get(runner_name, 0)
                heavy = is_heavy_session(self.config, cur_turns, cur_tokens)
                idle_limit = effective_idle_limit_sec(self.config, runner_name, cur_turns, cur_tokens)
                last_active = effective_last_activity_at(
                    st.last_activity_at,
                    proactive_items,
                    idle_limit_sec=idle_limit,
                    allow_proactive_bridge=not heavy,
                )

                # 1. Idle timeout -> start fresh session with a light handoff from recent transcript
                if (
                    sid
                    and idle_limit > 0
                    and last_active > 0
                    and (now - last_active) >= idle_limit
                ):
                    sid = None
                    st.sessions.pop(runner_name, None)
                    st.turns[runner_name] = 0
                    st.last_input_tokens[runner_name] = 0
                    st.pending_compact = False
                    if self.config.handoff_turns > 0:
                        handoff_entries = self.transcripts.recent_for_chat(
                            chat_id,
                            max_entries=self.config.handoff_turns * 2,
                            skip_trailing_proactive=len(proactive_items),
                        )
                # 2. High turns/tokens (or manual /compact) -> keep session, compact in-place
                elif sid and (
                    st.pending_compact
                    or (self.config.compact_turns > 0 and cur_turns >= self.config.compact_turns)
                    or (self.config.compact_input_tokens > 0 and cur_tokens >= self.config.compact_input_tokens)
                ):
                    do_compact = True

                prompt = pending_context(lang, proactive_items, "\n".join(batch))
                if handoff_entries:
                    prompt = handoff_context(lang, handoff_entries, prompt)

                run_cfg = self.config if lang == self.config.lang else replace(self.config, lang=lang)
                runner_fn = self.runners[runner_name]
                if "compact" in inspect.signature(runner_fn).parameters:
                    res: RunResult = await runner_fn(run_cfg, prompt, sid, compact=do_compact)
                else:
                    res = await runner_fn(run_cfg, prompt, sid)

                if res.session_id:
                    st.sessions[runner_name] = res.session_id
                if res.ok:
                    st.last_activity_at = time.time()
                    st.turns[runner_name] = 1 if (do_compact or sid is None) else (cur_turns + 1)
                    if res.input_tokens > 0:
                        st.last_input_tokens[runner_name] = res.input_tokens
                    elif do_compact or sid is None:
                        st.last_input_tokens[runner_name] = 0
                    if do_compact:
                        st.pending_compact = False
                self._persist()

                st.reply_sent = True
                st.inflight_texts = []
                if proactive_items:
                    self.pending_ctx.clear_for_chat(chat_id)

                user_text = "\n".join(batch)
                self.transcripts.append(chat_id, "user", user_text)

                if not res.ok:
                    err_msg = t(lang, "runner_error", runner=st.runner, error=res.error[:600])
                    await self.tg.send_text(chat_id, err_msg)
                elif res.text:
                    bubbles = split_bubbles(res.text)
                    for i, b in enumerate(bubbles):
                        if i > 0 and self.bubble_delay_sec > 0:
                            await self.tg.send_chat_action(chat_id, "typing")
                            await asyncio.sleep(self.bubble_delay_sec)
                        await self.tg.send_text(chat_id, b)
                    self.transcripts.append(chat_id, "assistant", "\n\n".join(bubbles), meta=st.runner)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                sys.stderr.flush()
                st.inflight_texts = []
                if not st.reply_sent:
                    st.reply_sent = True
                    try:
                        await self.tg.send_text(
                            chat_id,
                            t(st.lang, "runner_exception", runner=st.runner, exc_type=type(exc).__name__, error=str(exc)[:500]),
                        )
                    except Exception as notify_exc:
                        sys.stderr.write(f"[tribbie] failed to report error to chat {chat_id}: {notify_exc}\n")
                        sys.stderr.flush()
            finally:
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass

            if st.pending_texts:
                self._schedule_debounce(chat_id, st, last_text=st.pending_texts[-1])

        st.run_task = asyncio.create_task(_execute())

    async def _typing_loop(self, chat_id: int) -> None:
        try:
            while True:
                await self.tg.send_chat_action(chat_id, "typing")
                await asyncio.sleep(4.0)
        except asyncio.CancelledError:
            return

    async def _handle_command(self, chat_id: int, st: ChatState, raw: str) -> None:
        parts = raw.split()
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        lang = st.lang

        if cmd == "/new":
            st.sessions.pop(st.runner, None)
            st.turns[st.runner] = 0
            st.last_input_tokens[st.runner] = 0
            st.pending_compact = False
            self._persist()
            await self.tg.send_text(chat_id, t(lang, "new_ok", runner=st.runner))
        elif cmd == "/compact":
            if not st.sessions.get(st.runner):
                await self.tg.send_text(chat_id, t(lang, "compact_not_needed"))
                return
            st.pending_compact = True
            await self.tg.send_text(chat_id, t(lang, "compact_queued"))
        elif cmd == "/use":
            if arg not in self.runners:
                await self.tg.send_text(chat_id, t(lang, "use_choices", runners=", ".join(sorted(self.runners))))
                return
            st.runner = arg
            self._persist()
            await self.tg.send_text(chat_id, t(lang, "use_ok", runner=arg))
        elif cmd == "/debounce":
            if not arg:
                note = t(lang, "debounce_instant_note") if st.debounce_sec == 0 else ""
                await self.tg.send_text(chat_id, t(lang, "debounce_current", sec=st.debounce_sec, note=note))
                return
            try:
                val = float(arg)
                if val < 0 or val > 30:
                    raise ValueError
            except ValueError:
                await self.tg.send_text(chat_id, t(lang, "debounce_invalid"))
                return
            st.debounce_sec = val
            self._persist()
            note = t(lang, "debounce_instant_note") if val == 0 else ""
            await self.tg.send_text(chat_id, t(lang, "debounce_ok", sec=val, note=note))
        elif cmd == "/lang":
            if not arg:
                await self.tg.send_text(chat_id, t(lang, "lang_usage", lang=st.lang))
                return
            try:
                new_lang = normalize_lang(arg)
            except ValueError:
                await self.tg.send_text(chat_id, t(lang, "lang_usage", lang=st.lang))
                return
            st.lang = new_lang
            self._persist()
            if hasattr(self.tg, "set_my_commands"):
                try:
                    await self.tg.set_my_commands(bot_commands(new_lang))
                except Exception:
                    pass
            await self.tg.send_text(chat_id, t(new_lang, "lang_ok"))
        elif cmd == "/stop":
            cancelled = False
            if st.debounce_task and not st.debounce_task.done():
                st.debounce_task.cancel()
                cancelled = True
            if st.run_task and not st.run_task.done():
                st.run_task.cancel()
                cancelled = True
            st.pending_texts.clear()
            st.inflight_texts.clear()
            await self.tg.send_text(chat_id, t(lang, "stop_cancelled" if cancelled else "stop_idle"))
        elif cmd == "/status":
            sid = st.sessions.get(st.runner) or t(lang, "status_new_session")
            turn_cnt = st.turns.get(st.runner, 0)
            tok = st.last_input_tokens.get(st.runner, 0)
            eff_idle = effective_idle_limit_sec(self.config, st.runner, turn_cnt, tok)
            idle_h = round(eff_idle / 3600, 1) if eff_idle > 0 else 0
            tier_label = t(lang, "status_tier_heavy" if is_heavy_session(self.config, turn_cnt, tok) else "status_tier_light")
            debounce_desc = t(lang, "status_debounce_zero") if st.debounce_sec == 0 else f"{st.debounce_sec}s"
            body = t(
                lang,
                "status_body",
                runner=st.runner,
                lang=st.lang,
                debounce=debounce_desc,
                sid=sid,
                turns=turn_cnt,
                compact_turns=self.config.compact_turns,
                compact_k=self.config.compact_input_tokens // 1000,
                idle_h=idle_h,
                tier=tier_label,
            )
            if tok:
                body += t(lang, "status_tokens", tokens=tok)
            await self.tg.send_text(chat_id, body)
        else:
            await self.tg.send_text(chat_id, t(lang, "help", runners="|".join(sorted(self.runners))))
