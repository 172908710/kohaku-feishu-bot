"""The calls that ask a person for access in their own name (``userauth``)."""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qsl

import httpx
import pytest

from kohaku_feishu import userauth
from kohaku_feishu.userauth import DeviceCode, Tokens, UserAuth, UserAuthError, accounts_base
from tests.test_api import FakeClock

pytestmark = [pytest.mark.timeout(60)]

APP = "cli_testapp0001"
SECRET = "APP-SECRET-0123456789abcdef"
DEVICE = "DEVICE-CODE-0123456789"
USER_CODE = "WXYZ-1234"
LINK = "https://accounts.feishu.cn/oauth/v1/device/verify?flow_id=FLOW-0123456789"
ACCESS = "u-ACCESS-0123456789"
REFRESH = "ur-REFRESH-0123456789"
ALICE = "ou_alice0000000000000000000000001"
SECRETS = (SECRET, DEVICE, USER_CODE, "FLOW-0123456789", ACCESS, REFRESH, ALICE)

DEVICE_ANSWER = {
    "device_code": DEVICE,
    "user_code": USER_CODE,
    "verification_uri": "https://accounts.feishu.cn/oauth/v1/device/verify",
    "verification_uri_complete": LINK,
    "expires_in": 240,
    "interval": 5,
}
TOKEN_ANSWER = {
    "code": 0,
    "access_token": ACCESS,
    "expires_in": 7200,
    "refresh_token": REFRESH,
    "refresh_token_expires_in": 604800,
    "scope": "offline_access docx:document:readonly",
    "token_type": "Bearer",
}
# word for word what real Feishu answered while a version of the app waited for approval
AWAITS_APPROVAL = {
    "error": "access_denied",
    "error_description": "Unable to authorize. The app is pending approval.",
    "code": 20096,
}
PENDING = (400, {"error": "authorization_pending", "error_description": "not yet"})


