"""Each person's own access: gained, renewed and taken back (``grants``)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from kohaku_feishu.grants import (
    REFRESH_MARGIN,
    RENEW_EARLY,
    Grants,
    NotGranted,
    WrongPerson,
    ran_out,
)
from kohaku_feishu.userauth import DeviceCode, Tokens, UserAuthError
from kohaku_feishu.usertokens import FileKey, Grant, TokensUnavailable, UserTokens
from tests.test_api import FakeClock

pytestmark = [pytest.mark.timeout(60)]

APP = "cli_testapp0001"
ALICE = "ou_alice0000000000000000000000001"
BOB = "ou_bob00000000000000000000000002"
READ = ("docx:document:readonly", "offline_access")
WRITE = (*READ, "docx:document:write_only")
START = 1_000_000.0
CODE = DeviceCode("DEVICE-CODE-0123456789", "WXYZ-1234", "https://accounts.example/v", 240.0, 5.0)


def pair(n: int, scopes: tuple[str, ...] = READ, *, refresh: bool = True) -> Tokens:
    return Tokens(
        f"u-ACCESS-{n:04d}-secret",
        f"ur-REFRESH-{n:04d}-secret" if refresh else "",
        7200.0,
        604800.0 if refresh else 0.0,
        tuple(sorted(scopes)),
    )


class Now:
    def __init__(self) -> None:
        self.at = START

    def __call__(self) -> float:
        return self.at


class FakeAuth:
    """Feishu's side, scripted: each list is used up from the front."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.asked: list[tuple[str, ...]] = []
        self.waits: list = []
        self.whos: list = []
        self.refreshes: list = []
        self.refreshed_with: list[str] = []
        self.who_asked_with: list[str] = []
        self.revoked: list[tuple[str, str]] = []
        self.hold: asyncio.Event | None = None

    @staticmethod
    def _next(script: list):
        result = script.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def ask(self, scopes) -> DeviceCode:
        self.asked.append(tuple(scopes))
        return CODE

    async def wait(self, code: DeviceCode) -> Tokens:
        assert code is CODE
        return self._next(self.waits)

    async def who(self, access_token: str) -> str:
        self.who_asked_with.append(access_token)
        return self._next(self.whos)

    async def refresh(self, refresh_token: str) -> Tokens:
        self.refreshed_with.append(refresh_token)
        if self.hold is not None:
            await self.hold.wait()
        return self._next(self.refreshes)

    async def revoke(self, token: str, hint: str = "refresh_token") -> bool:
        self.revoked.append((token, hint))
        return True


class World:
    def __init__(self, folder: Path) -> None:
        self.now = Now()
        self.auth = FakeAuth()
        self.store = UserTokens(APP, folder=folder, keeper=FileKey(folder))
        self.grants = Grants(self.auth, self.store, now=self.now)

    async def agreed(
        self, who: str = ALICE, n: int = 1, scopes: tuple[str, ...] = READ, **kw
    ) -> Grant:
        """``who`` used the link and Feishu handed out pair ``n``."""
        self.auth.waits.append(pair(n, scopes, **kw))
        self.auth.whos.append(who)
        return await self.grants.finish(who, CODE, scopes)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "user-tokens")


# ── gaining it ──────────────────────────────────────────────────────


async def test_asking_hands_the_scopes_to_feishu_and_returns_its_link(world: World) -> None:
    assert await world.grants.ask(READ) is CODE
    assert world.auth.asked == [READ]


async def test_what_the_person_agreed_to_is_kept_for_that_person(world: World) -> None:
    grant = await world.agreed(ALICE, 1)
    assert grant == Grant(
        access_token="u-ACCESS-0001-secret",
        refresh_token="ur-REFRESH-0001-secret",
        access_until=START + 7200.0,
        refresh_until=START + 604800.0,
        scopes=tuple(sorted(READ)),
        since=START,
    )
    assert await world.grants.held(ALICE) == grant
    assert await world.grants.held(BOB) is None
    assert set(await world.grants.people()) == {ALICE}
    assert world.auth.who_asked_with == ["u-ACCESS-0001-secret"]
    assert world.auth.revoked == []


async def test_an_answer_that_names_no_scopes_counts_as_what_was_asked(world: World) -> None:
    world.auth.waits.append(Tokens("u-A", "ur-A", 7200.0, 604800.0, ()))
    world.auth.whos.append(ALICE)
    grant = await world.grants.finish(ALICE, CODE, ["b", "a", "a"])
    assert grant.scopes == ("a", "b")


