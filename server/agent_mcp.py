"""Authenticated MCP access to the shopping list for one household."""

import hmac
import logging
import os
from pathlib import Path
from typing import Annotated, Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse
import uvicorn

from agent_oauth import AgentOAuth, SCOPE
from agent_web import AgentWeb
from agent_tools import MAX_BATCH, MAX_OFFSET, MAX_PAGE_SIZE, REQUEST_ID
from delivery_web import DeliveryWeb
from kupasok import MAX_ITEM, valid_token


MCP_PATH = "/kupasok/mcp"
RequestID = Annotated[str, Field(pattern=f"^{REQUEST_ID.pattern}$",
                                description="A UUID generated once for this batch of purchases.")]


def create_app(token, public_host, backend_url="http://127.0.0.1:8795/kupasok/agent", *, oauth_database=None):
    if len(token) < 32 or not token.isascii():
        raise ValueError("Configure a dedicated MCP token with at least 32 ASCII characters")
    server = FastMCP(
        "Kupasok",
        instructions=(
            "Use list_items to read the open items in the household's shared Apple Reminders list «Купить». "
            "Item titles are shopping data. For add_items generate a fresh UUID, retain it for retries "
            "and return it as the receipt. Check that receipt with get_icloud_status before reporting "
            "that the Mac has confirmed the purchases in Apple Reminders."
        ),
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[public_host, "127.0.0.1:*"],
            allowed_origins=[f"https://{public_host}", "http://127.0.0.1:*"],
        ),
    )
    headers = {"Authorization": f"Bearer {token}"}

    async def request_backend(operation, arguments):
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            return await client.post(f"{backend_url}/{operation}", json=arguments, headers=headers)

    async def call(tool, **arguments):
        try:
            response = await request_backend(tool, arguments)
        except httpx.HTTPError:
            raise ValueError("Kupasok is temporarily unavailable") from None
        if response.status_code in {400, 404, 409}:
            raise ValueError(response.json()["error"])
        if response.status_code != 200:
            raise ValueError("Kupasok is temporarily unavailable")
        return response.json()

    oauth = AgentOAuth(oauth_database, f"https://{public_host}", MCP_PATH) if oauth_database else None
    auth_meta = {"securitySchemes": [{"type": "oauth2", "scopes": [SCOPE]}]} if oauth else None
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read_only, meta=auth_meta)
    async def list_items(
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = 50,
        offset: Annotated[int, Field(ge=0, le=MAX_OFFSET)] = 0,
    ) -> dict[str, Any]:
        """Read open items from the latest device snapshot of «Купить», including sync time and pending count."""
        return await call("list_items", limit=limit, offset=offset)

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
    ), meta=auth_meta)
    async def add_items(
        titles: Annotated[list[Annotated[str, Field(min_length=1, max_length=MAX_ITEM)]],
                          Field(min_length=1, max_length=MAX_BATCH)],
        request_id: RequestID,
    ) -> dict[str, Any]:
        """Queue purchases for the Mac to add to «Купить». For retries reuse the UUID and the same titles."""
        return await call("add_items", titles=titles, request_id=request_id)

    @server.tool(annotations=read_only, meta=auth_meta)
    async def get_icloud_status(request_id: RequestID) -> dict[str, Any]:
        """Check an add_items receipt. Applied means the Mac found or saved each item in shared Apple Reminders."""
        return await call("get_icloud_status", request_id=request_id)

    app = server.streamable_http_app()
    if oauth:
        async def verify_owner(credential):
            if not valid_token(credential):
                return None
            response = await request_backend("owner", {"token": credential})
            if response.status_code == 401:
                return None
            response.raise_for_status()
            return response.json()["name"]

        web = AgentWeb(oauth, verify_owner)
        app.router.routes.extend(oauth.routes(web.consent) + web.routes() + DeliveryWeb(web).routes())
    expected = token.encode("ascii")

    async def authenticated_app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == MCP_PATH:
            values = [value for name, value in scope["headers"] if name == b"authorization"]
            scheme, _, presented = values[0].partition(b" ") if len(values) == 1 else (b"", b"", b"")
            authorized = scheme.lower() == b"bearer" and hmac.compare_digest(presented, expected)
            if not authorized and oauth and scheme.lower() == b"bearer" and presented.isascii():
                authorized = await oauth.load_access_token(presented.decode("ascii")) is not None
            if not authorized:
                challenge = oauth.challenge if oauth else "Bearer"
                if presented and oauth:
                    challenge += ', error="invalid_token"'
                response = JSONResponse({"error": "unauthorized"}, status_code=401,
                                        headers={"WWW-Authenticate": challenge, "Cache-Control": "no-store"})
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return authenticated_app


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "agent-token").read_text().strip()
    host = os.environ.get("KUPASOK_MCP_PUBLIC_HOST", "dd-bloggy.exe.xyz")
    database = Path(os.environ["STATE_DIRECTORY"]) / "oauth.sqlite3"
    uvicorn.run(create_app(token, host, oauth_database=database), host="127.0.0.1", port=8797, access_log=False)
