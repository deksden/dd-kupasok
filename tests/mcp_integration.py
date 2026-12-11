"""Exercise Streamable HTTP, bearer scope, and Mac receipts against a temporary database."""

import asyncio
from pathlib import Path
import socket
import tempfile
import threading
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import uvicorn

from agent_mcp import MCP_PATH, create_app
from kupasok import make_server


BRIDGE = "fixture-bridge-" * 4
AGENT = "fixture-agent-" * 4
REQUEST_ID = "2def2467-bec0-4782-a07b-5a2704066921"


async def exercise(mcp_url, core_url):
    async with httpx.AsyncClient(timeout=4) as client:
        assert (await client.post(mcp_url, json={})).status_code == 401
        for token in ("wrong", BRIDGE):
            reply = await client.post(mcp_url, headers={"Authorization": f"Bearer {token}"}, json={})
            assert reply.status_code == 401
        reply = await client.post(f"{core_url}/sync/pull", headers={"Authorization": f"Bearer {AGENT}"}, json={})
        assert reply.status_code == 401
        reply = await client.post(f"{core_url}/agent/list_items", headers={"Authorization": f"Bearer {BRIDGE}"}, json={})
        assert reply.status_code == 401

    async with httpx.AsyncClient(timeout=4, headers={"Authorization": f"Bearer {AGENT}"}) as client:
        async with streamable_http_client(mcp_url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                assert tools.keys() == {"list_items", "add_items", "get_icloud_status"}
                assert tools["list_items"].annotations.readOnlyHint
                assert tools["add_items"].annotations.idempotentHint

                async def call(tool, arguments=None):
                    result = await session.call_tool(tool, arguments)
                    assert not result.isError, result
                    return result.structuredContent

                initial = await call("list_items")
                assert initial["freshness"] == "unavailable" and initial["items"] == []
                batch = {"request_id": REQUEST_ID, "titles": ["Молоко", "Хлеб"]}
                queued = await call("add_items", batch)
                assert not queued["all_applied"]
                assert [item["status"] for item in queued["items"]] == ["queued", "queued"]
                assert queued == await call("add_items", batch)
                assert (await session.call_tool("add_items", dict(batch, titles=["Яйца"]))).isError
                assert (await session.call_tool("add_items", dict(batch, titles=[" "]))).isError
                assert (await session.call_tool("get_icloud_status", {
                    "request_id": "00000000-0000-0000-0000-000000000000",
                })).isError
                receipt = {"request_id": REQUEST_ID}
                assert queued == await call("get_icloud_status", receipt)

                async with httpx.AsyncClient(timeout=4, headers={"Authorization": f"Bearer {BRIDGE}"}) as mac:
                    pulled = (await mac.post(f"{core_url}/sync/pull", json={})).json()["commands"]
                    command_ids = [command["id"] for command in pulled]
                    assert command_ids == [item["command_id"] for item in queued["items"]]
                    assert all(command["skipExisting"] for command in pulled)
                    (await mac.post(f"{core_url}/sync/push", json={
                        "items": ["Молоко"], "applied": command_ids[:1],
                    })).raise_for_status()
                    partial = await call("get_icloud_status", receipt)
                    assert not partial["all_applied"]
                    assert [item["status"] for item in partial["items"]] == ["applied", "queued"]
                    (await mac.post(f"{core_url}/sync/push", json={
                        "items": batch["titles"], "applied": command_ids,
                    })).raise_for_status()

                applied = await call("get_icloud_status", receipt)
                assert applied["all_applied"]
                assert applied["items"][0]["applied_at"] == partial["items"][0]["applied_at"]
                assert applied == await call("add_items", batch)
                page = await call("list_items", {"limit": 1})
                assert page["items"] == ["Молоко"] and page["next_offset"] == 1
                assert page["total"] == 2 and page["pending_count"] == 0
                assert page["last_device_sync_at"] and page["freshness"] == "recent"
                assert (await call("list_items", {"offset": 1}))["items"] == ["Хлеб"]


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        database = Path(directory) / "kupasok.sqlite3"
        with make_server(("127.0.0.1", 0), database, BRIDGE, agent_token=AGENT) as core:
            core_url = f"http://127.0.0.1:{core.server_port}/kupasok"
            mcp_url = f"http://127.0.0.1:{listener.getsockname()[1]}{MCP_PATH}"
            app = create_app(AGENT, "kupasok.example.org", f"{core_url}/agent")
            mcp = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical"))
            threads = [threading.Thread(target=core.serve_forever, daemon=True),
                       threading.Thread(target=mcp.run, kwargs={"sockets": [listener]}, daemon=True)]
            for thread in threads:
                thread.start()
            try:
                until = time.monotonic() + 5
                while not mcp.started and time.monotonic() < until:
                    time.sleep(0.01)
                assert mcp.started
                asyncio.run(exercise(mcp_url, core_url))
            finally:
                mcp.should_exit = True
                core.shutdown()
                for thread in threads:
                    thread.join(5)
    print("Kupasok MCP integration passed")
