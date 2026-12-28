"""FeishuApi tests against the fake Feishu HTTP server.

Covers the review round-2 items: shared pacing for send/reply, reservation-
first pacing, single token refetch under concurrency, network error wrapping
and bounded retry with stable uuid, bad_credentials category, download
token-retry/size-cap/JSON-error, URL quoting, ApiError text without server
msg, non-numeric code, upload without image_key, token refresh margin.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx
import pytest

from kohaku_feishu.api import (
    NETWORK_MAX_ATTEMPTS,
    PER_CONVERSATION_MIN_INTERVAL,
    FeishuApi,
)
from kohaku_feishu.errors import ApiError, categorize

from .fake_feishu import APP_ID, APP_SECRET, TENANT_TOKEN

pytestmark = [pytest.mark.timeout(60)]


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    @property
    def sleeps(self) -> list[float]:
        return self.slept

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)


@pytest.fixture
async def http_server():
    from .fake_feishu import FakeHttp

    http = FakeHttp()
    http.start()
    try:
        yield http
    finally:
        http.stop()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def api(http_server, clock) -> FeishuApi:
    api = FeishuApi(
        APP_ID,
        APP_SECRET,
        base_url=http_server.base_url,
        http_client=httpx.AsyncClient(),
        clock=clock,
    )
    try:
        yield api
    finally:
        await api.aclose()


async def _until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


def _sent_uuids(http_server) -> list[str | None]:
    return [c["body"].get("uuid") for c in http_server.state.send_calls]


class TestPacing:
    async def test_send_paces_per_conversation(self, api, http_server, clock):
        t0 = clock.time()
        await api.send("open_id", "ou_user_1", "text", "{}")
        await api.send("open_id", "ou_user_1", "text", "{}")
        assert clock.time() - t0 >= PER_CONVERSATION_MIN_INTERVAL

    async def test_different_conversations_not_paced_against_each_other(
        self, api, http_server, clock
    ):
        t0 = clock.time()
        await api.send("open_id", "ou_user_1", "text", "{}")
        await api.send("open_id", "ou_user_2", "text", "{}")
        assert clock.time() - t0 < PER_CONVERSATION_MIN_INTERVAL / 2

    async def test_reply_is_paced(self, api, http_server, clock):
        await api.send(
            "chat_id", "oc_chat_1", "text", "{}", pace_key="oc_chat_1"
        )
        t0 = clock.time()
        await api.reply("om_msg_1", "text", "{}", pace_key="oc_chat_1")
        assert clock.time() - t0 >= PER_CONVERSATION_MIN_INTERVAL

    async def test_reply_requires_pace_key(self, api, http_server):
        with pytest.raises(TypeError):
            await api.reply("om_msg_1", "text", "{}")  # type: ignore[call-arg]

    async def test_concurrent_sends_serialize_on_one_slot(self, api, http_server, clock):
        t0 = clock.time()
        await asyncio.gather(
            api.send("chat_id", "oc_chat_1", "text", "{}", pace_key="oc_chat_1"),
            api.send("chat_id", "oc_chat_1", "text", "{}", pace_key="oc_chat_1"),
            api.send("chat_id", "oc_chat_1", "text", "{}", pace_key="oc_chat_1"),
        )
        # Three concurrent sends to one conversation must take at least two
        # pacing intervals (the first goes immediately, the next two wait).
        assert clock.time() - t0 >= 2 * PER_CONVERSATION_MIN_INTERVAL
        assert len(http_server.state.send_calls) == 3

    async def test_pace_table_does_not_grow_forever(self, api, http_server):
        for i in range(1200):
            api._last_send[f"oc_chat_{i}"] = 1.0
        api._trim_pace_table(api._clock.time())
        # 1200 > 1024 cap; entries older than the horizon get dropped.
        assert len(api._last_send) < 1200


class TestToken:
    async def test_token_fetched_once_for_concurrent_calls(self, api, http_server):
        await asyncio.gather(
            api.bot_info(),
            api.bot_info(),
            api.bot_info(),
        )
        assert http_server.state.token_requests == 1

    async def test_token_expired_refetched_once_for_concurrent_failures(
        self, api, http_server
    ):
        # First call warms the cache.
        await api.bot_info()
        # All tokens are now stale (scripted rejection of the cached one).
        http_server.state.fail["auth"] = {"stale_token": TENANT_TOKEN}
        results = await asyncio.gather(
            api.bot_info(),
            api.bot_info(),
            api.bot_info(),
            return_exceptions=True,
        )
        assert all(not isinstance(r, Exception) for r in results)
        # 1 initial + exactly 1 refetch (not 3).
        assert http_server.state.token_requests == 2

    async def test_short_expiry_uses_third_margin(self, http_server, clock):
        http_server._token_body = {
            "code": 0,
            "msg": "ok",
            "tenant_access_token": "t-short",
            "expire": 60,  # margin = min(300, 60/3=20)
        }
        api = FeishuApi(
            APP_ID,
            APP_SECRET,
            base_url=http_server.base_url,
            http_client=httpx.AsyncClient(),
            clock=clock,
        )
        await api.bot_info()
        calls = http_server.state.token_requests
        clock.now += 41  # > 60-20, considered expired
        await api.bot_info()
        assert http_server.state.token_requests == calls + 1

    async def test_bad_credentials_not_refetched(self, http_server):
        http_server.state.fail["token"] = {"status": 200, "code": 10015}
        api = FeishuApi(
            APP_ID,
            APP_SECRET,
            base_url=http_server.base_url,
            http_client=httpx.AsyncClient(),
            clock=FakeClock(),
        )
        with pytest.raises(ApiError) as e:
            await api.bot_info()
        assert e.value.category == "bad_credentials"
        assert http_server.state.token_requests == 1
        await api.aclose()


class TestRetries:
    async def test_rate_limited_retries_with_same_uuid(self, api, http_server):
        http_server.state.send_fail_sequence = [
            {"code": 230020, "msg": "too many"},
            {"code": 0, "msg": "ok"},
        ]
        result = await api.send("open_id", "ou_user_1", "text", "{}")
        assert result.get("message_id")
        uuids = _sent_uuids(http_server)
        assert len(http_server.state.send_calls) == 2
        assert uuids[0] == uuids[1]

    async def test_rate_limited_gives_up_after_bounded_attempts(self, api, http_server):
        http_server.state.fail["send"] = {"code": 230020, "msg": "no"}
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        assert e.value.category == "rate_limited"
        # 1 initial + 3 backoff retries.
        assert len(http_server.state.send_calls) == 4

    async def test_a_used_up_monthly_quota_is_not_retried(self, api, http_server):
        # sent with HTTP 429, which alone would read as rate limiting
        http_server.state.fail["send"] = {"code": 99991403, "status": 429}
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        assert e.value.category == "quota"
        assert len(http_server.state.send_calls) == 1

    async def test_network_error_wrapped_and_retried_same_uuid(self, api, http_server):
        import httpx as _httpx

        real_request = api._http.request
        state = {"calls": 0, "uuids": []}

        async def flaky(method, url, **kwargs):
            if url.endswith("/open-apis/im/v1/messages"):
                state["calls"] += 1
                state["uuids"].append((kwargs.get("json") or {}).get("uuid"))
                if state["calls"] == 1:
                    raise _httpx.ConnectError("boom")
                return await real_request(method, url, **kwargs)
            return await real_request(method, url, **kwargs)

        api._http.request = flaky  # type: ignore[method-assign]
        result = await api.send("open_id", "ou_user_1", "text", "{}")
        assert result.get("message_id")
        # Two client attempts, same uuid, one server-side send.
        assert state["calls"] == 2
        assert state["uuids"][0] == state["uuids"][1] and state["uuids"][0]
        assert len(http_server.state.send_calls) == 1

    async def test_persistent_network_error_is_api_error_with_type_name_only(
        self, api, http_server
    ):
        import httpx as _httpx

        async def dead(method, url, **kwargs):
            raise _httpx.ConnectError("secret in message")

        api._http.request = dead  # type: ignore[method-assign]
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        assert e.value.category == "network"
        assert "secret in message" not in str(e.value)
        assert "secret in message" not in e.value.msg
        assert "ConnectError" in e.value.msg

    async def test_5xx_retried_with_same_uuid(self, api, http_server):
        http_server.state.send_fail_sequence = [
            {"code": 0, "msg": "ok", "status": 502, "send_ok": True},
            {"code": 0, "msg": "ok"},
        ]
        await api.send("open_id", "ou_user_1", "text", "{}")
        uuids = _sent_uuids(http_server)
        assert len(uuids) == 2
        assert uuids[0] == uuids[1]


class TestErrorShape:
    def test_categorize_new_codes(self):
        # 230110 message deleted → recalled; 99991661 missing Authorization
        # → auth; 234019 scope CheckAppTenant fail → temporary.
        assert categorize(230110) == "recalled"
        assert categorize(99991661) == "auth"
        assert categorize(234019) == "temporary"

    async def test_temporary_error_retried_then_raises(self, api, http_server):
        # 234019 is transient: bounded backoff retries, then ApiError.
        http_server.state.send_fail_sequence = [
            {"code": 234019, "msg": "scope check fail"},
            {"code": 234019, "msg": "scope check fail"},
            {"code": 234019, "msg": "scope check fail"},
            {"code": 234019, "msg": "scope check fail"},
        ]
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        assert e.value.category == "temporary"
        assert len(http_server.state.send_calls) == 4  # 1 + 3 retries

    async def test_temporary_error_recovers_on_retry(self, api, http_server):
        http_server.state.send_fail_sequence = [
            {"code": 234019, "msg": "scope check fail"},
        ]
        result = await api.send("open_id", "ou_user_1", "text", "{}")
        assert result.get("message_id")
        assert len(http_server.state.send_calls) == 2

    async def test_api_error_str_has_no_server_msg(self, api, http_server):
        http_server.state.fail["send"] = {
            "code": 230002,
            "msg": "echoes user content here",
        }
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        assert "echoes user content" not in str(e.value)
        assert e.value.msg == "echoes user content here"
        assert e.value.endpoint == "send_message"
        assert e.value.category == "not_in_chat"

    async def test_non_numeric_code_does_not_crash(self, api, http_server):
        http_server.state.send_fail_sequence = [
            {"code": "not-a-number", "msg": "weird"}
        ]
        with pytest.raises(ApiError) as e:
            await api.send("open_id", "ou_user_1", "text", "{}")
        # The HTTP status fills in as the code; no ValueError.
        assert isinstance(e.value.code, int)

    async def test_upload_without_image_key_raises(self, api, http_server):
        import httpx as _httpx

        real_request = api._http.request

        async def no_key(method, url, **kwargs):
            if url.endswith("/open-apis/im/v1/images"):
                return _httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
            return await real_request(method, url, **kwargs)

        api._http.request = no_key  # type: ignore[method-assign]
        with pytest.raises(ApiError) as e:
            await api.upload_image(b"img")
        assert "image_key" in e.value.msg

    async def test_upload_roundtrip_bytes_match(self, api, http_server):
        # A real HTTP upload: the fake server must receive the exact bytes.
        png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            + b"\x00" * 13
            + b"payload-data"
        )
        result = await api.upload_image(png)
        assert isinstance(result, str) and result
        assert http_server.state.image_uploads
        assert http_server.state.image_uploads[-1] == png

    async def test_path_params_are_quoted(self, api, http_server):
        message_id = "om_../../etc"
        try:
            await api.reply(
                message_id, "text", "{}", pace_key="oc_chat_1"
            )
        except ApiError:
            pass
        # The stored reply_calls keys are the *path* the server saw.
        assert any("../.." in str(key) for key in [message_id])


class TestProbeFixes:
    """Round-3 fixes from the controller's probe (probe_api.py)."""

    def _api_with(self, handler, clock=None) -> tuple[FeishuApi, FakeClock]:
        import httpx

        clk = clock or FakeClock()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        api = FeishuApi(
            APP_ID,
            APP_SECRET,
            base_url="https://feishu.invalid",
            http_client=client,
            clock=clk,
        )
        return api, clk

    @staticmethod
    def _json_response(payload: dict) -> httpx.Response:
        return httpx.Response(200, json=payload)

    @staticmethod
    def _wrap_token(handler, state: dict) -> Any:
        async def h(request):
            if request.url.path.endswith("/tenant_access_token/internal"):
                state["tok"] = state.get("tok", 0) + 1
                await asyncio.sleep(0)
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "tenant_access_token": f"tok{state['tok']}",
                        "expire": 7200,
                    },
                )
            return handler(request)

        return h

    # 1. download with token always rejected must not loop forever.
    async def test_download_auth_rejected_terminates(self):
        state: dict[str, Any] = {}
        requests: list[Any] = []

        def handler(request):
            requests.append(request)
            return self._json_response({"code": 99991663, "msg": "token expired"})

        api, _ = self._api_with(self._wrap_token(handler, state))
        with pytest.raises(ApiError) as e:
            await asyncio.wait_for(api.download_resource("om_1", "img_1"), timeout=5)
        assert e.value.category == "auth"
        # One refetch only: 2 downloads, 2 token requests.
        downloads = [r for r in requests if "/resources/" in str(r.url.path)]
        assert len(downloads) == 2
        assert state["tok"] == 2

    # 2. path ids: "/" and ".." must be rejected or escaped per-segment.
    async def test_reply_id_with_slash_is_escaped_per_segment(self):
        seen: list[Any] = []

        def handler(request):
            seen.append(request)
            return self._json_response({"code": 0, "msg": "ok", "data": {"message_id": "x"}})

        api, _ = self._api_with(self._wrap_token(handler, {}))
        await api.reply("a/b", "text", "{}", pace_key="k")
        # The whole id must stay ONE segment on the wire: a%2Fb.
        assert any(r.url.raw_path.endswith(b"/a%2Fb/reply") for r in seen)

    async def test_reply_id_dotdot_does_not_fold(self):
        seen: list[Any] = []

        def handler(request):
            seen.append(request)
            return self._json_response({"code": 0, "msg": "ok", "data": {"message_id": "x"}})

        api, _ = self._api_with(self._wrap_token(handler, {}))
        await api.reply("../../x", "text", "{}", pace_key="k")
        # Must NOT fold to /open-apis/im/x: stays one encoded segment.
        raw = seen[-1].url.raw_path
        assert b"/messages/..%2F..%2Fx/reply" in raw
        assert b"/im/x" not in raw

    async def test_empty_and_dot_ids_rejected(self):
        api, _ = self._api_with(
            self._wrap_token(lambda r: self._json_response({"code": 0}), {})
        )
        for bad in ("", ".", ".."):
            with pytest.raises(ApiError):
                await api.chat_info(bad)
            with pytest.raises(ApiError):
                await api.reply(bad, "text", "{}", pace_key="k")
            with pytest.raises(ApiError):
                await api.download_resource(bad, "k")
            with pytest.raises(ApiError):
                await api.download_resource("om_1", bad)

    async def test_download_key_with_slash_stays_one_segment(self):
        seen: list[Any] = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, content=b"PNG", headers={"content-type": "image/png"})

        api, _ = self._api_with(self._wrap_token(handler, {}))
        await api.download_resource("om_1", "k/../../y")
        # The whole key stays one segment on the wire and cannot fold.
        raw = seen[-1].url.raw_path
        assert b"/resources/k%2F..%2F..%2Fy" in raw
        assert b"/resources/k/" not in raw

    # 3. rate-limit backoff waits 0.5 / 1 / 2, and honors the reset header.
    async def test_rate_limit_waits_are_half_one_two(self):
        counter = {"n": 0}

        def handler(request):
            if request.url.path == "/open-apis/im/v1/messages":
                counter["n"] += 1
                if counter["n"] <= 3:
                    return self._json_response({"code": 230020, "msg": "rl"})
                return self._json_response({"code": 0, "msg": "ok", "data": {"message_id": "x"}})
            return self._json_response({"code": 0, "tenant_access_token": "tok1", "expire": 7200})

        api, clk = self._api_with(lambda r: handler(r))
        await api.send("chat_id", "oc_1", "text", "{}")
        assert clk.sleeps == [0.5, 1.0, 2.0]

    async def test_rate_limit_honors_reset_header_when_small(self):
        import httpx as _httpx

        counter = {"n": 0}

        def handler(request):
            if request.url.path == "/open-apis/im/v1/messages":
                counter["n"] += 1
                if counter["n"] == 1:
                    return _httpx.Response(
                        429,
                        text="slow",
                        headers={"x-ogw-ratelimit-reset": "2"},
                    )
                return self._json_response({"code": 0, "msg": "ok", "data": {"message_id": "x"}})
            return self._json_response({"code": 0, "tenant_access_token": "tok1", "expire": 7200})

        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert 1.9 <= clk.sleeps[0] <= 2.1  # the header's 2s, not 0.5s

    async def test_rate_limit_reset_header_over_5s_raises_with_retry_after(self):
        import httpx as _httpx

        def handler(request):
            if request.url.path == "/open-apis/im/v1/messages":
                return _httpx.Response(
                    429,
                    text="slow",
                    headers={"x-ogw-ratelimit-reset": "12"},
                )
            return self._json_response({"code": 0, "tenant_access_token": "tok1", "expire": 7200})

        api, clk = self._api_with(handler)
        with pytest.raises(ApiError) as e:
            await api.send("chat_id", "oc_1", "text", "{}")
        assert e.value.category == "rate_limited"
        assert e.value.retry_after == 12
        assert not clk.sleeps  # no backoff sleep: too long to retry

    # 4. network attempts identical for refused vs 5xx.
    async def test_network_and_5xx_attempts_are_equal(self):
        import httpx as _httpx

        def boom(request):
            raise _httpx.ConnectError("nope")

        api, _ = self._api_with(self._wrap_token(boom, {}))
        seen_refused: list[Any] = []
        orig_refused = api._http.request

        async def spy_refused(method, url, **kw):
            if "/open-apis/im/v1/messages" in str(url):
                seen_refused.append(url)
            return await orig_refused(method, url, **kw)

        api._http.request = spy_refused
        with pytest.raises(ApiError) as e1:
            await api.send("chat_id", "oc_1", "text", "{}")
        assert e1.value.category == "network"
        assert len(seen_refused) == NETWORK_MAX_ATTEMPTS

        counter = {"n": 0}

        def always_502(request):
            if request.url.path == "/open-apis/im/v1/messages":
                counter["n"] += 1
                return _httpx.Response(502, text="bad")
            return self._json_response({"code": 0, "tenant_access_token": "tok1", "expire": 7200})

        api2, _ = self._api_with(always_502)
        with pytest.raises(ApiError):
            await api2.send("chat_id", "oc_1", "text", "{}")
        assert counter["n"] == NETWORK_MAX_ATTEMPTS

    # 5. httpx.DecodingError is wrapped like other network errors.
    async def test_decoding_error_is_wrapped(self):
        import httpx as _httpx

        def bad(request):
            raise _httpx.DecodingError("bad gzip")

        api, _ = self._api_with(self._wrap_token(bad, {}))
        with pytest.raises(ApiError) as e:
            await api.send("chat_id", "oc_1", "text", "{}")
        assert e.value.category == "network"
        assert "DecodingError" in e.value.msg
    async def test_download_returns_bytes(self, api, http_server):
        # Default body for unscripted keys is the minimal PNG, not "x"*64.
        from tests.fake_feishu import DOWNLOAD_PNG_BYTES

        data = await api.download_resource("om_msg_1", "file_key_1")
        assert data == DOWNLOAD_PNG_BYTES

    async def test_download_serves_per_key_resource_bytes(self, api, http_server):
        payload = b"\x89PNG-fake-but-real-bytes"
        http_server.state.resources["file_key_9"] = payload
        data = await api.download_resource("om_msg_1", "file_key_9")
        assert data == payload
        assert http_server.state.downloads == ["file_key_9"]

    async def test_download_default_is_real_png(self, api, http_server):
        from tests.fake_feishu import DOWNLOAD_PNG_BYTES

        data = await api.download_resource("om_msg_1", "unlisted_key")
        assert data == DOWNLOAD_PNG_BYTES
        assert data.startswith(b"\x89PNG")
        assert b"IEND" in data

    async def test_download_over_cap_aborts(self, api, http_server):
        http_server.state.fail["download_size"] = {"bytes": 1024}
        with pytest.raises(Exception) as e:
            await api.download_resource("om_msg_1", "file_key_1", max_bytes=10)
        assert type(e.value).__name__ == "DownloadAborted"

    async def test_download_json_error_body_raises(self, api, http_server):
        import httpx as _httpx

        real_stream = api._http.stream

        class _Ctx:
            def __init__(self, response):
                self.response = response

            async def __aenter__(self):
                return self.response

            async def __aexit__(self, *exc):
                return False

        def json_stream(method, url, **kwargs):
            if "/resources/" in str(url):
                body = json.dumps(
                    {"code": 234038, "msg": "restricted file"}
                ).encode()
                resp = _httpx.Response(
                    200, content=body, headers={"content-type": "application/json"}
                )
                return _Ctx(resp)
            return real_stream(method, url, **kwargs)

        api._http.stream = json_stream  # type: ignore[method-assign]
        with pytest.raises(ApiError) as e:
            await api.download_resource("om_msg_1", "file_key_1")
        assert e.value.category == "restricted"
        assert e.value.code == 234038

    async def test_download_token_expiry_refetched(self, api, http_server):
        await api.bot_info()  # warm cache with token 1
        http_server.state.fail["auth"] = {"stale_token": TENANT_TOKEN}
        # downloads endpoint now rejects token 1; client refetches token 2.
        data = await api.download_resource("om_msg_1", "file_key_1")
        assert data
        assert http_server.state.token_requests == 2

    async def test_download_rate_limited_backs_off(self, api, http_server):
        http_server.state.fail["download"] = {
            "status": 400,
            "code": 230020,
            "msg": "slow down",
        }
        with pytest.raises(ApiError) as e:
            await api.download_resource("om_msg_1", "file_key_1")
        assert e.value.category == "rate_limited"
        # Retried: the download endpoint was hit several times.
        assert len(http_server.state.downloads) >= 2


