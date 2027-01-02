"""Feishu Open Platform REST client (token cache + IM endpoints).

Endpoints and parameters follow the open platform docs (open.feishu.cn/document):
- tenant_access_token: authentication-management_access-token_…internal.md
  (POST /open-apis/auth/v3/tenant_access_token/internal; response fields
  tenant_access_token, expire). That page lists no endpoint-specific error
  codes — it defers to the general list (generic_errors.md).
- send: msg_create.md (POST /open-apis/im/v1/messages?receive_id_type=…)
- reply: reply.md (POST /open-apis/im/v1/messages/:message_id/reply; the
  reply_in_thread body field belongs to reply, not send)
- upload_image: image_create.md (POST /open-apis/im/v1/images, multipart)
- download_resource: get-2.md (GET /open-apis/im/v1/messages/:message_id/
  resources/:file_key; binary stream on success)
- bot_info: bot_info.md (GET /open-apis/bot/v3/info)
- chat_info: group_chat_get-2.md (GET /open-apis/im/v1/chats/:chat_id)

Error codes and their meaning (sources: generic_errors.md / endpoint docs):
- Rate limited (back off and retry, same uuid): 230020 (msg_create.md),
  99991400, 1000004, 1000005 (generic_errors.md).
- Token invalid/expired (drop cache, refetch once): 99991663
  (generic_errors.md).
- Bad credentials (no retry, no refetch): 10015, 10005, 10012, 10013,
  10014, 11209 (generic_errors.md).
- No scope: 99991672, 230027; not in chat: 230002/234004/10030;
  recalled: 230011; not available: 230013; restricted: 234038.
- HTTP 429 with no body code also counts as rate_limited.

Behaviors:
- token cached with early refresh (margin = min(300s, expire/3));
- concurrent callers share one fetch;
- token-invalid (99991663) drops the cache only if the failing token is
  still the cached one, so N concurrent failures refetch once;
- per-conversation pacing shared by send and reply (pace_key);
- rate-limited requests retry with exponential backoff, same uuid; a usable
  x-ogw-ratelimit-reset header (finite, >= 0) can only lengthen a wait;
- network errors and HTTP 5xx wrap into ApiError category "network"
  (type name only) and retry a bounded number of times with the same uuid;
- downloads stream with a hard size cap, share the token retry/backoff
  policy, and reject JSON error bodies delivered with HTTP 200; error bodies
  are read only up to ERROR_BODY_MAX_BYTES;
- path parameters are URL-quoted (values come from external messages).

Secrets, tokens, connection URLs' query strings and message bodies never
appear in log lines or exception text.
"""

from __future__ import annotations

import asyncio
import json as json_lib
import logging
import math
import time
import uuid as uuid_lib
from collections import defaultdict
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from .errors import ApiError, DownloadAborted, ErrorCategory, categorize

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_BASE_URL", "MAX_DOWNLOAD_BYTES", "FeishuApi"]

DEFAULT_BASE_URL = "https://open.feishu.cn"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"

# msg_create.md: per-user send limit is 5 QPS. Stay safely under it locally.
PER_CONVERSATION_MIN_INTERVAL = 0.25  # 4 QPS per conversation
_PACE_TABLE_MAX = 1024  # bound the pacing table

# Retry policy: rate limit and network/5xx retry with exponential backoff.
RATE_LIMIT_MAX_ATTEMPTS = 3
RATE_LIMIT_BASE_DELAY = 0.5
# x-ogw-ratelimit-reset above this many seconds: do not retry, raise with
# retry_after (官方 frequency-control guide).
RATE_LIMIT_RESET_MAX = 5.0
NETWORK_MAX_ATTEMPTS = 2
NETWORK_BASE_DELAY = 0.25

# get-2.md: resources up to 100 MB; we cap lower for bot purposes.
MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024
# An error answer to a download is read only this far (max_bytes does not
# cover it); anything longer is treated like a body that is not JSON.
ERROR_BODY_MAX_BYTES = 64 * 1024


