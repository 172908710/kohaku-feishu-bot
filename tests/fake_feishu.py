"""A reusable fake Feishu server for tests.

Two halves, one port each:
- ``FakeHttp``: a local HTTP server (uvicorn) implementing the REST surface
  used by kohaku_feishu.api — tenant_access_token, bot info, chat info,
  send, reply, upload image, download resource. Scriptable failure modes.
- ``FakeWs``: a local WebSocket server (websockets.asyncio.server) that
  speaks the protobuf frame protocol — pushes events (whole or fragmented,
  in or out of order), collects ACKs, answers pings with pongs, pushes new
  ClientConfig, can drop the connection, and can reject handshakes with
  514/403 plus handshake-* headers.

Everything binds 127.0.0.1 with an OS-assigned port. Never touches the
network. Frame encoding uses google.protobuf, which is a test-only
dependency — mirroring the official SDK's pbbp2_pb2 layout.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import uvicorn
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from websockets.asyncio.server import ServerConnection, serve
from websockets.protocol import State

logger = logging.getLogger(__name__)

APP_ID = "cli_test_app"
APP_SECRET = "test_secret_do_not_log"
TENANT_TOKEN = "t-test-tenant-token"
SECOND_TOKEN = "t-test-tenant-token-2"

# How long a fake server may take to come up. Long on purpose: on a busy machine
# (several test runs at once) ten seconds were not enough. A server that starts
# quickly is not delayed by it.
START_WAIT_S = 60.0

# ---------------------------------------------------------------------------
# protobuf message classes (same layout as pbbp2.proto)
# ---------------------------------------------------------------------------


def _build_pb_classes():
    pool = descriptor_pool.DescriptorPool()
    header_fd = descriptor_pb2.FileDescriptorProto()
    header_fd.name = "header.proto"
    header_fd.package = "pbbp2"
    header_fd.syntax = "proto2"
    msg = header_fd.message_type.add()
    msg.name = "Header"
    for fname, fnum in (("key", 1), ("value", 2)):
        f = msg.field.add()
        f.name = fname
        f.number = fnum
        f.label = 2
        f.type = 9
    pool.Add(header_fd)

    frame_fd = descriptor_pb2.FileDescriptorProto()
    frame_fd.name = "frame.proto"
    frame_fd.package = "pbbp2"
    frame_fd.syntax = "proto2"
    frame_fd.dependency.append("header.proto")
    fmsg = frame_fd.message_type.add()
    fmsg.name = "Frame"
    spec = [
        ("SeqID", 1, 4, 2),
        ("LogID", 2, 4, 2),
        ("service", 3, 5, 2),
        ("method", 4, 5, 2),
        ("headers", 5, 11, 3),
        ("payload_encoding", 6, 9, 1),
        ("payload_type", 7, 9, 1),
        ("payload", 8, 12, 1),
        ("LogIDNew", 9, 9, 1),
    ]
    for fname, fnum, ftype, flabel in spec:
        f = fmsg.field.add()
        f.name = fname
        f.number = fnum
        f.type = ftype
        f.label = flabel
        if ftype == 11:
            f.type_name = ".pbbp2.Header"
    pool.Add(frame_fd)
    header_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("pbbp2.Header"))
    frame_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("pbbp2.Frame"))
    return header_cls, frame_cls


PbHeader, PbFrame = _build_pb_classes()


def build_frame(
    *,
    method: int = 1,
    service: int = 0,
    seq_id: int = 0,
    log_id: int = 0,
    headers: list[tuple[str, str]] | None = None,
    payload: bytes = b"",
) -> bytes:
    """Serialize one control/data frame exactly like the official SDK."""
    frame = PbFrame()
    frame.SeqID = seq_id
    frame.LogID = log_id
    frame.service = service
    frame.method = method
    for key, value in headers or []:
        h = frame.headers.add()
        h.key = key
        h.value = value
    if payload:
        frame.payload = payload
    return frame.SerializeToString()


def parse_frame(data: bytes) -> PbFrame:
    frame = PbFrame()
    frame.ParseFromString(data)
    return frame


def frame_headers(frame: PbFrame) -> dict[str, str]:
    return {h.key: h.value for h in frame.headers}


def event_payload(event: dict[str, Any]) -> bytes:
    return json.dumps(event).encode("utf-8")


# ---------------------------------------------------------------------------
# FakeWs — the long-connection server
# ---------------------------------------------------------------------------


@dataclass
class _WsScript:
    """Server behaviors a test can flip at runtime."""

    handshake_reject: tuple[int, dict[str, str]] | None = None
    # (status, extra headers) e.g. (514, {"handshake-autherrcode": "1000040350"})
    drop_after_handshake: bool = False
    answer_pings: bool = True
    config_on_pong: dict[str, int] | None = None
    # Accept the connection but never answer a close handshake: the client's
    # bounded close_timeout (not the server) ends the connection.
    ignore_close: bool = False


class FakeWs:
    """Feishu long-connection server stub."""

    def __init__(self, *, endpoint_config: dict[str, int] | None = None) -> None:
        self.script = _WsScript()
        self.endpoint_config = endpoint_config or {
            "ReconnectInterval": 1,
            "ReconnectNonce": 1,
            "PingInterval": 60,
        }
        self.acks: list[dict[str, Any]] = []
        self.received_frames: list[PbFrame] = []
        self.connections = 0
        self.handshakes = 0
        self._server: Any | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready_evt = threading.Event()
        self._stop_evt = threading.Event()
        self._ws_urls: list[str] = []
        self._connected_client: ServerConnection | None = None
        self._client_gone = asyncio.Event()
        self._pings_received = 0

    @property
    def ws_url(self) -> str:
        return self._ws_urls[0]

    def ws_url_for(self, device_id: str, service_id: str = "1") -> str:
        base = self.ws_url.replace("ws://", "").rstrip("/")
        return f"ws://{base}/?device_id={device_id}&service_id={service_id}"

    # -- lifecycle ---------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="fake-feishu-ws", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=START_WAIT_S):
            raise RuntimeError("fake ws server did not start")

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except Exception as e:  # pragma: no cover
            logger.warning("fake ws loop ended: %s", type(e).__name__)
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        # The handshake reject hook is consulted for every connection; it is
        # dynamic so tests can flip script.handshake_reject at runtime.
        async def process_request(connection, request):
            self.handshakes += 1
            reject = self.script.handshake_reject
            if reject is None:
                return None
            status, extra = reject
            # 514 is not a standard HTTPStatus, so build the Response by hand
            # (protocol.reject() would raise). 403 can go through respond().
            if 100 <= status < 600 and status not in (514,):
                resp = connection.respond(status, "rejected")
                # Headers supports __setitem__ on this path.
                resp.headers["handshake-status"] = str(status)
                for key, value in extra.items():
                    if key.startswith("handshake-"):
                        resp.headers[key] = value
                return resp
            from websockets.datastructures import Headers
            from websockets.http11 import Response as _R

            body = b"rejected"
            resp = _R(
                status,
                "Rejected",
                # a plain list here is never sent: serializing the response fails
                Headers(
                    [
                        ("Connection", "close"),
                        ("Content-Length", str(len(body))),
                        ("Content-Type", "text/plain; charset=utf-8"),
                        ("handshake-status", str(status)),
                        *[
                            (key, value)
                            for key, value in extra.items()
                            if key.startswith("handshake-")
                        ],
                    ]
                ),
                body,
            )
            return resp

        async def handler(ws: ServerConnection) -> None:
            parts = urlsplit(str(ws.request.path))
            query = parse_qs(parts.query)
            if "no" in query.get("reject", [""]):
                await ws.close(code=1011)
                return
            # the client first: a test on another thread sends once the count grows
            self._connected_client = ws
            self.connections += 1
            self._client_gone = asyncio.Event()
            try:
                if self.script.drop_after_handshake:
                    await ws.close()
                    return
                if self.script.ignore_close:
                    # Never respond to anything (incl. close): park on the
                    # connection's own EOF instead of polling sleeps.
                    await asyncio.Future()
                async for message in ws:
                    if isinstance(message, str):
                        message = message.encode()
                    frame = parse_frame(message)
                    self.received_frames.append(frame)
                    await self._on_frame(ws, frame)
            except Exception:  # noqa: S110 -- test double; swallow client errors
                pass
            finally:
                # A connection that has ended is not "the connected client"
                # (unless a later handler has taken over). Cleared before the
                # event is set: a test on another thread that sees the event
                # must not still read this connection.
                if self._connected_client is ws:
                    self._connected_client = None
                self._client_gone.set()

        # Never log the request path (contains device_id/service_id): pass
        # a child logger raised above DEBUG.
        import logging as _logging

        quiet = _logging.getLogger("tests.fake_feishu.quiet")
        quiet.setLevel(_logging.CRITICAL)
        self._server = await serve(
            handler,
            host="127.0.0.1",
            port=0,
            process_request=process_request,
            logger=quiet,
        )
        port = self._server.sockets[0].getsockname()[1]
        self._ws_urls.append(f"ws://127.0.0.1:{port}/callback/ws")
        self._ready_evt.set()
        await self._stop_evt_wrapper()

    async def _stop_evt_wrapper(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if self._stop_evt.is_set():
                self._server.close()
                await self._server.wait_closed()
                return

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._thread = None

    # -- test-facing actions (call from the pytest loop via run_async) --

    async def send_frame(self, data: bytes) -> None:
        # Wait briefly for the server handler to register the client: the
        # client can be READY (handshake done) a tick before the handler
        # coroutine runs on the server loop. Dropping here lost frames
        # intermittently (send_event right after wait_ready). The same wait
        # covers a reconnect: a connection that has ended or is closing does
        # not count (see _live_client), so the frame waits for the next one.
        deadline = time.monotonic() + 5.0
        client = self._live_client()
        while client is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            client = self._live_client()
        if client is not None:
            await self._on_server_loop(client.send, data)
        else:
            raise RuntimeError("fake ws server has no connected client")

    def _on_server_loop(self, func, *args):
        """Run a coroutine of the fake server's loop from the test loop."""
        loop = self._loop
        assert loop is not None
        return asyncio.wrap_future(asyncio.run_coroutine_threadsafe(func(*args), loop))

    def _live_client(self) -> ServerConnection | None:
        """The registered client, unless its connection is closing or closed.

        The handler forgets a connection when it ends, but a test can be here
        before that: a close is under way, or the handler never ends
        (``ignore_close``). Acting on such a connection is how a second drop
        right after a reconnect "dropped" the dead one again and did nothing,
        and how a send raised ConnectionClosedOK.

        Not covered: the client has just left and the server has not noticed
        yet. A test that needs the client's next connection waits for the
        connection count itself.
        """
        client = self._connected_client
        if client is not None and client.state is not State.OPEN:
            return None
        return client

    async def send_event(
        self,
        event: dict[str, Any],
        *,
        message_id: str = "om_test_1",
        seq: int = 0,
        total: int = 1,
        order: list[int] | None = None,
    ) -> None:
        """Push one event, optionally fragmented (sum>1), in given order."""
        payload = event_payload(event)
        if total <= 1:
            data = build_frame(
                headers=[
                    ("type", "event"),
                    ("message_id", message_id),
                    ("sum", "1"),
                    ("seq", "0"),
                ],
                payload=payload,
            )
            await self.send_frame(data)
            return
        # Split into exactly `total` chunks covering the whole payload.
        step = max(1, -(-len(payload) // total))
        chunks = [payload[i : i + step] for i in range(0, len(payload), step)]
        while len(chunks) < total:
            chunks.append(b"")
        chunks = chunks[:total]
        if b"".join(chunks) != payload:  # pragma: no cover - guard
            chunks[-1] = payload[-step:]
            chunks = chunks[:total]
        for idx in (order or range(total)):
            data = build_frame(
                headers=[
                    ("type", "event"),
                    ("message_id", message_id),
                    ("sum", str(total)),
                    ("seq", str(idx)),
                ],
                payload=chunks[idx],
            )
            await self.send_frame(data)

    async def drop_client(self) -> None:
        # Wait briefly for the handler to register the client (same race as
        # send_frame: the client can be READY a tick before the handler runs
        # on the server loop — reading None here silently dropped the drop).
        # A connection that is closing or closed does not count either: the
        # one to drop is the client's next connection (see _live_client).
        deadline = time.monotonic() + 5.0
        client = self._live_client()
        while client is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
            client = self._live_client()
        if client is None:
            return
        # Close the current client connection hard: a normal ws.close() waits
        # for the client's close echo (up to the library's close_timeout,
        # 10s); under load that stalled tests waiting to observe the drop.
        # A transport-level abort makes the drop immediate and observable.
        try:
            await asyncio.wait_for(self._on_server_loop(client.close), timeout=2.0)
        except (asyncio.TimeoutError, Exception):
            # Hard abort: close the underlying TCP transport.
            with contextlib.suppress(Exception):
                transport = client.transport
                if transport is not None:
                    transport.abort()

    async def wait_client_gone(self, timeout: float = 5.0) -> bool:
        if self._client_gone.is_set():
            return True
        try:
            await asyncio.wait_for(self._client_gone.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def ack_codes(self) -> list[int]:
        out = []
        for frame in self.received_frames:
            if frame.method == 1:
                try:
                    body = json.loads(bytes(frame.payload))
                    if "code" in body:
                        out.append(int(body["code"]))
                except (ValueError, TypeError):
                    pass
        return out

    async def _on_frame(self, ws: ServerConnection, frame: PbFrame) -> None:
        headers = frame_headers(frame)
        mtype = headers.get("type", "")
        if frame.method == 0:  # CONTROL
            if mtype == "ping" and self.script.answer_pings:
                self._pings_received += 1
                pong_payload = b""
                if self.script.config_on_pong is not None:
                    pong_payload = json.dumps(self.script.config_on_pong).encode()
                reply = build_frame(
                    method=0,
                    service=frame.service,
                    headers=[("type", "pong")],
                    payload=pong_payload,
                )
                await ws.send(reply)
            return
        if frame.method == 1 and "message_id" in headers and "code" in (
            _payload_json(frame) or {}
        ):
            self.acks.append({"headers": headers, "payload": _payload_json(frame) or {}})


def _payload_json(frame: PbFrame) -> dict[str, Any] | None:
    try:
        body = json.loads(bytes(frame.payload))
        return body if isinstance(body, dict) else None
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# FakeHttp — the REST API server
# ---------------------------------------------------------------------------


def _no_scope(scope: str) -> JSONResponse:
    return JSONResponse(
        {
            "code": 99991672,
            "msg": f"Access denied. One of the following scopes is required: [{scope}]",
        },
        status_code=400,
    )


@dataclass
class FakeHttpState:
    token_requests: int = 0
    token_calls: list[dict[str, Any]] = field(default_factory=list)
    send_calls: list[dict[str, Any]] = field(default_factory=list)
    reply_calls: list[dict[str, dict[str, Any]]] = field(default_factory=list)
    image_uploads: list[bytes] = field(default_factory=list)
    downloads: list[str] = field(default_factory=list)
    # Bytes served by download_resource per file_key. Unlisted keys get a
    # minimal valid PNG (download_png_bytes).
    resources: dict[str, bytes] = field(default_factory=dict)
    bot_info_calls: int = 0
    activate_status: int = 2  # what bot_info says about the app; 2 is enabled
    bot_info_code: int = 0  # bot_info refuses with this code
    chat_info_calls: int = 0
    chat_scope: bool = True  # im:chat:read
    # contact get-user: which contact permissions the app has, whom it may see
    contact_scopes: set[str] = field(default_factory=set)  # "base", "user_name"
    user_names: dict[str, str] = field(default_factory=dict)
    users_out_of_range: set[str] = field(default_factory=set)
    user_calls: list[str] = field(default_factory=list)
    # Failure scripting: {"token": {"status":..., "code":...}, "send": {...}, ...}
    fail: dict[str, dict[str, Any]] = field(default_factory=dict)
    tokens_issued: int = 0
    # e.g. {"i": 0} → first send returns 230020, then succeed
    send_fail_sequence: list[dict[str, Any]] = field(default_factory=list)


# A minimal 1x1 transparent PNG (valid header/IEND) — the default body for
# download_resource so "is it really an image" checks work without fixtures.
DOWNLOAD_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\x0bIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class FakeHttp:
    """Starlette/uvicorn app bound to 127.0.0.1 with a random port."""

    def __init__(self, *, token_body: dict[str, Any] | None = None) -> None:
        self.state = FakeHttpState()
        self._token_body = token_body
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._port = 0
        self.base_url = ""
        self.app = self._build_app()

    def _build_app(self) -> Starlette:
        async def token_endpoint(request: Request) -> Response:
            self.state.token_requests += 1
            body = await request.json()
            # Never log the request body (contains app_secret).
            self.state.token_calls.append({"keys": sorted(body.keys())})
            fail = self.state.fail.get("token")
            if fail:
                if fail.get("delay"):
                    await asyncio.sleep(fail["delay"])
                return JSONResponse(
                    {"code": fail.get("code", 10015), "msg": fail.get("msg", "app secret invalid")},
                    status_code=fail.get("status", 200),
                )
            if self._token_body is not None:
                return JSONResponse(self._token_body)
            if body.get("app_id") != APP_ID or body.get("app_secret") != APP_SECRET:
                return JSONResponse({"code": 10015, "msg": "app secret invalid"}, status_code=200)
            self.state.tokens_issued += 1
            token = TENANT_TOKEN if self.state.tokens_issued == 1 else SECOND_TOKEN
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": token,
                    "expire": 7200,
                }
            )

        async def bot_info(request: Request) -> Response:
            self.state.bot_info_calls += 1
            if self._auth_rejected(request):
                return self._auth_error()
            if self.state.bot_info_code:
                body = {"code": self.state.bot_info_code, "msg": "server words"}
                return JSONResponse(body, status_code=429)
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "ok",
                    "bot": {
                        "activate_status": self.state.activate_status,
                        "app_name": "TestBot",
                        "open_id": "ou_bot_open_id",
                    },
                }
            )

        async def chat_info(request: Request) -> Response:
            self.state.chat_info_calls += 1
            if self._auth_rejected(request):
                return self._auth_error()
            chat_id = request.path_params["chat_id"]
            if not self.state.chat_scope:
                return _no_scope("im:chat:read")
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "ok",
                    "data": {"name": f"群-{chat_id[-4:]}", "chat_id": chat_id},
                }
            )

        async def get_user(request: Request) -> Response:
            """contact/v3/users/:user_id, as its document describes it."""
            user_id = request.path_params["user_id"]
            self.state.user_calls.append(user_id)
            if self._auth_rejected(request):
                return self._auth_error()
            if "base" not in self.state.contact_scopes:
                return _no_scope("contact:contact.base:readonly")
            if user_id in self.state.users_out_of_range:
                return JSONResponse(
                    {"code": 41050, "msg": "no user authority"}, status_code=400
                )
            user = {"open_id": user_id, "mobile_visible": True, "city": "SECRET-CITY"}
            if "user_name" in self.state.contact_scopes:
                user["name"] = self.state.user_names.get(user_id, "")
            return JSONResponse({"code": 0, "msg": "success", "data": {"user": user}})

        async def send_message(request: Request) -> Response:
            if self._auth_rejected(request):
                return self._auth_error()
            receive_id_type = request.query_params.get("receive_id_type", "open_id")
            body = await request.json()
            self.state.send_calls.append({"receive_id_type": receive_id_type, "body": body})
            if self.state.send_fail_sequence:
                spec = self.state.send_fail_sequence.pop(0)
                if spec.get("code", 0) == 0 and not spec.get("send_ok", False):
                    # A "success" spec still returns the normal success body
                    # so the test can control only the status code.
                    return self._send_success()
                return JSONResponse(
                    {"code": spec.get("code", 0), "msg": spec.get("msg", "ok")},
                    status_code=spec.get("status", 200),
                )
            fail = self.state.fail.get("send")
            if fail:
                return JSONResponse(
                    {"code": fail.get("code", 230020), "msg": fail.get("msg", "rate limited")},
                    status_code=fail.get("status", 200),
                )
            return JSONResponse(
                {
                    "code": 0,
                    "msg": "ok",
                    "data": {"message_id": f"om_sent_{len(self.state.send_calls)}"},
                }
            )

        async def reply_message(request: Request) -> Response:
            if self._auth_rejected(request):
                return self._auth_error()
            message_id = request.path_params["message_id"]
            body = await request.json()
            self.state.reply_calls.append({message_id: body})
            reply_id = f"om_reply_{len(self.state.reply_calls)}"
            return JSONResponse(
                {"code": 0, "msg": "ok", "data": {"message_id": reply_id}}
            )

        async def upload_image(request: Request) -> Response:
            if self._auth_rejected(request):
                return self._auth_error()
            form = await request.form()
            image = form.get("image")
            content: bytes = b""
            if image is not None and hasattr(image, "read"):
                # starlette UploadFile.read is async.
                content = await image.read()
            elif isinstance(image, (bytes, bytearray)):
                content = bytes(image)
            self.state.image_uploads.append(bytes(content))
            image_key = f"img_{len(self.state.image_uploads)}"
            return JSONResponse(
                {"code": 0, "msg": "ok", "data": {"image_key": image_key}}
            )

        async def download_resource(request: Request) -> Response:
            if self._auth_rejected(request):
                return self._auth_error()
            file_key = request.path_params["file_key"]
            self.state.downloads.append(file_key)
            fail = self.state.fail.get("download")
            if fail:
                return JSONResponse(
                    {"code": fail.get("code", 234038), "msg": fail.get("msg", "restricted")},
                    status_code=fail.get("status", 400),
                )
            # Explicit per-key bytes win; else a scripted size; else a tiny PNG.
            if file_key in self.state.resources:
                return Response(content=self.state.resources[file_key], media_type="image/png")
            size = int(self.state.fail.get("download_size", {}).get("bytes", 0))
            if size:
                return Response(content=b"x" * size, media_type="image/png")
            return Response(content=DOWNLOAD_PNG_BYTES, media_type="image/png")

        return Starlette(
            routes=[
                Route(
                    "/open-apis/auth/v3/tenant_access_token/internal",
                    token_endpoint,
                    methods=["POST"],
                ),
                Route("/open-apis/bot/v3/info", bot_info, methods=["GET"]),
                Route("/open-apis/im/v1/chats/{chat_id}", chat_info, methods=["GET"]),
                Route("/open-apis/contact/v3/users/{user_id}", get_user, methods=["GET"]),
                Route("/open-apis/im/v1/messages", send_message, methods=["POST"]),
                Route(
                    "/open-apis/im/v1/messages/{message_id}/reply",
                    reply_message,
                    methods=["POST"],
                ),
                Route("/open-apis/im/v1/images", upload_image, methods=["POST"]),
                Route(
                    "/open-apis/im/v1/messages/{message_id}/resources/{file_key}",
                    download_resource,
                    methods=["GET"],
                ),
            ]
        )

    def _send_success(self) -> JSONResponse:
        return JSONResponse(
            {
                "code": 0,
                "msg": "ok",
                "data": {"message_id": f"om_sent_{len(self.state.send_calls)}"},
            }
        )

    def _auth_rejected(self, request: Request) -> bool:
        auth = request.headers.get("Authorization", "")
        # First-issued token is "valid"; simulate expiry by rejecting the
        # stale one when scripted.
        reject = self.state.fail.get("auth", {})
        if reject and auth == f"Bearer {reject.get('stale_token', TENANT_TOKEN)}":
            return True
        return not auth.startswith("Bearer ")

    def _auth_error(self) -> JSONResponse:
        return JSONResponse(
            {"code": 99991663, "msg": "tenant access token expired"},
            status_code=200,
        )

    def start(self) -> None:
        config = uvicorn.Config(
            self.app, host="127.0.0.1", port=0, log_level="warning", lifespan="off"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, name="fake-feishu-http", daemon=True
        )
        self._thread.start()
        for _ in range(int(START_WAIT_S / 0.05)):
            if self._server.started:
                break
            time.sleep(0.05)
        if not self._server.started:  # pragma: no cover
            raise RuntimeError("fake http server did not start")
        # Find the bound port from the server's sockets via the config.
        for sock in getattr(self._server, "servers", []) or []:
            for s in sock.get_sockets() if hasattr(sock, "get_sockets") else []:
                self._port = s.getsockname()[1]
                break
        if not self._port:
            # uvicorn with port=0: read it off the lifespan server objects
            for server in self._server.servers or []:
                sock = server.sockets[0] if server.sockets else None
                if sock is not None:
                    self._port = sock.getsockname()[1]
                    break
        self.base_url = f"http://127.0.0.1:{self._port}"
        return

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._thread = None