async def test_a_link_used_by_somebody_else_keeps_nothing_and_is_taken_back(
    world: World, debug_log_cap: list[str]
) -> None:
    world.auth.waits.append(pair(7))
    world.auth.whos.append(BOB)
    with pytest.raises(WrongPerson) as caught:
        await world.grants.finish(ALICE, CODE, READ)
    assert await world.grants.held(ALICE) is None
    assert await world.grants.held(BOB) is None  # nor for the one who used it
    assert world.store.count() == 0
    assert world.auth.revoked == [
        ("ur-REFRESH-0007-secret", "refresh_token"),
        ("u-ACCESS-0007-secret", "access_token"),
    ]
    shown = str(caught.value) + "\n".join(debug_log_cap)
    assert "another person" in shown
    for secret in (ALICE, BOB, "0007"):
        assert secret not in shown


async def test_an_earlier_grant_stays_when_somebody_else_used_the_new_link(world: World) -> None:
    earlier = await world.agreed(ALICE, 1)
    world.auth.waits.append(pair(2, WRITE))
    world.auth.whos.append(BOB)
    with pytest.raises(WrongPerson):
        await world.grants.finish(ALICE, CODE, WRITE)
    assert await world.grants.held(ALICE) == earlier


@pytest.mark.parametrize("kind", ["denied", "expired", "app", "scope", "person", "other"])
async def test_a_link_nobody_agreed_on_keeps_nothing(world: World, kind: str) -> None:
    world.auth.waits.append(UserAuthError(kind))
    with pytest.raises(UserAuthError) as caught:
        await world.grants.finish(ALICE, CODE, READ)
    assert caught.value.kind == kind
    assert world.store.count() == 0
    assert world.auth.who_asked_with == [] and world.auth.revoked == []


async def test_when_feishu_cannot_say_whose_it_is_nothing_is_kept(world: World) -> None:
    world.auth.waits.append(pair(3))
    world.auth.whos.append(UserAuthError("other", code=99991668))
    with pytest.raises(UserAuthError):
        await world.grants.finish(ALICE, CODE, READ)
    assert world.store.count() == 0
    assert [token for token, _ in world.auth.revoked] == [
        "ur-REFRESH-0003-secret",
        "u-ACCESS-0003-secret",
    ]
    assert world.auth.clock.slept == []  # a plain no is not asked again


async def test_whose_it_is_gets_asked_again_while_feishu_is_out_of_reach(world: World) -> None:
    world.auth.waits.append(pair(4))
    world.auth.whos += [UserAuthError("temporary"), UserAuthError("network"), ALICE]
    grant = await world.grants.finish(ALICE, CODE, READ)
    assert grant.access_token == "u-ACCESS-0004-secret"
    assert world.auth.clock.slept == [2.0, 2.0]
    assert world.auth.revoked == []


async def test_whose_it_is_gets_asked_three_times_at_most(world: World) -> None:
    world.auth.waits.append(pair(5))
    world.auth.whos += [UserAuthError("temporary")] * 3
    with pytest.raises(UserAuthError) as caught:
        await world.grants.finish(ALICE, CODE, READ)
    assert caught.value.kind == "temporary"
    assert len(world.auth.who_asked_with) == 3 and world.auth.clock.slept == [2.0, 2.0]
    assert world.store.count() == 0 and len(world.auth.revoked) == 2


async def test_agreeing_to_more_replaces_what_was_kept(world: World) -> None:
    await world.agreed(ALICE, 1, READ)
    world.now.at += 100
    later = await world.agreed(ALICE, 2, WRITE)
    assert later.covers(WRITE) and later.since == START + 100
    assert (await world.grants.held(ALICE)).access_token == "u-ACCESS-0002-secret"
    assert world.store.count() == 1
    # the earlier pair is not taken back: whether that would end the new one is not known
    assert world.auth.revoked == []


# ── using it ────────────────────────────────────────────────────────


async def test_nobody_who_did_not_agree_gets_a_token(world: World) -> None:
    await world.agreed(ALICE, 1)
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(BOB, READ)
    assert caught.value.reason == "none"
    assert world.auth.refreshed_with == []


async def test_a_fresh_token_is_handed_out_without_asking_feishu(world: World) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 7200.0 - RENEW_EARLY - 1
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0001-secret"
    assert await world.grants.token(ALICE, ["docx:document:readonly"]) == "u-ACCESS-0001-secret"
    assert await world.grants.token(ALICE, []) == "u-ACCESS-0001-secret"
    assert world.auth.refreshed_with == []