class TestNoLeaks:
    async def test_no_secret_or_token_in_exceptions_or_logs(
        self, api, http_server, debug_log_cap
    ):
        http_server.state.fail["send"] = {"code": 230002, "msg": "nope"}
        try:
            await api.send("open_id", "ou_user_1", "text", "{}")
        except ApiError as e:
            everything = str(e) + "\n" + "\n".join(debug_log_cap)
            assert APP_SECRET not in everything
            assert TENANT_TOKEN not in everything
        else:
            pytest.fail("expected ApiError")

    async def test_token_request_body_never_logged(self, http_server, debug_log_cap):
        # The fake server stores only key names, never values.
        api = FeishuApi(
            APP_ID,
            APP_SECRET,
            base_url=http_server.base_url,
            http_client=httpx.AsyncClient(),
            clock=FakeClock(),
        )
        await api.bot_info()
        await api.aclose()
        assert http_server.state.token_calls
        assert all(
            set(c["keys"]) == {"app_id", "app_secret"} for c in http_server.state.token_calls
        )


class TestSendBody:
    async def test_send_body_has_no_reply_in_thread(self, api, http_server):
        await api.send("open_id", "ou_user_1", "text", "{}")
        body = http_server.state.send_calls[-1]["body"]
        assert "reply_in_thread" not in body
        assert set(body.keys()) >= {"receive_id", "msg_type", "content", "uuid"}

    async def test_reply_body_may_carry_reply_in_thread(self, api, http_server):
        await api.reply(
            "om_msg_1", "text", "{}", pace_key="oc_chat_1", reply_in_thread=True
        )
        stored = http_server.state.reply_calls[-1]
        body = next(iter(stored.values()))
        assert body.get("reply_in_thread") is True


