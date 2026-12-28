"""Feishu long-connection (WebSocket) client.

Implements the Feishu Open Platform WS callback protocol without lark-oapi.
Reference for protocol behavior: larksuite/oapi-sdk-python ws_client.py (MIT).

Differences from the official SDK:

Connecting
- ``run()`` is awaitable inside the caller's event loop (official: ``start()``
  drives a module-level loop and blocks).
- Only App ID + App Secret: the SDK's other ways to sign in, its custom headers
  and connection host, and card callbacks are not implemented. The endpoint
  request sends ``locale: zh`` but not the SDK's User-Agent.
- Waits between attempts: after a connection that lasted 60 s, jitter(nonce)
  and at least 1 s; otherwise 2, 4, 8 ... s capped at ReconnectInterval, plus up
  to 2 s of jitter. Before those 2 s neither wait passes 300 s, even if the
  server asks for more (official: jitter(nonce) once, then ReconnectInterval, as
  sent, between attempts).
- ReconnectCount is ignored and network errors are retried forever (official:
  gives up after that many tries).
- Too many connections (code 1000040350, from the endpoint or as the
  autherrcode of a 514 handshake) is retried too, so the bot comes back by
  itself once the other clients are gone (official: stops).
- A refused handshake is judged by ``handshake-status`` alone (official also
  wants ``handshake-msg``, and retries when it is missing).
- A watchdog reconnects after 2*PingInterval + 10 s without a frame (official:
  none). PingInterval here is the larger of the current one and the one the ping
  loop is sleeping, so a pong that shortens it does not fire the watchdog before
  the next ping.
- A ping goes out on every connect (official: one ping loop for the client's
  life, so after a reconnect the next ping keeps the old schedule).
- ``ws://`` addresses are refused except for loopback hosts. A URL without
  ``device_id`` or ``service_id`` is accepted (official: needs both).
- The WebSocket never goes through a proxy (``proxy=None``), while the HTTP
  requests use the environment's proxy (httpx's default): behind a network that
  only lets a proxy out, checking the credentials works and connecting does not.
  The official client connects directly too, but passes the parameter only if
  ``websockets.connect`` has it (added in 15); we always pass it, so this package
  declares ``websockets>=15``.
- Own time limits: 15 s to connect, 2 s to close, httpx's 5 s for the endpoint
  request. websockets gets a logger that stays above DEBUG, so the ticket in
  the URL stays out of the logs.

Frames
- Handled one at a time, in order (official: a task per frame).
- A DATA frame needs only ``message_id``: a missing ``sum`` counts as 1, a
  missing ``seq`` as 0, ``trace_id`` is not used, and without ``type`` it is not
  an event, so it is ACKed 200 and not delivered (official: any of them missing
  is an error and nothing is sent back).
- A DATA frame whose type is not ``event`` (``card``, ...) is ACKed 200
  (official: no ACK).
- The ACK of a failed event carries ``biz_rt`` too (official: handled ones
  only), and no ACK carries ``data`` (official: the handler's return value, if
  any). Protobuf fields our codec does not know are not echoed.
- A pong's config replaces only the values it carries, each kept within sane
  bounds (official: takes all four as sent, absent ones become None).
- Fragments expire 30 s after the first one (official: 5 s after the latest) and
  are capped in count, messages in flight and total bytes. A duplicate is
  ignored (official: overwrites); a changed ``sum`` starts the message over
  (official: keeps the first buffer's size). Half-assembled messages are dropped
  on reconnect (official: they survive it).
- ``on_event`` gets the parsed dict (official: raw bytes go to its own
  dispatcher). Payloads are never logged (official: at DEBUG).
- ``last_error`` holds only our own text or an exception type name.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx
import websockets

from .errors import FatalAuthError, FrameError
from .frames import Frame, Header, decode_frame, encode_frame

logger = logging.getLogger(__name__)
# websockets' own logger would print the handshake path (with the connection
# ticket in the query string) at DEBUG; give it a child that never emits
# below INFO of this module's effective level.
_websockets_logger = logging.getLogger(f"{__name__}.websockets")
if _websockets_logger.level == logging.NOTSET:
    _websockets_logger.setLevel(logging.INFO)

__all__ = ["GEN_ENDPOINT_URI", "ClientConfig", "ConnState", "LongConn"]

GEN_ENDPOINT_URI = "/callback/ws/endpoint"
DEFAULT_BASE_URL = "https://open.feishu.cn"

# FrameType / MessageType from ws_enum.py
_METHOD_CONTROL = 0
_METHOD_DATA = 1
_TYPE_EVENT = "event"
_TYPE_PING = "ping"
_TYPE_PONG = "pong"

# Header keys from ws_const.py
H_TYPE = "type"
H_MESSAGE_ID = "message_id"
H_SUM = "sum"
H_SEQ = "seq"
H_TRACE_ID = "trace_id"
H_BIZ_RT = "biz_rt"

# Handshake status codes (ws_const.py; delivered as WS handshake response
# headers by the Feishu gateway, not part of the open API docs).
AUTH_FAILED_STATUS = 514
FORBIDDEN_STATUS = 403
EXCEED_CONN_LIMIT = 1000040350
H_HANDSHAKE_STATUS = "handshake-status"
H_HANDSHAKE_AUTH_ERRCODE = "handshake-autherrcode"

# Shown on the settings page as it is, and quoted by the user documentation.
TOO_MANY_CONNECTIONS = (
    "这个应用的长连接数超过了飞书的上限，会自动重试。"  # noqa: RUF001
    "请停掉其他用同一个 App ID 连接飞书的程序。"
)

# Fragmented DATA budgets (stricter than the official SDK on purpose).
FRAGMENT_TTL_SECONDS = 30.0
MAX_FRAGMENTS = 64
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
MAX_PENDING_MESSAGES = 256

# Endpoint body codes (ws_client.py). Official semantics: 0 OK; 1 and
# 1000040343 retry; everything else is a client (non-retryable) error.
_EP_OK = 0
_EP_RETRYABLE = frozenset({1, 1000040343})
# What real Feishu answered made-up credentials with (measured
# 2026-12-23). The only code known to mean that.
_EP_BAD_CREDENTIALS = 1000040345

# Retry cadence (per the official _reconnect, with our additions).
MIN_RETRY_DELAY = 1.0
MAX_RETRY_DELAY = 300.0
BACKOFF_BASE = 2.0
STABLE_CONNECTION_SECONDS = 60.0

# Close handshake budget: a server that ignores close must not stall stop().
# stop() overall budget STOP_WAIT_S is wall-clock; close gets CLOSE_TIMEOUT,
# the remainder goes to the run task (hard cancel past that).
CLOSE_TIMEOUT = 2.0
STOP_WAIT_S = 2.75


class ConnState:
    IDLE = "idle"
    CONNECTING = "connecting"
    READY = "ready"
    RECONNECTING = "reconnecting"
    FATAL = "fatal"
    STOPPED = "stopped"


@dataclass(frozen=True)
class ClientConfig:
    """Server-pushed reconnection parameters (ClientConfig in the API).

    Fields arriving as null/0/negative/garbage fall back to safe defaults;
    ``from_partial`` keeps unspecified fields from the previous config.
    """

    reconnect_interval: int = 120
    reconnect_nonce: int = 30
    ping_interval: int = 120

    @staticmethod
    def _clamp(raw: Any, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        if value < minimum:
            return default
        return min(value, maximum)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClientConfig:
        return cls(
            reconnect_interval=cls._clamp(data.get("ReconnectInterval"), 120, 1, 3600),
            reconnect_nonce=cls._clamp(data.get("ReconnectNonce"), 30, 0, 3600),
            ping_interval=cls._clamp(data.get("PingInterval"), 120, 1, 3600),
        )

    @classmethod
    def from_partial(cls, data: dict[str, Any], previous: ClientConfig) -> ClientConfig:
        """Merge a pong/push config: only present, sane fields replace."""
        updates: dict[str, int] = {}
        mapping = {
            "ReconnectInterval": "reconnect_interval",
            "ReconnectNonce": "reconnect_nonce",
            "PingInterval": "ping_interval",
        }
        for source_key, field in mapping.items():
            if source_key in data and data[source_key] is not None:
                updates[field] = cls._clamp(data[source_key], getattr(previous, field), 1, 3600)
                if field == "reconnect_nonce":
                    updates[field] = cls._clamp(data[source_key], getattr(previous, field), 0, 3600)
        return replace(previous, **updates) if updates else previous


class Clock(Protocol):
    def time(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def time(self) -> float:
        return asyncio.get_event_loop().time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _Retryable(Exception):
    """Internal: connection attempt failed, retry with backoff."""


class _ServerUnreachable(_Retryable):
    """Feishu could not be reached at all (network level)."""


class _ServerError(_Retryable):
    """Feishu answered but the response signals an error."""


class _HandshakeRejected(_Retryable):
    """The WS handshake was refused (non-403)."""


class RealRandom:
    # Jitter only spreads reconnect storms; no cryptographic need (S311).
    def jitter(self, nonce_seconds: float) -> float:
        return random.random() * nonce_seconds  # noqa: S311


StateCallback = Callable[[str], None]


def _validate_ws_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme == "wss":
        return url
    if parts.scheme == "ws":
        host = parts.hostname or ""
        try:
            addr = ipaddress.ip_address(host)
            if addr.is_loopback:
                return url
        except ValueError:
            if host == "localhost":
                return url
        raise _ServerError("refusing non-loopback ws endpoint")
    raise _ServerError("unsupported websocket scheme")


def _consume_task_exception(task: asyncio.Task[None]) -> None:
    """Retrieve an unobserved background-task exception.

    Called as a done callback for the run() task started by start(): if a
    fatal-auth run ends with an exception and nobody awaits the task, this
    consumes it so the event loop does not log "Task exception was never
    retrieved" at GC time. It re-raises nothing.
    """
    if not task.cancelled():
        task.exception()  # marks the exception as retrieved


def _safe_error_text(exc: Exception) -> str:
    """Our own exception classes carry fixed, sanitized text and are shown
    verbatim; anything foreign contributes only its type name."""
    if isinstance(exc, (_Retryable, FatalAuthError)):
        return str(exc)
    return f"unexpected error ({type(exc).__name__})"


@dataclass
class _PendingFragments:
    parts: list[bytes | None]
    total: int
    received: int
    size: int
    expires: float


class LongConn:
    """One Feishu long connection for one app.

    ``on_event(payload: dict)`` is awaited per event; a clean return ACKs
    200, an exception (or bad JSON) ACKs 500 so Feishu re-delivers.
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        base_url: str = DEFAULT_BASE_URL,
        clock: Clock | None = None,
        rng: RealRandom | None = None,
        on_state: StateCallback | None = None,
        http_client: httpx.AsyncClient | None = None,
        connect_timeout: float = 15.0,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._on_event = on_event
        self._base_url = base_url.rstrip("/")
        self._clock = clock or SystemClock()
        self._rng = rng or RealRandom()
        self._on_state = on_state
        self._http = http_client
        self._owns_http = http_client is None
        self._connect_timeout = connect_timeout

        self.state = ConnState.IDLE
        self.last_error = ""
        self.config = ClientConfig()
        self._ws: Any | None = None
        self._conn_id = ""
        self._service_id = 0
        self._fragments: dict[str, _PendingFragments] = {}
        self._pending_bytes = 0
        self._run_task: asyncio.Task[None] | None = None
        self._running = False
        self._stop_requested = False
        self._ready = asyncio.Event()
        self._failures = 0
        self._connected_since = 0.0
        self._ping_sleep = 0.0  # the interval the ping loop is sleeping now

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def _set_state(self, state: str) -> None:
        self.state = state
        if self._on_state:
            try:
                self._on_state(state)
            except Exception as e:
                logger.warning("on_state callback failed: %s", type(e).__name__)

    async def run(self) -> None:
        """Connect and keep the connection alive until ``stop()``.

        Raises FatalAuthError only when the server rejects the app itself
        (bad credentials, forbidden). Every network error retries forever
        with backoff.
        """
        if self._running:
            raise RuntimeError("LongConn.run() already in progress")
        self._running = True
        self._stop_requested = False
        try:
            while not self._stop_requested:
                try:
                    await self._connect_once()
                except FatalAuthError as e:
                    self.last_error = _safe_error_text(e)
                    self._set_state(ConnState.FATAL)
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # every non-fatal failure is retried
                    self.last_error = _safe_error_text(e)
                    self._failures += 1
                    self._set_state(ConnState.RECONNECTING)
                    await self._wait_before_retry(lived=self._last_lived())
                    continue
                # _connect_once returned: the connection served and ended.
                if self._stop_requested:
                    return
                lived = self._last_lived()
                if lived >= STABLE_CONNECTION_SECONDS:
                    self._failures = 0
                else:
                    self._failures += 1
                self._set_state(ConnState.RECONNECTING)
                await self._wait_before_retry(lived=lived)
        finally:
            self._running = False
            await self._teardown()

    def _last_lived(self) -> float:
        """How long the last connection survived (0 for a failed attempt)."""
        if self._connected_since <= 0:
            return 0.0
        return max(0.0, self._clock.time() - self._connected_since)

    async def _wait_before_retry(self, lived: float) -> None:
        """Wait before the next attempt; returns early when stopped.

        Per the official ``_reconnect`` (ws_client.py:403) with our additions:
        - lived >= STABLE_CONNECTION_SECONDS: the link was healthy, so just
          spread reconnects with jitter(nonce) (min 1s) and reset backoff.
        - failed to connect, or died young: exponential 2,4,8... plus a
          little jitter, capped at reconnect_interval.
        """
        nonce = self.config.reconnect_nonce
        if lived >= STABLE_CONNECTION_SECONDS:
            self._failures = 0
            delay = self._rng.jitter(nonce) if nonce > 0 else 0.0
            delay = max(delay, MIN_RETRY_DELAY)
            delay = min(delay, MAX_RETRY_DELAY)
        else:
            # First failure waits 2s, then 4, 8, ... — _failures was already
            # incremented before this call, so exponent = failures - 1.
            n = max(1, min(self._failures, 17))
            base = BACKOFF_BASE * (2 ** (n - 1))
            delay = min(base, max(self.config.reconnect_interval, MIN_RETRY_DELAY))
            delay = min(delay, MAX_RETRY_DELAY)
            if nonce > 0:
                delay += self._rng.jitter(min(nonce, 2.0))
        deadline = self._clock.time() + delay
        while not self._stop_requested:
            remaining = deadline - self._clock.time()
            if remaining <= 0:
                return
            await self._clock.sleep(min(remaining, 0.1))

    def start(self) -> asyncio.Task[None]:
        """Run ``run()`` as a background task; returns the task handle."""
        task = self._run_task
        if task is not None and not task.done():
            return task
        self._run_task = asyncio.get_running_loop().create_task(self.run())
        # Retrieve the exception when nobody awaits the background task:
        # without this a fatal-auth end prints "Task exception was never
        # retrieved" at GC time. Awaiting run() directly still raises normally.
        self._run_task.add_done_callback(_consume_task_exception)
        return self._run_task

    async def stop(self) -> None:
        """Stop the client; state becomes stopped, no background task survives.

        The whole call is bounded by STOP_WAIT_S (3s) even when the server
        ignores the close handshake: the close gets CLOSE_TIMEOUT (2s) and
        whatever remains goes to the task wait, then a hard cancel.
        """
        deadline = self._clock_time() + STOP_WAIT_S
        self._stop_requested = True
        ws = self._ws
        if ws is not None:
            # Reserve ~0.75s for the run task wake+shutdown: the loop sleeps
            # in 0.1s steps and checks _stop_requested.
            close_budget = max(
                0.1, min(CLOSE_TIMEOUT, deadline - self._clock_time() - 0.75)
            )
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), timeout=close_budget)
        task = self._run_task
        if task is not None and task is not asyncio.current_task():
            if not task.done():
                remaining = max(0.1, deadline - self._clock_time())
                # The run loop wakes from sleep within ~250ms; only cancel if
                # it refuses to finish promptly.
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
                except (asyncio.TimeoutError, FatalAuthError):
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, FatalAuthError):
                        await task
                except asyncio.CancelledError:
                    raise
        self._run_task = None
        await self._teardown()
        self._set_state(ConnState.STOPPED)

    def _clock_time(self) -> float:
        """Monotonic seconds for wall-clock budgets (independent of the
        injectable fake clock: stop() bounds must hold in real time)."""
        return time.monotonic()

    async def wait_ready(self, timeout: float | None = None) -> None:
        await asyncio.wait_for(self._ready.wait(), timeout)

    @property
    def state_detail(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "conn_id": self._conn_id,
            "last_error": self.last_error,
            "ping_interval": self.config.ping_interval,
            "pending_fragments": len(self._fragments),
        }

    # ------------------------------------------------------------------
    # connection
    # ------------------------------------------------------------------

    async def _connect_once(self) -> None:
        self._connected_since = 0.0
        self._set_state(ConnState.CONNECTING)
        url, config = await self._fetch_endpoint()
        if config is not None:
            self.config = config
        url = _validate_ws_url(url)  # raises _ServerError → retried
        try:
            ws = await asyncio.wait_for(
                websockets.connect(
                    url,
                    proxy=None,
                    open_timeout=self._connect_timeout,
                    close_timeout=CLOSE_TIMEOUT,
                    logger=_websockets_logger,
                ),
                timeout=self._connect_timeout,
            )
        except websockets.InvalidStatus as e:
            status = _handshake_status(e)
            if status == FORBIDDEN_STATUS:
                raise FatalAuthError("飞书拒绝了连接(无权访问, 状态 403)") from e
            if (
                status == AUTH_FAILED_STATUS
                and _handshake_number(e, H_HANDSHAKE_AUTH_ERRCODE) == EXCEED_CONN_LIMIT
            ):
                raise _HandshakeRejected(TOO_MANY_CONNECTIONS) from e
            # any other 514 (auth failed) and everything else: retry with a
            # fresh endpoint URL — the old one is spent either way.
            detail = f"(状态 {status})" if status else ""
            raise _HandshakeRejected(f"飞书拒绝了连接{detail}") from e
        except websockets.InvalidHandshake as e:
            # InvalidStatus is handled above; the rest (InvalidMessage,
            # InvalidUpgrade, ...) are also handshake refusals.
            raise _HandshakeRejected(
                f"飞书拒绝了连接({type(e).__name__})"
            ) from e
        except (OSError, asyncio.TimeoutError, httpx.HTTPError) as e:
            raise _ServerUnreachable(f"连不上飞书服务器({type(e).__name__})") from e
        except ValueError as e:
            raise _ServerUnreachable(f"连不上飞书服务器({type(e).__name__})") from e
        except websockets.InvalidURI as e:
            # URL garbage: permanent for this endpoint response; retrying
            # will re-fetch a new URL, so treat as transient.
            raise _ServerError("飞书返回的连接地址无法解析") from e

        self._ws = ws
        self._conn_id = _query_param(url, "device_id") or ""
        service = _query_param(url, "service_id")
        try:
            self._service_id = int(service) if service else 0
        except ValueError:
            self._service_id = 0
        self._fragments.clear()
        self._pending_bytes = 0
        self._connected_since = self._clock.time()
        self.last_error = ""
        self._ready.set()
        self._set_state(ConnState.READY)
        logger.info("longconn ready (conn_id=%s)", self._conn_id)
        await self._serve_connection()

    async def _fetch_endpoint(self) -> tuple[str, ClientConfig | None]:
        if self._http is None:
            self._http = httpx.AsyncClient()
        try:
            response = await self._http.post(
                self._base_url + GEN_ENDPOINT_URI,
                headers={"locale": "zh"},
                json={"AppID": self._app_id, "AppSecret": self._app_secret},
            )
        except httpx.HTTPError as e:
            raise _ServerUnreachable(f"连不上飞书服务器({type(e).__name__})") from e
        if response.status_code != 200:
            # Non-200 is "system busy" per ws_client.py; retried.
            raise _ServerError(f"飞书返回错误(HTTP {response.status_code})")
        try:
            body = response.json()
        except ValueError as e:
            raise _ServerError("飞书返回了无法解析的响应") from e
        code = body.get("code")
        if code == _EP_OK:
            data = body.get("data") or {}
            config = None
            if isinstance(data.get("ClientConfig"), dict):
                config = ClientConfig.from_dict(data["ClientConfig"])
            url = str(data.get("URL") or "")
            if not url:
                raise _ServerError("飞书返回的响应里没有连接地址")
            return url, config
        if code == EXCEED_CONN_LIMIT:
            raise _ServerError(TOO_MANY_CONNECTIONS)
        if isinstance(code, int) and code in _EP_RETRYABLE:
            raise _ServerError(f"飞书暂时繁忙(code {code})")
        # Official behavior: every other code is a client error — do not
        # retry; wrong app secret shows up here and would loop forever. Only
        # for the wrong-credentials code do we say to check them.
        if code == _EP_BAD_CREDENTIALS:
            raise FatalAuthError(f"飞书不接受这个应用(code {code}), 请检查 App ID 和 App Secret")
        detail = code if isinstance(code, int) else "格式不对"
        raise FatalAuthError(f"飞书不接受这个应用的长连接(code {detail})")

    # ------------------------------------------------------------------
    # serving one live connection
    # ------------------------------------------------------------------

    async def _serve_connection(self) -> None:
        """Receive frames until the connection ends. Cancels propagate."""
        assert self._ws is not None
        self._ping_sleep = 0.0  # a dead connection's sleep does not count
        ping_task = asyncio.create_task(self._ping_loop())
        try:
            while True:
                timeout = self._watchdog_timeout()
                try:
                    message = await asyncio.wait_for(self._ws.recv(), timeout=timeout)
                except asyncio.TimeoutError:
                    logger.warning("longconn watchdog fired; reconnecting")
                    return
                if isinstance(message, str):
                    message = message.encode()
                await self._handle_message(message)
        except asyncio.CancelledError:
            raise
        except (websockets.ConnectionClosed, OSError):
            return
        finally:
            self._ready.clear()
            with contextlib.suppress(Exception):
                await self._ws.close()
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ping_task

    def _watchdog_timeout(self) -> float:
        # A pong may have shortened PingInterval while the ping loop still sleeps
        # the longer one, and the server is silent until that ping.
        interval = max(self.config.ping_interval, self._ping_sleep, 1)
        return 2 * interval + 10.0

    async def _ping_loop(self) -> None:
        """Ping as soon as the connection is up, then every PingInterval."""
        while True:
            ws = self._ws
            if ws is None:
                return
            frame = Frame(
                headers=[Header(H_TYPE, _TYPE_PING)],
                service=self._service_id,
                method=_METHOD_CONTROL,
            )
            try:
                await ws.send(encode_frame(frame))
            except (websockets.ConnectionClosed, OSError):
                return
            self._ping_sleep = max(self.config.ping_interval, 1)
            await self._clock.sleep(self._ping_sleep)

    # ------------------------------------------------------------------
    # frame handling — nothing here may raise out of the receive loop
    # ------------------------------------------------------------------

    async def _handle_message(self, data: bytes) -> None:
        try:
            frame = decode_frame(data)
        except FrameError:
            logger.warning("longconn dropping undecodable frame")
            return
        try:
            if frame.method == _METHOD_CONTROL:
                await self._handle_control(frame)
            elif frame.method == _METHOD_DATA:
                await self._handle_data(frame)
        except (websockets.ConnectionClosed, OSError):
            raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                "longconn frame handler failed: %s", type(e).__name__
            )

    async def _handle_control(self, frame: Frame) -> None:
        # Only a pong means something: it may push a new config. A ping from
        # the server gets no answer, as in the official client.
        if frame.header_or(H_TYPE, "") != _TYPE_PONG or not frame.payload:
            return
        try:
            pushed = json.loads(frame.payload)
        except (ValueError, TypeError):
            logger.warning("longconn ignoring malformed pong config")
            return
        if isinstance(pushed, dict):
            self.config = ClientConfig.from_partial(pushed, self.config)

    async def _handle_data(self, frame: Frame) -> None:
        msg_id = frame.header_or(H_MESSAGE_ID, "")
        if not msg_id:
            logger.warning("longconn DATA frame without message_id; dropped")
            return
        type_ = frame.header_or(H_TYPE, "")
        try:
            total = int(frame.header_or(H_SUM, "1") or "1")
            seq = int(frame.header_or(H_SEQ, "0") or "0")
        except ValueError:
            logger.warning("longconn DATA frame with bad sum/seq; dropped")
            return
        payload = frame.payload
        if total > 1:
            payload = self._combine(msg_id, total, seq, payload)
            if payload is None:
                return
        if type_ != _TYPE_EVENT:
            # card etc.: not handled, still ACK 200 to stop retransmission.
            await self._ack(frame, 200)
            return
        try:
            parsed = json.loads(payload)
            if not isinstance(parsed, dict):
                raise ValueError("event payload is not an object")
        except (ValueError, TypeError):
            logger.warning("longconn event payload not json; acking 500")
            await self._ack(frame, 500)
            return
        start = self._clock.time()
        code = 200
        try:
            await self._on_event(parsed)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Only the exception *type* is logged; the payload may contain
            # message content which must never reach the logs.
            logger.warning(
                "longconn on_event handler failed: %s", type(e).__name__
            )
            code = 500
        biz_rt = max(0, int((self._clock.time() - start) * 1000))
        await self._ack(frame, code, biz_rt=biz_rt)

    async def _ack(self, frame: Frame, code: int, biz_rt: int = 0) -> None:
        reply = Frame(
            seq_id=frame.seq_id,
            log_id=frame.log_id,
            service=frame.service,
            method=_METHOD_DATA,
            headers=[Header(h.key, h.value) for h in frame.headers]
            + [Header(H_BIZ_RT, str(biz_rt))],
            # the official client sends back the frame it got with a new
            # payload, so these three go back as they came
            payload_encoding=frame.payload_encoding,
            payload_type=frame.payload_type,
            log_id_new=frame.log_id_new,
            payload=json.dumps({"code": code}).encode(),
        )
        await self._send(reply)

    async def _send(self, frame: Frame) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(encode_frame(frame))
        except (websockets.ConnectionClosed, OSError):
            with contextlib.suppress(Exception):
                await ws.close()

    # ------------------------------------------------------------------
    # fragment reassembly
    # ------------------------------------------------------------------

    def _combine(self, msg_id: str, total: int, seq: int, data: bytes) -> bytes | None:
        now = self._clock.time()
        self._expire_fragments(now)
        if total > MAX_FRAGMENTS:
            logger.warning("longconn fragment count over cap; dropped")
            return None
        pending = self._fragments.get(msg_id)
        if pending is not None and pending.total != total:
            # Disagreement between fragments of one message_id: drop all.
            self._drop_fragments(msg_id)
            pending = None
        if not 0 <= seq < total:
            logger.warning("longconn fragment seq out of range; dropped")
            return None
        if pending is None:
            if len(self._fragments) >= MAX_PENDING_MESSAGES:
                logger.warning("longconn too many pending fragmented messages")
                return None
            if self._pending_bytes + len(data) > MAX_PAYLOAD_BYTES:
                logger.warning("longconn fragment budget exceeded")
                return None
            parts: list[bytes | None] = [None] * total
            parts[seq] = data
            self._fragments[msg_id] = _PendingFragments(
                parts=parts,
                total=total,
                received=1,
                size=len(data),
                expires=now + FRAGMENT_TTL_SECONDS,
            )
            self._pending_bytes += len(data)
            return None
        if pending.parts[seq] is not None:
            return None  # duplicate fragment
        if pending.size + len(data) > MAX_PAYLOAD_BYTES:
            self._drop_fragments(msg_id)
            logger.warning("longconn assembled payload over cap; dropped")
            return None
        if self._pending_bytes + len(data) > MAX_PAYLOAD_BYTES:
            # The total budget across all half-assembled messages applies to
            # appends too, not only to the first fragment.
            self._drop_fragments(msg_id)
            logger.warning("longconn total pending bytes over cap; dropped one message")
            return None
        pending.parts[seq] = data
        pending.received += 1
        pending.size += len(data)
        self._pending_bytes += len(data)
        if pending.received < pending.total:
            return None
        payload = b"".join(part for part in pending.parts if part is not None)
        self._drop_fragments(msg_id)
        return payload

    def _drop_fragments(self, msg_id: str) -> None:
        pending = self._fragments.pop(msg_id, None)
        if pending is not None:
            self._pending_bytes = max(0, self._pending_bytes - pending.size)

    def _expire_fragments(self, now: float) -> None:
        for msg_id in [m for m, p in self._fragments.items() if p.expires < now]:
            self._drop_fragments(msg_id)
            logger.info("longconn expired incomplete fragments for one message")

    async def _teardown(self) -> None:
        ws = self._ws
        self._ws = None
        self._conn_id = ""
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if self._owns_http and self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None
        self._ready.clear()
        self._fragments.clear()
        self._pending_bytes = 0


def _handshake_number(exc: Exception, name: str) -> int | None:
    """One header of a refused handshake as a number; None when it is absent,
    repeated or not a number.

    Only this one name is asked for: making a dict of all the headers fails as
    soon as any of them (two ``Set-Cookie``, say) comes twice.
    """
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        return int(headers.get(name) or "")
    except (LookupError, TypeError, ValueError):  # repeated: MultipleValuesError
        return None


def _handshake_status(exc: Exception) -> int | None:
    return _handshake_number(exc, H_HANDSHAKE_STATUS)


def _query_param(url: str, name: str) -> str:
    values = parse_qs(urlsplit(url).query).get(name, [])
    return values[0] if values else ""
