"""Pluggable runners for Tribbie (`agy`, `claude`, `codex`, `dsh`, and direct Gemini API)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .acp_client import AcpError, AgyAcpClient
from .config import TribbieConfig
from .i18n import (
    agy_compact_prefix,
    chat_style_hint,
    gemini_compact_ack,
    gemini_compact_header,
    gemini_compact_prompt,
    t,
)


def load_prompt_overrides(config: TribbieConfig) -> tuple[str | None, str]:
    """Load optional hot-reloaded ~/.config/tribbie/system.md and style.md."""
    sys_path = config.config_dir / "system.md"
    style_path = config.config_dir / "style.md"
    system_prompt = sys_path.read_text(encoding="utf-8").strip() if sys_path.is_file() else ""
    style_prompt = style_path.read_text(encoding="utf-8").strip() if style_path.is_file() else ""
    return (system_prompt or None), (style_prompt or chat_style_hint(config.lang))


@dataclass(frozen=True)
class RunResult:
    ok: bool
    text: str
    session_id: str | None = None
    exit_code: int = 0
    error: str = ""
    input_tokens: int = 0


RunnerFn = Callable[..., Awaitable[RunResult]]


def _build_env() -> dict[str, str]:
    env = os.environ.copy()
    extra: list[str] = []
    nvm = Path.home() / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        def _ver(p: Path) -> tuple[int, ...]:
            nums = re.findall(r"\d+", p.name)
            return tuple(int(x) for x in nums) if nums else (0,)

        for d in sorted(nvm.glob("v*"), key=_ver, reverse=True):
            b = d / "bin"
            if b.is_dir():
                extra.append(str(b))
    extra.append(str(Path.home() / ".local" / "bin"))
    existing = env.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PATH"] = ":".join(extra) + (f":{existing}" if existing else "")
    return env


def _resolve_bin(name: str, env: dict[str, str], preferred: list[Path] | None = None) -> str:
    for p in preferred or []:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    raise FileNotFoundError(f"CLI runner binary not found: {name}")


def build_claude_argv(
    claude_bin: str,
    prompt: str,
    session_id: str | None,
    permission_mode: str,
    system_prompt: str | None = None,
    style_hint: str | None = None,
    *,
    lang: str = "en",
) -> list[str]:
    default_hint = chat_style_hint(lang)
    effective_style = default_hint if style_hint is None else style_hint
    argv = [
        claude_bin,
        "-p",
        "--output-format",
        "json",
        "--permission-mode",
        permission_mode,
    ]
    if system_prompt:
        argv.extend(["--system-prompt", system_prompt])
        if effective_style and effective_style != default_hint:
            argv.extend(["--append-system-prompt", effective_style])
    elif effective_style:
        argv.extend(["--append-system-prompt", effective_style])
    if session_id:
        argv.extend(["--resume", session_id])
    argv.extend(["--", prompt])
    return argv


def parse_claude_json(stdout: str, fallback_session_id: str | None) -> tuple[str, str | None, bool]:
    raw = stdout.strip()
    if not raw:
        return "", fallback_session_id, True
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            text = str(data.get("result") or "").strip()
            sid = str(data.get("session_id") or fallback_session_id or "") or None
            is_err = bool(data.get("is_error"))
            return text, sid, is_err
    except json.JSONDecodeError:
        pass
    return raw, fallback_session_id, False


def build_codex_argv(
    codex_bin: str,
    prompt: str,
    session_id: str | None,
    workdir: Path,
    style_hint: str | None = None,
    *,
    lang: str = "en",
) -> list[str]:
    effective_style = chat_style_hint(lang) if style_hint is None else style_hint
    full_prompt = prompt if session_id else f"{effective_style}\n\n{prompt}"
    if session_id:
        return [
            codex_bin,
            "exec",
            "resume",
            "--json",
            "--skip-git-repo-check",
            session_id,
            full_prompt,
        ]
    return [
        codex_bin,
        "exec",
        "--json",
        "-C",
        str(workdir),
        "--skip-git-repo-check",
        full_prompt,
    ]


def parse_codex_jsonl(stdout: str, fallback_session_id: str | None) -> tuple[str, str | None]:
    sid = fallback_session_id
    messages: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "thread.started" and ev.get("thread_id"):
            sid = str(ev["thread_id"])
        item = ev.get("item")
        if ev.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and item.get("text"):
                messages.append(str(item["text"]).strip())
    return "\n\n".join(m for m in messages if m), sid


async def _exec_cancellable(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
    stdin_text: str | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        input_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        out_b, err_b = await asyncio.wait_for(proc.communicate(input=input_bytes), timeout=timeout_sec)
        return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace")
    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        raise
    except asyncio.TimeoutError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        return 124, "", f"CLI runner timed out after {timeout_sec}s"


async def run_claude(config: TribbieConfig, prompt: str, session_id: str | None) -> RunResult:
    env = _build_env()
    cbin = _resolve_bin("claude", env, preferred=[Path.home() / ".local" / "bin" / "claude"])
    system_prompt, style_hint = load_prompt_overrides(config)
    argv = build_claude_argv(
        cbin,
        prompt,
        session_id,
        config.claude_permission_mode,
        system_prompt,
        style_hint,
        lang=config.lang,
    )
    rc, out, err = await _exec_cancellable(argv, config.workdir, env, config.cli_timeout_sec)
    text, new_sid, is_err = parse_claude_json(out, session_id)
    if rc != 0 or is_err:
        return RunResult(ok=False, text=text, session_id=new_sid, exit_code=rc, error=(err or text or f"exit {rc}").strip())
    return RunResult(ok=True, text=text, session_id=new_sid, exit_code=0)


async def run_codex(config: TribbieConfig, prompt: str, session_id: str | None) -> RunResult:
    env = _build_env()
    cbin = _resolve_bin("codex", env)
    system_prompt, style_hint = load_prompt_overrides(config)
    effective_hint = f"{system_prompt}\n\n{style_hint}".strip() if system_prompt else style_hint
    argv = build_codex_argv(cbin, prompt, session_id, config.workdir, effective_hint, lang=config.lang)
    rc, out, err = await _exec_cancellable(argv, config.workdir, env, config.cli_timeout_sec)
    text, new_sid = parse_codex_jsonl(out, session_id)
    if rc != 0:
        return RunResult(ok=False, text=text, session_id=new_sid, exit_code=rc, error=(err or text or f"exit {rc}").strip())
    return RunResult(ok=True, text=text, session_id=new_sid, exit_code=0)


def _build_dsh_patch_text(cyrene_bin: str | None) -> str:
    lines = [
        "# Auto-generated headless patch overlay for Tribbie DSH runner.",
        "- id: authorization\n  disabled: false\n",
        "- id: deepseek-account\n  disabled: false\n",
        "- id: credentials\n  disabled: false\n",
        "- id: session-log-deepseek\n  config:\n    enabled: false\n",
    ]
    if cyrene_bin:
        lines.append(
            "- insert:\n"
            "    - id: cyrene-mcp\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config:\n"
            "        serverName: cyrene\n"
            "        transport: stdio\n"
            f"        command: {cyrene_bin}\n"
            "        args: ['mcp']\n"
        )
    return "\n".join(lines)


def build_dsh_argv(dsh_bin: str, patch_path: Path, session_id: str | None) -> list[str]:
    argv = [
        dsh_bin,
        "--profile",
        "headless",
        "--patch",
        str(patch_path),
        "--json",
        "--permission-mode",
        "workspace-write",
        "--approval-policy",
        "never",
    ]
    if session_id:
        argv.extend(["--session-id", session_id])
    argv.append("-")
    return argv


def parse_dsh_jsonl(stdout: str, fallback_session_id: str | None) -> tuple[str, str | None, str]:
    sid = fallback_session_id
    final_text = ""
    text_parts: list[str] = []
    err_msg = ""
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        if etype == "session" and ev.get("sessionId"):
            sid = str(ev["sessionId"])
        elif etype == "text" and ev.get("text"):
            text_parts.append(str(ev["text"]).strip())
        elif etype == "final":
            if ev.get("sessionId"):
                sid = str(ev["sessionId"])
            if ev.get("text"):
                final_text = str(ev["text"]).strip()
        elif etype == "error":
            err_msg = str(ev.get("message") or "dsh error").strip()
    return (final_text or "\n\n".join(p for p in text_parts if p)), sid, err_msg


async def run_dsh(config: TribbieConfig, prompt: str, session_id: str | None) -> RunResult:
    env = _build_env()
    env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
    env["DSH_TELEMETRY_MODE"] = "DISABLED"

    dsh_candidates = sorted(
        (Path.home() / ".local" / "share" / "dsh").glob("*/node_modules/.bin/dsh"),
        key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.parent.parent.parent.name)) or (0,),
    )
    preferred = [dsh_candidates[-1]] if dsh_candidates else []
    dsh_bin = _resolve_bin("dsh", env, preferred=preferred)

    # Optional soft integration: auto-detect `cyrene` memory engine if installed.
    cyrene_bin = shutil.which("cyrene", path=env.get("PATH"))
    patch_path = config.state_dir / "dsh-tribbie.patch.yml"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(_build_dsh_patch_text(cyrene_bin), encoding="utf-8")

    stdin_text = prompt
    if not session_id:
        boot_ctx = ""
        if cyrene_bin:
            rc_b, out_b, _ = await _exec_cancellable(
                [cyrene_bin, "inject", "--harness", "dsh", "--event", "boot", "--cwd", str(config.workdir)],
                config.workdir,
                env,
                timeout_sec=10,
            )
            if rc_b == 0 and out_b.strip():
                boot_ctx = out_b.strip()
        system_prompt, style_hint = load_prompt_overrides(config)
        effective_hint = f"{system_prompt}\n\n{style_hint}".strip() if system_prompt else style_hint
        prefix = f"{boot_ctx}\n\n---\n\n{effective_hint}" if boot_ctx else effective_hint
        stdin_text = f"{prefix}\n\n{prompt}"

    argv = build_dsh_argv(dsh_bin, patch_path, session_id)
    rc, out, err = await _exec_cancellable(argv, config.workdir, env, config.cli_timeout_sec, stdin_text=stdin_text + "\n")
    text, new_sid, err_ev = parse_dsh_jsonl(out, session_id)
    if rc != 0 or err_ev:
        return RunResult(ok=False, text=text, session_id=new_sid, exit_code=rc, error=(err_ev or err or text or f"exit {rc}").strip())
    return RunResult(ok=True, text=text, session_id=new_sid, exit_code=0)


def _gemini_post_sync(
    base_url: str,
    model: str,
    api_key: str,
    payload: dict[str, Any],
    timeout: float = 90.0,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/v1beta/models/{model}:generateContent"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini API HTTP {exc.code}: {err_body[:500]}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Gemini API returned non-object JSON")
    return data


def parse_gemini_response(data: dict[str, Any]) -> tuple[str, int]:
    candidates = data.get("candidates")
    parts_text: list[str] = []
    if isinstance(candidates, list) and candidates:
        content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and not part.get("thought") and part.get("text"):
                    parts_text.append(str(part["text"]))
    usage = data.get("usageMetadata")
    in_toks = int(usage.get("promptTokenCount") or 0) if isinstance(usage, dict) else 0
    return "".join(parts_text).strip(), in_toks


def _load_gemini_session(path: Path) -> tuple[str, list[dict[str, Any]]]:
    if not path.is_file():
        return "", []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return "", []
    sys_inst = str(data.get("system_instruction") or "")
    contents = data.get("contents")
    return sys_inst, (list(contents) if isinstance(contents, list) else [])


def _save_gemini_session(path: Path, system_instruction: str, contents: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"system_instruction": system_instruction, "contents": contents}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


async def run_gemini(
    config: TribbieConfig,
    prompt: str,
    session_id: str | None,
    *,
    compact: bool = False,
) -> RunResult:
    if not config.gemini_api_key:
        return RunResult(
            ok=False,
            text="",
            session_id=session_id,
            exit_code=2,
            error=t(config.lang, "gemini_missing_key"),
        )

    env = _build_env()
    # Optional soft integration: auto-detect `cyrene` memory engine if installed.
    cyrene_bin = shutil.which("cyrene", path=env.get("PATH"))
    sid = session_id or str(uuid.uuid4())
    sess_path = config.gemini_sessions_dir / f"{sid}.json"
    sys_inst, contents = _load_gemini_session(sess_path) if session_id else ("", [])

    if not sys_inst:
        boot_ctx = ""
        if cyrene_bin:
            rc_b, out_b, _ = await _exec_cancellable(
                [cyrene_bin, "inject", "--harness", "gemini", "--event", "boot", "--session", sid, "--cwd", str(config.workdir)],
                config.workdir,
                env,
                timeout_sec=10,
            )
            if rc_b == 0 and out_b.strip():
                boot_ctx = out_b.strip()
        system_prompt, style_hint = load_prompt_overrides(config)
        effective_hint = f"{system_prompt}\n\n{style_hint}".strip() if system_prompt else style_hint
        sys_inst = f"{boot_ctx}\n\n---\n\n{effective_hint}".strip() if boot_ctx else effective_hint

    if compact and len(contents) > 4:
        older = contents[:-4]
        recent = contents[-4:]
        summary_req = older + [{"role": "user", "parts": [{"text": gemini_compact_prompt(config.lang)}]}]
        try:
            sum_data = await asyncio.to_thread(
                _gemini_post_sync,
                config.gemini_base_url,
                config.gemini_model,
                config.gemini_api_key,
                {
                    "systemInstruction": {"parts": [{"text": sys_inst}]},
                    "contents": summary_req,
                },
                float(min(config.cli_timeout_sec, 60)),
            )
            summary_text, _ = parse_gemini_response(sum_data)
            if summary_text:
                contents = [
                    {"role": "user", "parts": [{"text": f"{gemini_compact_header(config.lang)}\n{summary_text}"}]},
                    {"role": "model", "parts": [{"text": gemini_compact_ack(config.lang)}]},
                    *recent,
                ]
        except Exception:
            pass

    turn_recall = ""
    if cyrene_bin:
        rc_t, out_t, _ = await _exec_cancellable(
            [
                cyrene_bin,
                "inject",
                "--harness",
                "gemini",
                "--event",
                "turn",
                "--session",
                sid,
                "--cwd",
                str(config.workdir),
                "--query",
                prompt,
            ],
            config.workdir,
            env,
            timeout_sec=10,
        )
        if rc_t == 0 and out_t.strip():
            turn_recall = out_t.strip()

    user_turn_text = f"{turn_recall}\n\n{prompt}" if turn_recall else prompt
    next_contents = contents + [{"role": "user", "parts": [{"text": user_turn_text}]}]
    payload: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": sys_inst}]},
        "contents": next_contents,
    }
    if config.gemini_search:
        payload["tools"] = [{"google_search": {}}]

    try:
        data = await asyncio.to_thread(
            _gemini_post_sync,
            config.gemini_base_url,
            config.gemini_model,
            config.gemini_api_key,
            payload,
            float(min(config.cli_timeout_sec, 120)),
        )
    except Exception as exc:
        return RunResult(ok=False, text="", session_id=sid, exit_code=1, error=str(exc))

    reply_text, in_toks = parse_gemini_response(data)
    if not reply_text:
        return RunResult(ok=False, text="", session_id=sid, exit_code=1, error="Gemini API returned empty text", input_tokens=in_toks)

    next_contents.append({"role": "model", "parts": [{"text": reply_text}]})
    _save_gemini_session(sess_path, sys_inst, next_contents)
    return RunResult(ok=True, text=reply_text, session_id=sid, exit_code=0, input_tokens=in_toks)


_ACP_CLIENTS: dict[tuple[str, str], AgyAcpClient] = {}


def _get_agy_client(config: TribbieConfig) -> AgyAcpClient:
    env = _build_env()
    abin = _resolve_bin("agy", env, preferred=[Path("/usr/local/bin/agy"), Path.home() / ".local/bin/agy"])
    key = (abin, str(config.workdir))
    client = _ACP_CLIENTS.get(key)
    if client is None:
        client = AgyAcpClient(abin, config.workdir, env)
        _ACP_CLIENTS[key] = client
    return client


async def warmup_runner(config: TribbieConfig, runner_name: str) -> None:
    """Warm up persistent local runners (currently `agy acp`) in the background on daemon startup."""
    if runner_name == "agy":
        await _get_agy_client(config).warmup()


async def run_agy(
    config: TribbieConfig,
    prompt: str,
    session_id: str | None,
    *,
    compact: bool = False,
) -> RunResult:
    """Ultra-thin client forwarding raw messages to official `agy acp` (no outer system prompt injection)."""
    client = _get_agy_client(config)

    wire_prompt = f"{agy_compact_prefix(config.lang)}{prompt}" if (session_id and compact) else prompt
    try:
        text, new_sid, in_toks = await client.prompt(
            wire_prompt,
            session_id,
            timeout=float(config.cli_timeout_sec),
        )
        return RunResult(ok=True, text=text, session_id=new_sid, exit_code=0, input_tokens=in_toks)
    except AcpError as exc:
        if exc.code == -32000:
            return RunResult(
                ok=False,
                text="",
                session_id=session_id,
                exit_code=2,
                error=t(config.lang, "agy_unauth"),
            )
        return RunResult(ok=False, text="", session_id=session_id, exit_code=1, error=exc.message)
    except asyncio.TimeoutError:
        return RunResult(
            ok=False,
            text="",
            session_id=session_id,
            exit_code=124,
            error=f"agy acp timed out after {config.cli_timeout_sec}s",
        )


RUNNERS: dict[str, RunnerFn] = {
    "agy": run_agy,
    "gemini": run_gemini,
    "claude": run_claude,
    "codex": run_codex,
    "dsh": run_dsh,
}
