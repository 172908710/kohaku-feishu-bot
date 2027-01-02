"""The sealed entries of what people allowed in their own name (``usertokens``)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from kohaku_feishu import paths, usertokens
from kohaku_feishu.usertokens import DpapiKey, FileKey, Grant, UserTokens

pytestmark = [pytest.mark.timeout(60)]

APP = "cli_testapp0001"
OTHER_APP = "cli_secondapp1234"
ALICE = "ou_alice0000000000000000000000001"
BOB = "ou_bob00000000000000000000000002"
ACCESS = "u-ACCESS-secret-of-alice-0123456789"
REFRESH = "ur-REFRESH-secret-of-alice-0123456789"


def grant(
    access: str = ACCESS, refresh: str = REFRESH, scopes=("docx:document:readonly",)
) -> Grant:
    return Grant(
        access_token=access,
        refresh_token=refresh,
        access_until=2000.0,
        refresh_until=9000.0,
        scopes=tuple(scopes),
        since=1000.0,
    )


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return tmp_path / "user-tokens"


def tokens(folder: Path, app: str = APP) -> UserTokens:
    """With the key in a plain file, so the tests say the same on every system."""
    return UserTokens(app, folder=folder, keeper=FileKey(folder))


def everything_in(folder: Path) -> bytes:
    return b"\n".join(path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file())


# ── keeping and finding ─────────────────────────────────────────────


def test_what_was_put_comes_back(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    assert store.get(ALICE) == grant()
    assert tokens(folder).get(ALICE) == grant()  # read from the file, not from memory


def test_nobody_else_has_an_entry(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    assert store.get(BOB) is None
    assert tokens(folder, OTHER_APP).get(ALICE) is None


def test_before_anything_was_put_there_is_nothing_and_no_folder(folder: Path) -> None:
    store = tokens(folder)
    assert store.get(ALICE) is None
    assert store.people() == {}
    assert store.count() == 0
    assert not folder.exists()


def test_a_later_put_replaces_the_earlier_one(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.put(ALICE, grant(access="u-NEW", refresh="ur-NEW"))
    assert store.get(ALICE).access_token == "u-NEW"
    assert store.count() == 1


def test_people_lists_everybody(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.put(BOB, grant(access="u-BOB", refresh="ur-BOB"))
    assert set(store.people()) == {ALICE, BOB}
    assert store.people()[BOB].access_token == "u-BOB"


def test_the_default_folder_is_below_the_config_directory(safety: Path) -> None:
    store = UserTokens(APP)
    assert store.folder == paths.user_tokens_dir()
    assert store.folder == safety / "feishu-bot" / "user-tokens"
    assert not store.folder.exists()  # asking where it is makes nothing


@pytest.mark.parametrize("bad", ["", "../x", "cli_", "a/b", "cli_app\\..", None])
def test_only_an_app_id_names_a_file(folder: Path, bad) -> None:
    with pytest.raises(ValueError):
        UserTokens(bad, folder=folder)


@pytest.mark.parametrize("bad", ["", None, 7])
def test_an_entry_needs_a_person(folder: Path, bad) -> None:
    with pytest.raises(ValueError):
        tokens(folder).put(bad, grant())


# ── what lies on the disk ───────────────────────────────────────────


def test_no_token_lies_in_the_files_as_it_is(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    on_disk = everything_in(folder)
    assert ACCESS.encode() not in on_disk
    assert REFRESH.encode() not in on_disk
    assert b"docx:document" not in on_disk  # nor what was allowed
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["version"] == 1 and saved["sealed_by"] == "file"
    assert list(saved["people"]) == [ALICE]


def test_the_same_grant_is_sealed_differently_each_time(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    first = json.loads(store.path.read_text(encoding="utf-8"))["people"][ALICE]
    store.put(ALICE, grant())
    second = json.loads(store.path.read_text(encoding="utf-8"))["people"][ALICE]
    assert first != second


def test_an_entry_moved_to_another_person_does_not_open(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    saved["people"][BOB] = saved["people"][ALICE]
    store.path.write_text(json.dumps(saved), encoding="utf-8")
    assert store.get(BOB) is None
    assert set(store.people()) == {ALICE}
    assert store.count() == 2


def test_an_entry_moved_to_another_app_does_not_open(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    other = tokens(folder, OTHER_APP)
    other.path.write_bytes(store.path.read_bytes())
    assert other.get(ALICE) is None
    assert other.people() == {}


def test_a_changed_entry_does_not_open(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    sealed = saved["people"][ALICE]
    saved["people"][ALICE] = sealed[:-6] + ("AAAAA=" if not sealed.endswith("AAAAA=") else "BBBBB=")
    store.path.write_text(json.dumps(saved), encoding="utf-8")
    assert store.get(ALICE) is None


@pytest.mark.parametrize(
    "junk", [b"", b"not json", b"[]", b'{"people": []}', b'{"people": 3}', b"\xff\xfe"]
)
def test_a_damaged_file_counts_as_empty_and_the_next_put_starts_it_anew(
    folder: Path, junk
) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.path.write_bytes(junk)
    assert store.get(ALICE) is None
    assert store.people() == {}
    store.put(BOB, grant())
    assert set(store.people()) == {BOB}


@pytest.mark.parametrize("entry", ['"x"', "{}", '{"access_token": ""}', '{"access_token": "a"}'])
def test_an_entry_that_opens_but_is_no_grant_counts_as_absent(folder: Path, entry: str) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    key = FileKey(folder).key()
    nonce = b"\x00" * 12
    sealed = usertokens.AESGCM(key).encrypt(nonce, entry.encode(), store._bound_to(ALICE))
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    saved["people"][ALICE] = usertokens.base64.b64encode(nonce + sealed).decode()
    store.path.write_text(json.dumps(saved), encoding="utf-8")
    assert store.get(ALICE) is None


# ── the key ─────────────────────────────────────────────────────────


def test_without_the_key_no_entry_opens(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    FileKey(folder).path.unlink()
    assert store.get(ALICE) is None
    assert store.people() == {}
    assert store.count() == 1


def test_with_another_key_no_entry_opens(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    FileKey(folder).path.write_bytes(b"\x01" * 32)
    assert store.get(ALICE) is None


@pytest.mark.parametrize("held", [b"", b"short", b"\x00" * 31, b"\x00" * 33])
def test_a_key_of_the_wrong_length_counts_as_lost(folder: Path, held: bytes) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    FileKey(folder).path.write_bytes(held)
    assert FileKey(folder).key() is None
    assert store.get(ALICE) is None


def test_after_the_key_was_lost_a_put_begins_anew_for_every_app(folder: Path) -> None:
    store, other = tokens(folder), tokens(folder, OTHER_APP)
    store.put(ALICE, grant())
    other.put(ALICE, grant())
    FileKey(folder).path.unlink()
    store.put(BOB, grant(access="u-BOB"))
    assert set(store.people()) == {BOB}  # Alice's entry could not be opened any more
    assert store.count() == 1
    assert other.count() == 0  # nor could the other app's
    assert store.get(BOB).access_token == "u-BOB"


def test_two_apps_share_the_key_and_keep_their_own_files(folder: Path) -> None:
    store, other = tokens(folder), tokens(folder, OTHER_APP)
    store.put(ALICE, grant())
    key = FileKey(folder).path.read_bytes()
    other.put(BOB, grant(access="u-BOB"))
    assert FileKey(folder).path.read_bytes() == key
    assert set(store.people()) == {ALICE} and set(other.people()) == {BOB}


# ── forgetting ──────────────────────────────────────────────────────


def test_dropping_a_person_returns_what_was_held_and_leaves_the_others(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.put(BOB, grant(access="u-BOB"))
    assert store.drop(ALICE) == grant()
    assert store.get(ALICE) is None
    assert store.drop(ALICE) is None
    assert set(store.people()) == {BOB}
    assert ALICE.encode() not in everything_in(folder)


def test_dropping_works_when_the_entry_no_longer_opens(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    FileKey(folder).path.unlink()
    assert store.drop(ALICE) is None  # nothing to take back at Feishu
    assert store.count() == 0


def test_dropping_everybody_removes_the_file_and_the_key(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.put(BOB, grant(access="u-BOB"))
    held = store.drop_all()
    assert sorted(one.access_token for one in held) == sorted([ACCESS, "u-BOB"])
    assert not store.path.exists()
    assert not FileKey(folder).path.exists()
    assert store.people() == {}
    left = [path.name for path in folder.iterdir()]
    assert left in ([], ["lock"])  # nothing of anybody


def test_dropping_everybody_keeps_the_key_another_app_still_needs(folder: Path) -> None:
    store, other = tokens(folder), tokens(folder, OTHER_APP)
    store.put(ALICE, grant())
    other.put(BOB, grant(access="u-BOB"))
    store.drop_all()
    assert other.get(BOB).access_token == "u-BOB"
    other.drop_all()
    assert not FileKey(folder).path.exists()


def test_dropping_everybody_works_without_the_key(folder: Path) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    FileKey(folder).path.unlink()
    assert store.drop_all() == []
    assert not store.path.exists()


def test_dropping_everybody_when_there_is_nothing(folder: Path) -> None:
    assert tokens(folder).drop_all() == []


# ── nothing leaks ───────────────────────────────────────────────────


def test_a_grant_does_not_print_its_tokens() -> None:
    shown = f"{grant()!r} {grant()}"
    assert ACCESS not in shown and REFRESH not in shown
    assert "docx:document:readonly" in shown


def test_covers_is_about_every_scope_wanted() -> None:
    held = grant(scopes=("a", "b"))
    assert held.covers(["a"]) and held.covers(("a", "b")) and held.covers([])
    assert not held.covers(["a", "c"])


def test_nothing_of_a_person_reaches_the_log(folder: Path, debug_log_cap: list[str]) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())
    store.get(ALICE)
    store.people()
    store.path.write_bytes(b"damaged " + ACCESS.encode())
    store.get(ALICE)
    store.put(ALICE, grant())
    FileKey(folder).path.write_bytes(b"short")
    store.get(ALICE)
    store.drop(ALICE)
    store.drop_all()
    logged = "\n".join(debug_log_cap)
    assert "damaged" in logged and "does not open" in logged  # the log was caught
    for secret in (ACCESS, REFRESH, ALICE, "docx:document"):
        assert secret not in logged


def test_a_file_that_cannot_be_written_is_said_without_a_path(folder: Path, monkeypatch) -> None:
    store = tokens(folder)
    store.put(ALICE, grant())

    def refuse(*args, **kwargs):
        raise PermissionError(13, "denied", str(store.path))

    monkeypatch.setattr(usertokens.os, "replace", refuse)
    monkeypatch.setattr(usertokens, "_IO_RETRY_SLEEP", 0.0)
    with pytest.raises(usertokens.TokensUnavailable) as caught:
        store.put(BOB, grant())
    assert str(folder) not in str(caught.value) and BOB not in str(caught.value)
    monkeypatch.undo()
    assert set(store.people()) == {ALICE}  # what was there is still whole


# ── Windows: the key belongs to the account ─────────────────────────

windows = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows'")


@windows
def test_dpapi_gives_back_what_it_wrapped() -> None:
    secret = bytes(range(32))
    wrapped = usertokens._dpapi(True, secret)
    assert secret not in wrapped and len(wrapped) > len(secret)
    assert usertokens._dpapi(False, wrapped) == secret


@windows
def test_dpapi_refuses_what_it_did_not_wrap() -> None:
    wrapped = bytearray(usertokens._dpapi(True, bytes(32)))
    wrapped[-1] ^= 0xFF
    with pytest.raises(OSError):
        usertokens._dpapi(False, bytes(wrapped))
    with pytest.raises(OSError):
        usertokens._dpapi(False, b"never wrapped")


@windows
def test_on_windows_the_key_file_does_not_hold_the_key(folder: Path) -> None:
    store = UserTokens(APP, folder=folder)  # the default keeper
    assert isinstance(store.keeper, DpapiKey)
    store.put(ALICE, grant())
    key = DpapiKey(folder).key()
    assert key is not None and len(key) == 32
    assert key not in everything_in(folder)
    assert ACCESS.encode() not in everything_in(folder)
    assert json.loads(store.path.read_text(encoding="utf-8"))["sealed_by"] == "dpapi"
    assert UserTokens(APP, folder=folder).get(ALICE) == grant()


@windows
def test_on_windows_a_key_file_that_is_not_ours_counts_as_lost(folder: Path) -> None:
    store = UserTokens(APP, folder=folder)
    store.put(ALICE, grant())
    DpapiKey(folder).path.write_bytes(b"\x00" * 32)  # a bare key: DPAPI did not wrap it
    assert store.get(ALICE) is None
    store.put(BOB, grant())
    assert set(store.people()) == {BOB}


def test_elsewhere_the_key_lies_in_a_file(folder: Path, monkeypatch) -> None:
    monkeypatch.setattr(usertokens.sys, "platform", "linux")
    assert isinstance(usertokens.default_keeper(folder), FileKey)
    monkeypatch.setattr(usertokens.sys, "platform", "win32")
    assert isinstance(usertokens.default_keeper(folder), DpapiKey)
