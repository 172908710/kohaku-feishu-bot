"""Each person's own access to Feishu: gained, renewed and taken back.

Between the calls to Feishu (``userauth``) and the sealed entries (``usertokens``).
The rules that live here:

- A token is handed out for one person and only from that person's entry. Which
  person is the caller's to say: ``hub`` takes it from the private chat a message
  came from, never from what the AI wrote.
- What comes back from an authorization counts only if Feishu says that it
  belongs to the person who was asked. Anything else is taken back at once.
- A refresh token works once. The new pair is stored before it is used, one
  renewal per person at a time.
- When a renewal is refused the entry goes, and the person is asked again.

No token is logged or put into an error.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable

from kohakuterrarium.utils.logging import get_logger

from .errors import FeishuError
from .userauth import DeviceCode, Tokens, UserAuth, UserAuthError
from .usertokens import Grant, UserTokens

logger = get_logger("kohaku_feishu.grants")

__all__ = ["Grants", "NotGranted", "WrongPerson", "ran_out"]

# renew this long before the access token runs out: a call is not caught midway
RENEW_EARLY = 300.0
# a refresh token this close to its end is not tried any more
REFRESH_MARGIN = 60.0
# asking Feishu whose token it is: tries, and the pause between them
_WHO_TRIES = 3
_WHO_PAUSE = 2.0
# failures of a renewal that say nothing about the person's agreement
_KEEPS = frozenset({"network", "temporary", "app", "scope"})


class NotGranted(FeishuError):
    """The person has to agree (again) before this can be done.

    ``reason``: ``none`` (never agreed, or took it back) · ``scope`` (agreed to
    less than is needed now) · ``gone`` (what they agreed to no longer holds).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"the person has not allowed this: {reason}")
        self.reason = reason


class WrongPerson(FeishuError):
    """Somebody else than the person asked used the link. Nothing was kept."""

    def __init__(self) -> None:
        super().__init__("the authorization was given by another person; it was taken back")


def ran_out(grant: Grant, now: float) -> bool:
    """Whether nothing of this grant can be used any more: its token is past its
    time and no renewal is to be had. ``Grants.token`` drops such a one when it
    is asked for; until then the entry is still kept, and they agree anew."""
    renewable = bool(grant.refresh_token) and now < grant.refresh_until - REFRESH_MARGIN
    return not renewable and now >= grant.access_until


