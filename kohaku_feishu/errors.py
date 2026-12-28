"""Error types shared by the Feishu client modules.

Nothing here ever embeds credentials or message content — errors carry codes,
endpoint names and short descriptions only.

Error classes carry a ``category`` so callers can branch on behavior instead
of comparing numeric codes (rate_limited / quota / auth / no_scope /
not_in_chat / recalled / not_available / restricted / other).
"""

from __future__ import annotations

__all__ = [
    "QUOTA_TEXT",
    "ApiError",
    "AuthError",
    "DownloadAborted",
    "ErrorCategory",
    "FatalAuthError",
    "FeishuError",
    "FrameError",
    "PayloadTooLarge",
    "categorize",
]

ErrorCategory = str

# Server text kept on ApiError.msg is cut to this many characters.
_MSG_MAX_CHARS = 300


class FeishuError(Exception):
    """Base class for all kohaku_feishu errors."""


class AuthError(FeishuError):
    """Credentials were rejected (HTTP 401-ish or app secret refused)."""

    category = "auth"


class FatalAuthError(AuthError):
    """Credentials are wrong; retrying with the same pair will not help.

    The long connection stops retrying until new credentials are supplied.
    """


class ApiError(FeishuError):
    """The Feishu REST API returned a non-zero business code or HTTP error.

    ``str()`` deliberately carries only the endpoint, code and category;
    the server-provided ``msg`` stays on the ``msg`` attribute (cut to
    300 characters) since it can echo message content and must not reach logs.
    """

    def __init__(
        self,
        code: int,
        msg: str,
        endpoint: str,
        category: ErrorCategory = "other",
        *,
        http_status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"feishu api error on {endpoint}: code={code} category={category}")
        self.code = code
        self.msg = msg[:_MSG_MAX_CHARS]
        self.endpoint = endpoint
        self.category = category
        self.http_status = http_status
        # Rate limit: server-advised seconds (x-ogw-ratelimit-reset) when the
        # wait is too long to retry inline.
        self.retry_after = retry_after


class FrameError(FeishuError):
    """A protobuf frame could not be decoded (truncated, corrupt, wrong wire type)."""


class PayloadTooLarge(FeishuError):
    """An inbound fragmented payload exceeded its size/parts budget."""


class DownloadAborted(FeishuError):
    """A streaming download was stopped because it exceeded the size limit."""


# ---------------------------------------------------------------------------
# Code → category mapping
# ---------------------------------------------------------------------------

# Sources: the general error code list (通用错误码) and the page of each endpoint
# on open.feishu.cn/document; per-item notes where the doc does not cover it.
_RATE_LIMITED = frozenset({230020, 99991400, 1000004, 1000005})
# Token invalid/expired: drop cache, refetch once (generic_errors.md 99991663).
_AUTH = frozenset({99991663, 99991661})
# 99991661: request missing Authorization (auth header lost) — fix and redo
# like 99991663.
# Bad credentials — user must fix app_id/app_secret; no retry, no refetch.
# 10015 wrong app secret (generic_errors.md); 10005 app id unauthorized;
# 10012/10013 get app/tenant token fail; 10014: the real token endpoint
# answered a made-up app id with ``{"code":10014,"msg":"app id not exists"}``
# (seen 2026-12-23; the general list words this code differently).
# 11209 app not exist (generic_errors.md). The tenant-token endpoint doc
# itself lists no codes (it defers to the general list).
_BAD_CREDENTIALS = frozenset({10015, 10005, 10012, 10013, 10014, 11209})
_NO_SCOPE = frozenset({99991672, 230027})
_NOT_IN_CHAT = frozenset({230002, 234004, 10030})
_RECALLED = frozenset({230011, 230110})
# 230110: message deleted (get interface family) — same handling as recalled.
_NOT_AVAILABLE = frozenset({230013})
_RESTRICTED = frozenset({234038})
# 234019: scope CheckAppTenant fail — permission info not fetched yet;
# transient, retry works.
_TEMPORARY = frozenset({234019})
# 99991403: the tenant's monthly API calls are used up.
# Retrying cannot help, and it arrives with HTTP 429, so it is told apart
# from rate limiting.
_QUOTA = frozenset({99991403})
# What people are told then: on the settings page and as the AI's failed send.
QUOTA_TEXT = (
    "飞书这个月的调用额度用完了，机器人暂时不能回复。请公司的飞书管理员在管理后台的"  # noqa: RUF001
    "「费用中心 → 权益数据」里查看，升级版本或等下个月。"  # noqa: RUF001
)

# Rate limited / token expired are carried as ApiError with the matching
# category ("rate_limited" / "auth") — no dedicated subclasses, so callers
# branch on ``category`` only.


def categorize(code: int, http_status: int | None = None) -> ErrorCategory:
    """Map a Feishu business code (and optional HTTP status) to a category."""
    if code in _QUOTA:
        return "quota"
    if code in _RATE_LIMITED:
        return "rate_limited"
    if code in _AUTH:
        return "auth"
    if code in _BAD_CREDENTIALS:
        return "bad_credentials"
    if code in _NO_SCOPE:
        return "no_scope"
    if code in _NOT_IN_CHAT:
        return "not_in_chat"
    if code in _RECALLED:
        return "recalled"
    if code in _NOT_AVAILABLE:
        return "not_available"
    if code in _RESTRICTED:
        return "restricted"
    if code in _TEMPORARY:
        return "temporary"
    if http_status == 429:
        # Some rate-limit responses come as HTTP 429 without a body code.
        return "rate_limited"
    return "other"
