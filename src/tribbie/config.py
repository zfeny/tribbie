"""Configuration loading for Tribbie (env vars + optional ~/.config/tribbie/env & config.json)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .i18n import normalize_lang


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "tribbie"


def default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "tribbie"


@dataclass(frozen=True)
class TribbieConfig:
    bot_token: str
    allowed_user_ids: tuple[int, ...]
    default_runner: str = "claude"
    lang: str = "en"
    workdir: Path = Path.home()
    debounce_sec: float = 0.0
    short_msg_extra_sec: float = 0.0
    short_msg_max_chars: int = 8
    poll_timeout_sec: int = 20
    cli_timeout_sec: int = 300
    claude_permission_mode: str = "bypassPermissions"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_search: bool = True
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    idle_reset_sec: int = 10 * 3600
    heavy_session_tokens: int = 35_000
    heavy_session_turns: int = 12
    heavy_short_cache_sec: int = 3600
    heavy_long_cache_sec: int = 8 * 3600
    compact_turns: int = 40
    compact_input_tokens: int = 120_000
    handoff_turns: int = 3
    state_dir: Path = default_state_dir()
    config_dir: Path = default_config_dir()

    @property
    def sessions_path(self) -> Path:
        return self.state_dir / "sessions.json"

    @property
    def offset_path(self) -> Path:
        return self.state_dir / "tg_offset.txt"

    @property
    def pending_context_path(self) -> Path:
        return self.state_dir / "pending_context.json"

    @property
    def transcripts_dir(self) -> Path:
        return self.state_dir / "transcripts"

    @property
    def gemini_sessions_dir(self) -> Path:
        return self.state_dir / "gemini_sessions"


def _parse_user_ids(raw: str | list[int] | None) -> tuple[int, ...]:
    if not raw:
        return ()
    if isinstance(raw, list):
        return tuple(int(x) for x in raw)
    return tuple(int(part.strip()) for part in raw.split(",") if part.strip())


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def load_config(config_dir: Path | None = None, state_dir: Path | None = None, require_token: bool = True) -> TribbieConfig:
    cdir = config_dir or Path(os.environ.get("TRIBBIE_CONFIG_DIR") or default_config_dir()).expanduser()
    sdir = state_dir or Path(os.environ.get("TRIBBIE_STATE_DIR") or default_state_dir()).expanduser()

    env_file = _parse_env_file(cdir / "env")

    def _env(key: str) -> str | None:
        return os.environ.get(key) or env_file.get(key)

    file_cfg: dict[str, object] = {}
    cfg_json = cdir / "config.json"
    if cfg_json.is_file():
        loaded = json.loads(cfg_json.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            file_cfg = loaded

    token = (_env("TRIBBIE_TG_BOT_TOKEN") or str(file_cfg.get("bot_token") or "")).strip()
    if require_token and not token:
        raise ValueError("Missing TRIBBIE_TG_BOT_TOKEN (set env var, ~/.config/tribbie/env, or bot_token in config.json).")

    raw_users = _env("TRIBBIE_TG_ALLOWED_USERS") or file_cfg.get("allowed_user_ids")
    allowed = _parse_user_ids(raw_users)  # type: ignore[arg-type]
    if require_token and not allowed:
        raise ValueError("Missing TRIBBIE_TG_ALLOWED_USERS (fail-closed: at least one Telegram user ID is required).")

    default_runner = str(_env("TRIBBIE_RUNNER") or file_cfg.get("default_runner") or "claude").strip()
    lang = normalize_lang(str(_env("TRIBBIE_LANG") or file_cfg.get("lang") or "en"))
    workdir = Path(str(_env("TRIBBIE_WORKDIR") or file_cfg.get("workdir") or Path.home())).expanduser()

    raw_debounce = _env("TRIBBIE_DEBOUNCE_SEC")
    if raw_debounce is None:
        raw_debounce = file_cfg.get("debounce_sec")
    debounce_sec = float(raw_debounce) if raw_debounce is not None else 0.0

    raw_short_extra = file_cfg.get("short_msg_extra_sec")
    short_extra = float(raw_short_extra) if raw_short_extra is not None else 0.0
    raw_short_max = file_cfg.get("short_msg_max_chars")
    short_max = int(raw_short_max) if raw_short_max is not None else 8

    raw_poll_timeout = _env("TRIBBIE_POLL_TIMEOUT_SEC")
    if raw_poll_timeout is None:
        raw_poll_timeout = file_cfg.get("poll_timeout_sec")
    poll_timeout = int(raw_poll_timeout) if raw_poll_timeout is not None else 20

    cli_timeout = int(_env("TRIBBIE_CLI_TIMEOUT_SEC") or file_cfg.get("cli_timeout_sec") or 300)
    perm_mode = str(_env("TRIBBIE_CLAUDE_PERMISSION_MODE") or file_cfg.get("claude_permission_mode") or "bypassPermissions")
    gemini_api_key = str(_env("GEMINI_API_KEY") or _env("TRIBBIE_GEMINI_API_KEY") or file_cfg.get("gemini_api_key") or "").strip()
    gemini_model = str(_env("TRIBBIE_GEMINI_MODEL") or file_cfg.get("gemini_model") or "gemini-3.8-flash").strip()

    raw_search = _env("TRIBBIE_GEMINI_SEARCH")
    if raw_search is not None:
        gemini_search = raw_search.strip().lower() not in ("0", "false", "no", "off")
    else:
        gemini_search = bool(file_cfg.get("gemini_search", True))

    gemini_base_url = str(
        _env("TRIBBIE_GEMINI_BASE_URL") or file_cfg.get("gemini_base_url") or "https://generativelanguage.googleapis.com"
    ).strip().rstrip("/")

    def _int_cfg(env_key: str, json_key: str, default: int) -> int:
        raw = _env(env_key)
        if raw is not None:
            return int(raw)
        raw_json = file_cfg.get(json_key)
        return int(raw_json) if raw_json is not None else default

    idle_reset = _int_cfg("TRIBBIE_IDLE_RESET_SEC", "idle_reset_sec", 10 * 3600)
    heavy_tokens = _int_cfg("TRIBBIE_HEAVY_SESSION_TOKENS", "heavy_session_tokens", 35_000)
    heavy_turns = _int_cfg("TRIBBIE_HEAVY_SESSION_TURNS", "heavy_session_turns", 12)
    heavy_short_cache = _int_cfg("TRIBBIE_HEAVY_SHORT_CACHE_SEC", "heavy_short_cache_sec", 3600)
    heavy_long_cache = _int_cfg("TRIBBIE_HEAVY_LONG_CACHE_SEC", "heavy_long_cache_sec", 8 * 3600)
    compact_turns = _int_cfg("TRIBBIE_COMPACT_TURNS", "compact_turns", 40)
    compact_tokens = _int_cfg("TRIBBIE_COMPACT_INPUT_TOKENS", "compact_input_tokens", 120_000)
    handoff_turns = _int_cfg("TRIBBIE_HANDOFF_TURNS", "handoff_turns", 3)

    return TribbieConfig(
        bot_token=token,
        allowed_user_ids=allowed,
        default_runner=default_runner,
        lang=lang,
        workdir=workdir,
        debounce_sec=debounce_sec,
        short_msg_extra_sec=short_extra,
        short_msg_max_chars=short_max,
        poll_timeout_sec=poll_timeout,
        cli_timeout_sec=cli_timeout,
        claude_permission_mode=perm_mode,
        gemini_api_key=gemini_api_key,
        gemini_model=gemini_model,
        gemini_search=gemini_search,
        gemini_base_url=gemini_base_url,
        idle_reset_sec=idle_reset,
        heavy_session_tokens=heavy_tokens,
        heavy_session_turns=heavy_turns,
        heavy_short_cache_sec=heavy_short_cache,
        heavy_long_cache_sec=heavy_long_cache,
        compact_turns=compact_turns,
        compact_input_tokens=compact_tokens,
        handoff_turns=handoff_turns,
        state_dir=sdir,
        config_dir=cdir,
    )