class Grants:
    """The grants of one app's people."""

    def __init__(
        self, auth: UserAuth, tokens: UserTokens, *, now: Callable[[], float] = time.time
    ) -> None:
        self._auth = auth
        self._tokens = tokens
        self._now = now
        self._locks: dict[str, asyncio.Lock] = {}
        self._wipes = 0  # how often everybody's grants were taken back

    def _lock(self, open_id: str) -> asyncio.Lock:
        return self._locks.setdefault(open_id, asyncio.Lock())

    async def _keep(self, open_id: str, grant: Grant, wipes: int) -> None:
        """Write ``grant`` down, unless everybody's were taken back since ``wipes``.

        A renewal or an agreement that was under way then must not bring a grant
        back: what came of it is taken back at Feishu too.
        """
        await asyncio.to_thread(self._tokens.put, open_id, grant)
        if self._wipes != wipes:
            await asyncio.to_thread(self._tokens.drop, open_id)
            await self._void(grant.access_token, grant.refresh_token)
            raise NotGranted("gone")

    def _grant(self, tokens: Tokens, *, since: float, scopes: Iterable[str]) -> Grant:
        now = self._now()
        return Grant(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            access_until=now + tokens.expires_in,
            refresh_until=now + tokens.refresh_expires_in,
            # an answer that names no scopes: what was asked for, or held before
            scopes=tokens.scopes or tuple(sorted(set(scopes))),
            since=since,
        )

    async def _void(self, access_token: str, refresh_token: str) -> None:
        """Take tokens back at Feishu, as far as it lets us."""
        if refresh_token:
            await self._auth.revoke(refresh_token, "refresh_token")
        if access_token:
            await self._auth.revoke(access_token, "access_token")

    # ── using it ───────────────────────────────────────────────────

    async def token(self, open_id: str, scopes: Iterable[str], *, refused: str = "") -> str:
        """An access token of this person that covers ``scopes``.

        ``refused`` is an access token Feishu has just turned down: it is not
        handed out again, whatever its time says.

        Raises ``NotGranted`` when they have to agree first, ``UserAuthError`` when
        the renewal could not be made just now.
        """
        wanted = tuple(scopes)
        async with self._lock(open_id):
            wipes = self._wipes
            grant = await asyncio.to_thread(self._tokens.get, open_id)
            if grant is None:
                raise NotGranted("none")
            if not grant.covers(wanted):
                raise NotGranted("scope")
            now = self._now()
            # somebody may have renewed it since: then the one kept is another
            good = not (refused and grant.access_token == refused)
            if good and now < grant.access_until - RENEW_EARLY:
                return grant.access_token
            if not grant.refresh_token or now >= grant.refresh_until - REFRESH_MARGIN:
                if good and now < grant.access_until:
                    return grant.access_token  # no renewal to be had: good while it lasts
                await asyncio.to_thread(self._tokens.drop, open_id)
                raise NotGranted("gone")
            try:
                new = await self._auth.refresh(grant.refresh_token)
            except UserAuthError as exc:
                if exc.kind in _KEEPS:
                    if good and now < grant.access_until:
                        return grant.access_token
                    raise
                await asyncio.to_thread(self._tokens.drop, open_id)
                logger.info("a person's grant was refused at renewal: %s", exc.kind)
                raise NotGranted("gone") from None
            renewed = self._grant(new, since=grant.since, scopes=grant.scopes)
            await self._keep(open_id, renewed, wipes)
            if not renewed.covers(wanted):
                raise NotGranted("scope")
            return renewed.access_token

    async def held(self, open_id: str) -> Grant | None:
        """What is kept for this person, without renewing it."""
        return await asyncio.to_thread(self._tokens.get, open_id)

    async def people(self) -> dict[str, Grant]:
        return await asyncio.to_thread(self._tokens.people)

    # ── gaining it ─────────────────────────────────────────────────

    async def ask(self, scopes: Iterable[str]) -> DeviceCode:
        """A link on which one person can agree to ``scopes``."""
        return await self._auth.ask(scopes)

    async def finish(self, open_id: str, code: DeviceCode, scopes: Iterable[str]) -> Grant:
        """Wait until the link was used, and keep the grant if ``open_id`` used it.

        Raises ``UserAuthError`` (refused, ran out, …) or ``WrongPerson``, and
        ``NotGranted`` when everybody's grants were taken back meanwhile.
        """
        wipes = self._wipes
        tokens = await self._auth.wait(code)
        try:
            who = await self._whose(tokens.access_token)
        except UserAuthError:
            await self._void(tokens.access_token, tokens.refresh_token)
            raise
        if who != open_id:
            await self._void(tokens.access_token, tokens.refresh_token)
            logger.warning("an authorization link was used by another person; nothing was kept")
            raise WrongPerson()
        grant = self._grant(tokens, since=self._now(), scopes=scopes)
        async with self._lock(open_id):
            await self._keep(open_id, grant, wipes)
        return grant

    async def _whose(self, access_token: str) -> str:
        for left in range(_WHO_TRIES - 1, -1, -1):
            try:
                return await self._auth.who(access_token)
            except UserAuthError as exc:
                if not left or exc.kind not in ("network", "temporary"):
                    raise
                await self._auth.clock.sleep(_WHO_PAUSE)
        raise AssertionError("unreachable")  # pragma: no cover

    # ── taking it back ─────────────────────────────────────────────

    async def take_back(self, open_id: str) -> bool:
        """Forget this person's grant here and at Feishu. False when none was kept."""
        async with self._lock(open_id):
            grant = await asyncio.to_thread(self._tokens.drop, open_id)
        if grant is None:
            return False
        await self._void(grant.access_token, grant.refresh_token)
        return True

    async def take_back_all(self) -> int:
        """Forget everybody's grant of this app. Returns how many could be taken back."""
        self._wipes += 1  # before anything else: see _keep
        held = await asyncio.to_thread(self._tokens.drop_all)
        for grant in held:
            await self._void(grant.access_token, grant.refresh_token)
        return len(held)
