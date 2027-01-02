"""A person's own documents at Feishu, asked for with that person's access token.

Each call is one documented open platform request (the pages were read on
2026-12-28 and 2026-12-29); what the server answers comes back as its ``data``.
The calls that change something are the last ones here. None of them is made
for an AI: see ``docschange``.

- The token travels in the ``Authorization`` header and nowhere else.
- What becomes part of an address (a document, sheet, table or record id) is
  checked letter by letter first: a name the AI made up cannot turn a request
  into one for another address.
- No redirect is followed, and an answer is read up to a bound.
- ``str()`` of an error has the kind and Feishu's number, never its words.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from .api import DEFAULT_BASE_URL
from .errors import FeishuError

__all__ = ["DocsApi", "DocsError"]

MAX_ANSWER_BYTES = 20 * 1024 * 1024
SEARCH_MOST = 50  # per request, both searches
SEARCH_WINDOW = 200  # 搜索云文档: offset + count stays below this

# 通用错误码 (server-docs/api-call-guide/generic-error-code)
_TOKEN = frozenset({99991663, 99991668, 99991677})  # the access token is not taken
_NOT_AGREED = frozenset({99991679})  # the person did not allow this
_APP_SCOPE = frozenset({99991672})  # the app was not given the permission
_APP = frozenset({99991401, 99991403, 99991662, 99991673})  # the app itself may not
# and what each kind of document says of itself (the error tables of its pages)
_LIMIT = frozenset({99991400, 1254290})
_DENIED = frozenset({1770032, 1770040, 131006, 1310213, 1254302, 1254303, 1254304})
_MISSING = frozenset(
    {
        *(1770002, 1770003),  # docx: not found, deleted
        131005,  # wiki
        *(1310214, 1310249),  # sheets: not found, deleted
        *(1254003, 1254004, 1254005, 1254006),  # bitable: a wrong id
        *(1254040, 1254041, 1254042, 1254043),  # bitable: no such app, table, view, record
    }
)
_LARGE = frozenset({1770033, 1254030})
_TEMPORARY = frozenset({1254036, 1254291, 1254607, 1255040})

_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
_RANGE = re.compile(r"[A-Za-z0-9]{1,40}![A-Z]{1,3}[0-9]{1,7}:[A-Z]{1,3}[0-9]{1,7}")
_ONCE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_RENDERED = ("ToString", "Formula")  # a cell as it shows, or with its formula as written
_SCOPE_NAME = re.compile(r"[a-z0-9_.:\-]{3,80}")
_SCOPES_MOST = 10


class DocsError(FeishuError):
    """A request for a person's documents did not work.

    ``kind``: ``network`` · ``temporary`` · ``limit`` (too many requests) ·
    ``token`` (the access token is not taken: renew it) · ``not_agreed`` (the
    person's grant does not include this) · ``app_scope`` (the app was not given
    the permission) · ``app`` (the app may not call at all) · ``denied`` (this
    person may not see or change it) · ``missing`` (no such thing) · ``large`` ·
    ``bad`` (what was asked for makes no sense) · ``other``.

    ``scopes``: the permissions Feishu named as missing, if it named any.

    ``unclear``: Feishu took the request and its answer is no plain no, so what
    was asked for may have been done. It matters for a request that changes
    something; no answer at all (``network``, ``temporary``) leaves as much open.
    """

    def __init__(
        self,
        kind: str,
        *,
        code: int | None = None,
        scopes: tuple[str, ...] = (),
        unclear: bool = False,
    ) -> None:
        numbered = "" if code is None else f" code={code}"
        super().__init__(f"feishu documents: {kind}{numbered}")
        self.kind = kind
        self.code = code
        self.scopes = scopes
        self.unclear = unclear


def _id(value: Any) -> str:
    """``value`` as a part of an address, or ``bad``."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise DocsError("bad")
    return value


def _cells(value: Any) -> str:
    """``<sheetId>!A1:B2``, or ``bad``."""
    if not isinstance(value, str) or not _RANGE.fullmatch(value):
        raise DocsError("bad")
    return value


def _once(value: Any) -> str:
    """A uuid4 that lets Feishu know a request it has seen before, or ``bad``."""
    if not isinstance(value, str) or not _ONCE.fullmatch(value):
        raise DocsError("bad")
    return value


