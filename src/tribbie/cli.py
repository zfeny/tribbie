"""Tribbie CLI: run Telegram long-polling daemon, send proactive messages, or inspect status."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from . import __version__
from .config import load_config
from .i18n import bot_commands
from .router import PendingContextStore, SessionStore, TranscriptLog, TribbieRouter, split_bubbles
from .runners import warmup_runner
from .telegram_api import TelegramClient


def _load_offset(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def _save_offset(path: Path, offset: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(f"{offset}\n", encoding="utf-8")
    os.replace(tmp, path)


def _poll_error_delay(consecutive_errors: int) -> float:
    """Fast retry (0.2s) on first transient poll hiccup; exponential backoff up to 10s on sustained failures."""
    if consecutive_errors <= 1:
        return 0.2
    return min(0.5 * (2 ** (consecutive_errors - 2)), 10.0)


async def _run_daemon() -> int:
    cfg = load_config(require_token=True)
    tg = TelegramClient(cfg.bot_token)
    router = TribbieRouter(cfg, tg)
    offset = _load_offset(cfg.offset_path)

    try:
        await tg.set_my_commands(bot_commands(cfg.lang))
    except Exception as exc:
        sys.stderr.write(f"[tribbie] setMyCommands warning: {exc}\n")

    async def _bg_warmup() -> None:
        try:
            await warmup_runner(cfg, cfg.default_runner)
            if cfg.default_runner == "agy":
                sys.stderr.write("[tribbie] warmed up agy acp\n")
                sys.stderr.flush()
        except Exception as exc:
            sys.stderr.write(f"[tribbie] warmup warning ({cfg.default_runner}): {exc}\n")
            sys.stderr.flush()

    warmup_task = asyncio.create_task(_bg_warmup())

    sys.stderr.write(
        f"[tribbie] started runner={cfg.default_runner} lang={cfg.lang} debounce={cfg.debounce_sec}s "
        f"poll_timeout={cfg.poll_timeout_sec}s allowed_users={list(cfg.allowed_user_ids)}\n"
    )
    sys.stderr.flush()

    consecutive_errors = 0
    try:
        while True:
            try:
                updates = await tg.get_updates(offset=offset, timeout=cfg.poll_timeout_sec)
                consecutive_errors = 0
                for upd in updates:
                    uid = upd.get("update_id")
                    if isinstance(uid, int):
                        offset = uid + 1
                        _save_offset(cfg.offset_path, offset)
                    await router.handle_update(upd)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                consecutive_errors += 1
                delay = _poll_error_delay(consecutive_errors)
                sys.stderr.write(f"[tribbie] poll error (#{consecutive_errors}, retry in {delay:.1f}s): {exc}\n")
                sys.stderr.flush()
                await asyncio.sleep(delay)
    finally:
        if not warmup_task.done():
            warmup_task.cancel()
            try:
                await warmup_task
            except asyncio.CancelledError:
                pass
    return 0


async def _send_proactive(
    text: str,
    chat_id: int | None,
    *,
    silent: bool = False,
    source: str = "",
    note_path: str = "",
) -> int:
    cfg = load_config(require_token=True)
    target = chat_id if chat_id is not None else cfg.allowed_user_ids[0]
    tg = TelegramClient(cfg.bot_token)
    bubbles = split_bubbles(text)
    ids: list[int] = []
    for i, bubble in enumerate(bubbles):
        if i > 0:
            await tg.send_chat_action(target, "typing")
            await asyncio.sleep(0.5)
        ids.extend(await tg.send_text(target, bubble, disable_notification=silent))
    joined = "\n\n".join(bubbles)
    PendingContextStore(cfg.pending_context_path).append(
        target,
        joined,
        source=source,
        note_path=note_path,
    )
    TranscriptLog(cfg.transcripts_dir).append(target, "proactive", joined, meta=source or "send")
    print(json.dumps({"ok": True, "chat_id": target, "silent": silent, "message_ids": ids}, ensure_ascii=False))
    return 0


def cmd_run(_args: argparse.Namespace) -> int:
    try:
        return asyncio.run(_run_daemon())
    except KeyboardInterrupt:
        return 0
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2


def cmd_send(args: argparse.Namespace) -> int:
    text = args.message
    if text == "-":
        text = sys.stdin.read().strip()
    if not text:
        sys.stderr.write("Error: empty message\n")
        return 2
    try:
        return asyncio.run(
            _send_proactive(
                text,
                args.chat_id,
                silent=args.silent,
                source=args.source,
                note_path=args.note_path,
            )
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2


def cmd_status(_args: argparse.Namespace) -> int:
    cfg = load_config(require_token=False)
    sessions = SessionStore(cfg.sessions_path).load()
    print(
        json.dumps(
            {
                "version": __version__,
                "config_dir": str(cfg.config_dir),
                "state_dir": str(cfg.state_dir),
                "token_configured": bool(cfg.bot_token),
                "gemini_api_key_configured": bool(cfg.gemini_api_key),
                "gemini_model": cfg.gemini_model,
                "allowed_user_ids": list(cfg.allowed_user_ids),
                "default_runner": cfg.default_runner,
                "lang": cfg.lang,
                "debounce_sec": cfg.debounce_sec,
                "workdir": str(cfg.workdir),
                "sessions": sessions,
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tribbie", description="Ultra-thin, zero-dependency, chat-first Telegram bridge for local AI CLIs.")
    p.add_argument("--version", action="version", version=f"tribbie {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("run", help="Run Telegram long-polling daemon")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("send", help="Send a proactive Telegram message and record it for reply context")
    sp.add_argument("message", help="Message text, or '-' to read from stdin")
    sp.add_argument("--chat-id", type=int, default=None, help="Target chat ID (default: first allowed user)")
    sp.add_argument("--silent", action="store_true", help="Send quietly without notification sound (disable_notification)")
    sp.add_argument("--source", default="", help="Optional origin tag (e.g. cron/backup, heartbeat/agy) saved for reply context")
    sp.add_argument("--note-path", default="", help="Optional associated note path saved for reply context")
    sp.set_defaults(func=cmd_send)

    sp = sub.add_parser("status", help="Show Tribbie config and active CLI session mappings")
    sp.set_defaults(func=cmd_status)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