class Clock(Protocol):
    def time(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def time(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _TokenState:
    __slots__ = ("expire", "fetched_at", "token")

    def __init__(self) -> None:
        self.token: str = ""
        self.expire: float = 0.0
        self.fetched_at: float = 0.0

    def valid(self, now: float) -> bool:
        if not self.token:
            return False
        margin = min(300.0, max(self.expire, 1.0) / 3.0)
        age = now - self.fetched_at
        return age < max(self.expire - margin, 0.0)


class FeishuApi:
    """Async REST client for one Feishu app (app_id + app_secret)."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=False, timeout=httpx.Timeout(30.0)
        )
        self._clock = clock or SystemClock()
        self._token = _TokenState()
        self._token_lock = asyncio.Lock()
        self._pace_lock = asyncio.Lock()
        self._last_send: defaultdict[str, float] = defaultdict(float)

    @property
    def base_url(self) -> str:
        """The open platform address this client talks to."""
        return self._base_url

    # ------------------------------------------------------------------
    # token
    # ------------------------------------------------------------------

    async def _get_token(
        self, *, force: bool = False, force_if_stale_token: str | None = None
    ) -> str:
        """Return a current tenant_access_token; concurrent callers fetch once.

        ``force_if_stale_token``: refetch only when the cached token is still
        the one that failed; concurrent failures on the same token then share
        one refetch instead of N.
        """
        now = self._clock.time()
        if force_if_stale_token is None and not force and self._token.valid(now):
            return self._token.token
        async with self._token_lock:
            now = self._clock.time()
            if force_if_stale_token is not None:
                if self._token.token != force_if_stale_token:
                    # Another caller already refreshed (or dropped) it.
                    if self._token.valid(now):
                        return self._token.token
                    # Fall through to a fresh fetch below.
                else:
                    self._token = _TokenState()
            elif not force and self._token.valid(now):
                return self._token.token
            response = None
            try:
                response = await self._request_raw(
                    "POST",
                    self._base_url + TOKEN_PATH,
                    json={"app_id": self._app_id, "app_secret": self._app_secret},
                )
            except httpx.HTTPError as e:
                raise ApiError(
                    -1,
                    type(e).__name__,
                    "tenant_access_token",
                    "network",
                ) from e
            body = _safe_json(response)
            if response.status_code == 200 and body and _code_of(body) == 0:
                token = str(body.get("tenant_access_token") or "")
                expire = _to_float(body.get("expire"))
                if token and expire and expire > 0:
                    self._token.token = token
                    self._token.expire = expire
                    self._token.fetched_at = self._clock.time()
                    return token
                raise ApiError(-1, "token response missing fields", "tenant_access_token")
            code = _code_of(body) or response.status_code
            raise ApiError(
                int(code),
                str((body or {}).get("msg") or "token request failed"),
                "tenant_access_token",
                categorize(int(code), response.status_code),
                http_status=response.status_code,
            )

    def _drop_cached_token(self, token: str) -> None:
        """Invalidate only if the failing token is still the cached one.

        With N concurrent requests failing on the same stale token, only the
        first drop matters; the rest see a fresh token and refetch once.
        """
        if self._token.token and self._token.token == token:
            self._token = _TokenState()

    # ------------------------------------------------------------------
    # raw request + bounded retries
    # ------------------------------------------------------------------

    async def _request_raw(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self._http.request(
            method,
            url,
            params=params,
            json=json,
            data=data,
            files=files,
            headers=headers,
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        max_attempts: int = 1,
        network_attempts: int = 1,
    ) -> dict[str, Any]:
        """Send one API request with bounded retry on rate limit / network.

        ``path`` must already be fully built: external ids are embedded via
        ``_quote_id`` (one percent-encoded segment each, "/"→%2F, traversal
        ids refused) so the caller's f-string is safe to send as-is.
        """
        attempt = 0
        net_attempt = 0
        while True:
            token = await self._get_token()
            net_attempt += 1
            try:
                response = await self._http.request(
                    method,
                    self._base_url + path,
                    params=params,
                    json=json_body,
                    data=data,
                    files=files,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as e:
                if net_attempt < network_attempts:
                    delay = NETWORK_BASE_DELAY * (2 ** (net_attempt - 1))
                    logger.info(
                        "feishu api network error on %s (%s); retrying",
                        endpoint,
                        type(e).__name__,
                    )
                    await self._clock.sleep(delay)
                    continue
                raise ApiError(-1, type(e).__name__, endpoint, "network") from e
            body = _safe_json(response)
            code = _code_of(body)
            if response.status_code == 200 and code == 0:
                return body
            category = categorize(int(code or response.status_code), response.status_code)
            if category in ("rate_limited", "temporary") and attempt < max_attempts:
                # temporary (e.g. 234019): transient server-side condition;
                # back off and retry a bounded number of times, same as rate
                # limited.
                #
                # Rate limiting (官方 api-call-guide/frequency-control): HTTP
                # 429 (legacy 400), code 99991400, header
                # x-ogw-ratelimit-reset = suggested seconds. Honor it when
                # ≤ RATE_LIMIT_RESET_MAX (5s); longer waits abort the retries
                # and raise with retry_after instead. A wait is never shorter
                # than our own backoff, so a header of 0 cannot hot-loop.
                reset = _ratelimit_reset(response)
                if reset is not None and reset > RATE_LIMIT_RESET_MAX:
                    raise ApiError(
                        int(code or response.status_code or 0),
                        str((body or {}).get("msg") or response.reason_phrase or "rate limited"),
                        endpoint,
                        category,
                        http_status=response.status_code,
                        retry_after=reset,
                    )
                delay = max(reset or 0.0, RATE_LIMIT_BASE_DELAY * (2**attempt))
                logger.info(
                    "feishu api %s on %s; backing off",
                    category,
                    endpoint,
                )
                await self._clock.sleep(delay)
                attempt += 1
                continue
            if (
                category == "network"
                or response.status_code >= 500
            ) and net_attempt < network_attempts:
                await self._clock.sleep(NETWORK_BASE_DELAY * (2 ** (net_attempt - 1)))
                continue
            raise ApiError(
                int(code or response.status_code or 0),
                str((body or {}).get("msg") or response.reason_phrase or "request failed"),
                endpoint,
                category,
                http_status=response.status_code,
            )

    async def _request_json_with_token_retry(
        self,
        method: str,
        path: str,
        *,
        endpoint: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Request; on token-invalid (99991663) refetch token once and retry."""
        token = await self._get_token()
        try:
            return await self._request_json(method, path, endpoint=endpoint, **kwargs)
        except ApiError as e:
            if e.category == "auth":
                await self._get_token(force_if_stale_token=token)
                return await self._request_json(method, path, endpoint=endpoint, **kwargs)
            raise

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    async def bot_info(self) -> dict[str, Any]:
        """GET /open-apis/bot/v3/info — bot's own open_id, name, status."""
        body = await self._request_json_with_token_retry(
            "GET", "/open-apis/bot/v3/info", endpoint="bot_info"
        )
        return dict(body.get("bot") or {})

    async def chat_info(self, chat_id: str) -> dict[str, Any]:
        """GET /open-apis/im/v1/chats/:chat_id — group name, description, etc."""
        try:
            chat_segment = _quote_id(chat_id)
        except ValueError as e:
            raise ApiError(-1, str(e), "chat_info", "other") from e
        body = await self._request_json_with_token_retry(
            "GET",
            f"/open-apis/im/v1/chats/{chat_segment}",
            endpoint="chat_info",
        )
        return dict(body.get("data") or {})

    async def user_name(self, open_id: str) -> str:
        """GET /open-apis/contact/v3/users/:id — the display name, "" when the
        app may not read names. Everything else in the answer is dropped here.
        """
        try:
            user_segment = _quote_id(open_id)
        except ValueError as e:
            raise ApiError(-1, str(e), "get_user", "other") from e
        body = await self._request_json_with_token_retry(
            "GET",
            f"/open-apis/contact/v3/users/{user_segment}",
            params={"user_id_type": "open_id"},
            endpoint="get_user",
        )
        user = (body.get("data") or {}).get("user") or {}
        return str(user.get("name") or "")

    async def send(
        self,
        receive_id_type: str,
        receive_id: str,
        msg_type: str,
        content: str,
        *,
        pace_key: str | None = None,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        """POST /open-apis/im/v1/messages?receive_id_type=… — send a message.

        ``pace_key`` is the conversation key for local rate limiting (the
        chat_id or the peer open_id); send and reply share one budget per
        conversation. Defaults to ``receive_id``.

        A dedup uuid is generated when none is given; rate-limit and network
        retries reuse the same uuid so the server deduplicates.
        """
        if uuid is None:
            uuid = str(uuid_lib.uuid4())
        body: dict[str, Any] = {
            "receive_id": receive_id,
            "msg_type": msg_type,
            "content": content,
            "uuid": uuid,
        }
        await self._pace(pace_key or receive_id)
        result = await self._request_json_with_token_retry(
            "POST",
            "/open-apis/im/v1/messages",
            endpoint="send_message",
            params={"receive_id_type": receive_id_type},
            json_body=body,
            max_attempts=RATE_LIMIT_MAX_ATTEMPTS,
            network_attempts=NETWORK_MAX_ATTEMPTS,
        )
        return dict(result.get("data") or {})

    async def reply(
        self,
        message_id: str,
        msg_type: str,
        content: str,
        *,
        pace_key: str,
        uuid: str | None = None,
        reply_in_thread: bool | None = None,
    ) -> dict[str, Any]:
        """POST /open-apis/im/v1/messages/:message_id/reply — reply to a message.

        ``pace_key`` (required) shares the local rate budget with send for
        the same conversation.
        """
        if uuid is None:
            uuid = str(uuid_lib.uuid4())
        body: dict[str, Any] = {
            "msg_type": msg_type,
            "content": content,
            "uuid": uuid,
        }
        if reply_in_thread is not None:
            body["reply_in_thread"] = reply_in_thread
        await self._pace(pace_key)
        try:
            id_segment = _quote_id(message_id)
        except ValueError as e:
            raise ApiError(-1, str(e), "reply_message", "other") from e
        result = await self._request_json_with_token_retry(
            "POST",
            f"/open-apis/im/v1/messages/{id_segment}/reply",
            endpoint="reply_message",
            json_body=body,
            max_attempts=RATE_LIMIT_MAX_ATTEMPTS,
            network_attempts=NETWORK_MAX_ATTEMPTS,
        )
        return dict(result.get("data") or {})

    async def upload_image(self, image_bytes: bytes, *, image_type: str = "message") -> str:
        """POST /open-apis/im/v1/images — returns the image_key."""
        result = await self._request_json_with_token_retry(
            "POST",
            "/open-apis/im/v1/images",
            endpoint="upload_image",
            data={"image_type": image_type},
            files={"image": ("image", image_bytes, "application/octet-stream")},
        )
        data = result.get("data") or {}
        image_key = str(data.get("image_key") or "")
        if not image_key:
            raise ApiError(-1, "upload response missing image_key", "upload_image")
        return image_key

    async def download_resource(
        self,
        message_id: str,
        file_key: str,
        *,
        resource_type: str = "image",
        max_bytes: int = MAX_DOWNLOAD_BYTES,
    ) -> bytes:
        """GET /open-apis/im/v1/messages/:message_id/resources/:file_key.

        Streams with a hard size cap; exceeding it aborts the download.
        Shares token retry and rate-limit backoff with the other endpoints.
        An HTTP 200 body that is a JSON error object raises ApiError instead
        of being returned as resource bytes.
        """
        try:
            path = (
                "/open-apis/im/v1/messages/"
                f"{_quote_id(message_id)}"
                f"/resources/{_quote_id(file_key)}"
            )
        except ValueError as e:
            raise ApiError(-1, str(e), "download_resource", "other") from e
        attempt = 0
        net_attempt = 0
        auth_attempt = 0
        while True:
            token = await self._get_token()
            outcome = await self._download_once(
                path, resource_type, token, max_bytes=max_bytes
            )
            if isinstance(outcome, bytes):
                return outcome
            # outcome is an error dict: decide retry or raise outside the
            # stream context (token refetch must not run inside an open
            # response, or the connection pool deadlocks).
            code, category, msg, status, reset = outcome
            if category == "auth":
                if auth_attempt == 0:
                    # Refetch the token once; a second auth rejection raises —
                    # matching _request_json_with_token_retry (no infinite
                    # loop when the token is always rejected).
                    await self._get_token(force_if_stale_token=token)
                    auth_attempt += 1
                    continue
                raise ApiError(int(code), msg, "download_resource", category, http_status=status)
            if category in ("rate_limited", "temporary") and attempt < RATE_LIMIT_MAX_ATTEMPTS:
                # temporary: transient (234019) — bounded backoff like rate
                # limited. The
                # x-ogw-ratelimit-reset header is honored up to
                # RATE_LIMIT_RESET_MAX and never shortens the backoff, same as
                # _request_json.
                if reset is not None and reset > RATE_LIMIT_RESET_MAX:
                    raise ApiError(
                        int(code),
                        msg,
                        "download_resource",
                        category,
                        http_status=status,
                        retry_after=reset,
                    )
                await self._clock.sleep(
                    max(reset or 0.0, RATE_LIMIT_BASE_DELAY * (2**attempt))
                )
                attempt += 1
                continue
            if category == "network" or (status or 0) >= 500:
                # NETWORK_MAX_ATTEMPTS counts requests, not retries.
                net_attempt += 1
                if net_attempt < NETWORK_MAX_ATTEMPTS:
                    await self._clock.sleep(NETWORK_BASE_DELAY * (2 ** (net_attempt - 1)))
                    continue
            raise ApiError(int(code), msg, "download_resource", category, http_status=status)

    async def _download_once(
        self, path: str, resource_type: str, token: str, *, max_bytes: int
    ) -> bytes | tuple[int, ErrorCategory, str, int | None, float | None]:
        """One download attempt. Returns bytes on success, or an error tuple
        (code, category, msg, http_status, ratelimit_reset) to retry/raise."""
        try:
            async with self._http.stream(
                "GET",
                self._base_url + path,
                params={"type": resource_type},
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status_code != 200 or self._download_is_json_error(response):
                    body = await _read_error_body(response) or {}
                    code = _code_of(body) or response.status_code or 0
                    category = categorize(int(code), response.status_code)
                    reason = response.reason_phrase or "download failed"
                    return (
                        int(code),
                        category,
                        str(body.get("msg") or reason),
                        response.status_code,
                        _ratelimit_reset(response),
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise DownloadAborted(
                            f"download exceeded {max_bytes} bytes (resource aborted)"
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as e:
            return -1, "network", type(e).__name__, None, None

    # ------------------------------------------------------------------
    # housekeeping
    # ------------------------------------------------------------------

    async def _pace(self, pace_key: str) -> None:
        """Local per-conversation pacing below the documented 5 QPS.

        Reservation-first: the slot is claimed under a lock before sleeping,
        so concurrent senders serialize instead of racing to the same slot.
        """
        async with self._pace_lock:
            now = self._clock.time()
            last = self._last_send.get(pace_key, 0.0)
            wait = last + PER_CONVERSATION_MIN_INTERVAL - now
            reserved_at = max(now, last + PER_CONVERSATION_MIN_INTERVAL)
            self._last_send[pace_key] = reserved_at
            self._trim_pace_table(now)
        if wait > 0:
            await self._clock.sleep(wait)

    def _trim_pace_table(self, now: float) -> None:
        if len(self._last_send) > _PACE_TABLE_MAX:
            horizon = now - PER_CONVERSATION_MIN_INTERVAL * 4
            for key in [k for k, v in self._last_send.items() if v < horizon]:
                del self._last_send[key]

    @staticmethod
    def _download_is_json_error(response: httpx.Response) -> bool:
        """True when a 200 response is actually a JSON error object."""
        if "application/json" not in response.headers.get("content-type", "").lower():
            return False
        # Header-level check only; the body is read by the caller.
        return True

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def error_category(self, error: ApiError) -> ErrorCategory:
        return error.category


def _quote_id(value: str) -> str:
    """Percent-encode an external id as ONE path segment (safe="").

    An id containing "/" becomes %2F (still one segment for the server) and
    can never fold into another path. Empty, "." and ".." are refused —
    they cannot name a Feishu resource and would risk path traversal.
    """
    if value in ("", ".", ".."):
        raise ValueError(f"invalid path id: {value!r}")
    return quote(value, safe="")


def _ratelimit_reset(response: httpx.Response) -> float | None:
    """x-ogw-ratelimit-reset header as seconds.

    None, as if the header were absent, unless it is a finite number >= 0.
    """
    raw = response.headers.get("x-ogw-ratelimit-reset")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


async def _read_error_body(response: httpx.Response) -> dict[str, Any] | None:
    """The JSON object of a streamed error answer, or None.

    Stops pulling at ERROR_BODY_MAX_BYTES; a body cut there does not parse.
    """
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        raw += chunk
        if len(raw) >= ERROR_BODY_MAX_BYTES:
            break
    try:
        body = json_lib.loads(raw[:ERROR_BODY_MAX_BYTES])
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _safe_json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _code_of(body: dict[str, Any] | None) -> int | None:
    if body is None:
        return None
    raw = body.get("code")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw)
    return None


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