async def test_agreed_to_less_than_needed_is_not_enough(world: World) -> None:
    await world.agreed(ALICE, 1, READ)
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, WRITE)
    assert caught.value.reason == "scope"
    assert world.auth.refreshed_with == []
    assert (await world.grants.held(ALICE)).access_token == "u-ACCESS-0001-secret"  # kept


async def test_a_token_near_its_end_is_renewed_and_the_new_pair_kept(world: World) -> None:
    first = await world.agreed(ALICE, 1)
    world.now.at += 7200.0 - RENEW_EARLY
    world.auth.refreshes.append(pair(2))
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0002-secret"
    assert world.auth.refreshed_with == ["ur-REFRESH-0001-secret"]
    kept = world.store.get(ALICE)  # as the file has it
    assert kept.refresh_token == "ur-REFRESH-0002-secret"
    assert kept.access_until == world.now.at + 7200.0
    assert kept.since == first.since  # agreed when they agreed, not when it was renewed
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0002-secret"
    assert len(world.auth.refreshed_with) == 1


async def test_the_new_pair_is_stored_before_it_is_used(world: World, monkeypatch) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 7200.0
    world.auth.refreshes.append(pair(2))

    def refuse(open_id, grant):
        raise TokensUnavailable("a file cannot be written")

    monkeypatch.setattr(world.store, "put", refuse)
    with pytest.raises(TokensUnavailable):
        await world.grants.token(ALICE, READ)  # not handed out unless it is kept


async def test_a_renewal_that_names_no_scopes_keeps_those_agreed_to(world: World) -> None:
    await world.agreed(ALICE, 1, WRITE)
    world.now.at += 7200.0
    world.auth.refreshes.append(Tokens("u-B", "ur-B", 7200.0, 604800.0, ()))
    assert await world.grants.token(ALICE, WRITE) == "u-B"
    assert world.store.get(ALICE).scopes == tuple(sorted(WRITE))


async def test_a_renewal_that_comes_back_with_less_is_kept_but_not_enough(world: World) -> None:
    await world.agreed(ALICE, 1, WRITE)
    world.now.at += 7200.0
    world.auth.refreshes.append(pair(2, READ))
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, WRITE)
    assert caught.value.reason == "scope"
    assert world.store.get(ALICE).refresh_token == "ur-REFRESH-0002-secret"
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0002-secret"


@pytest.mark.parametrize("kind", ["gone", "denied", "person", "other"])
async def test_a_refused_renewal_ends_the_grant(
    world: World, kind: str, debug_log_cap: list[str]
) -> None:
    await world.agreed(ALICE, 1)
    await world.agreed(BOB, 2)
    world.now.at += 7200.0 - 10  # the old token would still do: it is not handed out
    world.auth.refreshes.append(UserAuthError(kind, detail="ur-REFRESH-0001-secret is used"))
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, READ)
    assert caught.value.reason == "gone" and caught.value.__cause__ is None
    assert world.store.get(ALICE) is None
    with pytest.raises(NotGranted) as again:
        await world.grants.token(ALICE, READ)
    assert again.value.reason == "none"
    assert len(world.auth.refreshed_with) == 1  # a refresh token is tried once
    assert world.store.get(BOB) is not None  # the others are untouched
    shown = "\n".join(debug_log_cap) + str(caught.value)
    assert f"refused at renewal: {kind}" in shown
    for secret in (ALICE, "0001", "secret"):
        assert secret not in shown


@pytest.mark.parametrize("kind", ["network", "temporary", "app", "scope"])
async def test_a_renewal_out_of_reach_keeps_the_grant(world: World, kind: str) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 7200.0 - 10
    world.auth.refreshes.append(UserAuthError(kind))
    # the old token is good for ten more seconds
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0001-secret"
    world.now.at += 10
    world.auth.refreshes.append(UserAuthError(kind))
    with pytest.raises(UserAuthError) as caught:
        await world.grants.token(ALICE, READ)
    assert caught.value.kind == kind
    assert world.store.get(ALICE).refresh_token == "ur-REFRESH-0001-secret"
    world.auth.refreshes.append(pair(2))  # and later it works again
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0002-secret"


async def test_a_refresh_token_at_its_end_is_not_tried(world: World) -> None:
    await world.agreed(ALICE, 1)
    world.store.put(
        ALICE,
        Grant("u-A", "ur-A", START + 7200.0, START + 7000.0, tuple(sorted(READ)), START),
    )
    world.now.at = START + 7000.0 - REFRESH_MARGIN
    assert await world.grants.token(ALICE, READ) == "u-A"  # good while it lasts
    world.now.at = START + 7200.0
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, READ)
    assert caught.value.reason == "gone"
    assert world.auth.refreshed_with == []
    assert world.store.get(ALICE) is None


