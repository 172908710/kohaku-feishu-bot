"""Inbound image download for the feed, cached flat in the app's cache dir.

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/media.py`` with changes
for Feishu:
- downloads go through :meth:`FeishuApi.download_resource` (message_id +
  image_key, tenant-token auth) instead of a public URL fetch — there is no
  SSRF surface to guard, so the public-address check does not apply;
- the cache is ``cache_dir(app_id)`` (flat, hashed names — never an external
  file name), bounded by count and total bytes, evicting the oldest;
- ``no_scope`` renders ``[图片:无权限下载]``, ``restricted`` renders
  ``[图片:对方设置了禁止下载]``, everything else ``[图片:下载失败]``;
- bytes are verified as a real image by magic header; anything undecodable
  is never handed to the AI;
- a ``clear`` of the history invalidates in-flight downloads: a download
  finishing after the clear must not write back into the cache;
- downloads run in parallel with a per-image timeout; one slow image never
  delays the text delivery.
"""

import asyncio
import base64
import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kohakuterrarium.llm.message import ImagePart
from kohakuterrarium.utils.logging import get_logger

from .api import FeishuApi
from .errors import ApiError, DownloadAborted
from .paths import cache_dir

logger = get_logger("kohaku_feishu.media")

MAX_IMAGE_BYTES = 10 * 1024 * 1024
DEFAULT_TIMEOUT_S = 10.0
# how many images of one delivery are fetched at once: as many as a delivery could
# have before there could be twenty, so that each still gets the line it had
DOWNLOADS_AT_ONCE = 8
MAX_CACHED_FILES = 200
MAX_CACHE_TOTAL_BYTES = 128 * 1024 * 1024
# Sorted by magic bytes; Feishu images are jpeg/png/gif/webp/bmp.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"BM", "image/bmp"),
)


def sniff_image(data: bytes) -> str | None:
    """Return the MIME type when ``data`` starts with a known image magic.

    WebP needs the full ``RIFF....WEBP`` header. BMP is recognized as an
    image (``sniff_image`` also serves the outbound path, where Feishu
    accepts BMP bytes) but is never handed to the model by
    :func:`model_mime` — vision endpoints commonly reject it.
    """
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    for magic, mime in _MAGIC:
        if data[: len(magic)] == magic:
            return mime
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def model_mime(data: bytes) -> str | None:
    """Return the MIME the model accepts (BMP and unknown → None)."""
    mime = sniff_image(data)
    if mime == "image/bmp":
        return None
    return mime


@dataclass(frozen=True)
class ImageOptions:
    """Limits for turning inbound images into vision input."""

    enabled: bool = True
    detail: Literal["auto", "low", "high"] = "auto"
    max_per_delivery: int = 20
    max_bytes: int = MAX_IMAGE_BYTES
    # all the images of one delivery together: what eight of the largest came
    # to, before there could be twenty of them
    max_total_bytes: int = 8 * MAX_IMAGE_BYTES
    timeout: float = DEFAULT_TIMEOUT_S


def _marker(category: str, tag: str = "") -> str:
    """One failure marker, carrying its ``m12.1`` tag when known."""
    label = f" {tag}" if tag else ""
    if category == "no_scope":
        return f"[图片{label}:无权限下载]"
    if category == "restricted":
        return f"[图片{label}:对方设置了禁止下载]"
    if category == "unsupported":
        return f"[图片{label}:格式不支持]"
    if category == "too_much":
        return f"[图片{label}:这批图加起来太大 这张没有读]"
    return f"[图片{label}:下载失败]"


def _cache_name(app_id: str, message_id: str, image_key: str) -> Path:
    """Flat, hashed cache file name; external names never touch the disk."""
    digest = hashlib.sha256(
        f"{app_id}\x00{message_id}\x00{image_key}".encode()
    ).hexdigest()[:32]
    return cache_dir(app_id) / f"img-{digest}.bin"


class ImageCache:
    """Bounded flat cache of downloaded images for one app."""

    def __init__(
        self,
        app_id: str,
        *,
        max_files: int = MAX_CACHED_FILES,
        max_total_bytes: int = MAX_CACHE_TOTAL_BYTES,
    ):
        self.app_id = app_id
        self.max_files = max_files
        self.max_total_bytes = max_total_bytes
        self._generation = 0

    def invalidate(self) -> None:
        """Drop all entries: a history clear makes in-flight results stale."""
        self._generation += 1

    def _write(self, data: bytes, name: Path) -> None:
        folder = name.parent
        folder.mkdir(parents=True, exist_ok=True)
        name.write_bytes(data)

    def store(self, message_id: str, image_key: str, data: bytes) -> Path:
        """Cache one verified image and evict old files past the bounds."""
        name = _cache_name(self.app_id, message_id, image_key)
        self._write(data, name)
        self._evict()
        return name

    def _evict(self) -> None:
        folder = cache_dir(self.app_id)
        if not folder.is_dir():
            return
        files = [p for p in folder.iterdir() if p.is_file()]
        items: list[tuple[float, int, Path]] = []
        total = 0
        for p in files:
            try:
                stat = p.stat()
            except OSError:
                continue
            items.append((stat.st_mtime, stat.st_size, p))
            total += stat.st_size
        items.sort()
        over_count = len(items) - self.max_files
        while items and (over_count > 0 or total > self.max_total_bytes):
            _, size, victim = items.pop(0)
            try:
                victim.unlink()
                total -= size
                over_count -= 1
            except OSError:
                pass

    def cached(self, message_id: str, image_key: str) -> Path | None:
        """Return the cached copy of one image when it exists, else None."""
        name = _cache_name(self.app_id, message_id, image_key)
        return name if name.is_file() else None