def _dicts(found: Any) -> list[dict[str, Any]]:
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def _named_scopes(answer: dict) -> tuple[str, ...]:
    """The permission names in ``error.permission_violations``, and only names."""
    error = answer.get("error")
    listed = error.get("permission_violations") if isinstance(error, dict) else None
    names: list[str] = []
    for entry in listed if isinstance(listed, list) else []:
        subject = entry.get("subject") if isinstance(entry, dict) else None
        if isinstance(subject, str) and _SCOPE_NAME.fullmatch(subject) and subject not in names:
            names.append(subject)
    return tuple(names[:_SCOPES_MOST])


def _error(status: int, answer: dict) -> DocsError:
    code = answer.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    scopes = _named_scopes(answer)
    for kind, codes in (
        ("token", _TOKEN),
        ("not_agreed", _NOT_AGREED),
        ("app_scope", _APP_SCOPE),
        ("app", _APP),
        ("limit", _LIMIT),
        ("denied", _DENIED),
        ("missing", _MISSING),
        ("large", _LARGE),
        ("temporary", _TEMPORARY),
    ):
        if code in codes:
            return DocsError(kind, code=code, scopes=scopes)
    by_status = {400: "bad", 401: "token", 403: "denied", 404: "missing", 429: "limit"}
    kind = by_status.get(status) or ("temporary" if status >= 500 else "other")
    return DocsError(kind, code=code, scopes=scopes)