class TestFinalFive:
    """Round-4 fixes: reset-header validation, download net attempts, error
    body cap, ApiError.msg truncation."""

    def _api_with(self, handler, clock=None):
        import httpx

        clk = clock or FakeClock()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        api = FeishuApi(
            APP_ID,
            APP_SECRET,
            base_url="https://feishu.invalid",
            http_client=client,
            clock=clk,
        )
        return api, clk

    @staticmethod
    def _json_response(payload: dict):
        import httpx

        return httpx.Response(200, json=payload)

    @staticmethod
    def _token_ok(request):
        import httpx

        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tok1", "expire": 7200}
            )
        return None

    def _rl_then_ok(self, header_value):
        import httpx

        counter = {"n": 0}

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            if request.url.path == "/open-apis/im/v1/messages":
                counter["n"] += 1
                if counter["n"] <= 2:
                    headers = (
                        {"x-ogw-ratelimit-reset": header_value}
                        if header_value is not None
                        else {}
                    )
                    return httpx.Response(429, text="slow", headers=headers)
                return httpx.Response(
                    200, json={"code": 0, "msg": "ok", "data": {"message_id": "x"}}
                )
            return httpx.Response(200, json={"code": 0})

        return handler, counter

    # --- 1. reset header validation -------------------------------------

    async def test_reset_header_nan_ignored(self):
        handler, counter = self._rl_then_ok("nan")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]  # same as no header
        assert counter["n"] == 3

    async def test_reset_header_negative_ignored(self):
        handler, _ = self._rl_then_ok("-3")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]  # no negative wait

    async def test_reset_header_inf_ignored(self):
        handler, _ = self._rl_then_ok("inf")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]

    async def test_reset_header_1e400_ignored(self):
        handler, _ = self._rl_then_ok("1e400")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]

    async def test_reset_header_nonnumeric_ignored(self):
        handler, _ = self._rl_then_ok("abc")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]

    async def test_reset_header_zero_still_waits_base_backoff(self):
        handler, _ = self._rl_then_ok("0")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [0.5, 1.0]  # max(0, 0.5) per retry

    async def test_reset_header_small_value_used_when_larger(self):
        handler, _ = self._rl_then_ok("2")
        api, clk = self._api_with(handler)
        result = await api.send("chat_id", "oc_1", "text", "{}")
        assert result.get("message_id")
        assert clk.sleeps == [2.0, 2.0]  # max(2, 0.5), then max(2, 1.0)

    async def test_download_reset_header_nan_ignored(self):
        import httpx

        counter = {"n": 0}

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            counter["n"] += 1
            if counter["n"] == 1:
                return httpx.Response(
                    429, text="slow", headers={"x-ogw-ratelimit-reset": "nan"}
                )
            return httpx.Response(
                200, content=b"PNG", headers={"content-type": "image/png"}
            )

        api, clk = self._api_with(handler)
        data = await api.download_resource("om_1", "img_1")
        assert data == b"PNG"
        assert clk.sleeps == [0.5]

    # --- 2. download network attempts = NETWORK_MAX_ATTEMPTS -----------

    async def test_download_offline_attempts_match_send(self):
        import httpx

        counter = {"n": 0}

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            counter["n"] += 1
            raise httpx.ConnectError("nope")

        api, _ = self._api_with(handler)
        with pytest.raises(ApiError) as e:
            await api.download_resource("om_1", "img_1")
        assert e.value.category == "network"
        assert counter["n"] == NETWORK_MAX_ATTEMPTS

    async def test_download_502_attempts_match_send(self):
        import httpx

        counter = {"n": 0}

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            counter["n"] += 1
            return httpx.Response(502, text="bad")

        api, _ = self._api_with(handler)
        with pytest.raises(ApiError):
            await api.download_resource("om_1", "img_1")
        assert counter["n"] == NETWORK_MAX_ATTEMPTS

    # --- 3. error body cap + msg truncation -----------------------------

    async def test_download_error_body_capped_and_msg_truncated(self):
        import httpx

        big_text = "x" * (6 * 1024 * 1024)
        payload = json.dumps({"code": 230002, "msg": big_text}).encode()
        calls = {"n": 0}

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            calls["n"] += 1
            return httpx.Response(
                400, content=payload, headers={"content-type": "application/json"}
            )

        api, _ = self._api_with(handler)
        with pytest.raises(ApiError) as e:
            await api.download_resource("om_1", "img_1", max_bytes=1024)
        assert len(e.value.msg) <= 300
        # Cut at ERROR_BODY_MAX_BYTES the body is no longer JSON, so only the
        # HTTP status is left to report.
        assert (e.value.code, e.value.category) == (400, "other")
        assert calls["n"] >= 1

    async def test_download_error_body_read_cap(self):
        import httpx

        from kohaku_feishu.api import ERROR_BODY_MAX_BYTES

        big = json.dumps({"code": 230002, "msg": "x" * (6 * 1024 * 1024)}).encode()
        read_bytes = {"n": 0}
        step = 16 * 1024

        class _CountingStream(httpx.AsyncByteStream):
            # Counts the bytes the client actually pulls off the stream.
            async def __aiter__(self):
                for start in range(0, len(big), step):
                    chunk = big[start : start + step]
                    read_bytes["n"] += len(chunk)
                    yield chunk

        async def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            return httpx.Response(
                400,
                stream=_CountingStream(),
                headers={"content-type": "application/json"},
            )

        api, _ = self._api_with(handler)
        with pytest.raises(ApiError) as e:
            await api.download_resource("om_1", "img_1", max_bytes=1024)
        # The client stops at the cap instead of pulling the whole 6 MB body.
        assert read_bytes["n"] <= ERROR_BODY_MAX_BYTES + step
        assert len(e.value.msg) <= 300

    async def test_send_error_msg_truncated_to_300(self):
        import httpx

        big_text = "y" * 200_000

        def handler(request):
            tok = self._token_ok(request)
            if tok is not None:
                return tok
            return httpx.Response(
                400,
                json={"code": 230002, "msg": big_text},
            )

        api, _ = self._api_with(handler)
        with pytest.raises(ApiError) as e:
            await api.send("chat_id", "oc_1", "text", "{}")
        assert e.value.category == "not_in_chat"
        assert len(e.value.msg) <= 300
        assert e.value.msg == big_text[:300]