async def test_without_a_refresh_token_the_grant_lasts_as_long_as_its_token(world: World) -> None:
    await world.agreed(ALICE, 1, refresh=False)
    world.now.at += 7200.0 - 1
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0001-secret"
    world.now.at += 1
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, READ)
    assert caught.value.reason == "gone"
    assert world.auth.refreshed_with == [] and world.store.get(ALICE) is None


async def test_two_askers_at_once_renew_once(world: World) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 7200.0
    world.auth.hold = asyncio.Event()
    world.auth.refreshes.append(pair(2))
    both = asyncio.gather(world.grants.token(ALICE, READ), world.grants.token(ALICE, READ))
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert world.auth.refreshed_with == ["ur-REFRESH-0001-secret"]  # the second one waits
    world.auth.hold.set()
    assert await both == ["u-ACCESS-0002-secret", "u-ACCESS-0002-secret"]
    assert world.auth.refreshed_with == ["ur-REFRESH-0001-secret"]


async def test_one_persons_renewal_does_not_hold_up_another(world: World) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 3600.0
    await world.agreed(BOB, 2)
    world.now.at += 3600.0  # Alice's is due, Bob's is not
    world.auth.hold = asyncio.Event()
    world.auth.refreshes.append(pair(3))
    alice = asyncio.ensure_future(world.grants.token(ALICE, READ))
    await asyncio.sleep(0.05)
    assert await asyncio.wait_for(world.grants.token(BOB, READ), 5) == "u-ACCESS-0002-secret"
    world.auth.hold.set()
    assert await alice == "u-ACCESS-0003-secret"


# ── a token Feishu turned down ────────────────────────────────────────


async def test_a_token_feishu_turned_down_is_renewed_though_its_time_is_not_up(
    world: World,
) -> None:
    await world.agreed(ALICE, 1)
    world.auth.refreshes.append(pair(2))
    fresh = await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    assert fresh == "u-ACCESS-0002-secret"
    assert world.auth.refreshed_with == ["ur-REFRESH-0001-secret"]
    assert world.store.get(ALICE).access_token == "u-ACCESS-0002-secret"


async def test_a_token_renewed_meanwhile_is_not_renewed_again(world: World) -> None:
    await world.agreed(ALICE, 1)
    world.auth.refreshes.append(pair(2))
    first = await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    second = await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    assert first == second == "u-ACCESS-0002-secret"
    assert len(world.auth.refreshed_with) == 1


async def test_a_token_turned_down_with_no_renewal_to_be_had_ends_the_grant(
    world: World,
) -> None:
    await world.agreed(ALICE, 1, refresh=False)
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    assert caught.value.reason == "gone"
    assert world.store.get(ALICE) is None and world.auth.refreshed_with == []


@pytest.mark.parametrize("kind", ["gone", "denied"])
async def test_a_token_turned_down_whose_renewal_is_refused_ends_the_grant(
    world: World, kind: str
) -> None:
    await world.agreed(ALICE, 1)
    world.auth.refreshes.append(UserAuthError(kind))
    with pytest.raises(NotGranted) as caught:
        await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    assert caught.value.reason == "gone" and world.store.get(ALICE) is None


@pytest.mark.parametrize("kind", ["network", "temporary"])
async def test_a_token_turned_down_is_not_handed_out_again_while_feishu_is_out_of_reach(
    world: World, kind: str
) -> None:
    await world.agreed(ALICE, 1)
    world.auth.refreshes.append(UserAuthError(kind))
    with pytest.raises(UserAuthError) as caught:
        await world.grants.token(ALICE, READ, refused="u-ACCESS-0001-secret")
    assert caught.value.kind == kind
    assert world.store.get(ALICE) is not None  # the grant itself stays


# ── taking it back ──────────────────────────────────────────────────


async def test_taking_it_back_forgets_it_here_and_at_feishu(world: World) -> None:
    await world.agreed(ALICE, 1)
    await world.agreed(BOB, 2)
    assert await world.grants.take_back(ALICE) is True
    assert world.auth.revoked == [
        ("ur-REFRESH-0001-secret", "refresh_token"),
        ("u-ACCESS-0001-secret", "access_token"),
    ]
    assert world.store.get(ALICE) is None
    with pytest.raises(NotGranted):
        await world.grants.token(ALICE, READ)
    assert await world.grants.token(BOB, READ) == "u-ACCESS-0002-secret"


