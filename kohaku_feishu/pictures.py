"""The only pictures ``feishu_send`` can send: those generated in this session.

KT keeps each picture a model or its image tool makes at
``<session>.artifacts/generated_images/<sha256 of the content>/<name>``. The AI
names one by its age, ``latest`` or ``latest.2``, so nothing it writes is used
as a path. A file counts only if nothing from the artifacts folder down to it
is a link, it has no second name elsewhere, and its content still matches the
hash it is filed under.
"""

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any

from .errors import FeishuError
from .media import MAX_IMAGE_BYTES

_ALIAS = re.compile(r"latest(?:\.([1-9][0-9]{0,2}))?")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NAME_SURROGATE = 0x20000000  # reparse points that stand for another path
_WITHOUT = "Send the text without images."


def _own(path: Path) -> os.stat_result | None:
    """What is at ``path`` itself: None for nothing, a link or a junction."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    # a Windows junction is a directory to lstat, told apart by its tag only
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) & _NAME_SURROGATE:
        return None
    return info


def _folder(path: Path) -> list[Path]:
    """The entries of ``path``, if it is a folder in its own right."""
    info = _own(path)
    if info is None or not stat.S_ISDIR(info.st_mode):
        return []
    try:
        return list(path.iterdir())
    except OSError:
        return []


def _newest_first(artifacts: Path) -> list[tuple[Path, int, str]]:
    """(file, size, hash it is filed under) of every picture that counts."""
    root = artifacts / "generated_images"
    found = []
    if _own(artifacts) is not None:
        for folder in _folder(root):
            if not _SHA256.fullmatch(folder.name):
                continue
            for path in _folder(folder):
                info = _own(path)
                if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                    continue
                found.append((info.st_mtime_ns, path.name, path, info.st_size, folder.name))
    found.sort(reverse=True)
    return [(path, size, digest) for _, _, path, size, digest in found]


def generated_picture(store: Any, spec: str) -> bytes:
    """The picture ``spec`` names in the session of ``store``, or why not.

    Reads files: run it off the event loop.
    """
    match = _ALIAS.fullmatch(spec)
    if match is None:
        raise FeishuError(
            f"{spec!r} cannot be sent. Only pictures generated in this session can "
            f"be: latest (the newest) or latest.2 (the one before it). {_WITHOUT}"
        )
    artifacts = getattr(store, "artifacts_dir", None)
    if artifacts is None:
        raise FeishuError(
            f"this AI keeps no session, so it has no picture to send. {_WITHOUT}"
        )
    number = int(match.group(1) or 1)
    pictures = _newest_first(Path(artifacts))
    if number > len(pictures):
        raise FeishuError(
            f"there is no {spec}: {len(pictures)} picture(s) generated in this "
            f"session can be sent. {_WITHOUT}"
        )
    path, size, digest = pictures[number - 1]
    if size > MAX_IMAGE_BYTES:
        raise FeishuError(
            f"{spec} is {size / 1048576:.1f} MB; images are limited to 10 MB. {_WITHOUT}"
        )
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise FeishuError(
            f"{spec} could not be read ({type(exc).__name__}). {_WITHOUT}"
        ) from exc
    if hashlib.sha256(data).hexdigest() != digest:
        raise FeishuError(
            f"{spec} is not sent: its file was changed after it was made. {_WITHOUT}"
        )
    return data
