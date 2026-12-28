"""Shared fixtures for the integration journey tests."""

from __future__ import annotations

import asyncio

import pytest

import kohaku_feishu.hub as hub_registry
from kohaku_feishu.paths import lock_path
from tests.fake_feishu import APP_ID, FakeHttp, FakeWs
from tests.integration.world import World


@pytest.fixture()
def servers():
    """A fake Feishu pair (WebSocket + HTTP) on real local ports."""
    ws = FakeWs()
    ws.start()
    http = FakeHttp()
    http.start()
    yield ws, http
    ws.stop()
    http.stop()


@pytest.fixture(autouse=True)
async def nothing_left_behind(safety):
    """Every integration test ends with no hub, no held lock and no task.

    Autouse, so it is set up before the test's own fixtures and therefore
    checks after they have shut their engines down.
    """
    yield
    await _assert_nothing_left()


async def _assert_nothing_left(grace: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace
    while True:
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if not tasks and not hub_registry.running_hubs():
            break
        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.05)
    assert not hub_registry.running_hubs(), "a hub was never released"
    lock = hub_registry.HubLock(lock_path(APP_ID))
    lock.acquire()  # BotInUse here means something kept the app's lock
    lock.release()
    names = [getattr(t.get_coro(), "__qualname__", t.get_name()) for t in tasks]
    assert not names, f"tasks left running: {names[:5]}"


@pytest.fixture()
async def world(safety, monkeypatch, servers):
    """A :class:`World` whose engines are shut down after the test."""
    made = World(safety, monkeypatch, *servers)
    yield made
    await made.close()
