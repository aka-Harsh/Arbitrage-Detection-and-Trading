"""A WebSocket client that keeps itself alive.

Venue feeds fail in many ways: clean disconnects, silent stalls where the
socket stays open but no data arrives, forced disconnects after N hours,
handshake rejections and rate-limit bans. ``ResilientWebSocket`` handles all
of them the same way: close, wait with exponential backoff and full jitter,
reconnect and let the connector resubscribe and resync in ``on_open``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import msgspec
import structlog
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from arbiter.core.errors import BookIntegrityError

log = structlog.get_logger(__name__)

Message = str | bytes
OnOpen = Callable[["ResilientWebSocket"], Awaitable[None]]
OnMessage = Callable[[Message, int], Awaitable[None] | None]
OnClose = Callable[[str], Awaitable[None] | None]
UrlFactory = Callable[[], Awaitable[str]]


@dataclass(frozen=True)
class WsSettings:
    ping_interval_s: float | None = 20.0
    """Protocol-level ping. Set ``None`` for venues that use app-level pings."""
    ping_timeout_s: float | None = 20.0
    stall_timeout_s: float = 30.0
    """Reconnect when no message arrives for this long."""
    open_timeout_s: float = 15.0
    base_backoff_s: float = 1.0
    max_backoff_s: float = 60.0
    stable_after_s: float = 60.0
    """A connection that lived this long resets the backoff."""
    max_session_s: float | None = None
    """Reconnect proactively after this long, before the venue forces it."""
    app_ping_interval_s: float | None = None
    app_ping_payload: Any = None
    """Message sent every ``app_ping_interval_s`` for venues that need app-level pings."""
    max_message_bytes: int | None = 16 * 1024 * 1024


@dataclass
class WsStats:
    connects: int = 0
    disconnects: int = 0
    messages: int = 0
    bytes: int = 0
    last_message_ns: int = 0
    last_error: str | None = None
    connected: bool = False
    history: list[str] = field(default_factory=list)


class StallError(Exception):
    pass


class SessionExpiredError(Exception):
    pass


class ResilientWebSocket:
    def __init__(
        self,
        name: str,
        url: str | UrlFactory,
        *,
        on_open: OnOpen,
        on_message: OnMessage,
        on_close: OnClose | None = None,
        settings: WsSettings | None = None,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self.name = name
        self._url = url
        self._on_open = on_open
        self._on_message = on_message
        self._on_close = on_close
        self.settings = settings or WsSettings()
        self._now_ns = now_ns
        self._ws: ClientConnection | None = None
        self._stopping = False
        self.stats = WsStats()

    async def _resolve_url(self) -> str:
        if isinstance(self._url, str):
            return self._url
        return await self._url()

    async def send(self, message: Message | dict[str, Any] | list[Any]) -> None:
        """Send text, bytes, or a dict/list encoded as JSON."""
        if self._ws is None:
            raise ConnectionError(f"{self.name}: not connected")
        if isinstance(message, (dict, list)):
            message = msgspec.json.encode(message).decode()
        await self._ws.send(message)

    async def close(self) -> None:
        self._stopping = True
        if self._ws is not None:
            await self._ws.close()

    def is_stopping(self) -> bool:
        return self._stopping

    def _record(self, text: str) -> None:
        self.stats.history.append(text)
        del self.stats.history[:-20]

    async def run(self) -> None:
        """Connect and read forever, reconnecting on any failure. Cancel to stop."""
        attempt = 0
        while not self.is_stopping():
            started = time.monotonic()
            reason = "closed"
            try:
                url = await self._resolve_url()
                async with connect(
                    url,
                    ping_interval=self.settings.ping_interval_s,
                    ping_timeout=self.settings.ping_timeout_s,
                    open_timeout=self.settings.open_timeout_s,
                    max_size=self.settings.max_message_bytes,
                    close_timeout=5,
                ) as ws:
                    self._ws = ws
                    self.stats.connects += 1
                    self.stats.connected = True
                    self.stats.last_message_ns = self._now_ns()
                    log.info("ws_connected", feed=self.name, attempt=attempt)
                    await self._on_open(self)
                    await self._read_loop(ws, started)
            except asyncio.CancelledError:
                raise
            except InvalidStatus as exc:
                status = exc.response.status_code
                reason = f"handshake rejected with HTTP {status}"
                if status in (418, 429):
                    attempt = max(attempt, 5)
            except StallError:
                reason = f"no data for {self.settings.stall_timeout_s}s"
            except SessionExpiredError:
                reason = "proactive session refresh"
                attempt = -1
            except ConnectionClosed as exc:
                reason = f"connection closed ({exc.rcvd.code if exc.rcvd else 'no close frame'})"
            except BookIntegrityError as exc:
                reason = f"book integrity: {exc}"
            except (OSError, TimeoutError, WebSocketException) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                reason = f"handler error {type(exc).__name__}: {exc}"
                log.exception("ws_handler_error", feed=self.name)
            finally:
                self._ws = None
                if self.stats.connected:
                    self.stats.disconnects += 1
                self.stats.connected = False

            if self.is_stopping():
                break
            self.stats.last_error = reason
            self._record(reason)
            log.warning("ws_disconnected", feed=self.name, reason=reason)
            if self._on_close is not None:
                result = self._on_close(reason)
                if result is not None:
                    await result

            if time.monotonic() - started >= self.settings.stable_after_s:
                attempt = 0
            attempt += 1
            await asyncio.sleep(self._backoff(attempt))

    def _backoff(self, attempt: int) -> float:
        if attempt <= 0:
            return 0.0
        cap = min(self.settings.max_backoff_s, self.settings.base_backoff_s * 2 ** (attempt - 1))
        return random.uniform(0, cap)

    async def _read_loop(self, ws: ClientConnection, started: float) -> None:
        ping_task = None
        if self.settings.app_ping_interval_s and self.settings.app_ping_payload is not None:
            ping_task = asyncio.create_task(self._app_ping_loop())
        try:
            while True:
                if (
                    self.settings.max_session_s is not None
                    and time.monotonic() - started >= self.settings.max_session_s
                ):
                    raise SessionExpiredError()
                try:
                    message = await asyncio.wait_for(ws.recv(), timeout=self.settings.stall_timeout_s)
                except TimeoutError as exc:
                    raise StallError() from exc
                recv_ns = self._now_ns()
                self.stats.messages += 1
                self.stats.bytes += len(message)
                self.stats.last_message_ns = recv_ns
                result = self._on_message(message, recv_ns)
                if result is not None:
                    await result
        finally:
            if ping_task is not None:
                ping_task.cancel()

    async def _app_ping_loop(self) -> None:
        assert self.settings.app_ping_interval_s is not None
        while True:
            await asyncio.sleep(self.settings.app_ping_interval_s)
            try:
                await self.send(self.settings.app_ping_payload)
            except (ConnectionError, ConnectionClosed):
                return
