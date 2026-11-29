"""Zero-dependency Telegram Bot API client using stdlib http.client (IPv4 + TCP keepalive)."""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import ssl
import urllib.parse
from typing import Any

from .tg_html import md_to_tg_html

TG_MAX_CHARS = 4096
_KEEPALIVE_IDLE_SEC = 5
_KEEPALIVE_INTVL_SEC = 3
_KEEPALIVE_CNT = 2


def _connect_ipv4(host: str, port: int, timeout: float) -> socket.socket:
    """Open a TCP socket strictly over IPv4 with kernel TCP keepalive enabled."""
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _KEEPALIVE_IDLE_SEC)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE_INTVL_SEC)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, _KEEPALIVE_CNT)
            return sock
        except OSError as exc:
            last_err = exc
            sock.close()
    assert last_err is not None
    raise last_err


class _IPv4HTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        timeout = float(self.timeout) if self.timeout is not None else 30.0
        self.sock = _connect_ipv4(self.host, self.port, timeout)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        timeout = float(self.timeout) if self.timeout is not None else 30.0
        raw_sock = _connect_ipv4(self.host, self.port, timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def split_telegram_chunks(text: str, limit: int = TG_MAX_CHARS) -> list[str]:
    """Split long text cleanly on paragraph/line boundaries within Telegram's 4096-char limit."""
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= limit:
        return [stripped]

    chunks: list[str] = []
    remaining = stripped
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 3:
            cut = window.rfind("\n")
        if cut < limit // 3:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class TelegramClient:
    def __init__(self, bot_token: str, base_url: str = "https://api.telegram.org"):
        self.bot_token = bot_token
        self.api_root = f"{base_url.rstrip('/')}/bot{bot_token}"
        parsed = urllib.parse.urlsplit(self.api_root)
        self._scheme = parsed.scheme or "https"
        self._host = parsed.hostname or "api.telegram.org"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl.create_default_context() if self._scheme == "https" else None
        self._poll_conn: http.client.HTTPConnection | None = None

    def _new_conn(self, timeout: float) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return _IPv4HTTPSConnection(self._host, self._port, timeout=timeout, context=self._ssl_ctx)
        return _IPv4HTTPConnection(self._host, self._port, timeout=timeout)

    def _close_poll_conn(self) -> None:
        conn = self._poll_conn
        self._poll_conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _post_on_conn(
        self,
        conn: http.client.HTTPConnection,
        method: str,
        payload: dict[str, Any],
        *,
        keep_alive: bool,
    ) -> Any:
        path = f"{self._base_path}/{method}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Connection": "keep-alive" if keep_alive else "close",
        }
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"Telegram API {method} HTTP {resp.status}: {raw}")
        data = json.loads(raw)
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API {method} failed: {data}")
        if resp.will_close:
            conn.close()
        return data.get("result")

    def _post_sync(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> Any:
        conn = self._new_conn(timeout)
        try:
            return self._post_on_conn(conn, method, payload, keep_alive=False)
        finally:
            conn.close()

    def _poll_sync(self, payload: dict[str, Any], timeout: float) -> Any:
        for attempt in range(2):
            conn = self._poll_conn
            if conn is None or conn.sock is None:
                conn = self._new_conn(timeout)
                self._poll_conn = conn
            else:
                conn.timeout = timeout
                conn.sock.settimeout(timeout)
            try:
                return self._post_on_conn(conn, "getUpdates", payload, keep_alive=True)
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest, BrokenPipeError, ConnectionResetError):
                self._close_poll_conn()
                if attempt == 0:
                    continue
                raise
            except Exception:
                self._close_poll_conn()
                raise
        return []

    async def call(self, method: str, payload: dict[str, Any], timeout: float = 35.0) -> Any:
        return await asyncio.to_thread(self._post_sync, method, payload, timeout)

    async def get_updates(self, offset: int | None = None, timeout: int = 20) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = offset
        res = await asyncio.to_thread(self._poll_sync, payload, float(timeout + 3))
        return res if isinstance(res, list) else []

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        try:
            await self.call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10.0)
        except Exception:
            pass

    async def set_my_commands(self, commands: list[dict[str, str]]) -> None:
        await self.call("setMyCommands", {"commands": commands}, timeout=15.0)

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        disable_notification: bool = False,
    ) -> list[int]:
        msg_ids: list[int] = []
        for chunk in split_telegram_chunks(text):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": md_to_tg_html(chunk),
                "parse_mode": "HTML",
            }
            if disable_notification:
                payload["disable_notification"] = True
            try:
                res = await self.call("sendMessage", payload, timeout=15.0)
            except RuntimeError as exc:
                if "can't parse entities" not in str(exc):
                    raise
                fallback: dict[str, Any] = {"chat_id": chat_id, "text": chunk}
                if disable_notification:
                    fallback["disable_notification"] = True
                res = await self.call("sendMessage", fallback, timeout=15.0)
            if isinstance(res, dict) and "message_id" in res:
                msg_ids.append(int(res["message_id"]))
        return msg_ids
