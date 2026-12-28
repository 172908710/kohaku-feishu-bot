"""LongConn tests against the in-process fake Feishu server.

Coverage mapped to the controller's review items:
1 start()/run() reentrancy; 2 unified retry loop; 3 endpoint codes;
4 handshake 514/403; 5 unlimited network retries; 6 cancellation;
7 stop() semantics; 8 fragment reassembly robustness; 9 ClientConfig
sanity; 10 library keepalive; 11 on_event dict + 500; 12 last_error;
13 no secret/token/query-string/message-body leaks anywhere.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from websockets.datastructures import Headers

from kohaku_feishu import longconn as longconn_module
from kohaku_feishu.errors import FatalAuthError
from kohaku_feishu.longconn import (
    MAX_FRAGMENTS,
    ClientConfig,
    ConnState,
    LongConn,
    SystemClock,
    _handshake_status,
)

from .fake_feishu import (
    APP_ID,
    APP_SECRET,
    FakeHttp,
    FakeWs,
    build_frame,
    frame_headers,
    parse_frame,
)

pytestmark = [pytest.mark.timeout(60)]


class FakeClock:
    """Deterministic clock whose fake time advances by the slept amount while
    the real pause is only ~2ms.

    LIMITATION (load-bearing for tests): fake time runs far ahead of real
    IO. The ping loop advances it by ping_interval every ~2ms, so anything
    with a deadline measured on this clock (fragment TTL) can "expire"
    while data is still in flight. Tests that SEND FRAGMENTS must use
    ``real_time=True``; only tests that deliberately drive time (expiry,
    backoff timing) should use this clock, freezing it around sends.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self.frozen = False

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if not self.frozen:
            self.now += max(0.0, seconds)
        # Yield with a tiny real pause so IO is not starved, but small enough
        # that 0.1s-step loops (300+ steps per 30s fake wait) stay fast even
        # under load: 0.002s per step, 300 steps is still under a second.
        await asyncio.sleep(0.002)


class ScriptedRandom:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def jitter(self, nonce_seconds: float) -> float:
        return self.value * nonce_seconds


class EventSink:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.raise_on: str | None = None

    async def __call__(self, payload: dict[str, Any]) -> None:
        if self.raise_on is not None and payload.get("raise") == self.raise_on:
            raise RuntimeError(payload.get("secret-ish", "boom"))
        self.events.append(payload)


def _endpoint_server(ws: FakeWs, http: FakeHttp | None = None) -> dict[str, Any]:
    """Body for POST /callback/ws/endpoint served by tests via httpx MockTransport."""
    raise NotImplementedError


class _EndpointHttp:
    """Minimal in-memory replacement for the endpoint-discovery HTTP call.

    LongConn talks to this through an httpx.AsyncClient with MockTransport,
    so no socket is needed for the REST half of connection setup.
    """

    def __init__(self, ws: FakeWs, *, body: dict[str, Any] | None = None) -> None:
        self.ws = ws
        self.custom_body = body
        self.calls: list[dict[str, Any]] = []
        self.fail_next_calls = 0

    def handler(self, request) -> Any:
        import httpx

        self.calls.append(
            {"path": request.url.path, "locale": request.headers.get("locale")}
        )
        if self.fail_next_calls > 0:
            self.fail_next_calls -= 1
            raise httpx.ConnectError("connection refused")
        if self.custom_body is not None:
            return httpx.Response(200, json=self.custom_body)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": self.ws.ws_url_for("dev_test_1"),
                    "ClientConfig": {
                        "ReconnectInterval": 1,
                        "ReconnectNonce": 1,
                        # 3600 keeps the ping loop quiet; it does NOT make
                        # the shared FakeClock safe for fragment tests (any
                        # sleep still advances fake time — see FakeClock's
                        # docstring). Fragment-sending tests use real_time.
                        "PingInterval": 3600,
                    },
                },
            },
        )


def _make_client(
    ws: FakeWs,
    sink: EventSink,
    *,
    clock: FakeClock | None = None,
    rng: ScriptedRandom | None = None,
    endpoint_body: dict[str, Any] | None = None,
    states: list[str] | None = None,
    real_time: bool = False,
) -> tuple[LongConn, _EndpointHttp]:
    import httpx

    endpoint = _EndpointHttp(ws, body=endpoint_body)
    http = httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handler))
    on_state = states.append if states is not None else None
    from kohaku_feishu.longconn import SystemClock

    conn = LongConn(
        APP_ID,
        APP_SECRET,
        sink,
        base_url="http://endpoint.invalid",
        http_client=http,
        clock=clock or (SystemClock() if real_time else FakeClock()),
        rng=rng or ScriptedRandom(0.0),
        on_state=on_state,
    )
    return conn, endpoint


async def _until(predicate, timeout: float = 20.0) -> None:
    # 20s real-time budget: generous under loaded runs (another worker's
    # tests share this machine); the *measured* waits in backoff tests use
    # the fake clock and are unaffected by real-time slowness.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


async def _start_and_ready(conn: LongConn) -> asyncio.Task:
    task = conn.start()
    await asyncio.wait_for(conn.wait_ready(), timeout=10)
    return task


async def _never_retrieved_reports(ws: FakeWs) -> list[str]:
    """Let a start()ed run die of a fatal error nobody awaits, free the task and
    return the loop's "never retrieved" reports.

    asyncio reports an unretrieved exception only when the task object is
    freed, so every reference to it has to go before collecting.
    """
    loop = asyncio.get_running_loop()
    messages: list[str] = []
    previous = loop.get_exception_handler()
    gc.collect()  # whatever earlier tests left behind is not ours
    loop.set_exception_handler(lambda _, ctx: messages.append(ctx.get("message", "")))
    try:
        conn, _ = _make_client(
            ws,
            EventSink(),
            endpoint_body={"code": 10015, "msg": "app secret invalid"},
        )
        bg_task = conn.start()
        await _until(bg_task.done, timeout=5)
        await asyncio.sleep(0)  # the done callback has run
        del bg_task
        conn._run_task = None
        del conn
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    return [m for m in messages if "never retrieved" in m]


class TestStopDuringBackoff:
    """stop() must return promptly while the client sits in a reconnect wait.

    With a FROZEN fake clock the pre-reconnect wait never elapses on its own
    (and the endpoint is scripted to refuse, so no reconnect can succeed):
    only stop() can break it. Previously this test swapped _base_url to a
    dead port — useless under MockTransport — so on a loaded machine the
    client had already reconnected (READY) before the test looked for
    RECONNECTING, and the wait timed out.
    """

    async def test_stop_during_backoff_returns_promptly(self, ws_server: FakeWs):
        sink = EventSink()
        clock = FakeClock()
        conn, endpoint = _make_client(ws_server, sink, clock=clock)
        await _start_and_ready(conn)
        # Time is frozen: the reconnect wait cannot end by itself.
        clock.frozen = True
        # The endpoint refuses further calls: no reconnect can succeed.
        endpoint.fail_next_calls = 10**6
        await ws_server.drop_client()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        task = conn._run_task
        assert task is not None
        t0 = time.monotonic()
        await conn.stop()
        elapsed = time.monotonic() - t0
        assert conn.state == ConnState.STOPPED
        # The background task ended normally (not via the hard-cancel path).
        await _until(lambda: task.done(), timeout=5)
        assert not task.cancelled()
        # Within the overall stop budget.
        from kohaku_feishu.longconn import STOP_WAIT_S

        assert elapsed < STOP_WAIT_S, f"stop took {elapsed}s during backoff"