class DocsApi:
    """The document requests, each with the token of the person they are for."""

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = base_url.rstrip("/") + "/open-apis"
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=False, timeout=httpx.Timeout(30.0)
        )

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def _call(
        self,
        token: str,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(token, str) or not token:
            raise DocsError("token")
        raw = bytearray()
        try:
            async with self._http.stream(
                method,
                self._base + path,
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                status = response.status_code
                async for chunk in response.aiter_bytes():
                    raw += chunk
                    if len(raw) > MAX_ANSWER_BYTES:
                        if status >= 500:  # as any answer of that kind, whatever its length
                            raise DocsError("temporary")
                        raise DocsError("large", unclear=200 <= status < 300)
        except httpx.HTTPError:
            raise DocsError("network") from None
        except (httpx.InvalidURL, ValueError):  # words that cannot be sent as they are
            raise DocsError("bad") from None
        try:
            answer = json.loads(bytes(raw))
        except (ValueError, RecursionError):
            answer = None
        if not isinstance(answer, dict):
            answer = {}
        code = answer.get("code")
        numbered = isinstance(code, int) and not isinstance(code, bool)
        if status == 200 and numbered and code == 0:
            data = answer.get("data")
            return data if isinstance(data, dict) else {}
        error = _error(status, answer)
        # a success in all but its form, or one that nobody can read
        error.unclear = 200 <= status < 300 and (not numbered or code == 0)
        raise error

    # ── finding ────────────────────────────────────────────────────

    async def search(
        self, token: str, words: str, *, count: int = 20, offset: int = 0
    ) -> dict[str, Any]:
        """搜索云文档: ``docs_entities`` (``docs_token``, ``docs_type``, ``title``),
        ``has_more``, ``total``."""
        count = min(max(int(count), 1), SEARCH_MOST)
        offset = min(max(int(offset), 0), SEARCH_WINDOW - 1 - count)
        body = {"search_key": words, "count": count, "offset": offset}
        return await self._call(token, "POST", "/suite/docs-api/search/object", body=body)

    async def wiki_search(
        self, token: str, words: str, *, page_size: int = 20, page_token: str = ""
    ) -> dict[str, Any]:
        """搜索 Wiki: ``items`` (``node_id``, ``obj_token``, ``obj_type``, ``title``,
        ``url``), ``has_more``, ``page_token``."""
        params: dict[str, Any] = {"page_size": min(max(int(page_size), 1), SEARCH_MOST)}
        if page_token:
            params["page_token"] = page_token
        return await self._call(
            token, "POST", "/wiki/v2/nodes/search", params=params, body={"query": words}
        )

    async def wiki_node(self, token: str, node_token: str) -> dict[str, Any]:
        """获取知识空间节点信息: the ``node`` (``obj_type``, ``obj_token``, ``title``)."""
        data = await self._call(
            token, "GET", "/wiki/v2/spaces/get_node", params={"token": _id(node_token)}
        )
        node = data.get("node")
        return node if isinstance(node, dict) else {}

    # ── documents ──────────────────────────────────────────────────

    async def document(self, token: str, document_id: str) -> dict[str, Any]:
        """获取文档基本信息: ``document_id``, ``revision_id``, ``title``."""
        data = await self._call(token, "GET", f"/docx/v1/documents/{_id(document_id)}")
        document = data.get("document")
        return document if isinstance(document, dict) else {}

    async def document_text(self, token: str, document_id: str) -> str:
        """获取文档纯文本内容."""
        data = await self._call(
            token, "GET", f"/docx/v1/documents/{_id(document_id)}/raw_content", params={"lang": 0}
        )
        content = data.get("content")
        return content if isinstance(content, str) else ""

    # ── spreadsheets ───────────────────────────────────────────────

    async def spreadsheet(self, token: str, spreadsheet_token: str) -> dict[str, Any]:
        """获取电子表格信息: ``title``, ``token``, ``url``."""
        data = await self._call(token, "GET", f"/sheets/v3/spreadsheets/{_id(spreadsheet_token)}")
        spreadsheet = data.get("spreadsheet")
        return spreadsheet if isinstance(spreadsheet, dict) else {}

    async def sheets(self, token: str, spreadsheet_token: str) -> list[dict[str, Any]]:
        """获取工作表: each with ``sheet_id``, ``title``, ``hidden``, ``resource_type``
        and ``grid_properties`` (``row_count``, ``column_count``)."""
        data = await self._call(
            token, "GET", f"/sheets/v3/spreadsheets/{_id(spreadsheet_token)}/sheets/query"
        )
        return _dicts(data.get("sheets"))

    async def sheet_values(
        self, token: str, spreadsheet_token: str, cells: str, *, rendered: str = "ToString"
    ) -> dict[str, Any]:
        """读取单个范围 (``<sheetId>!A1:B2``): the ``valueRange`` (``range``, ``values``)."""
        if not isinstance(cells, str) or not _RANGE.fullmatch(cells):
            raise DocsError("bad")
        if rendered not in _RENDERED:
            raise DocsError("bad")
        data = await self._call(
            token,
            "GET",
            f"/sheets/v2/spreadsheets/{_id(spreadsheet_token)}/values/{cells}",
            params={"valueRenderOption": rendered, "dateTimeRenderOption": "FormattedString"},
        )
        found = data.get("valueRange")
        return found if isinstance(found, dict) else {}

    # ── bitable ────────────────────────────────────────────────────

    async def base(self, token: str, app_token: str) -> dict[str, Any]:
        """获取多维表格元数据: ``app_token``, ``name``, ``revision``."""
        data = await self._call(token, "GET", f"/bitable/v1/apps/{_id(app_token)}")
        app = data.get("app")
        return app if isinstance(app, dict) else {}

    async def tables(self, token: str, app_token: str) -> list[dict[str, Any]]:
        """列出数据表 (the first hundred): each with ``table_id`` and ``name``."""
        data = await self._call(
            token, "GET", f"/bitable/v1/apps/{_id(app_token)}/tables", params={"page_size": 100}
        )
        return _dicts(data.get("items"))

    async def records(
        self,
        token: str,
        app_token: str,
        table_id: str,
        *,
        page_size: int = 20,
        page_token: str = "",
    ) -> dict[str, Any]:
        """查询记录: ``items`` (``record_id``, ``fields``), ``has_more``, ``page_token``,
        ``total``."""
        params: dict[str, Any] = {
            "page_size": min(max(int(page_size), 1), 100),
            "user_id_type": "open_id",
        }
        if page_token:
            params["page_token"] = page_token
        return await self._call(
            token,
            "POST",
            f"/bitable/v1/apps/{_id(app_token)}/tables/{_id(table_id)}/records/search",
            params=params,
            body={"automatic_fields": False},
        )

    async def records_by_id(
        self, token: str, app_token: str, table_id: str, record_ids: list[str]
    ) -> dict[str, Any]:
        """批量获取记录: ``records`` (``record_id``, ``fields``), ``absent_record_ids``,
        ``forbidden_record_ids``."""
        return await self._call(
            token,
            "POST",
            f"/bitable/v1/apps/{_id(app_token)}/tables/{_id(table_id)}/records/batch_get",
            body={
                "record_ids": [_id(one) for one in record_ids],
                "user_id_type": "open_id",
                "automatic_fields": False,
            },
        )

    # ── changing: only ever what a person has just confirmed ───────

    async def blocks(self, token: str, document_id: str, *, page_token: str = "") -> dict[str, Any]:
        """获取文档所有块: ``items`` (``block_id``, ``block_type`` and the body under the
        name of its kind), ``has_more``, ``page_token``."""
        params: dict[str, Any] = {"page_size": 500, "document_revision_id": -1}
        if page_token:
            params["page_token"] = page_token
        return await self._call(
            token, "GET", f"/docx/v1/documents/{_id(document_id)}/blocks", params=params
        )

    async def block(self, token: str, document_id: str, block_id: str) -> dict[str, Any]:
        """获取块的内容: the ``block`` as it is now."""
        data = await self._call(
            token,
            "GET",
            f"/docx/v1/documents/{_id(document_id)}/blocks/{_id(block_id)}",
            params={"document_revision_id": -1},
        )
        block = data.get("block")
        return block if isinstance(block, dict) else {}

    async def add_blocks(
        self, token: str, document_id: str, children: list[dict[str, Any]], *, once: str
    ) -> dict[str, Any]:
        """创建块: ``children`` after everything else in the document. ``once`` is a
        uuid4: the same request sent twice adds them once."""
        document = _id(document_id)
        return await self._call(
            token,
            "POST",
            f"/docx/v1/documents/{document}/blocks/{document}/children",
            params={"document_revision_id": -1, "client_token": _once(once)},
            body={"children": children, "index": -1},
        )

    async def set_block_text(
        self, token: str, document_id: str, block_id: str, elements: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """更新块的内容 (``update_text_elements``): the text of one block becomes
        ``elements``."""
        return await self._call(
            token,
            "PATCH",
            f"/docx/v1/documents/{_id(document_id)}/blocks/{_id(block_id)}",
            params={"document_revision_id": -1},
            body={"update_text_elements": {"elements": elements}},
        )

    async def new_document(self, token: str, title: str) -> dict[str, Any]:
        """创建文档, among the person's own: the ``document`` (``document_id``, ``title``)."""
        data = await self._call(token, "POST", "/docx/v1/documents", body={"title": title})
        document = data.get("document")
        return document if isinstance(document, dict) else {}

    async def write_cells(
        self, token: str, spreadsheet_token: str, ranges: list[tuple[str, list[list[Any]]]]
    ) -> dict[str, Any]:
        """向多个范围写入数据: each ``(<sheetId>!A1:B2, rows)`` replaces what those cells
        hold, all of them or none."""
        body = {"valueRanges": [{"range": _cells(at), "values": rows} for at, rows in ranges]}
        return await self._call(
            token,
            "POST",
            f"/sheets/v2/spreadsheets/{_id(spreadsheet_token)}/values_batch_update",
            body=body,
        )

    async def append_rows(
        self, token: str, spreadsheet_token: str, cells: str, rows: list[list[Any]]
    ) -> dict[str, Any]:
        """追加数据 below the table that ``cells`` lies in. Rows are put in for them
        (``INSERT_ROWS``): the default of this request writes over what follows."""
        return await self._call(
            token,
            "POST",
            f"/sheets/v2/spreadsheets/{_id(spreadsheet_token)}/values_append",
            params={"insertDataOption": "INSERT_ROWS"},
            body={"valueRange": {"range": _cells(cells), "values": rows}},
        )

    async def add_record(
        self, token: str, app_token: str, table_id: str, fields: dict[str, Any], *, once: str
    ) -> dict[str, Any]:
        """新增记录: the ``record`` (``record_id``, ``fields``). ``once`` as in
        ``add_blocks``."""
        data = await self._call(
            token,
            "POST",
            f"/bitable/v1/apps/{_id(app_token)}/tables/{_id(table_id)}/records",
            params={"user_id_type": "open_id", "client_token": _once(once)},
            body={"fields": fields},
        )
        record = data.get("record")
        return record if isinstance(record, dict) else {}

    async def set_record(
        self, token: str, app_token: str, table_id: str, record_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """更新记录: the fields given are set, the others stay as they are."""
        data = await self._call(
            token,
            "PUT",
            f"/bitable/v1/apps/{_id(app_token)}/tables/{_id(table_id)}"
            f"/records/{_id(record_id)}",
            params={"user_id_type": "open_id"},
            body={"fields": fields},
        )
        record = data.get("record")
        return record if isinstance(record, dict) else {}
