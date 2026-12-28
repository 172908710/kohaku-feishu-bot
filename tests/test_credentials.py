"""Credentials tests: validation, atomicity, env override, secret hygiene."""

from __future__ import annotations

import json
import os
import stat

import pytest

from kohaku_feishu.credentials import (
    Credentials,
    CredentialsError,
    CredentialsMissing,
    CredentialStore,
    InvalidAppId,
    InvalidAppSecret,
    valid_app_id,
)

GOOD_ID = "cli_a1b2c3d4e5f6g7"
GOOD_SECRET = "AbCdEf12345678"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)


class TestPaths:
    def test_cache_dir_per_app_and_root(self, tmp_path, monkeypatch):
        # Controller finding 15: each app gets its own cache subfolder.
        from kohaku_feishu.paths import cache_dir, root_dir, vault_path

        monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path))
        assert cache_dir() == root_dir() / "cache"
        assert cache_dir("cli_app1") == root_dir() / "cache" / "cli_app1"
        assert cache_dir("cli_app2") != cache_dir("cli_app1")
        assert vault_path("cli_app1") == root_dir() / "data" / "cli_app1.kvault"

    def test_paths_reresolve_config_dir_on_each_call(self, tmp_path, monkeypatch):
        # paths must not freeze the config dir at import time.
        from kohaku_feishu.paths import root_dir

        monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "one"))
        first = root_dir()
        monkeypatch.setenv("KT_CONFIG_DIR", str(tmp_path / "two"))
        assert root_dir() != first


class TestAppIdValidation:
    def test_accepts_feishu_shape(self):
        assert valid_app_id("cli_a1b2c3d4e5")
        assert valid_app_id("cli_ABCDEF1234")

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "cli_",
            "cli_ab",  # too short tail
            "app_abcdefgh",  # wrong prefix
            "cli_abcd-efgh",  # dash not allowed
            "cli_abcd/efgh",
            "cli_abcd\\efgh",
            "cli_abcd:efgh",
            "../evil",
            "cli_abcd\x00efg",
            "cli_" + "x" * 65,  # too long
            "CLI_ABCDEF1234",  # uppercase prefix
        ],
    )
    def test_rejects_dangerous_shapes(self, bad):
        assert not valid_app_id(bad)

    def test_rejects_trailing_newline(self):
        # Controller finding 12: a pasted id ending in a newline must not
        # slip past a ``$``-anchored regex.
        assert not valid_app_id(GOOD_ID + "\n")
        assert not valid_app_id(" " + GOOD_ID + "\r\n")

    def test_save_strips_surrounding_whitespace(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(f"  {GOOD_ID} \n", f"\t{GOOD_SECRET}\n"))
        assert store.load() == Credentials(GOOD_ID, GOOD_SECRET)

    def test_env_id_is_validated(self, tmp_path, monkeypatch):
        # Controller finding 11: an env id like ../../evil must not win.
        store = CredentialStore(tmp_path / "c.json")
        monkeypatch.setenv("FEISHU_APP_ID", "../../evil")
        monkeypatch.setenv("FEISHU_APP_SECRET", "whatever12345")
        with pytest.raises(CredentialsMissing):
            store.load()

    def test_file_id_is_validated(self, tmp_path):
        # Controller finding 11: a hand-edited file must not smuggle a path.
        path = tmp_path / "c.json"
        path.write_text(
            json.dumps({"default": "../../evil",
                        "apps": {"../../evil": {"app_secret": "x" * 20}}}),
            encoding="utf-8",
        )
        store = CredentialStore(path)
        with pytest.raises(CredentialsMissing):
            store.load()

    def test_apps_wrong_type_raises(self, tmp_path):
        # Controller finding 13: a non-dict apps section is a clean error.
        path = tmp_path / "c.json"
        path.write_text(
            json.dumps({"default": None, "apps": ["not", "a", "dict"]}),
            encoding="utf-8",
        )
        store = CredentialStore(path)
        with pytest.raises(CredentialsError, match="apps"):
            store.load()

    def test_invalid_utf8_raises_clean_error(self, tmp_path):
        path = tmp_path / "c.json"
        path.write_bytes(b'{"apps": "\xff\xfe"}')
        store = CredentialStore(path)
        with pytest.raises(CredentialsError, match="UTF-8"):
            store.load()

    def test_save_rejects_invalid_id(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        with pytest.raises(InvalidAppId):
            store.save(Credentials("../evil", GOOD_SECRET))
        assert not store.path.exists()  # nothing was written

    def test_invalid_id_error_never_echoes_input(self, tmp_path):
        # Controller finding 13: a Secret pasted into the App ID box must
        # not be reflected back in the error text.
        secret_like = "SuperSecretValue12345"
        store = CredentialStore(tmp_path / "c.json")
        with pytest.raises(InvalidAppId) as exc:
            store.save(Credentials(secret_like, GOOD_SECRET))
        assert secret_like not in str(exc.value)

    def test_save_rejects_invalid_secret(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        with pytest.raises(InvalidAppSecret):
            store.save(Credentials(GOOD_ID, "short"))
        assert not store.path.exists()


class TestStore:
    def test_save_load_roundtrip_and_default(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, GOOD_SECRET))
        store.save(Credentials("cli_secondapp1234", "sEcReTtEsT99"), make_default=False)
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
        assert store.load() == Credentials(GOOD_ID, GOOD_SECRET)
        assert store.load("cli_secondapp1234") == Credentials("cli_secondapp1234", "sEcReTtEsT99")
        assert store.list_app_ids() == [GOOD_ID, "cli_secondapp1234"]
        assert store.default_app_id() == GOOD_ID

    def test_plain_json_on_disk(self, tmp_path):
        # Design decision 10: the file is plain JSON, not encrypted.
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, GOOD_SECRET))
        data = json.loads(store.path.read_text(encoding="utf-8"))
        assert data["apps"][GOOD_ID]["app_secret"] == GOOD_SECRET

    def test_no_tmp_left_behind_and_valid_json(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, GOOD_SECRET))
        store.save(Credentials(GOOD_ID, "AnotherSecret88"))
        assert not list(tmp_path.glob("*.tmp"))
        json.loads(store.path.read_text(encoding="utf-8"))

    def test_remove(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, GOOD_SECRET))
        store.save(Credentials("cli_secondapp1234", "sEcReTtEsT99"), make_default=False)
        assert store.remove() == GOOD_ID
        assert store.default_app_id() == "cli_secondapp1234"
        assert store.remove("nonsense") is None
        with pytest.raises(CredentialsMissing):
            store.load(GOOD_ID)

    def test_load_missing_raises(self, tmp_path):
        store = CredentialStore(tmp_path / "none.json")
        with pytest.raises(CredentialsMissing) as exc:
            store.load()
        assert "FEISHU_APP_ID" in str(exc.value)  # tells how to provide them
        assert GOOD_SECRET not in str(exc.value)

    def test_corrupt_file_raises_clean_error(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.path.write_text("{not json", encoding="utf-8")
        with pytest.raises(CredentialsError, match="not valid JSON"):
            store.load()

    def test_repr_hides_secret(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, "VerySecretValue9"))
        assert "VerySecretValue9" not in repr(store.load())
        assert "***" in repr(store.load())


