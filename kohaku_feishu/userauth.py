"""Asking a person for access to their own things in Feishu, with no callback address.

The device-code way (RFC 8628) as Feishu's own open-source programs use it. The open
platform documents have no page for it; the addresses and fields are those of
``larksuite/openclaw-lark`` (``src/core/device-flow.ts``) and ``larksuite/cli``
(``internal/auth``), read on 2026-12-28:

1. ``POST accounts.feishu.cn/oauth/v1/device_authorization``: HTTP Basic with the
   app id and secret, form ``client_id`` and ``scope``. The answer has a link for
   the person and a ``device_code`` for us.
2. ``POST open.feishu.cn/open-apis/authen/v2/oauth/token`` with
   ``grant_type=urn:ietf:params:oauth:grant-type:device_code`` every few seconds
   until the person agreed, refused, or the code ran out.

Documented by Feishu: the refresh (same token address, ``grant_type=refresh_token``;
a refresh token works once) and ``/open-apis/authen/v1/user_info``. Not documented:
``/oauth/v1/revoke``, which ``larksuite/cli`` uses to log out.

Only this computer calls out. Secrets travel in headers and bodies, never in an
address. Nothing here logs a token, a code or a server's words, and ``str()`` of
an error has none of them.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from kohakuterrarium.utils.logging import get_logger

from .api import DEFAULT_BASE_URL, Clock, SystemClock
from .errors import FeishuError

logger = get_logger("kohaku_feishu.userauth")

__all__ = ["OFFLINE", "DeviceCode", "Tokens", "UserAuth", "UserAuthError", "accounts_base"]

DEVICE_PATH = "/oauth/v1/device_authorization"
REVOKE_PATH = "/oauth/v1/revoke"
TOKEN_PATH = "/open-apis/authen/v2/oauth/token"
USER_INFO_PATH = "/open-apis/authen/v1/user_info"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
# without it Feishu gives no refresh token, and the person agrees anew every two hours
OFFLINE = "offline_access"

# what the server says of time is taken within these bounds only
_CODE_LIFE = (30.0, 1800.0, 240.0)  # least, most, when it says nothing
_INTERVAL = (1.0, 60.0, 5.0)
_SLOWER_BY = 5.0
_ACCESS_LIFE = 7200.0
_REFRESH_LIFE = 604800.0
_DETAIL_MAX = 200

# The token address (获取 user_access_token, v3 page): what a code means for us.
# 20096 is not on that page. Real Feishu gave it, beside the error "access_denied",
# while a version of the app waited for the company's approval: nobody had said no.
_APP = frozenset({20002, 20009, 20036, 20048, 20069, 20096})  # the app may not, or not yet
_PERSON = frozenset({20008, 20010, 20066})  # this person may not use the app
_SCOPE = frozenset({20027, 20067, 20068})  # asked for what the app was not given
_TEMPORARY = frozenset({20050, 20072})


class UserAuthError(FeishuError):
    """A step of the authorization did not work.

    ``kind``: ``network`` · ``temporary`` (Feishu's side, try later) · ``app`` (the app
    may not do this) · ``scope`` (a permission is not switched on for the app) ·
    ``person`` (this person may not use the app) · ``denied`` (they said no) ·
    ``expired`` (nobody agreed in time) · ``gone`` (what they once allowed no longer
    holds: they must agree anew) · ``other``.

    ``error`` and ``detail`` are the server's words, for a person who debugs: never
    logged, never in ``str()``.
    """

    def __init__(
        self, kind: str, *, code: int | None = None, error: str = "", detail: str = ""
    ) -> None:
        numbered = "" if code is None else f" code={code}"
        super().__init__(f"feishu user authorization: {kind}{numbered}")
        self.kind = kind
        self.code = code
        self.error = error[:_DETAIL_MAX]
        self.detail = detail[:_DETAIL_MAX]


@dataclass(frozen=True)
class DeviceCode:
    """One request to a person: the link is theirs, the device code ours."""

    device_code: str
    user_code: str
    link: str
    expires_in: float
    interval: float

    def __repr__(self) -> str:
        return f"DeviceCode(expires_in={self.expires_in:.0f}, device_code=***)"


@dataclass(frozen=True)
class Tokens:
    """What Feishu handed out for one person."""

    access_token: str
    refresh_token: str
    expires_in: float
    refresh_expires_in: float
    scopes: tuple[str, ...]

    def __repr__(self) -> str:
        return f"Tokens(scopes={self.scopes!r}, tokens=***)"


def accounts_base(base_url: str) -> str:
    """Where the accounts live for an open platform address: ``open.X`` → ``accounts.X``."""
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    if not host.startswith("open."):
        return base_url.rstrip("/")
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://accounts.{host[len('open.'):]}{port}"


def _number(value: Any, least: float, most: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number <= 0:  # NaN, zero, negative
        return default
    return min(max(number, least), most)


def _words(data: dict, key: str) -> str:
    value = data.get(key)
    return value if isinstance(value, str) else ""


def _code(data: dict) -> int | None:
    value = data.get("code")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _kind(status: int, data: dict, *, refreshing: bool = False) -> str:
    """What an answer that is no success means."""
    code, error = _code(data), _words(data, "error")
    if code in _TEMPORARY or status >= 500:
        return "temporary"
    if code in _APP or error in ("invalid_client", "unauthorized_client", "unsupported_grant_type"):
        return "app"
    if code in _SCOPE or error == "invalid_scope":
        return "scope"
    if code in _PERSON:
        return "person"
    if error == "access_denied":
        return "denied"
    if refreshing:
        # every other refusal of a refresh token: it is used up, run out or taken back
        return "gone" if 400 <= status < 500 else "other"
    if error in ("expired_token", "invalid_grant"):
        return "expired"
    return "other"


class UserAuth:
    """The authorization calls of one app. Holds no person's token."""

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
        self._open = base_url.rstrip("/")
        self._accounts = accounts_base(self._open)
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=False, timeout=httpx.Timeout(30.0)
        )
        self.clock = clock or SystemClock()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    # ── one request ────────────────────────────────────────────────

    def _basic(self) -> dict[str, str]:
        pair = f"{self._app_id}:{self._app_secret}".encode()
        return {"Authorization": "Basic " + base64.b64encode(pair).decode()}

    async def _call(self, method: str, url: str, **kwargs: Any) -> tuple[int, dict]:
        """The status and the JSON object of an answer; ``{}`` when it is none."""
        try:
            response = await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise UserAuthError("network", detail=type(exc).__name__) from None
        try:
            data = response.json()
        except ValueError:
            data = {}
        return response.status_code, data if isinstance(data, dict) else {}

    def _refused(self, status: int, data: dict, *, refreshing: bool = False) -> UserAuthError:
        return UserAuthError(
            _kind(status, data, refreshing=refreshing),
            code=_code(data),
            error=_words(data, "error"),
            detail=_words(data, "error_description") or _words(data, "msg"),
        )

    @staticmethod
    def _tokens(status: int, data: dict) -> Tokens | None:
        """The tokens of an answer, only if it is a plain success."""
        access = _words(data, "access_token")
        if status != 200 or not access or _words(data, "error") or _code(data) not in (None, 0):
            return None
        refresh = _words(data, "refresh_token")
        return Tokens(
            access_token=access,
            refresh_token=refresh,
            expires_in=_number(data.get("expires_in"), 1.0, 30 * 86400.0, _ACCESS_LIFE),
            refresh_expires_in=(
                _number(data.get("refresh_token_expires_in"), 1.0, 400 * 86400.0, _REFRESH_LIFE)
                if refresh
                else 0.0
            ),
            scopes=tuple(sorted(set(_words(data, "scope").split()))),
        )

    # ── the steps ──────────────────────────────────────────────────

    async def ask(self, scopes: Iterable[str]) -> DeviceCode:
        """Get a link for a person to agree to ``scopes`` (and to staying agreed)."""
        scope = " ".join(sorted({*scopes, OFFLINE}))
        status, data = await self._call(
            "POST",
            self._accounts + DEVICE_PATH,
            data={"client_id": self._app_id, "scope": scope},
            headers=self._basic(),
        )
        device_code = _words(data, "device_code")
        link = _words(data, "verification_uri_complete") or _words(data, "verification_uri")
        if status != 200 or _words(data, "error") or not device_code or not link:
            raise self._refused(status, data)
        return DeviceCode(
            device_code=device_code,
            user_code=_words(data, "user_code"),
            link=link,
            expires_in=_number(data.get("expires_in"), *_CODE_LIFE),
            interval=_number(data.get("interval"), *_INTERVAL),
        )

    async def wait(self, code: DeviceCode) -> Tokens:
        """Ask until the person agreed. Raises ``denied`` or ``expired`` otherwise."""
        interval = code.interval
        deadline = self.clock.time() + code.expires_in
        while True:
            await self.clock.sleep(interval)
            if self.clock.time() >= deadline:
                raise UserAuthError("expired")
            try:
                status, data = await self._call(
                    "POST",
                    self._open + TOKEN_PATH,
                    data={
                        "grant_type": DEVICE_GRANT,
                        "device_code": code.device_code,
                        "client_id": self._app_id,
                        "client_secret": self._app_secret,
                    },
                )
            except UserAuthError:  # the network: the person may still be agreeing
                interval = min(interval + 1.0, _INTERVAL[1])
                continue
            tokens = self._tokens(status, data)
            if tokens is not None:
                return tokens
            error = _words(data, "error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval = min(interval + _SLOWER_BY, _INTERVAL[1])
                continue
            refused = self._refused(status, data)
            if refused.kind == "temporary":
                interval = min(interval + 1.0, _INTERVAL[1])
                continue
            raise refused

    async def refresh(self, refresh_token: str) -> Tokens:
        """Trade a refresh token for new tokens. It works once: keep the new one first."""
        status, data = await self._call(
            "POST",
            self._open + TOKEN_PATH,
            json={
                "grant_type": "refresh_token",
                "client_id": self._app_id,
                "client_secret": self._app_secret,
                "refresh_token": refresh_token,
            },
        )
        tokens = self._tokens(status, data)
        if tokens is None:
            raise self._refused(status, data, refreshing=True)
        return tokens

    async def who(self, access_token: str) -> str:
        """The open_id of the person a token belongs to."""
        status, data = await self._call(
            "GET",
            self._open + USER_INFO_PATH,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        inner = data.get("data")
        open_id = _words(inner, "open_id") if isinstance(inner, dict) else ""
        if status != 200 or _code(data) != 0 or not open_id:
            raise UserAuthError("temporary" if status >= 500 else "other", code=_code(data))
        return open_id

    async def revoke(self, token: str, hint: str = "refresh_token") -> bool:
        """Tell Feishu a token no longer counts. False when that could not be done:
        the token then lives until it runs out by itself.
        """
        if not token:
            return False
        try:
            status, data = await self._call(
                "POST",
                self._accounts + REVOKE_PATH,
                data={"client_id": self._app_id, "token": token, "token_type_hint": hint},
                headers=self._basic(),
            )
        except UserAuthError:
            return False
        done = status == 200 and not _words(data, "error") and _code(data) in (None, 0)
        if not done:
            logger.warning(
                "a token was not taken back at Feishu: status %s, code %s", status, _code(data)
            )
        return done
