"""Ultra-thin Agent Client Protocol (ACP) stdio client for official `agy acp`.

Follows the thin-client boundary: Tribbie does not wrap `agy acp` in an outer
system prompt or custom agent loop; identity and chat style live in native Antigravity
Rules (`~/.gemini/AGENTS.md`, `<workdir>/AGENTS.md`) and optional external hooks.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from . import __version__


class AcpError(RuntimeError):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AgyAcpClient:
    """Manages a single persistent `agy acp` JSON-RPC 2.0 stdio subprocess."""

    def __init__(
        self,
        agy_bin: str,
        cwd: Path,
        env: dict[str, str],
        *,
        extra_args: tuple[str, ...] = ("--dangerously-skip-permissions",),
    ):
        self.agy_bin = agy_bin
        self.cwd = cwd
        self.env = env
        self.extra_args = extra_args
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._loaded_sessions: set[str] = set()
        self._lock = asyncio.Lock()

    def _is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._loaded_sessions.clear()
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    async def _send(self, obj: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        on_notification: Any | None = None,
    ) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdout is not None
        req_id = self._next_id
        self._next_id += 1

        async def _read_loop() -> dict[str, Any]:
            assert self._proc is not None and self._proc.stdout is not None
            while True:
                raw = await self._proc.stdout.readline()
                if not raw:
                    await self.close()
                    raise AcpError(-1, "agy acp process closed stdout unexpectedly")
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                    if "error" in msg and isinstance(msg["error"], dict):
                        err = msg["error"]
                        raise AcpError(int(err.get("code") or -1), str(err.get("message") or "ACP error"))
                    res = msg.get("result")
                    return res if isinstance(res, dict) else {}
                if "id" in msg and "method" in msg:
                    await self._handle_server_request(msg)
                elif on_notification is not None:
                    on_notification(msg)

        try:
            await self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            return await asyncio.wait_for(_read_loop(), timeout=timeout)
        except OSError as exc:
            await self.close()
            raise AcpError(-1, f"agy acp pipe error: {exc}") from exc

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        """Respond cleanly to server-initiated JSON-RPC requests (e.g. session/request_permission)."""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        if method == "session/request_permission":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            options = params.get("options") if isinstance(params.get("options"), list) else []
            chosen = None
            for opt in options:
                if isinstance(opt, dict) and str(opt.get("kind") or "").startswith("allow"):
                    chosen = opt.get("optionId")
                    break
            if chosen is not None:
                await self._send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "selected", "optionId": chosen}}})
                return
        await self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported client method: {method}"}})

    async def _ensure_started(self) -> None:
        if self._is_alive():
            return
        await self.close()
        self._proc = await asyncio.create_subprocess_exec(
            self.agy_bin,
            "acp",
            *self.extra_args,
            cwd=str(self.cwd),
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        await self._rpc(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "tribbie", "version": __version__},
            },
            timeout=30.0,
        )

    async def warmup(self) -> None:
        """Pre-start the persistent `agy acp` subprocess so the first message has zero cold start."""
        async with self._lock:
            await self._ensure_started()

    async def _authenticate_cached(self) -> None:
        """Attempt non-interactive authenticate using cached oauth-personal credentials."""
        try:
            await self._rpc("authenticate", {"methodId": "oauth-personal"}, timeout=15.0)
        except AcpError as exc:
            raise AcpError(-32000, exc.message) from exc

    async def prompt(
        self,
        text: str,
        session_id: str | None,
        *,
        timeout: float = 300.0,
    ) -> tuple[str, str, int]:
        """Send one raw prompt turn over ACP and return `(reply_text, session_id, input_tokens)`."""
        async with self._lock:
            await self._ensure_started()
            sid = session_id

            if sid and sid not in self._loaded_sessions:
                try:
                    await self._rpc(
                        "session/resume",
                        {"sessionId": sid, "cwd": str(self.cwd), "mcpServers": []},
                        timeout=30.0,
                    )
                    self._loaded_sessions.add(sid)
                except AcpError as exc:
                    if exc.code == -32000:
                        await self._authenticate_cached()
                        try:
                            await self._rpc(
                                "session/resume",
                                {"sessionId": sid, "cwd": str(self.cwd), "mcpServers": []},
                                timeout=30.0,
                            )
                            self._loaded_sessions.add(sid)
                        except AcpError as exc2:
                            if exc2.code == -32000:
                                raise
                            sid = None
                    else:
                        sid = None

            if not sid:
                try:
                    created = await self._rpc(
                        "session/new",
                        {"cwd": str(self.cwd), "mcpServers": []},
                        timeout=30.0,
                    )
                except AcpError as exc:
                    if exc.code != -32000:
                        raise
                    await self._authenticate_cached()
                    created = await self._rpc(
                        "session/new",
                        {"cwd": str(self.cwd), "mcpServers": []},
                        timeout=30.0,
                    )
                sid = str(created.get("sessionId") or "")
                if not sid:
                    raise AcpError(-1, "agy acp session/new did not return sessionId")
                self._loaded_sessions.add(sid)

            chunks: list[str] = []
            usage_tokens = 0

            def _on_notif(msg: dict[str, Any]) -> None:
                nonlocal usage_tokens
                if msg.get("method") != "session/update":
                    return
                params = msg.get("params")
                if not isinstance(params, dict):
                    return
                upd = params.get("update")
                if not isinstance(upd, dict):
                    return
                kind = str(upd.get("sessionUpdate") or "")
                if kind == "agent_message_chunk":
                    content = upd.get("content")
                    if isinstance(content, dict) and content.get("type") == "text" and content.get("text"):
                        chunks.append(str(content["text"]))
                elif kind == "usage_update":
                    used = upd.get("used") or upd.get("inputTokens") or 0
                    if isinstance(used, (int, float)) and used > 0:
                        usage_tokens = int(used)

            try:
                res = await self._rpc(
                    "session/prompt",
                    {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                    timeout=timeout,
                    on_notification=_on_notif,
                )
            except asyncio.CancelledError:
                if self._is_alive():
                    try:
                        await self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
                    except Exception:
                        pass
                await self.close()
                raise
            except (asyncio.TimeoutError, AcpError) as exc:
                if isinstance(exc, asyncio.TimeoutError):
                    await self.close()
                raise

            usage = res.get("usage")
            if isinstance(usage, dict):
                in_toks = usage.get("inputTokens") or usage.get("input_tokens") or usage.get("totalTokens") or 0
                if isinstance(in_toks, (int, float)) and in_toks > 0:
                    usage_tokens = int(in_toks)

            return "".join(chunks).strip(), sid, usage_tokens