async def download_image(
    api: FeishuApi,
    message_id: str,
    image_key: str,
    *,
    options: ImageOptions,
    cache: ImageCache | None = None,
    tag: str = "",
) -> ImagePart | str:
    """Download one image and return an ``ImagePart`` or a marker string.

    The marker distinguishes no-scope (the app lacks ``im:resource`` or
    ``im:message:readonly``), restricted (234038 — the sender disabled
    downloads), unsupported (BMP for the model) and any other failure, and
    carries the ``tag`` (``m12.1``) so the AI can tell which image failed.
    A cache entry (when ``cache`` is given) is only written while its
    generation is still current, so a ``clear`` during the download
    discards the result.
    """
    if cache is not None:
        generation = cache._generation
    try:
        data = await asyncio.wait_for(
            api.download_resource(
                message_id, image_key, max_bytes=options.max_bytes
            ),
            timeout=options.timeout,
        )
    except asyncio.TimeoutError:
        logger.info(
            "image download timed out", key=image_key[:8], timeout=options.timeout
        )
        return _marker("other", tag)
    except DownloadAborted:
        logger.info("image download aborted", key=image_key[:8])
        return _marker("other", tag)
    except ApiError as exc:
        logger.info(
            "image download failed", key=image_key[:8], category=exc.category
        )
        return _marker(exc.category, tag)
    mime = model_mime(data)
    if mime is None:
        if sniff_image(data) == "image/bmp":
            logger.info("image is BMP; not sent to the model", key=image_key[:8])
            return _marker("unsupported", tag)
        logger.info("image bytes not a recognized image", key=image_key[:8])
        return _marker("other", tag)
    if cache is not None and cache._generation == generation:
        try:
            cache.store(message_id, image_key, data)
        except OSError as exc:
            logger.info("image cache write failed", error=type(exc).__name__)
    encoded = base64.b64encode(data).decode("ascii")
    return ImagePart(
        url=f"data:{mime};base64,{encoded}",
        detail=options.detail,
        source_type="feishu",
        source_name=tag or image_key[:16],
    )


async def images_for(
    api: FeishuApi,
    messages: list[dict],
    options: ImageOptions,
    cache: ImageCache | None = None,
) -> tuple[list[ImagePart], list[str]]:
    """Download the images of ``messages`` in parallel, in message order.

    Returns ``(parts, markers)``: the decoded images for the model — in the
    order the messages name them, each with ``source_name`` carrying its
    ``m12.1`` tag — and the per-image failure markers (also tagged and in
    order). A slow or stuck image only delays itself, up to
    ``options.timeout``. Every failure of a single image — including
    unexpected exceptions — downgrades that image to a marker; the delivery
    itself never fails. Beyond ``max_per_delivery`` images the newest are
    kept and the omission is reported. Of images that together are more than
    ``max_total_bytes`` the newest are kept too, and each one left out gets
    a marker of its own. ``DOWNLOADS_AT_ONCE`` run at a time; the time one
    may take starts when its own download does.
    """
    slots: list[tuple[str, dict, str]] = []
    for msg in messages:
        for index, key in enumerate(msg.get("images") or [], start=1):
            slots.append((f"m{msg.get('seq')}.{index}", msg, str(key)))
    if not options.enabled:
        return [], [f"[image {tag}]" for tag, _m, _k in slots]
    omitted = 0
    if len(slots) > options.max_per_delivery:
        omitted = len(slots) - options.max_per_delivery
        # keep the newest: the last max_per_delivery slots
        slots = slots[-options.max_per_delivery :]
    parts: list[tuple[int, ImagePart]] = []
    markers: list[tuple[int, str]] = []
    gate = asyncio.Semaphore(DOWNLOADS_AT_ONCE)

    async def one(order: int, tag: str, msg: dict, key: str) -> None:
        try:
            async with gate:
                outcome = await download_image(
                    api,
                    str(msg.get("message_id") or ""),
                    key,
                    options=options,
                    cache=cache,
                    tag=tag,
                )
        except Exception as exc:
            logger.warning(
                "image download raised", tag=tag, error=type(exc).__name__
            )
            outcome = _marker("other", tag)
        if isinstance(outcome, ImagePart):
            parts.append((order, outcome))
        else:
            markers.append((order, outcome))

    await asyncio.gather(
        *(one(i, tag, msg, key) for i, (tag, msg, key) in enumerate(slots))
    )
    total = 0
    kept: list[tuple[int, ImagePart]] = []
    for order, part in sorted(parts, key=lambda p: p[0], reverse=True):  # newest first
        encoded = part.url.partition(",")[2]
        total += len(encoded) * 3 // 4 - encoded[-2:].count("=")  # the picture's bytes
        if total > options.max_total_bytes:
            markers.append((order, _marker("too_much", slots[order][0])))
        else:
            kept.append((order, part))
    ordered_parts = [part for _o, part in sorted(kept, key=lambda p: p[0])]
    ordered_markers = [mark for _o, mark in sorted(markers, key=lambda m: m[0])]
    if omitted:
        ordered_markers.append(
            f"({omitted} older images not downloaded; feishu_history shows them)"
        )
    return ordered_parts, ordered_markers