class Feishu:
    """Answers in the order given, and keeps what was asked."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.asked: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        if isinstance(body, (bytes, str)):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)


def auth_for(feishu: Feishu, clock: FakeClock | None = None, **kwargs) -> UserAuth:
    client = httpx.AsyncClient(transport=httpx.MockTransport(feishu.handle))
    return UserAuth(APP, SECRET, http_client=client, clock=clock or FakeClock(), **kwargs)


def form(request: httpx.Request) -> dict[str, str]:
    return dict(parse_qsl(request.content.decode()))


def device(expires_in: float = 240.0, interval: float = 5.0) -> DeviceCode:
    return DeviceCode(DEVICE, USER_CODE, LINK, expires_in, interval)


# ── where the accounts live ─────────────────────────────────────────


@pytest.mark.parametrize(
    "open_base, accounts",
    [
        ("https://open.feishu.cn", "https://accounts.feishu.cn"),
        ("https://open.feishu.cn/", "https://accounts.feishu.cn"),
        ("https://open.larksuite.com", "https://accounts.larksuite.com"),
        ("https://open.feishu.cn:8443", "https://accounts.feishu.cn:8443"),
        ("http://127.0.0.1:8123", "http://127.0.0.1:8123"),
        ("http://127.0.0.1:8123/", "http://127.0.0.1:8123"),
    ],
)
def test_the_accounts_address_follows_the_open_platform_address(open_base, accounts) -> None:
    assert accounts_base(open_base) == accounts


def test_its_own_client_follows_no_redirect() -> None:
    auth = UserAuth(APP, SECRET)
    assert auth._http.follow_redirects is False


# ── asking for a link ───────────────────────────────────────────────


async def test_ask_sends_the_app_and_the_scopes_and_returns_the_link() -> None:
    feishu = Feishu((200, DEVICE_ANSWER))
    code = await auth_for(feishu).ask(["wiki:wiki:readonly", "docx:document:readonly"])
    assert code == DeviceCode(DEVICE, USER_CODE, LINK, 240.0, 5.0)
    (request,) = feishu.asked
    assert request.method == "POST"
    assert str(request.url) == "https://accounts.feishu.cn/oauth/v1/device_authorization"
    basic = base64.b64encode(f"{APP}:{SECRET}".encode()).decode()
    assert request.headers["authorization"] == f"Basic {basic}"
    assert form(request) == {
        "client_id": APP,
        "scope": "docx:document:readonly offline_access wiki:wiki:readonly",
    }


async def test_ask_always_asks_to_stay_agreed_and_names_no_scope_twice() -> None:
    feishu = Feishu((200, DEVICE_ANSWER), (200, DEVICE_ANSWER))
    auth = auth_for(feishu)
    await auth.ask([])
    await auth.ask(["offline_access", "a", "a"])
    assert form(feishu.asked[0])["scope"] == "offline_access"
    assert form(feishu.asked[1])["scope"] == "a offline_access"


async def test_ask_takes_the_plain_link_when_there_is_no_complete_one() -> None:
    answer = {**DEVICE_ANSWER, "verification_uri_complete": ""}
    code = await auth_for(Feishu((200, answer))).ask(["a"])
    assert code.link == "https://accounts.feishu.cn/oauth/v1/device/verify"


@pytest.mark.parametrize(
    "said, expires_in, interval",
    [
        ({}, 240.0, 5.0),
        ({"expires_in": "soon", "interval": None}, 240.0, 5.0),
        ({"expires_in": 0, "interval": 0}, 240.0, 5.0),
        ({"expires_in": -5, "interval": -1}, 240.0, 5.0),
        ({"expires_in": 5, "interval": 0.01}, 30.0, 1.0),
        ({"expires_in": 10**9, "interval": 10**9}, 1800.0, 60.0),
        ({"expires_in": float("nan"), "interval": "7"}, 240.0, 7.0),
        ({"expires_in": 600, "interval": 3}, 600.0, 3.0),
    ],
)
async def test_what_the_server_says_of_time_is_taken_within_bounds(
    said, expires_in, interval
) -> None:
    answer = {key: value for key, value in DEVICE_ANSWER.items() if key not in said}
    body = json.dumps({**answer, **said})  # NaN as json.dumps writes it
    code = await auth_for(Feishu((200, body))).ask(["a"])
    assert (code.expires_in, code.interval) == (expires_in, interval)


@pytest.mark.parametrize(
    "status, body, kind",
    [
        (400, {"error": "invalid_scope", "error_description": "scope x is not enabled"}, "scope"),
        (200, {"code": 20027, "msg": "scope not enabled"}, "scope"),
        (400, {"code": 20068}, "scope"),
        (401, {"error": "invalid_client"}, "app"),
        (400, {"error": "unauthorized_client"}, "app"),
        (400, {"error": "unsupported_grant_type"}, "app"),
        (400, {"code": 20036, "msg": "grant type not supported"}, "app"),
        (400, {"code": 20048}, "app"),
        (400, {"code": 20010}, "person"),
        (500, {}, "temporary"),
        (503, "<html>busy</html>", "temporary"),
        (400, {"code": 20072}, "temporary"),
        (200, {"device_code": DEVICE}, "other"),  # no link
        (200, {"verification_uri": LINK}, "other"),  # no code
        (200, {}, "other"),
        (200, [1, 2], "other"),
        (200, "not json", "other"),
        (302, DEVICE_ANSWER, "other"),  # an answer from elsewhere is none
        (200, {**DEVICE_ANSWER, "error": "invalid_scope"}, "scope"),
    ],
)
async def test_ask_says_what_kind_of_refusal_it_met(status, body, kind) -> None:
    feishu = Feishu((status, body))
    with pytest.raises(UserAuthError) as caught:
        await auth_for(feishu).ask(["a"])
    assert caught.value.kind == kind
    assert len(feishu.asked) == 1  # asked once, not again


async def test_a_refusal_keeps_the_servers_words_apart_from_its_message() -> None:
    body = {"code": 20027, "error": "invalid_scope", "error_description": "scope SECRET-WORDS"}
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu((400, body))).ask(["a"])
    error = caught.value
    assert (error.code, error.error, error.detail) == (20027, "invalid_scope", "scope SECRET-WORDS")
    assert str(error) == "feishu user authorization: scope code=20027"
    assert "SECRET-WORDS" not in repr(error)


async def test_the_servers_words_are_cut_short() -> None:
    body = {"error": "x" * 5000, "error_description": "y" * 5000}
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu((400, body))).ask(["a"])
    assert len(caught.value.error) == 200 and len(caught.value.detail) == 200


async def test_a_code_that_is_no_whole_number_is_none() -> None:
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu((400, {"code": "20027", "msg": 7}))).ask(["a"])
    assert caught.value.code is None and caught.value.detail == ""
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu((400, {"code": True}))).ask(["a"])
    assert caught.value.code is None


async def test_no_network_is_said_as_such_without_the_address() -> None:
    feishu = Feishu(httpx.ConnectError(f"cannot reach https://x/?secret={SECRET}"))
    with pytest.raises(UserAuthError) as caught:
        await auth_for(feishu).ask(["a"])
    error = caught.value
    assert error.kind == "network" and error.detail == "ConnectError"
    assert SECRET not in str(error) and error.__cause__ is None


# ── waiting for the person ──────────────────────────────────────────


async def test_wait_asks_at_the_pace_it_was_told_until_the_person_agreed() -> None:
    clock = FakeClock()
    slow = (400, {"error": "slow_down"})
    feishu = Feishu(PENDING, PENDING, slow, (200, TOKEN_ANSWER))
    tokens = await auth_for(feishu, clock).wait(device())
    assert tokens == Tokens(
        ACCESS, REFRESH, 7200.0, 604800.0, ("docx:document:readonly", "offline_access")
    )
    assert clock.slept == [5.0, 5.0, 5.0, 10.0]  # waits first, and slower when told
    for request in feishu.asked:
        assert request.method == "POST"
        assert str(request.url) == "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
        assert "authorization" not in request.headers
        assert form(request) == {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": DEVICE,
            "client_id": APP,
            "client_secret": SECRET,
        }


async def test_slow_down_never_slows_beyond_a_minute() -> None:
    clock = FakeClock()
    slow = (400, {"error": "slow_down"})
    feishu = Feishu(*[slow] * 14, (200, TOKEN_ANSWER))
    await auth_for(feishu, clock).wait(device(expires_in=1800.0))
    assert max(clock.slept) == 60.0 and clock.slept[-1] == 60.0


@pytest.mark.parametrize(
    "status, body, kind",
    [
        (400, {"error": "access_denied"}, "denied"),
        (400, {"error": "expired_token"}, "expired"),
        (400, {"error": "invalid_grant"}, "expired"),
        (400, {"code": 20010, "error_description": "no permission"}, "person"),
        (400, {"code": 20036}, "app"),
        (400, {"error": "invalid_client"}, "app"),
        (400, AWAITS_APPROVAL, "app"),
        (400, {"error": "something new"}, "other"),
        (200, {}, "other"),
        (200, {**TOKEN_ANSWER, "code": 20024}, "other"),  # a token beside a failure is none
        (200, {**TOKEN_ANSWER, "error": "access_denied"}, "denied"),
        (200, {**TOKEN_ANSWER, "access_token": ""}, "other"),
        (200, {**TOKEN_ANSWER, "access_token": 7}, "other"),
        (302, TOKEN_ANSWER, "other"),  # an answer from elsewhere is none
        (201, TOKEN_ANSWER, "other"),
    ],
)
async def test_wait_ends_when_the_answer_is_final(status, body, kind) -> None:
    feishu = Feishu(PENDING, (status, body))
    with pytest.raises(UserAuthError) as caught:
        await auth_for(feishu).wait(device())
    assert caught.value.kind == kind
    assert len(feishu.asked) == 2


async def test_wait_gives_up_when_the_code_ran_out_and_asks_no_more() -> None:
    clock = FakeClock()
    feishu = Feishu(*[PENDING] * 50)
    with pytest.raises(UserAuthError) as caught:
        await auth_for(feishu, clock).wait(device(expires_in=30.0, interval=5.0))
    assert caught.value.kind == "expired"
    assert len(feishu.asked) == 5  # at 5, 10, 15, 20, 25 seconds; none at 30
    assert sum(clock.slept) == 30.0


async def test_wait_goes_on_through_a_network_failure_and_a_busy_server() -> None:
    clock = FakeClock()
    feishu = Feishu(
        httpx.ReadTimeout("slow"), (502, "bad gateway"), (500, {"code": 20050}), (200, TOKEN_ANSWER)
    )
    tokens = await auth_for(feishu, clock).wait(device())
    assert tokens.access_token == ACCESS
    assert clock.slept == [5.0, 6.0, 7.0, 8.0]  # a little slower after each


async def test_tokens_without_a_refresh_token_say_so() -> None:
    answer = {key: value for key, value in TOKEN_ANSWER.items() if not key.startswith("refresh")}
    tokens = await auth_for(Feishu((200, answer))).wait(device())
    assert tokens.refresh_token == "" and tokens.refresh_expires_in == 0.0


async def test_tokens_take_their_times_within_bounds_and_their_scopes_once() -> None:
    answer = {
        **TOKEN_ANSWER,
        "expires_in": "?",
        "refresh_token_expires_in": 10**12,
        "scope": "b  a b\n",
    }
    tokens = await auth_for(Feishu((200, answer))).wait(device())
    assert tokens.expires_in == 7200.0
    assert tokens.refresh_expires_in == 400 * 86400.0
    assert tokens.scopes == ("a", "b")
    answer = {key: value for key, value in TOKEN_ANSWER.items() if key not in ("scope", "code")}
    tokens = await auth_for(Feishu((200, answer))).wait(device())
    assert tokens.scopes == () and tokens.access_token == ACCESS


# ── renewing ────────────────────────────────────────────────────────


async def test_refresh_trades_the_refresh_token_for_new_tokens() -> None:
    new = {**TOKEN_ANSWER, "access_token": "u-NEW", "refresh_token": "ur-NEW"}
    feishu = Feishu((200, new))
    tokens = await auth_for(feishu).refresh(REFRESH)
    assert (tokens.access_token, tokens.refresh_token) == ("u-NEW", "ur-NEW")
    (request,) = feishu.asked
    assert str(request.url) == "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "grant_type": "refresh_token",
        "client_id": APP,
        "client_secret": SECRET,
        "refresh_token": REFRESH,
    }


@pytest.mark.parametrize(
    "status, body, kind",
    [
        (400, {"error": "invalid_grant"}, "gone"),
        (400, {"code": 20037, "error_description": "refresh token expired"}, "gone"),
        (400, {"code": 20024}, "gone"),
        (401, {}, "gone"),
        (400, "not json", "gone"),
        (400, {"error": "access_denied"}, "denied"),
        (400, {"code": 20010}, "person"),
        (400, {"code": 20066}, "person"),
        (400, {"code": 20002}, "app"),
        (400, {"code": 20069}, "app"),
        (400, AWAITS_APPROVAL, "app"),
        (500, {"code": 20050}, "temporary"),
        (503, {}, "temporary"),
        (200, {"code": 20072}, "temporary"),
        (200, {}, "other"),
        (302, TOKEN_ANSWER, "other"),
    ],
)
async def test_refresh_says_whether_the_grant_is_gone_or_only_out_of_reach(
    status, body, kind
) -> None:
    feishu = Feishu((status, body))
    with pytest.raises(UserAuthError) as caught:
        await auth_for(feishu).refresh(REFRESH)
    assert caught.value.kind == kind
    assert len(feishu.asked) == 1  # a refresh token works once: never tried again here


async def test_refresh_without_network() -> None:
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu(httpx.ConnectError("down"))).refresh(REFRESH)
    assert caught.value.kind == "network"


# ── whose token it is ───────────────────────────────────────────────


async def test_who_asks_with_the_token_and_returns_the_person() -> None:
    feishu = Feishu((200, {"code": 0, "data": {"open_id": ALICE, "name": "Alice"}}))
    assert await auth_for(feishu).who(ACCESS) == ALICE
    (request,) = feishu.asked
    assert request.method == "GET"
    assert str(request.url) == "https://open.feishu.cn/open-apis/authen/v1/user_info"
    assert request.headers["authorization"] == f"Bearer {ACCESS}"


@pytest.mark.parametrize(
    "status, body, kind",
    [
        (401, {"code": 99991668, "msg": "invalid access token"}, "other"),
        (200, {"code": 0, "data": {}}, "other"),
        (200, {"code": 0, "data": {"open_id": ""}}, "other"),
        (200, {"code": 0, "data": {"open_id": 7}}, "other"),
        (200, {"code": 0, "data": [ALICE]}, "other"),
        (200, {"code": 1, "data": {"open_id": ALICE}}, "other"),
        (200, {"data": {"open_id": ALICE}}, "other"),
        (200, "not json", "other"),
        (302, {"code": 0, "data": {"open_id": ALICE}}, "other"),
        (500, {}, "temporary"),
    ],
)
async def test_who_names_nobody_unless_the_answer_is_whole(status, body, kind) -> None:
    with pytest.raises(UserAuthError) as caught:
        await auth_for(Feishu((status, body))).who(ACCESS)
    assert caught.value.kind == kind
    assert caught.value.detail == "" and caught.value.error == ""


# ── taking it back ──────────────────────────────────────────────────


async def test_revoke_tells_feishu_which_token_no_longer_counts() -> None:
    feishu = Feishu((200, {}), (200, {"code": 0}))
    auth = auth_for(feishu)
    assert await auth.revoke(REFRESH) is True
    assert await auth.revoke(ACCESS, "access_token") is True
    first, second = feishu.asked
    assert str(first.url) == "https://accounts.feishu.cn/oauth/v1/revoke"
    basic = base64.b64encode(f"{APP}:{SECRET}".encode()).decode()
    assert first.headers["authorization"] == f"Basic {basic}"
    assert form(first) == {"client_id": APP, "token": REFRESH, "token_type_hint": "refresh_token"}
    assert form(second) == {"client_id": APP, "token": ACCESS, "token_type_hint": "access_token"}


@pytest.mark.parametrize(
    "answer",
    [
        (400, {"error": "invalid_request"}),
        (404, "not found"),
        (200, {"error": "unsupported_token_type"}),
        (200, {"code": 20001}),
        (500, {}),
        (302, {}),
        httpx.ConnectError("down"),
    ],
)
async def test_revoke_says_when_it_could_not_be_done_and_never_raises(answer) -> None:
    assert await auth_for(Feishu(answer)).revoke(REFRESH) is False


async def test_revoke_of_no_token_asks_nothing() -> None:
    feishu = Feishu()
    assert await auth_for(feishu).revoke("") is False
    assert feishu.asked == []


# ── another address, and nothing leaks ──────────────────────────────


async def test_a_test_address_is_used_for_everything() -> None:
    feishu = Feishu(
        (200, DEVICE_ANSWER),
        (200, TOKEN_ANSWER),
        (200, {"code": 0, "data": {"open_id": ALICE}}),
        (200, TOKEN_ANSWER),
        (200, {}),
    )
    auth = auth_for(feishu, base_url="http://127.0.0.1:8123/")
    code = await auth.ask(["a"])
    tokens = await auth.wait(code)
    await auth.who(tokens.access_token)
    await auth.refresh(tokens.refresh_token)
    await auth.revoke(tokens.refresh_token)
    assert [str(request.url) for request in feishu.asked] == [
        "http://127.0.0.1:8123/oauth/v1/device_authorization",
        "http://127.0.0.1:8123/open-apis/authen/v2/oauth/token",
        "http://127.0.0.1:8123/open-apis/authen/v1/user_info",
        "http://127.0.0.1:8123/open-apis/authen/v2/oauth/token",
        "http://127.0.0.1:8123/oauth/v1/revoke",
    ]


def test_codes_and_tokens_do_not_print_themselves() -> None:
    tokens = Tokens(ACCESS, REFRESH, 7200.0, 604800.0, ("a",))
    shown = f"{device()!r} {device()} {tokens!r} {tokens}"
    for secret in SECRETS:
        assert secret not in shown
    assert "'a'" in shown


async def test_no_secret_is_in_an_address_or_in_the_log(debug_log_cap: list[str]) -> None:
    refused = {"error": "invalid_grant", "error_description": f"token {REFRESH} is used"}
    feishu = Feishu(
        (200, DEVICE_ANSWER),
        PENDING,
        (200, TOKEN_ANSWER),
        (200, {"code": 0, "data": {"open_id": ALICE}}),
        (200, TOKEN_ANSWER),
        (400, refused),
        (400, {"error": "invalid_request", "error_description": f"token {REFRESH}"}),
        (200, {}),
        (400, {"error": "invalid_scope", "error_description": f"app {SECRET}"}),
    )
    auth = auth_for(feishu)
    code = await auth.ask(["a"])
    tokens = await auth.wait(code)
    await auth.who(tokens.access_token)
    await auth.refresh(tokens.refresh_token)
    with pytest.raises(UserAuthError) as gone:
        await auth.refresh(tokens.refresh_token)
    assert await auth.revoke(tokens.refresh_token) is False
    assert await auth.revoke(tokens.access_token, "access_token") is True
    with pytest.raises(UserAuthError) as scope:
        await auth.ask(["a"])
    assert feishu.answers == []
    for request in feishu.asked:
        for secret in SECRETS:
            assert secret not in str(request.url)
    logged = "\n".join(debug_log_cap)
    assert "was not taken back" in logged  # the log was caught
    shown = f"{logged} {gone.value} {gone.value!r} {scope.value} {scope.value!r}"
    for secret in SECRETS:
        assert secret not in shown


async def test_closing_leaves_a_client_it_was_given_open() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(Feishu().handle))
    auth = UserAuth(APP, SECRET, http_client=client)
    await auth.aclose()
    assert not client.is_closed
    await client.aclose()
    own = UserAuth(APP, SECRET)
    await own.aclose()
    assert own._http.is_closed


def test_the_paths_are_those_of_feishus_own_programs() -> None:
    assert userauth.DEVICE_PATH == "/oauth/v1/device_authorization"
    assert userauth.REVOKE_PATH == "/oauth/v1/revoke"
    assert userauth.TOKEN_PATH == "/open-apis/authen/v2/oauth/token"
    assert userauth.USER_INFO_PATH == "/open-apis/authen/v1/user_info"