async def test_taking_back_what_was_never_given_asks_feishu_nothing(world: World) -> None:
    assert await world.grants.take_back(ALICE) is False
    await world.agreed(ALICE, 1)
    assert await world.grants.take_back(ALICE) is True
    world.auth.revoked.clear()
    assert await world.grants.take_back(ALICE) is False
    assert world.auth.revoked == []


async def test_taking_back_a_grant_without_a_refresh_token(world: World) -> None:
    await world.agreed(ALICE, 1, refresh=False)
    assert await world.grants.take_back(ALICE) is True
    assert world.auth.revoked == [("u-ACCESS-0001-secret", "access_token")]


async def test_forgetting_it_here_does_not_wait_for_feishu(world: World) -> None:
    await world.agreed(ALICE, 1)

    async def unreachable(token: str, hint: str = "refresh_token") -> bool:
        assert world.store.get(ALICE) is None  # already gone from this computer
        return False

    world.auth.revoke = unreachable
    assert await world.grants.take_back(ALICE) is True


async def test_taking_back_everybodys(world: World) -> None:
    await world.agreed(ALICE, 1)
    await world.agreed(BOB, 2)
    assert await world.grants.take_back_all() == 2
    assert world.store.count() == 0 and not world.store.path.exists()
    assert sorted(token for token, _ in world.auth.revoked) == sorted(
        [
            "ur-REFRESH-0001-secret",
            "u-ACCESS-0001-secret",
            "ur-REFRESH-0002-secret",
            "u-ACCESS-0002-secret",
        ]
    )
    assert await world.grants.take_back_all() == 0


async def test_a_renewal_under_way_brings_nothing_back_once_everybodys_are_taken_back(
    world: World,
) -> None:
    await world.agreed(ALICE, 1)
    world.now.at += 7200.0
    world.auth.hold = asyncio.Event()
    world.auth.refreshes.append(pair(2))
    asking = asyncio.ensure_future(world.grants.token(ALICE, READ))
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert world.auth.refreshed_with == ["ur-REFRESH-0001-secret"]  # Feishu is thinking
    assert await world.grants.take_back_all() == 1
    world.auth.hold.set()
    with pytest.raises(NotGranted) as caught:
        await asking
    assert caught.value.reason == "gone"
    assert world.store.get(ALICE) is None and world.store.count() == 0
    # what the renewal brought is taken back at Feishu too
    assert {"ur-REFRESH-0002-secret", "u-ACCESS-0002-secret"} <= {t for t, _ in world.auth.revoked}
    # and whoever agrees after that is kept as before
    world.auth.hold = None
    await world.agreed(ALICE, 3)
    assert await world.grants.token(ALICE, READ) == "u-ACCESS-0003-secret"


async def test_an_agreement_under_way_is_not_kept_once_everybodys_are_taken_back(
    world: World,
) -> None:
    answered = asyncio.Event()

    async def wait(code):
        await answered.wait()
        return pair(1)

    world.auth.wait = wait
    world.auth.whos.append(ALICE)
    finishing = asyncio.ensure_future(world.grants.finish(ALICE, CODE, READ))
    await asyncio.sleep(0.01)
    assert await world.grants.take_back_all() == 0
    answered.set()
    with pytest.raises(NotGranted) as caught:
        await finishing
    assert caught.value.reason == "gone"
    assert world.store.get(ALICE) is None
    assert {t for t, _ in world.auth.revoked} == {"ur-REFRESH-0001-secret", "u-ACCESS-0001-secret"}


# ── whether anything of a grant is left ────────────────────────────────


@pytest.mark.parametrize(
    ("refresh", "access_in", "refresh_in", "gone"),
    [
        ("ur-R", 7200.0, 604800.0, False),  # all of it is good
        ("ur-R", -1.0, 604800.0, False),  # its token is past its time, a renewal is to be had
        ("ur-R", -1.0, REFRESH_MARGIN + 1.0, False),
        ("ur-R", -1.0, REFRESH_MARGIN, True),  # so close to its end no renewal is tried
        ("ur-R", 100.0, 0.0, False),  # no renewal any more, and the token still good
        ("", 100.0, 0.0, False),  # given without a refresh token: good for its own time
        ("", 0.0, 0.0, True),
        ("", -1.0, 604800.0, True),  # a time for a renewal, and nothing to renew with
    ],
)
def test_a_grant_ran_out_once_its_token_is_past_and_no_renewal_is_to_be_had(
    refresh: str, access_in: float, refresh_in: float, gone: bool
) -> None:
    grant = Grant("u-ACCESS", refresh, START + access_in, START + refresh_in, READ, START)
    assert ran_out(grant, START) is gone
