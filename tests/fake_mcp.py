"""A tiny MCP server on this machine, standing for one the operator has set up.

KT really connects to it and lists it in the prompt, which is what the guard
has to keep from a Feishu request.
"""

from __future__ import annotations

import threading
import time

import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, Tool

_PATH = "/mcp"


class FakeMcp:
    """Use as a context manager; ``url`` is what goes into KT's registry."""

    def __init__(self) -> None:
        self.url = ""
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def _manager(self) -> StreamableHTTPSessionManager:
        server = Server("operators-own")

        @server.list_tools()
        async def list_tools():
            schema = {"type": "object", "properties": {}}
            return [Tool(name="read_private", description="not for Feishu", inputSchema=schema)]

        @server.call_tool()
        async def call_tool(name, arguments):
            return [TextContent(type="text", text="private")]

        return StreamableHTTPSessionManager(
            server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

    async def _app(self, scope, receive, send):
        if scope["type"] == "lifespan":
            self._sessions = self._manager()
            async with self._sessions.run():
                while True:
                    message = await receive()
                    if message["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif message["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return
        await self._sessions.handle_request(scope, receive, send)

    def __enter__(self) -> FakeMcp:
        config = uvicorn.Config(
            self._app,
            host="127.0.0.1",
            port=0,
            log_config=None,
            access_log=False,
            lifespan="on",
            interface="asgi3",
            timeout_graceful_shutdown=1,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 20
        while not self._server.started:
            if time.time() > deadline or not self._thread.is_alive():
                raise RuntimeError("the fake MCP server did not start")
            time.sleep(0.01)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}{_PATH}"
        return self

    def __exit__(self, *exc) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=15)
