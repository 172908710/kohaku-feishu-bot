"""Tests for media.py: download, markers, magic sniffing, cache bounds."""

from __future__ import annotations

import asyncio

import pytest

from kohaku_feishu import media as media_mod
from kohaku_feishu.errors import ApiError
from kohaku_feishu.media import (
    ImageCache,
    ImageOptions,
    ImagePart,
    download_image,
    images_for,
    sniff_image,
)

PNG = bytes.fromhex("89504e470d0a1a0a") + b"IDAT-fake-payload"
APP = "cli_mediatest1"


class FakeApi:
    """FeishuApi stand-in: only download_resource matters here."""

    def __init__(self, data: bytes | None = PNG, error: Exception | None = None):
        self.data = data
        self.error = error
        self.calls: list[tuple[str, str]] = []
        self.delay = 0.0

    async def download_resource(self, message_id, file_key, *, max_bytes=..., **kw):
        self.calls.append((message_id, file_key))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.data


class FakeApiError(ApiError):
    """A real ApiError with only the category set (endpoint/code unused)."""

    def __init__(self, category: str) -> None:
        super().__init__(0, "x", "test", category=category)  # type: ignore[arg-type]


def _options(**over) -> ImageOptions:
    base = {"enabled": True, "max_per_delivery": 8, "timeout": 5.0}
    base.update(over)
    return ImageOptions(**base)  # type: ignore[arg-type]


@pytest.fixture()
def cache_root(tmp_path, monkeypatch):

    root = tmp_path / "kt-config"
    root.mkdir()
    monkeypatch.setenv("KT_CONFIG_DIR", str(root))
    return root