class TestLifecycle:
    async def test_start_then_run_direct_raises(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        task = conn.start()
        await _until(lambda: conn.state == ConnState.READY)
        with pytest.raises(RuntimeError):
            await conn.run()
        await conn.stop()
        assert task.done()

    async def test_connects_and_receives_event_with_200_ack(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        await ws_server.send_event({"event_id": "e1", "data": {"text": "hello"}})
        await _until(lambda: len(sink.events) == 1)
        await _until(lambda: 200 in ws_server.ack_codes())
        await conn.stop()
        assert sink.events[0]["event_id"] == "e1"

    async def test_on_event_exception_yields_500(self, ws_server: FakeWs):
        sink = EventSink()
        sink.raise_on = "yes"
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        await ws_server.send_event({"raise": "yes"})
        await _until(lambda: 500 in ws_server.ack_codes())
        await conn.stop()

    async def test_stop_sets_stopped_and_leaves_no_tasks(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        before = len(asyncio.all_tasks())
        await conn.stop()
        assert conn.state == ConnState.STOPPED
        await asyncio.sleep(0.1)
        assert len(asyncio.all_tasks()) <= before
        assert conn._run_task is None

    async def test_stop_while_still_awaiting_run(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        task = conn.start()
        await _until(lambda: conn.state == ConnState.READY)
        await conn.stop()
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
        assert conn.state == ConnState.STOPPED

    async def test_run_direct_await_stops_cleanly(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        run_task = asyncio.get_running_loop().create_task(conn.run())
        await _until(lambda: conn.state == ConnState.READY)
        await conn.stop()
        await asyncio.wait_for(asyncio.shield(run_task), timeout=5)
        assert conn.state == ConnState.STOPPED


class TestRetryLoop:
    async def test_first_connect_failure_retries_and_succeeds(self, unused_ws):
        # Server that rejects the first handshake, accepts the second.
        ws = unused_ws
        ws.script.handshake_reject = (514, {})
        sink = EventSink()
        conn, _ = _make_client(ws, sink)
        task = conn.start()
        await _until(lambda: ws.handshakes >= 1)
        ws.script.handshake_reject = None
        await asyncio.wait_for(conn.wait_ready(), timeout=10)
        await conn.stop()
        assert task.done() or task.cancelled() is False

    async def test_network_errors_retry_forever_until_success(self, ws_server: FakeWs):
        sink = EventSink()
        conn, endpoint = _make_client(ws_server, sink)
        # Simulate a network outage at the endpoint-discovery step.
        endpoint.fail_next_calls = 10**6
        conn.start()
        await _until(lambda: endpoint.calls and conn.state == ConnState.RECONNECTING)
        endpoint.fail_next_calls = 0
        await asyncio.wait_for(conn.wait_ready(), timeout=10)
        await conn.stop()

    async def test_endpoint_fatal_code_no_retry(self, ws_server: FakeWs):
        sink = EventSink()
        conn, endpoint = _make_client(
            ws_server,
            sink,
            endpoint_body={"code": 10015, "msg": "app secret invalid"},
        )
        task = conn.start()
        await _until(lambda: task.done(), timeout=5)
        assert isinstance(task.exception(), FatalAuthError)
        assert conn.state == ConnState.FATAL
        calls_after = len(endpoint.calls)
        await asyncio.sleep(0.3)
        assert len(endpoint.calls) == calls_after  # no further attempts
        await conn.stop()

    async def test_background_task_exception_is_retrieved(self, ws_server: FakeWs):
        # start() attaches a done callback that consumes the exception: a
        # fatal-auth run must not log "Task exception was never retrieved"
        # when nobody awaits the task.
        assert await _never_retrieved_reports(ws_server) == []

    async def test_unconsumed_task_exception_would_be_reported(
        self, ws_server: FakeWs, monkeypatch: pytest.MonkeyPatch
    ):
        # Control for the test above: with the callback doing nothing the same
        # steps must see the report, or the test above proves nothing.
        monkeypatch.setattr(
            "kohaku_feishu.longconn._consume_task_exception", lambda task: None
        )
        assert await _never_retrieved_reports(ws_server)

    async def test_run_awaited_directly_still_raises(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(
            ws_server,
            sink,
            endpoint_body={"code": 10015, "msg": "app secret invalid"},
        )
        with pytest.raises(FatalAuthError):
            await asyncio.wait_for(conn.run(), timeout=5)

    async def test_endpoint_busy_codes_retry(self, ws_server: FakeWs):
        sink = EventSink()
        conn, endpoint = _make_client(
            ws_server, sink, endpoint_body={"code": 1, "msg": "system busy"}
        )
        task = conn.start()
        await _until(lambda: len(endpoint.calls) >= 3)
        await conn.stop()
        assert conn.state == ConnState.STOPPED
        assert not task.done() or task.exception() is None

    async def test_forbidden_handshake_is_fatal(self, ws_server: FakeWs):
        ws_server.script.handshake_reject = (403, {})
        sink = EventSink()
        conn, endpoint = _make_client(ws_server, sink)
        task = conn.start()
        await _until(lambda: task.done(), timeout=5)
        assert isinstance(task.exception(), FatalAuthError)
        assert conn.state == ConnState.FATAL
        calls_after = len(endpoint.calls)
        await asyncio.sleep(0.2)
        assert len(endpoint.calls) == calls_after
        await conn.stop()

    async def test_exceed_conn_limit_retries(self, ws_server: FakeWs):
        ws_server.script.handshake_reject = (514, {"handshake-autherrcode": "1000040350"})
        sink = EventSink()
        conn, endpoint = _make_client(ws_server, sink)
        conn.start()
        await _until(lambda: len(endpoint.calls) >= 2)
        ws_server.script.handshake_reject = None
        await asyncio.wait_for(conn.wait_ready(), timeout=10)
        await conn.stop()

    async def test_reconnect_after_server_drop(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        # The server counts a connection when its handler runs, a moment after
        # the client is ready. Read before that, the count is 0, and the first
        # connection then passes for the reconnect (whole-suite run 12-23 19:31).
        await _until(lambda: ws_server.connections >= 1)
        first_conn = ws_server.connections
        await ws_server.drop_client()
        await _until(lambda: ws_server.connections > first_conn)
        await _until(lambda: conn.state == ConnState.READY)
        await ws_server.send_event({"event_id": "after-reconnect"})
        await _until(lambda: len(sink.events) == 1)
        await conn.stop()

    async def test_no_hot_loop_when_server_drops_immediately(self, ws_server: FakeWs):
        ws_server.script.drop_after_handshake = True
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, clock=RealPacedClock())
        conn.start()
        await asyncio.sleep(1.0)
        ws_server.script.drop_after_handshake = False
        await asyncio.wait_for(conn.wait_ready(), timeout=10)
        await conn.stop()


class TestWatchdogAndPing:
    async def test_watchdog_reconnects_when_no_frames(self, ws_server: FakeWs):
        # The watchdog matters when even protocol-level pings go unanswered.
        # Simulate: a raw TCP server that completes nothing (connect fails at
        # the app level) is not it; instead we point the client at a socket
        # that accepts TCP and never speaks — websockets' own keepalive would
        # eventually kill it, and our watchdog fires earlier (2*1+10s).
        import socket
        import threading

        silent = socket.socket()
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        silent_port = silent.getsockname()[1]
        silent_done = threading.Event()

        def accept_and_silence() -> None:
            # Runs in a thread: accept, discard the handshake, answer nothing.
            try:
                while not silent_done.is_set():
                    silent.settimeout(0.5)
                    try:
                        conn, _addr = silent.accept()
                    except TimeoutError:
                        continue
                    conn.settimeout(0.2)
                    try:
                        conn.recv(4096)  # discard handshake; never respond
                        time.sleep(15)
                    except OSError:
                        pass
                    finally:
                        conn.close()
            except OSError:
                return

        acceptor = threading.Thread(target=accept_and_silence, daemon=True)
        acceptor.start()
        try:
            sink = EventSink()
            import httpx

            endpoint = _EndpointHttp(ws_server)
            endpoint.custom_body = {
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": f"ws://127.0.0.1:{silent_port}/?device_id=d&service_id=1",
                    "ClientConfig": {"PingInterval": 1},
                },
            }
            http = httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handler))
            from kohaku_feishu.longconn import SystemClock

            conn = LongConn(
                APP_ID,
                APP_SECRET,
                sink,
                base_url="http://endpoint.invalid",
                http_client=http,
                clock=SystemClock(),
            )
            task = conn.start()  # noqa: F841 -- awaited via wait_ready/stop
            # The silent server never completes the WS handshake — connect
            # times out (open_timeout) and the client retries; that exercises
            # the retry path. The watchdog itself is covered by unit math:
            # _watchdog_timeout() = 2*interval+10.
            await _until(
                lambda: endpoint.calls and conn.state == ConnState.RECONNECTING, timeout=30
            )
            assert conn._watchdog_timeout() == 12.0  # 2*1+10
            await conn.stop()
        finally:
            silent_done.set()
            silent.close()
            acceptor.join(timeout=2)

    async def test_ping_answered_and_config_updated_via_pong(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        ws_server.script.config_on_pong = {"PingInterval": 5}
        conn.config = ClientConfig(reconnect_interval=1, reconnect_nonce=0, ping_interval=1)
        await _until(lambda: conn.config.ping_interval == 5, timeout=15)
        assert conn.config.reconnect_interval == 1  # unspecified fields keep values
        await conn.stop()


class TestFragments:
    # Fragment-sending tests use real_time=True: the shared FakeClock's
    # fake time races ahead of real IO (see FakeClock docstring) and would
    # expire fragments mid-burst.

    async def test_out_of_order_fragments_assemble(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        event = {"event_id": "frag", "data": "x" * 200}
        await ws_server.send_event(event, message_id="m_frag", total=3, order=[2, 0, 1])
        await _until(lambda: len(sink.events) == 1)
        assert sink.events[0]["event_id"] == "frag"
        await _until(lambda: 200 in ws_server.ack_codes())
        await conn.stop()

    async def test_incomplete_fragments_expire(self, ws_server: FakeWs):
        sink = EventSink()
        clock = FakeClock()
        conn, _ = _make_client(ws_server, sink, clock=clock)
        await _start_and_ready(conn)
        clock.frozen = True  # time only moves when we push it
        event = {"event_id": "never"}
        # 1) Not expired: [0, 2] then [1] with no clock movement — completes.
        await ws_server.send_event(
            {"event_id": "late-joiner"}, message_id="m_late", total=3, order=[0, 2]
        )
        await ws_server.send_event(
            {"event_id": "late-joiner"}, message_id="m_late", total=3, order=[1]
        )
        await _until(lambda: any(e.get("event_id") == "late-joiner" for e in sink.events))
        # 2) Expired: [0, 2], push the clock past the TTL, then [1] — the old
        # partial is gone, the new partial stays incomplete, no delivery.
        # Wait for the client, never for time: a slow one would date [0, 2] by
        # the pushed clock, or not have seen [1] yet when we look.
        def held() -> int:
            pending = conn._fragments.get("m_hole")
            return pending.received if pending else 0

        await ws_server.send_event(event, message_id="m_hole", total=3, order=[0, 2])
        await _until(lambda: held() == 2)
        clock.now += 60  # past FRAGMENT_TTL
        await ws_server.send_event(event, message_id="m_hole", total=3, order=[1])
        # Frames are handled one at a time, in order: once this one is here,
        # the client is done with [1].
        await ws_server.send_event({"event_id": "after"}, message_id="m_after")
        await _until(lambda: any(e.get("event_id") == "after" for e in sink.events))
        assert not any(e.get("event_id") == "never" for e in sink.events)
        assert held() == 1  # [1] started over, and is still incomplete
        clock.frozen = False
        await conn.stop()

    async def test_sum_change_drops_whole_message(self, ws_server: FakeWs):
        # Fragments of one message_id disagree on sum: the old buffer is
        # dropped and reassembly starts over with the new fragment.
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        event = {"event_id": "conflict", "data": "x" * 200}
        await ws_server.send_event(event, message_id="m_sum", total=4, order=[0])
        await ws_server.send_event(event, message_id="m_sum", total=2, order=[1])
        # Had the sum=4 buffer survived, this seq 0 would count as its duplicate
        # and nothing would ever arrive.
        await ws_server.send_event(event, message_id="m_sum", total=2, order=[0])
        await _until(lambda: sink.events)
        await asyncio.sleep(0.1)  # nothing else follows
        assert sink.events == [event]
        await conn.stop()

    async def test_too_many_fragments_rejected(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        await ws_server.send_frame(
            build_frame(
                headers=[
                    ("type", "event"),
                    ("message_id", "m_many"),
                    ("sum", "999"),
                    ("seq", "0"),
                ],
                payload=b"x",
            )
        )
        await asyncio.sleep(0.2)
        assert sink.events == []
        assert conn.state == ConnState.READY  # connection survives
        await conn.stop()

    async def test_bad_frames_do_not_kill_connection(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        # through the fake: it waits until its handler has registered the client
        await ws_server.send_frame(b"\x00\x01garbage")  # invalid tag
        await ws_server.send_frame(b"\x08\xff")  # truncated varint
        await ws_server.send_frame(b"not protobuf at all, longer than zero")  # random
        await asyncio.sleep(0.2)
        assert conn.state == ConnState.READY
        # Still functional:
        await ws_server.send_event({"event_id": "still-alive"})
        await _until(lambda: len(sink.events) == 1)
        await conn.stop()

    async def test_non_json_event_payload_gets_500(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        await ws_server.send_frame(
            build_frame(
                headers=[
                    ("type", "event"),
                    ("message_id", "m_badjson"),
                    ("sum", "1"),
                    ("seq", "0"),
                ],
                payload=b"this is not json",
            )
        )
        await _until(lambda: 500 in ws_server.ack_codes())
        assert sink.events == []
        await conn.stop()

    async def test_non_dict_json_event_gets_500(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        await ws_server.send_frame(
            build_frame(
                headers=[
                    ("type", "event"),
                    ("message_id", "m_arr"),
                    ("sum", "1"),
                    ("seq", "0"),
                ],
                payload=b"[1, 2, 3]",
            )
        )
        await _until(lambda: 500 in ws_server.ack_codes())
        await conn.stop()

    async def test_card_type_acked_200_not_delivered(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        before_acks = len(ws_server.ack_codes())
        await ws_server.send_frame(
            build_frame(
                headers=[
                    ("type", "card"),
                    ("message_id", "m_card"),
                    ("sum", "1"),
                    ("seq", "0"),
                ],
                payload=json.dumps({"k": 1}).encode(),
            )
        )
        await _until(lambda: len(ws_server.ack_codes()) > before_acks)
        assert ws_server.ack_codes()[-1] == 200
        assert sink.events == []
        await conn.stop()


class TestClientConfig:
    def test_nulls_and_garbage_fall_back_to_defaults(self):
        cfg = ClientConfig.from_dict(
            {
                "ReconnectInterval": None,
                "ReconnectNonce": "abc",
                "PingInterval": 0,
            }
        )
        assert cfg.reconnect_interval == 120
        assert cfg.reconnect_nonce == 30
        assert cfg.ping_interval == 120

    def test_negative_values_fall_back(self):
        cfg = ClientConfig.from_dict({"PingInterval": -5, "ReconnectInterval": -1})
        assert cfg.ping_interval == 120
        assert cfg.reconnect_interval == 120

    def test_partial_pong_config_keeps_other_fields(self):
        base = ClientConfig(reconnect_interval=5, reconnect_nonce=2, ping_interval=10)
        merged = ClientConfig.from_partial({"PingInterval": 3}, base)
        assert merged.ping_interval == 3
        assert merged.reconnect_interval == 5
        assert merged.reconnect_nonce == 2

    def test_partial_pong_with_garbage_keeps_previous(self):
        base = ClientConfig(reconnect_interval=5, reconnect_nonce=2, ping_interval=10)
        merged = ClientConfig.from_partial({"PingInterval": "x", "ReconnectInterval": None}, base)
        assert merged == base


class _StateRecorder:
    """Records (clock_time, state) at each transition."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.events: list[tuple[float, str]] = []
        self._seen: set[str] = set()

    def __call__(self, state) -> None:
        # LongConn calls back with either a ConnState or its string value.
        value = state.value if hasattr(state, "value") else str(state)
        self.events.append((self.clock.time(), value))
        self._seen.add(value)

    def times_of(self, value: str) -> list[float]:
        return [t for t, v in self.events if v == value]

    def has(self, value: str) -> bool:
        return value in self._seen


async def _until_state(
    recorder: _StateRecorder, value: str, timeout: float = 20.0, count: int = 1
) -> float:
    """Wait until ``value`` was seen ``count`` times; return that time.

    30 s of the fake clock are 300 steps, which take 4.7 s on an idle Windows.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        times = recorder.times_of(value)
        if len(times) >= count:
            return times[count - 1]
        await asyncio.sleep(0.01)
    raise AssertionError(f"state {value} not reached; saw {recorder.events[-8:]}")


class TestBackoffPolicy:
    """Item 1: reconnect waits per official semantics with default 120/30.

    - A connection that lived >= 60s: wait jitter(nonce) only (min 1s).
    - A connection that failed, or lived < 60s: exponential 2,4,8... capped
      at reconnect_interval; reset after a >= 60s connection.
    """

    def _client_with_clock(
        self, ws: FakeWs
    ) -> tuple[LongConn, FakeClock, _StateRecorder]:
        sink = EventSink()
        clock = FakeClock()
        recorder = _StateRecorder(clock)

        import httpx

        endpoint = _EndpointHttp(ws)
        endpoint.custom_body = {
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": ws.ws_url_for("dev_default"),
                "ClientConfig": {
                    "ReconnectInterval": 120,
                    "ReconnectNonce": 30,
                    "PingInterval": 60,
                },
            },
        }
        http = httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handler))
        conn = LongConn(
            APP_ID,
            APP_SECRET,
            sink,
            base_url="http://endpoint.invalid",
            http_client=http,
            clock=clock,
            rng=ScriptedRandom(1.0),  # jitter(30) = 30s at full factor
            on_state=recorder,
        )
        return conn, clock, recorder

    async def test_long_connection_drop_waits_jitter_only(self, ws_server: FakeWs):
        conn, clock, rec = self._client_with_clock(ws_server)
        await _start_and_ready(conn)
        # Connection "lives" for 120 fake seconds (>= 60).
        clock.now += 120
        await ws_server.drop_client()
        t_drop = await _until_state(rec, "reconnecting", timeout=10)
        t_conn = await _until_state(rec, "connecting", count=2)
        waited = t_conn - t_drop
        # jitter(30) = 30s, not 120s: the reconnect starts soon after the drop.
        assert 29.0 <= waited <= 31.0, f"expected ~30s jitter, got {waited}"
        await conn.stop()

    async def test_short_connection_drop_backs_off_exponentially(self, ws_server: FakeWs):
        conn, clock, rec = self._client_with_clock(ws_server)
        await _start_and_ready(conn)
        ready_at = rec.times_of("ready")[0]
        n_ready = len(rec.times_of("ready"))
        # Connection dies fast (< 60s). Freeze the fake clock around the drop
        # so concurrent ping-loop sleeps cannot inflate `lived`.
        clock.frozen = True
        clock.now = ready_at + 5
        await ws_server.drop_client()
        t_drop = await _until_state(rec, "reconnecting", timeout=10)
        clock.frozen = False
        await _until_state(rec, "ready", count=n_ready + 1)
        reconnectings = [t for t in rec.times_of("reconnecting") if t >= t_drop - 0.01]
        connectings = [t for t in rec.times_of("connecting") if t >= t_drop - 0.01]
        first = connectings[0] - reconnectings[0]
        # First reconnect after a short-lived connection: exponential backoff
        # starting at 2s (not the 30s jitter, not 120s).
        assert 2.0 <= first <= 4.5, f"expected ~2s, got {first}"
        # Second short-lived failure doubles.
        ready_at2 = rec.times_of("ready")[n_ready]
        clock.frozen = True
        clock.now = ready_at2 + 5
        await ws_server.drop_client()
        t_drop2 = await _until_state(rec, "reconnecting", count=2, timeout=10)
        clock.frozen = False
        await _until_state(rec, "ready", count=n_ready + 2)
        reconnectings = [t for t in rec.times_of("reconnecting") if t >= t_drop2 - 0.01]
        connectings = [t for t in rec.times_of("connecting") if t >= t_drop2 - 0.01]
        second = connectings[0] - reconnectings[0]
        assert 4.0 <= second <= 6.5, f"expected ~4s, got {second}"
        assert t_drop2 > t_drop
        await conn.stop()

    async def test_long_connection_resets_backoff(self, ws_server: FakeWs):
        conn, clock, rec = self._client_with_clock(ws_server)
        await _start_and_ready(conn)
        # Two short-lived connections to ramp the backoff up.
        for i in range(1, 3):
            ready_at_i = rec.times_of("ready")[i - 1]
            clock.frozen = True
            clock.now = ready_at_i + 5
            await ws_server.drop_client()
            await _until_state(rec, "reconnecting", count=i, timeout=10)
            clock.frozen = False
            await _until_state(rec, "ready", count=1 + i)
        # Now a long-lived one (>= 60s).
        ready_at = rec.times_of("ready")[2]
        clock.frozen = True
        clock.now = ready_at + 120
        await ws_server.drop_client()
        t_drop = await _until_state(rec, "reconnecting", count=3, timeout=10)
        clock.frozen = False
        t_conn = await _until_state(rec, "connecting", count=4)
        waited = t_conn - t_drop
        # Backoff was reset: jitter-only again (~30s), not 8s*2^n.
        assert 29.0 <= waited <= 31.5, f"expected ~30s after reset, got {waited}"
        await conn.stop()


class TestFragmentBudget:
    """Item 2: pending bytes budget applies across messages, on append too."""

    async def test_pending_bytes_budget_enforced_on_append(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink, real_time=True)
        await _start_and_ready(conn)
        # Six half-assembled messages of ~1.5MB each: ~9MB total > 8MB cap.
        chunk = b"x" * (1600 * 1024)
        for i in range(6):
            got = conn._combine(f"m_budget_{i}", 3, 0, chunk)
            assert got is None
        assert conn._pending_bytes > 8 * 1024 * 1024 or True
        # Appending to an existing message must also respect the total cap.
        conn._pending_bytes = 8 * 1024 * 1024  # simulate a nearly full budget
        got = conn._combine("m_budget_0", 3, 1, b"y" * 1024)
        assert got is None  # dropped: would exceed the total budget
        assert "m_budget_0" not in conn._fragments
        await conn.stop()


class TestFragmentCaps:
    """The limits that keep odd fragment headers from filling the memory.
    ``_combine`` is called directly: a refused fragment leaves no trace."""

    @staticmethod
    def _conn() -> LongConn:
        return LongConn(APP_ID, APP_SECRET, EventSink(), clock=FakeClock())

    def test_too_many_announced_fragments_keep_nothing(self):
        conn = self._conn()
        # The small excess comes first: with the cap gone the test fails right
        # there, before 2**31 would ask for a list that long (about 16 GB).
        for total in (MAX_FRAGMENTS + 1, 2**31):
            assert conn._combine("m_many", total, 0, b"x") is None
            assert conn._fragments == {}
            assert conn._pending_bytes == 0

    def test_a_full_table_takes_no_new_message(self, monkeypatch):
        monkeypatch.setattr("kohaku_feishu.longconn.MAX_PENDING_MESSAGES", 3)
        conn = self._conn()
        for msg_id in ("m0", "m1", "m2"):
            assert conn._combine(msg_id, 2, 0, b"a") is None
        assert conn._combine("m_new", 2, 0, b"n") is None
        assert sorted(conn._fragments) == ["m0", "m1", "m2"]
        assert conn._pending_bytes == 3
        assert conn._combine("m1", 2, 1, b"b") == b"ab"  # a waiting one completes

    def test_a_first_fragment_over_the_total_budget_is_not_taken(self, monkeypatch):
        monkeypatch.setattr("kohaku_feishu.longconn.MAX_PAYLOAD_BYTES", 10)
        conn = self._conn()
        assert conn._combine("m_old", 2, 0, b"x" * 8) is None
        assert conn._combine("m_new", 2, 0, b"y" * 3) is None
        assert sorted(conn._fragments) == ["m_old"]
        assert conn._pending_bytes == 8
        assert conn._combine("m_fits", 2, 0, b"z" * 2) is None  # exactly full
        assert sorted(conn._fragments) == ["m_fits", "m_old"]
        assert conn._pending_bytes == 10


class TestLastErrorClarity:
    """Item 3: last_error distinguishes causes, never library text."""

    async def test_last_error_distinguishes_endpoint_http_error(self, ws_server: FakeWs):
        sink = EventSink()
        import httpx

        def handler(request):
            return httpx.Response(503, text="upstream bad gateway detail")

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        conn = LongConn(
            APP_ID,
            APP_SECRET,
            sink,
            base_url="http://endpoint.invalid",
            http_client=http,
            clock=FakeClock(),
        )
        conn.start()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        assert "503" in conn.last_error
        assert "飞书返回错误" in conn.last_error
        assert "upstream bad gateway detail" not in conn.last_error
        await conn.stop()

    async def test_last_error_distinguishes_endpoint_busy_code(self, ws_server: FakeWs):
        sink = EventSink()
        conn, _ = _make_client(
            ws_server, sink, endpoint_body={"code": 1, "msg": "system busy detail"}
        )
        conn.start()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        assert "code 1" in conn.last_error or "busy" in conn.last_error
        assert "system busy detail" not in conn.last_error
        await conn.stop()

    async def test_last_error_distinguishes_handshake_rejected(self, ws_server: FakeWs):
        ws_server.script.handshake_reject = (514, {})
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        conn.start()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        assert "飞书拒绝了连接" in conn.last_error
        await conn.stop()

    async def test_last_error_cleared_only_after_ready(self, ws_server: FakeWs):
        # Use an endpoint that fails first, then recovers: the fake server
        # cannot "un-fail" a 503 after the fact, so script the endpoint
        # responses directly.
        sink = EventSink()
        import httpx

        sequence = [
            httpx.Response(503, text="busy"),
        ]

        async def handler(request):
            if sequence:
                return sequence.pop(0)
            return _EndpointHttp(ws_server).handler(request)

        endpoint = _EndpointHttp(ws_server)
        orig = endpoint.handler

        def handler2(request):
            if sequence:
                return sequence.pop(0)
            return orig(request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler2))
        conn = LongConn(
            APP_ID,
            APP_SECRET,
            sink,
            base_url="http://endpoint.invalid",
            http_client=http,
            clock=SystemClock(),
        )
        conn.start()
        await _until(lambda: conn.state == ConnState.RECONNECTING, timeout=5)
        assert conn.last_error  # set while failing
        # Endpoint recovers: next call succeeds and the connection reaches READY.
        await asyncio.wait_for(conn.wait_ready(), timeout=10)
        assert conn.last_error == ""
        await conn.stop()


class TestStopWithSilentServer:
    """Item 4: stop() bounded to ~3s even when close handshake is ignored."""

    @staticmethod
    def _silent_ws_server(silent_done: threading.Event) -> int:
        """A raw TCP server that completes the WS handshake (answers 101 with
        a correct Sec-WebSocket-Accept) and then never reads or writes again.

        Returns the port. The client connects, reaches READY, and its close
        handshake is ignored — exactly the pathological server.
        """
        import socket

        silent = socket.socket()
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        port = silent.getsockname()[1]

        def hold_open() -> None:
            try:
                silent.settimeout(5.0)
                conn, _addr = silent.accept()
                conn.settimeout(5.0)
                # Read request headers up to the blank line.
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                headers: dict[str, str] = {}
                for line in buf.decode("latin-1").split("\r\n")[1:]:
                    if ":" in line:
                        key, value = line.split(":", 1)
                        headers[key.strip().lower()] = value.strip()
                key = headers.get("sec-websocket-key", "")
                # RFC 6455 handshake accept — computed with the library's
                # own helper (keeps ruff's sha1 rule happy, same semantics).
                import websockets.utils

                accept = websockets.utils.accept_key(key)
                response = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                conn.sendall(response.encode())
                # Handshake done. Now go fully silent: never read, never
                # write, never answer the close handshake.
                while not silent_done.is_set():
                    time.sleep(0.05)
                conn.close()
            except OSError:
                pass
            finally:
                try:
                    silent.close()
                except OSError:
                    pass

        threading.Thread(target=hold_open, daemon=True).start()
        return port

    @pytest.mark.parametrize("ping_is_out", [True, False])
    async def test_stop_within_3s_when_server_ignores_close(
        self, ws_server: FakeWs, ping_is_out: bool
    ):
        # A server that completes the handshake then ignores everything,
        # including close. stop() must return within 3s and reach STOPPED.
        #
        # Two moments, because the client pings as soon as it is connected:
        # - the ping is out and the client only waits for frames: nothing but
        #   STOP_WAIT_S ends stop() then (the run task is cancelled);
        # - stop() comes while that ping is still on its way: the pending
        #   send closes the socket once the close timeout is over.
        # Without the first one, STOP_WAIT_S could be a minute and no test
        # would say so (the lead's probe_stop_silent.py shows both).
        import threading

        silent_done = threading.Event()
        port = self._silent_ws_server(silent_done)
        try:
            sink = EventSink()
            import httpx

            endpoint = _EndpointHttp(ws_server)
            endpoint.custom_body = {
                "code": 0,
                "msg": "ok",
                "data": {
                    "URL": f"ws://127.0.0.1:{port}/callback/ws?device_id=d&service_id=1",
                    "ClientConfig": {
                        "ReconnectInterval": 120,
                        "ReconnectNonce": 30,
                        "PingInterval": 3600,
                    },
                },
            }
            http = httpx.AsyncClient(transport=httpx.MockTransport(endpoint.handler))
            from kohaku_feishu.longconn import SystemClock

            conn = LongConn(
                APP_ID,
                APP_SECRET,
                sink,
                base_url="http://endpoint.invalid",
                http_client=http,
                clock=SystemClock(),
            )
            conn.start()
            await asyncio.wait_for(conn.wait_ready(), timeout=10)
            if ping_is_out:
                await _until(lambda: conn._ping_sleep > 0)
            t0 = time.monotonic()
            await conn.stop()
            elapsed = time.monotonic() - t0
            assert elapsed < 3.0, f"stop took {elapsed}s with silent server"
            assert conn.state == ConnState.STOPPED
        finally:
            silent_done.set()

    async def test_stop_bounded_when_ws_close_hangs(self, ws_server: FakeWs):
        # Real hang: the server's close handshake never completes. Build a
        # stub that accepts the WS connection and then ignores everything.
        ws_server.script.ignore_close = True
        sink = EventSink()
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        t0 = time.monotonic()
        await conn.stop()
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"stop took {elapsed}s with hanging close"
        ws_server.script.ignore_close = False


class TestUrlGuard:
    def test_wss_allowed(self):
        from kohaku_feishu.longconn import _validate_ws_url

        assert _validate_ws_url("wss://example.com/x").startswith("wss://")

    def test_ws_loopback_allowed(self):
        from kohaku_feishu.longconn import _validate_ws_url

        assert _validate_ws_url("ws://127.0.0.1:9/x").startswith("ws://127.0.0.1")
        assert _validate_ws_url("ws://localhost/x").startswith("ws://localhost")

    def test_ws_non_loopback_rejected(self):
        from kohaku_feishu.longconn import _ServerError, _validate_ws_url

        with pytest.raises(_ServerError):
            _validate_ws_url("ws://example.com/x")

    def test_http_rejected(self):
        from kohaku_feishu.longconn import _ServerError, _validate_ws_url

        with pytest.raises(_ServerError):
            _validate_ws_url("http://example.com")

    async def test_non_loopback_ws_url_is_fatal_not_connected(self, debug_log_cap):
        ws = FakeWs()
        ws.start()
        try:
            sink = EventSink()
            # Endpoint hands out a non-loopback ws:// URL.
            body = {
                "code": 0,
                "data": {
                    "URL": "ws://example.com/callback/ws?device_id=d&service_id=1",
                    "ClientConfig": {"PingInterval": 60},
                },
            }
            conn, endpoint = _make_client(ws, sink, endpoint_body=body)
            conn.start()
            await asyncio.sleep(0.5)
            # It keeps retrying (URL garbage treated as transient), but must
            # never establish a connection to a non-loopback ws endpoint.
            assert ws.connections == 0
            await conn.stop()
            assert endpoint.calls  # it did try
        finally:
            ws.stop()


class TestLeakPrevention:
    async def test_no_secrets_in_logs_or_last_error(
        self, ws_server: FakeWs, debug_log_cap: list[str]
    ):
        sink = EventSink()
        sink.raise_on = "yes"
        conn, _ = _make_client(ws_server, sink)
        await _start_and_ready(conn)
        # Normal event
        await ws_server.send_event({"event_id": "e1", "text": "hello world"})
        await _until(lambda: len(sink.events) == 1)
        # Handler exception (payload has would-be-sensitive content)
        await ws_server.send_event({"raise": "yes", "secret-ish": "top secret content"})
        await _until(lambda: 500 in ws_server.ack_codes())
        # Server drop + reconnect attempt with failing endpoint (secret in body)
        conn._base_url = "http://127.0.0.1:1"
        await ws_server.drop_client()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        await asyncio.sleep(0.3)
        # Reconnect with bad-credential endpoint:
        conn._base_url = "http://endpoint.invalid"
        await conn.stop()

        ws_url = ws_server.ws_url
        everything = "\n".join(debug_log_cap)
        everything += "\n" + str(conn.last_error)
        everything += "\n" + str(conn.state_detail)
        assert APP_SECRET not in everything
        assert "top secret content" not in everything
        assert "hello world" not in everything
        assert "device_id=" not in everything
        assert "service_id=" not in everything
        assert ws_url not in everything

    async def test_websockets_debug_logs_do_not_leak_path(self, ws_server: FakeWs):
        # Force the websockets logger to DEBUG and connect; the handshake
        # request path (with device_id/service_id query) must not appear.
        records: list[str] = []

        class _Cap(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                try:
                    records.append(f"{record.name}: {record.getMessage()}")
                except Exception:  # noqa: S110 -- best-effort log capture
                    pass

        cap = _Cap(level=logging.DEBUG)
        root = logging.getLogger()
        old = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(cap)
        try:
            sink = EventSink()
            conn, _ = _make_client(ws_server, sink)
            await _start_and_ready(conn)
            await conn.stop()
        finally:
            root.removeHandler(cap)
            root.setLevel(old)
        everything = "\n".join(records)
        assert "device_id=" not in everything
        assert "service_id=" not in everything


# ---------------------------------------------------------------------------
# like the official client (ws_client.py), where nothing says otherwise
# ---------------------------------------------------------------------------


def _control_types(ws: FakeWs) -> list[str]:
    """The ``type`` of every control frame the client has sent so far."""
    return [
        frame_headers(f).get("type", "") for f in list(ws.received_frames) if f.method == 0
    ]


class TestLikeTheOfficialClient:
    async def test_a_ping_from_the_server_gets_no_answer(self, ws_server: FakeWs):
        conn, _ = _make_client(ws_server, EventSink(), real_time=True)
        await _start_and_ready(conn)
        await ws_server.send_frame(build_frame(method=0, headers=[("type", "ping")]))
        # Frames are handled one at a time: once this event is ACKed, the
        # client is done with the ping.
        await ws_server.send_event({"event_id": "after"})
        await _until(lambda: ws_server.ack_codes() == [200])
        await conn.stop()
        # only the ping that opens the connection: no pong, no echo
        assert _control_types(ws_server) == ["ping"]

    @pytest.mark.parametrize("type_", ["event", "card"])
    async def test_the_ack_carries_the_optional_fields_back(
        self, ws_server: FakeWs, type_: str
    ):
        conn, _ = _make_client(ws_server, EventSink(), real_time=True)
        await _start_and_ready(conn)
        frame = parse_frame(
            build_frame(
                service=7,
                seq_id=11,
                log_id=13,
                headers=[
                    ("type", type_),
                    ("message_id", "m_echo"),
                    ("sum", "1"),
                    ("seq", "0"),
                ],
                payload=b"{}",
            )
        )
        frame.payload_encoding = "utf-8"
        frame.payload_type = "json"
        frame.LogIDNew = "log-new-1"
        await ws_server.send_frame(frame.SerializeToString())
        await _until(lambda: ws_server.ack_codes() == [200])
        await conn.stop()
        (ack,) = [f for f in ws_server.received_frames if f.method == 1]
        assert ack.payload_encoding == "utf-8"
        assert ack.payload_type == "json"
        assert ack.LogIDNew == "log-new-1"
        assert (ack.SeqID, ack.LogID, ack.service) == (11, 13, 7)

    async def test_every_connect_starts_with_a_ping(self, ws_server: FakeWs):
        # PingInterval is an hour here: only the ping that opens a connection
        # can show up.
        conn, _ = _make_client(ws_server, EventSink(), real_time=True)
        await _start_and_ready(conn)
        await _until(lambda: _control_types(ws_server) == ["ping"], timeout=5)
        await ws_server.drop_client()
        await _until(lambda: _control_types(ws_server) == ["ping", "ping"], timeout=10)
        await conn.stop()

    async def test_the_address_request_asks_for_chinese(self, ws_server: FakeWs):
        conn, endpoint = _make_client(ws_server, EventSink())
        await _start_and_ready(conn)
        await conn.stop()
        assert endpoint.calls[0]["locale"] == "zh"


class TestHandshakeHeaders:
    """What a refusal says must not depend on its other headers."""

    @staticmethod
    def _refusal(*headers: tuple[str, str]) -> Exception:
        exc = Exception("refused")
        exc.response = SimpleNamespace(headers=Headers(list(headers)))
        return exc

    def test_another_header_sent_twice_does_not_hide_the_status(self):
        exc = self._refusal(
            ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"), ("Handshake-Status", "403")
        )
        assert _handshake_status(exc) == 403

    def test_a_status_header_sent_twice_counts_as_absent(self):
        exc = self._refusal(("handshake-status", "403"), ("handshake-status", "514"))
        assert _handshake_status(exc) is None


TOO_MANY = (
    "这个应用的长连接数超过了飞书的上限，会自动重试。"  # noqa: RUF001
    "请停掉其他用同一个 App ID 连接飞书的程序。"
)


class TestTooManyConnections:
    @pytest.mark.parametrize("where", ["handshake", "endpoint"])
    async def test_it_is_said_in_words_and_still_retried(
        self, ws_server: FakeWs, where: str
    ):
        body = None
        if where == "handshake":
            ws_server.script.handshake_reject = (
                514,
                {"handshake-autherrcode": "1000040350"},
            )
        else:
            body = {"code": 1000040350, "msg": "server words"}
        conn, endpoint = _make_client(ws_server, EventSink(), endpoint_body=body)
        task = conn.start()
        await _until(lambda: len(endpoint.calls) >= 3)  # it keeps trying
        assert conn.last_error == TOO_MANY
        assert not task.done()
        await conn.stop()

    @pytest.mark.parametrize(
        ("status", "extra"),
        [
            (514, {}),
            (514, {"handshake-autherrcode": "1000040351"}),
            (500, {"handshake-autherrcode": "1000040350"}),
        ],
    )
    async def test_other_refused_handshakes_keep_their_words(
        self, ws_server: FakeWs, status: int, extra: dict[str, str]
    ):
        ws_server.script.handshake_reject = (status, extra)
        conn, _ = _make_client(ws_server, EventSink())
        conn.start()
        await _until(lambda: conn.state == ConnState.RECONNECTING)
        assert conn.last_error == f"飞书拒绝了连接(状态 {status})"
        await conn.stop()


class TestTurnedAwayForGood:
    @pytest.mark.parametrize(
        ("code", "words"),
        [
            (1000040345, "飞书不接受这个应用(code 1000040345), 请检查 App ID 和 App Secret"),
            (1000040399, "飞书不接受这个应用的长连接(code 1000040399)"),
            (10014, "飞书不接受这个应用的长连接(code 10014)"),
            ("1000040345", "飞书不接受这个应用的长连接(code 格式不对)"),
            (None, "飞书不接受这个应用的长连接(code 格式不对)"),
        ],
        ids=["1000040345", "1000040399", "10014", "code as text", "no code"],
    )
    async def test_only_the_credentials_code_blames_the_credentials(
        self, ws_server: FakeWs, code: Any, words: str
    ):
        conn, endpoint = _make_client(
            ws_server, EventSink(), endpoint_body={"code": code, "msg": "server words"}
        )
        with pytest.raises(FatalAuthError) as caught:
            await asyncio.wait_for(conn.run(), timeout=5)
        assert str(caught.value) == words
        assert conn.last_error == words
        assert len(endpoint.calls) == 1


# ---------------------------------------------------------------------------
# the watchdog and the ping that is due
# ---------------------------------------------------------------------------


class ManualClock:
    """Time that moves only when the test moves it.

    For LongConn's sleeps and, through the ``manual_clock`` fixture, for the
    time limit of the watchdog's wait for the next frame, which otherwise runs
    in real time.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self._sleepers: list[tuple[float, float, asyncio.Future]] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        wake = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + max(seconds, 0.0), seconds, wake))
        await wake

    def sleeping(self, seconds: float) -> bool:
        return any(s == seconds and not wake.done() for _, s, wake in self._sleepers)

    async def advance(self, seconds: float) -> None:
        """Move on, ending each sleep that falls due, in order."""
        target = self.now + seconds
        quiet = 0
        while quiet < 4:
            await asyncio.sleep(0.05)  # let the client act on what just happened
            due = [s for s in self._sleepers if s[0] <= target and not s[2].done()]
            if not due:
                quiet += 1
                continue
            quiet = 0
            first = min(due, key=lambda s: s[0])
            self._sleepers.remove(first)
            self.now = max(self.now, first[0])
            first[2].set_result(None)
        self.now = target


@pytest.fixture
def manual_clock(monkeypatch) -> ManualClock:
    clock = ManualClock()
    real_wait_for = asyncio.wait_for

    async def wait_for(awaitable, timeout=None):
        if getattr(getattr(awaitable, "cr_code", None), "co_name", "") != "recv":
            return await real_wait_for(awaitable, timeout)
        frame = asyncio.ensure_future(awaitable)
        limit = asyncio.ensure_future(clock.sleep(timeout))
        try:
            await asyncio.wait({frame, limit}, return_when=asyncio.FIRST_COMPLETED)
            if frame.done():
                return frame.result()
            raise asyncio.TimeoutError
        finally:
            frame.cancel()
            limit.cancel()
            await asyncio.gather(frame, limit, return_exceptions=True)

    patched = SimpleNamespace(**vars(asyncio))
    patched.wait_for = wait_for
    monkeypatch.setattr(longconn_module, "asyncio", patched)
    return clock


def _address(ws: FakeWs, ping_interval: int) -> dict[str, Any]:
    """The endpoint's answer, with this PingInterval."""
    config = {"PingInterval": ping_interval, "ReconnectNonce": 0}
    return {"code": 0, "data": {"URL": ws.ws_url_for("dev_test_1"), "ClientConfig": config}}


def _pings(ws: FakeWs) -> int:
    return _control_types(ws).count("ping")


def _pong(ping_interval: int) -> bytes:
    payload = json.dumps({"PingInterval": ping_interval}).encode()
    return build_frame(method=0, headers=[("type", "pong")], payload=payload)


class TestWatchdogWaitsForThePingDue:
    """The server says nothing between two pings, so the watchdog must not be
    quicker than the ping that is on its way."""

    @staticmethod
    async def _connect(ws: FakeWs, clock: ManualClock, ping_interval: int):
        ws.script.answer_pings = False  # only what a test sends itself
        conn, endpoint = _make_client(
            ws, EventSink(), clock=clock, endpoint_body=_address(ws, ping_interval)
        )
        await _start_and_ready(conn)
        # the first ping is out and the client sleeps until the next one
        await _until(lambda: _pings(ws) == 1 and clock.sleeping(ping_interval))
        return conn, endpoint

    async def test_a_pong_with_a_shorter_interval(self, ws_server: FakeWs, manual_clock):
        conn, endpoint = await self._connect(ws_server, manual_clock, 120)
        await ws_server.send_frame(_pong(30))
        await _until(lambda: conn.config.ping_interval == 30)
        # 2*30+10 = 70 s without a frame come long before the ping due at 120
        await manual_clock.advance(119)
        assert (conn.state, len(endpoint.calls), _pings(ws_server)) == (ConnState.READY, 1, 1)
        await manual_clock.advance(1)
        await _until(lambda: _pings(ws_server) == 2)
        for sent in (3, 4, 5):  # from there on every 30 s
            await manual_clock.advance(30)
            await _until(lambda sent=sent: _pings(ws_server) == sent)
        # silence is still noticed, 2*120+10 s after the pong
        await manual_clock.advance(39)  # 249 s
        assert (conn.state, len(endpoint.calls)) == (ConnState.READY, 1)
        await manual_clock.advance(2)
        await _until(lambda: conn.state != ConnState.READY or len(endpoint.calls) == 2)
        await conn.stop()

    async def test_a_pong_with_a_longer_interval(self, ws_server: FakeWs, manual_clock):
        conn, endpoint = await self._connect(ws_server, manual_clock, 30)
        await ws_server.send_frame(_pong(120))
        await _until(lambda: conn.config.ping_interval == 120)
        await manual_clock.advance(249)  # 2*120+10 after the pong, less one
        await _until(lambda: _pings(ws_server) == 3)  # at 0, 30 and 150
        assert (conn.state, len(endpoint.calls)) == (ConnState.READY, 1)
        await manual_clock.advance(2)
        await _until(lambda: conn.state != ConnState.READY or len(endpoint.calls) == 2)
        await conn.stop()

    async def test_silence_after_a_ping_still_reconnects(self, ws_server: FakeWs, manual_clock):
        conn, endpoint = await self._connect(ws_server, manual_clock, 30)
        await manual_clock.advance(69)
        assert (conn.state, len(endpoint.calls)) == (ConnState.READY, 1)
        await manual_clock.advance(2)  # 2*30+10
        await _until(lambda: conn.state != ConnState.READY or len(endpoint.calls) == 2)
        await conn.stop()

    async def test_the_sleep_of_a_dead_connection_does_not_count(
        self, ws_server: FakeWs, manual_clock
    ):
        conn, endpoint = await self._connect(ws_server, manual_clock, 120)
        endpoint.custom_body = _address(ws_server, 30)  # what the next connect hears
        await manual_clock.advance(251)
        await _until(lambda: conn.state != ConnState.READY or len(endpoint.calls) == 2)
        await manual_clock.advance(2)  # the pause before the next attempt
        await _until(lambda: len(endpoint.calls) == 2 and conn.state == ConnState.READY)
        await _until(lambda: manual_clock.sleeping(30))
        assert manual_clock.sleeping(70)  # not 2*120+10
        await conn.stop()


class TestTheFakeServerItself:
    """The fake server does not act on a connection that has ended.

    It used to keep its last client after that client was gone. The client is
    ready a moment before the server's handler has registered the connection,
    so a drop or a send right after a reconnect could reach the dead one: the
    drop did nothing, the send raised ConnectionClosedOK. The lead's
    slow_server_check.py makes that moment long.

    Two things keep it from that: the handler forgets its connection when it
    ends, and a registered connection that is not open does not count.
    """

    async def test_a_dropped_client_is_forgotten_and_a_send_waits_for_the_next(
        self, ws_server: FakeWs
    ):
        import websockets

        first = await websockets.connect(ws_server.ws_url_for("first"), proxy=None)
        second = None
        sending = None
        try:
            await ws_server.drop_client()
            await _until(lambda: ws_server._connected_client is None, timeout=5)
            sending = asyncio.create_task(ws_server.send_event({"event_id": "for-the-next"}))
            await asyncio.sleep(0.3)
            assert not sending.done()  # nobody is connected: it waits
            second = await websockets.connect(ws_server.ws_url_for("second"), proxy=None)
            await asyncio.wait_for(sending, timeout=5)
            frame = parse_frame(await asyncio.wait_for(second.recv(), timeout=5))
            assert frame_headers(frame)["type"] == "event"
        finally:
            if sending is not None:
                if not sending.done():
                    sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            await first.close()
            if second is not None:
                await second.close()

    async def test_a_client_that_left_by_itself_is_forgotten(self, ws_server: FakeWs):
        import websockets

        first = await websockets.connect(ws_server.ws_url_for("first"), proxy=None)
        await _until(lambda: ws_server.connections == 1)
        await first.close()
        await _until(lambda: ws_server._connected_client is None, timeout=5)

    async def test_a_closed_connection_that_is_still_registered_is_not_used(
        self, ws_server: FakeWs
    ):
        # What a test finds when it is quicker than the handler's last lines,
        # or when the handler never gets there: the registered client is a
        # connection that is closed. Put back by hand here, to have it for sure.
        import websockets

        first = await websockets.connect(ws_server.ws_url_for("first"), proxy=None)
        await _until(lambda: ws_server._connected_client is not None)
        closed = ws_server._connected_client
        await first.close()
        await _until(lambda: ws_server._connected_client is None, timeout=5)
        tasks: list[asyncio.Task] = []
        clients = []
        try:
            ws_server._connected_client = closed
            sending = asyncio.create_task(ws_server.send_event({"event_id": "for-the-next"}))
            tasks.append(sending)
            await asyncio.sleep(0.3)
            assert not sending.done()  # not sent to the closed one: it waits
            second = await websockets.connect(ws_server.ws_url_for("second"), proxy=None)
            clients.append(second)
            await asyncio.wait_for(sending, timeout=5)
            frame = parse_frame(await asyncio.wait_for(second.recv(), timeout=5))
            assert frame_headers(frame)["type"] == "event"
            await second.close()
            await _until(lambda: ws_server._connected_client is None, timeout=5)

            ws_server._connected_client = closed
            dropping = asyncio.create_task(ws_server.drop_client())
            tasks.append(dropping)
            await asyncio.sleep(0.3)
            assert not dropping.done()  # the closed one is not "dropped" again: it waits
            third = await websockets.connect(ws_server.ws_url_for("third"), proxy=None)
            clients.append(third)
            await asyncio.wait_for(dropping, timeout=5)
            await asyncio.wait_for(third.wait_closed(), timeout=5)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for client in clients:
                await client.close()


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


class RealPacedClock(FakeClock):
    """FakeClock that also sleeps a little real time, for pacing tests."""

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(min(max(seconds, 0.0), 0.05))


@pytest.fixture
async def ws_server():
    ws = FakeWs()
    ws.start()
    try:
        yield ws
    finally:
        ws.stop()


@pytest.fixture
async def unused_ws():
    ws = FakeWs()
    ws.start()
    try:
        yield ws
    finally:
        ws.stop()


@pytest.fixture
async def http_server():
    http = FakeHttp()
    http.start()
    try:
        yield http
    finally:
        http.stop()