class TestEnvOverride:
    def test_both_vars_override_file(self, tmp_path, monkeypatch):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, "file-secret-1"))
        monkeypatch.setenv("FEISHU_APP_ID", "cli_envvar00001")
        monkeypatch.setenv("FEISHU_APP_SECRET", "env-secret-2")
        assert store.load() == Credentials("cli_envvar00001", "env-secret-2")
        # Named load of the file id still reads the file.
        assert store.load(GOOD_ID) == Credentials(GOOD_ID, "file-secret-1")

    def test_half_set_env_falls_back_to_file(self, tmp_path, monkeypatch):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, "file-secret-1"))
        monkeypatch.setenv("FEISHU_APP_ID", "cli_envvar00001")
        assert store.load() == Credentials(GOOD_ID, "file-secret-1")

    def test_no_env_uses_file(self, tmp_path):
        store = CredentialStore(tmp_path / "c.json")
        store.save(Credentials(GOOD_ID, "file-secret-1"))
        assert store.load() == Credentials(GOOD_ID, "file-secret-1")


class TestConcurrency:
    def test_locked_read_modify_write_no_lost_update(self, tmp_path):
        import threading

        store = CredentialStore(tmp_path / "c.json")
        n_threads, n_rounds = 6, 12
        ids = [f"cli_apptest{i:04d}" for i in range(n_threads)]

        def worker(idx: int) -> None:
            for _ in range(n_rounds):
                store.save(Credentials(ids[idx], f"secret-{idx}-value"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads)
        stored = set(store.list_app_ids())
        assert stored == set(ids)  # every writer survived
        for idx, app_id in enumerate(ids):
            assert store.load(app_id).app_secret == f"secret-{idx}-value"