class TestSniff:
    def test_known_magics(self):
        assert sniff_image(PNG) == "image/png"
        assert sniff_image(b"\xff\xd8\xff\xe0" + b"junk") == "image/jpeg"
        assert sniff_image(b"GIF89a" + b"x") == "image/gif"
        assert sniff_image(b"BM" + b"x") == "image/bmp"
        assert sniff_image(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"

    def test_not_an_image(self):
        assert sniff_image(b"hello world text") is None
        assert sniff_image(b"") is None
        assert sniff_image(b"<html>not an image</html>") is None
        # RIFF but not WEBP (e.g. WAV) is not an image either.
        assert sniff_image(b"RIFF\x00\x00\x00\x00WAVE") is None


class TestDownloadImage:
    async def test_success_returns_image_part(self, cache_root):
        api = FakeApi()
        cache = ImageCache(APP)
        out = await download_image(
            api, "om_1", "key1", options=_options(), cache=cache
        )
        assert isinstance(out, ImagePart)
        assert out.url.startswith("data:image/png;base64,")
        assert api.calls == [("om_1", "key1")]
        # Cached flat under the app cache dir with a hashed name.
        cached = cache.cached("om_1", "key1")
        assert cached is not None and cached.is_file()
        assert cached.parent == media_mod.cache_dir(APP)
        assert cached.name.startswith("img-")

    async def test_no_scope_marker(self, cache_root):
        api = FakeApi(error=FakeApiError("no_scope"))
        out = await download_image(
            api, "om_1", "key1", options=_options(), cache=None
        )
        assert out == "[图片:无权限下载]"

    async def test_restricted_marker(self, cache_root):
        api = FakeApi(error=FakeApiError("restricted"))
        out = await download_image(
            api, "om_1", "key1", options=_options(), cache=None
        )
        assert out == "[图片:对方设置了禁止下载]"

    async def test_other_failure_marker(self, cache_root):
        api = FakeApi(error=FakeApiError("network"))
        out = await download_image(
            api, "om_1", "key1", options=_options(), cache=None
        )
        assert out == "[图片:下载失败]"

    async def test_timeout_marker(self, cache_root):
        api = FakeApi()
        api.delay = 5.0
        out = await download_image(
            api, "om_1", "key1", options=_options(timeout=0.05), cache=None
        )
        assert out == "[图片:下载失败]"

    async def test_undecodable_bytes_never_reach_ai(self, cache_root):
        api = FakeApi(data=b"plain text pretending to be an image")
        cache = ImageCache(APP)
        out = await download_image(
            api, "om_1", "key1", options=_options(), cache=cache
        )
        assert out == "[图片:下载失败]"
        assert cache.cached("om_1", "key1") is None  # never written

    async def test_clear_during_download_discards_result(self, cache_root):
        api = FakeApi()
        api.delay = 0.2
        cache = ImageCache(APP)

        async def clear_midway():
            await asyncio.sleep(0.05)
            cache.invalidate()

        results = await asyncio.gather(
            download_image(api, "om_1", "key1", options=_options(), cache=cache),
            clear_midway(),
        )
        part = results[0]
        assert isinstance(part, ImagePart)  # the model still gets the bytes
        assert cache.cached("om_1", "key1") is None  # but not the cache


class TestImagesFor:
    def _msg(self, seq=1, mid="om_1", keys=("k1",)):
        return {
            "seq": seq,
            "message_id": mid,
            "text": "hi",
            "images": list(keys),
            "files": [],
        }

    async def test_parallel_downloads(self, cache_root):
        api = FakeApi()
        api.delay = 0.1
        msgs = [self._msg(seq=1, mid="om_1"), self._msg(seq=2, mid="om_2")]
        t0 = asyncio.get_event_loop().time()
        parts, markers = await images_for(api, msgs, _options(), cache=None)
        elapsed = asyncio.get_event_loop().time() - t0
        assert len(parts) == 2
        assert markers == []
        assert elapsed < 0.35  # ran concurrently, not 4x0.1 serially

    async def test_disabled_returns_markers_only(self, cache_root):
        api = FakeApi()
        parts, markers = await images_for(
            api, [self._msg()], _options(enabled=False), cache=None
        )
        assert parts == []
        assert markers == ["[image m1.1]"]
        assert api.calls == []  # nothing downloaded

    async def test_max_per_delivery_cap(self, cache_root):
        api = FakeApi()
        msgs = [self._msg(seq=1, mid="om_1", keys=("k1", "k2", "k3"))]
        parts, markers = await images_for(
            api, msgs, _options(max_per_delivery=2), cache=None
        )
        # Keep the NEWEST two (k2, k3): one is dropped, not two.
        assert sorted(c[1] for c in api.calls) == ["k2", "k3"]
        assert len(parts) == 2
        assert [p.source_name for p in parts] == ["m1.2", "m1.3"]
        assert any("1 older images" in m for m in markers)

    def test_twenty_of_one_delivery_and_together_what_eight_could_be(self):
        options = ImageOptions()
        assert options.max_per_delivery == 20
        assert options.max_total_bytes == 8 * media_mod.MAX_IMAGE_BYTES

    @pytest.mark.parametrize(("room", "kept"), [(0, ["m1.2", "m1.3"]), (-1, ["m1.3"])])
    async def test_images_too_large_together_keep_the_newest(self, cache_root, room, kept):
        api = FakeApi()
        msgs = [self._msg(seq=1, mid="om_1", keys=("k1", "k2", "k3"))]
        parts, markers = await images_for(
            api, msgs, _options(max_total_bytes=2 * len(PNG) + room), cache=None
        )
        assert [p.source_name for p in parts] == kept
        left_out = [f"m1.{n}" for n in (1, 2, 3) if f"m1.{n}" not in kept]
        # each one left out is named, in the order of the messages
        assert markers == [f"[图片 {tag}:这批图加起来太大 这张没有读]" for tag in left_out]

    async def test_too_large_together_is_said_of_one_that_was_fetched(self, cache_root):
        """Beyond the count the oldest is not fetched at all; of the three that are,
        the oldest is the one too many, and it is named by its own place."""
        api = FakeApi()
        msgs = [self._msg(seq=1, mid="om_1", keys=("k1", "k2", "k3", "k4"))]
        parts, markers = await images_for(
            api, msgs, _options(max_per_delivery=3, max_total_bytes=2 * len(PNG)), cache=None
        )
        assert sorted(c[1] for c in api.calls) == ["k2", "k3", "k4"]
        assert [p.source_name for p in parts] == ["m1.3", "m1.4"]
        assert markers[0] == "[图片 m1.2:这批图加起来太大 这张没有读]"
        assert len(markers) == 2 and "1 older images" in markers[1]

    async def test_twenty_are_fetched_eight_at_a_time(self, cache_root):
        """As many at once as a delivery could have before: twenty at once would
        share the line, and more of them would run out of their time."""
        assert media_mod.DOWNLOADS_AT_ONCE == 8
        running: list[int] = []
        most: list[int] = []

        class Counting(FakeApi):
            async def download_resource(self, message_id, file_key, *, max_bytes=..., **kw):
                running.append(1)
                most.append(len(running))
                try:
                    await asyncio.sleep(0.01)
                    return await super().download_resource(message_id, file_key)
                finally:
                    running.pop()

        keys = tuple(f"k{n}" for n in range(1, 21))
        parts, markers = await images_for(
            Counting(), [self._msg(keys=keys)], _options(max_per_delivery=20), cache=None
        )
        assert len(parts) == 20 and markers == []
        assert max(most) == 8

    async def test_parts_and_markers_keep_message_order(self, cache_root):
        # Two messages, first fails, second succeeds: parts come back in
        # message order with their tags, and so do markers (round-6 #7).
        ok_api = FakeApi(data=PNG)
        fail_api = FakeApi(error=FakeApiError("no_scope"))

        class Switcher:
            def __init__(self):
                self.n = 0

            async def download_resource(self, message_id, file_key, **kw):
                self.n += 1
                api = fail_api if file_key == "kA" else ok_api
                return await api.download_resource(message_id, file_key, **kw)

        msgs = [
            self._msg(seq=2, mid="om_2", keys=("kA",)),
            self._msg(seq=1, mid="om_1", keys=("kB",)),
        ]
        parts, markers = await images_for(
            Switcher(), msgs, _options(), cache=None
        )
        assert [p.source_name for p in parts] == ["m1.1"]
        assert markers == ["[图片 m2.1:无权限下载]"]

    async def test_bmp_never_reaches_model(self, cache_root):
        api = FakeApi(data=bytes([0x42, 0x4D]) + b"rest-of-bmp")
        parts, markers = await images_for(
            api, [self._msg()], _options(), cache=None
        )
        assert parts == []  # BMP is an image but not model input (round-6 #8)
        assert markers == ["[图片 m1.1:格式不支持]"]

    async def test_unexpected_exception_isolated(self, cache_root):
        class Exploder:
            async def download_resource(self, *a, **kw):
                raise RuntimeError("surprise")

        api = Exploder()
        parts, markers = await images_for(
            api, [self._msg()], _options(), cache=None
        )
        assert parts == []
        assert markers == ["[图片 m1.1:下载失败]"]

    async def test_slow_image_does_not_block_text(self, cache_root):
        # The caller can pass a zero-image list; the point is the timeout
        # bound: a stuck download returns a marker after the timeout.
        api = FakeApi()
        api.delay = 1.0
        parts, markers = await images_for(
            api, [self._msg()], _options(timeout=0.05), cache=None
        )
        assert parts == []
        # the marker is tagged with the image's position
        assert markers == ["[图片 m1.1:下载失败]"]


class TestImageCache:
    def test_count_bound_evicts_oldest(self, cache_root):
        cache = ImageCache(APP, max_files=3)
        import os

        for i in range(5):
            name = cache.store(f"om_{i}", f"key_{i}", PNG)
            # distinct mtimes so ordering is deterministic
            os.utime(name, (1000 + i, 1000 + i))
        files = list(media_mod.cache_dir(APP).iterdir())
        assert len(files) <= 3
        # The newest three keys survive; the two oldest were evicted.
        assert cache.cached("om_4", "key_4") is not None
        assert cache.cached("om_0", "key_0") is None  # evicted: no path

    def test_total_bytes_bound(self, cache_root):
        big = PNG + b"x" * 5000
        cache = ImageCache(APP, max_files=100, max_total_bytes=12000)
        import os

        for i in range(5):
            name = cache.store(f"om_{i}", f"key_{i}", big)
            os.utime(name, (1000 + i, 1000 + i))
        files = [p for p in media_mod.cache_dir(APP).iterdir() if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        assert total <= 12000

    def test_names_are_hashed_not_external(self, cache_root):
        cache = ImageCache(APP)
        name = cache.store(
            "om_1", "../../evil/../home/user.png", PNG
        )
        assert name.parent == media_mod.cache_dir(APP)
        assert name.name.startswith("img-")
        assert "evil" not in name.name and "home" not in name.name

    def test_invalidate_then_store_writes_again(self, cache_root):
        cache = ImageCache(APP)
        cache.store("om_1", "k", PNG)
        assert cache.cached("om_1", "k") is not None
        cache.invalidate()
        # The old entry is stale: the next store overwrites it and the
        # generation check makes revalidation explicit.
        cache.store("om_2", "k2", PNG)
        assert cache.cached("om_2", "k2") is not None
