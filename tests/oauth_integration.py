"""Exercise owner sign-in and OAuth with an isolated Kupasok and SQLite databases."""

import asyncio
from base64 import b64encode, urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
import threading
from time import time
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp.shared.auth import OAuthClientInformationFull
from starlette.testclient import TestClient

from agent_mcp import MCP_PATH, create_app
from agent_oauth import AgentOAuth, CLIENT_ID, METADATA_PATH, OWNER, PREFIX, REDIRECT_URI, SCOPE, key
from agent_web import DELIVERY_PATH, PATH, TICKET_SECONDS
from kupasok import make_server


BRIDGE = "fixture-bridge-" * 4
AGENT = "fixture-agent-" * 4
NAME = "Владелец тестового списка"


async def run(directory, core_url):
    host = "kupasok.example.org"
    origin = "https://" + host
    resource = origin + MCP_PATH
    database = Path(directory) / "oauth.sqlite3"
    oauth = AgentOAuth(database, origin, MCP_PATH)
    now = int(time())
    legacy = token_urlsafe(32)
    legacy_data = {"client_id": CLIENT_ID, "resource": resource, "subject": OWNER, "scopes": [SCOPE],
                   "expires_at": now + 3600}
    with oauth.db() as db:
        oauth.save(db, legacy, "refresh", "a" * 64, legacy_data, now + 3600)

    async def fixture_client(self, client_id):
        if client_id == CLIENT_ID:
            return OAuthClientInformationFull(client_id=CLIENT_ID, redirect_uris=[REDIRECT_URI],
                                              scope=SCOPE, token_endpoint_auth_method="none",
                                              grant_types=["authorization_code", "refresh_token"])

    AgentOAuth.get_client = fixture_client
    app = create_app(AGENT, host, backend_url=core_url + "/agent", oauth_database=database)
    headers = {"Origin": origin}
    bridge = {"Authorization": f"Bearer {BRIDGE}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        blocked = await client.post(MCP_PATH, json={})
        assert blocked.status_code == 401
        assert str(oauth.resource_metadata_url) in blocked.headers["www-authenticate"]
        metadata = (await client.get(str(oauth.resource_metadata_url))).json()
        assert metadata["resource"] == resource and metadata["authorization_servers"] == [oauth.issuer]
        issuer = (await client.get(METADATA_PATH)).json()
        assert issuer["issuer"] == oauth.issuer and issuer["code_challenge_methods_supported"] == ["S256"]

        assert "Вход владельца" in (await client.get(PATH)).text
        assert (await client.get(DELIVERY_PATH)).status_code == 401
        assert (await client.post(DELIVERY_PATH, headers=headers, data={"action": "save"})).status_code == 403
        assert (await client.post(PATH + "/api/list", json={})).status_code == 401
        assert (await client.post(PATH + "/api/open", json={})).status_code == 401
        assert (await client.post(PATH + "/api/code", headers={"Authorization": f"Bearer {AGENT}"})).status_code == 401
        async with httpx.AsyncClient() as phone:
            pairing = (await phone.post(core_url + "/mobile/v1/pairing/issue", headers=bridge, json={})).json()["code"]
            device = (await phone.post(core_url + "/mobile/v1/pairing/redeem", json={"code": pairing})).json()["token"]
        assert (await client.post(PATH + "/api/code", headers={"Authorization": f"Bearer {device}"})).status_code == 401
        assert (await client.post(PATH + "/api/open", headers={"Authorization": f"Bearer {device}"})).status_code == 401

        initial = (await client.post(PATH + "/api/list", headers=bridge, json={})).json()["connections"]
        assert len(initial) == 1 and initial[0]["connectedAt"] is None
        assert await oauth.load_refresh_token(None, legacy)
        issued = (await client.post(PATH + "/api/code", headers=bridge, json={})).json()
        assert issued["expiresIn"] == 300

        verifier = token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI,
                  "resource": resource, "scope": SCOPE, "state": token_urlsafe(16),
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        assert (await client.get(PREFIX + "/authorize", params=dict(params, code_challenge_method="plain"))).status_code == 400
        auth = await client.get(PREFIX + "/authorize", params=dict(params, redirect_uri="https://example.net"))
        assert auth.status_code == 400
        auth = await client.get(PREFIX + "/authorize", params=dict(params, scope="other"))
        error = parse_qs(urlsplit(auth.headers["location"]).query)
        assert error["iss"] == [oauth.issuer] and error["error"] == ["invalid_scope"]
        auth = await client.get(PREFIX + "/authorize", params=params)
        consent_url = auth.headers["location"]
        request, = parse_qs(urlsplit(consent_url).query)["request"]
        assert "Вход владельца" in (await client.get(consent_url)).text
        action = {"action": "allow"}
        assert (await client.post(consent_url, headers=headers, data=action)).status_code == 403
        handoff = await client.get(PATH + "/open")
        script = handoff.text.split("<script>", 1)[1].split("</script>", 1)[0]
        script_hash = b64encode(sha256(script.encode()).digest()).decode()
        assert f"script-src 'sha256-{script_hash}'" in handoff.headers["content-security-policy"]
        assert "set-cookie" not in handoff.headers
        response = await client.post(PATH + "/api/open", headers=bridge, json={})
        assert response.headers["cache-control"] == "no-store"
        ticket = response.raise_for_status().json()["ticket"]
        with oauth.db() as db:
            expiry, = db.execute("SELECT expires_at FROM oauth WHERE digest=?", (key(ticket),)).fetchone()
        assert expiry <= time() + TICKET_SECONDS
        assert (await client.post(PATH + "/login", headers={"Origin": "https://example.net"},
                                  data={"ticket": ticket})).status_code == 403
        handoff_login = await client.post(PATH + "/login", headers=headers, data={"ticket": ticket})
        assert handoff_login.status_code == 303 and handoff_login.headers["location"] == PATH
        assert "HttpOnly" in handoff_login.headers["set-cookie"] and "Secure" in handoff_login.headers["set-cookie"]
        assert "Разрешить доступ" in (await client.get(consent_url)).text
        assert (await client.post(PATH + "/api/list", headers=bridge, json={})).json()["connections"] == initial
        assert (await client.post(PATH + "/login", headers=headers, data={"ticket": ticket})).status_code == 401
        assert (await client.post(PATH + "/logout", headers=headers)).status_code == 303

        delivery_code = (await client.post(PATH + "/api/code", headers=bridge, json={})).json()["code"]
        delivery_login = await client.post(PATH + "/login", headers=headers,
                                           data={"code": delivery_code, "next": "delivery"})
        assert delivery_login.status_code == 303 and delivery_login.headers["location"] == DELIVERY_PATH
        assert "Сохранённых адресов пока нет" in (await client.get(DELIVERY_PATH)).text
        home = {"action": "save", "label": "Тестовый <дом>", "city": "Тестоград",
                "street": "улица Первая, 1", "apartment": "2"}
        office = dict(home, label="Тестовый офис", street="улица Вторая, 3", apartment="4")
        assert (await client.post(DELIVERY_PATH, data=home)).status_code == 403
        assert (await client.post(DELIVERY_PATH, headers=headers, data=dict(home, city=""))).status_code == 400
        assert (await client.post(DELIVERY_PATH, headers=headers, data=home)).status_code == 303
        assert (await client.post(DELIVERY_PATH, headers=headers, data=home)).status_code == 409
        assert (await client.post(DELIVERY_PATH, headers=headers, data=office)).status_code == 303
        owner_page = await client.get(DELIVERY_PATH)
        assert owner_page.headers["cache-control"] == "no-store"
        assert "Тестовый &lt;дом&gt;" in owner_page.text and "Тестовый <дом>" not in owner_page.text
        with oauth.db() as db:
            first_id, second_id = [row[0] for row in db.execute("SELECT id FROM delivery_addresses ORDER BY rowid")]
            assert db.execute("SELECT id FROM delivery_addresses WHERE preferred=1").fetchone() == (first_id,)
            db.execute("INSERT INTO delivery_addresses VALUES (?, ?, ?, ?, ?, '', 1)",
                       ("b" * 32, "Другой владелец", "Чужой адрес", "Другой город", "Офис"))
        assert "Чужой адрес" not in (await client.get(DELIVERY_PATH)).text
        assert (await client.post(DELIVERY_PATH, headers=headers,
                                  data={"action": "delete", "id": "b" * 32})).status_code == 404
        assert (await client.post(DELIVERY_PATH, headers=headers,
                                  data={"action": "default", "id": second_id})).status_code == 303
        editing = await client.get(DELIVERY_PATH, params={"edit": second_id})
        assert 'value="Тестовый офис"' in editing.text
        assert (await client.post(DELIVERY_PATH, headers=headers,
                                  data=dict(office, id=second_id, apartment="5"))).status_code == 303
        with oauth.db() as db:
            assert db.execute("SELECT id, apartment FROM delivery_addresses WHERE owner=? AND preferred=1",
                              (NAME,)).fetchone() == (second_id, "5")
        assert (await client.post(DELIVERY_PATH, headers=headers,
                                  data={"action": "delete", "id": second_id})).status_code == 303
        with oauth.db() as db:
            assert db.execute("SELECT id FROM delivery_addresses WHERE owner=? AND preferred=1",
                              (NAME,)).fetchone() == (first_id,)
        assert (await client.post(PATH + "/logout", headers=headers)).status_code == 303
        assert "Тестоград" not in (await client.get(DELIVERY_PATH)).text

        expired = (await client.post(PATH + "/api/open", headers=bridge, json={})).json()["ticket"]
        with oauth.db() as db:
            db.execute("UPDATE oauth SET expires_at=? WHERE digest=?", (int(time()) - 1, key(expired)))
        assert (await client.post(PATH + "/login", headers=headers, data={"ticket": expired})).status_code == 401

        login = {"code": issued["code"], "request": request}
        assert (await client.post(PATH + "/login", headers={"Origin": "https://example.net"}, data=login)).status_code == 403
        logged_in = await client.post(PATH + "/login", headers=headers, data=login)
        assert logged_in.status_code == 303 and logged_in.headers["location"] == PREFIX + "/consent?request=" + request
        assert "HttpOnly" in logged_in.headers["set-cookie"] and "Secure" in logged_in.headers["set-cookie"]
        assert (await client.post(PATH + "/login", headers=headers, data=login)).status_code == 401
        assert "Разрешить доступ" in (await client.get(consent_url)).text
        assert (await client.post(consent_url, headers={"Origin": "https://example.net"}, data=action)).status_code == 403
        callback = await client.post(consent_url, headers=headers, data=action)
        assert callback.status_code == 303
        data = parse_qs(urlsplit(callback.headers["location"]).query)
        assert data["iss"] == [oauth.issuer] and data["state"] == [params["state"]]
        assert (await client.post(consent_url, headers=headers, data=action)).status_code == 410

        code, = data["code"]
        form = {"client_id": CLIENT_ID, "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI,
                "code": code, "code_verifier": verifier, "resource": resource}
        endpoint = PREFIX + "/token"
        assert (await client.post(endpoint, data=dict(form, resource=origin))).json()["error"] == "invalid_target"
        assert (await client.post(endpoint, data=dict(form, code_verifier=token_urlsafe(32)))).json()["error"] == "invalid_grant"
        first, second = await asyncio.gather(client.post(endpoint, data=form), client.post(endpoint, data=form))
        assert sorted([first.status_code, second.status_code]) == [200, 400]
        credentials = first.json() if first.status_code == 200 else second.json()
        assert credentials["token_type"].lower() == "bearer"
        assert await oauth.load_access_token(credentials["access_token"])
        assert not await oauth.load_access_token(credentials["refresh_token"])
        current = (await client.post(PATH + "/api/list", headers=bridge, json={})).json()["connections"]
        assert len(current) == 2 and current[0]["authorizedBy"] == NAME
        assert current[0]["connectedAt"] >= now
        assert NAME in (await client.get(PATH)).text
        with TestClient(app, base_url=origin) as mcp:
            mcp_headers = {"Authorization": "Bearer " + credentials["access_token"],
                           "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
            def tool_request(method, args):
                return mcp.post(MCP_PATH, headers=mcp_headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": args,
                }).raise_for_status().json()["result"]

            tool_request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                        "clientInfo": {"name": "test", "version": "1"}})
            tools = tool_request("tools/list", {})["tools"]
            assert all(tool["_meta"]["securitySchemes"][0]["scopes"] == [SCOPE] for tool in tools)
            result = tool_request("tools/call", {"name": "list_items", "arguments": {}})["structuredContent"]
            assert result["list"] == "Купить" and result["total"] == 0

        refresh = {"client_id": CLIENT_ID, "grant_type": "refresh_token", "resource": resource,
                   "refresh_token": credentials["refresh_token"]}
        replacement = (await client.post(endpoint, data=refresh)).json()
        assert await oauth.load_access_token(replacement["access_token"])
        assert not await oauth.load_access_token(credentials["access_token"])
        assert (await client.post(endpoint, data=refresh)).json()["error"] == "invalid_grant"
        assert (await client.post(PATH + "/api/list", headers=bridge, json={})).json()["connections"] == current

        grant = {"id": current[0]["id"]}
        assert (await client.post(PATH + "/disconnect", data=grant)).status_code == 403
        assert (await client.post(PATH + "/disconnect", headers=headers, data=grant)).status_code == 303
        assert not await oauth.load_access_token(replacement["access_token"])
        denied = await client.post(MCP_PATH, json={}, headers={"Authorization": "Bearer " + replacement["access_token"]})
        assert denied.status_code == 401 and 'error="invalid_token"' in denied.headers["www-authenticate"]
        assert not await oauth.load_refresh_token(None, replacement["refresh_token"])
        result = (await client.post(PATH + "/api/disconnect", headers=bridge, json={"id": initial[0]["id"]})).json()
        assert result["connections"] == []
        assert not await oauth.load_refresh_token(None, legacy)
        assert (await client.post(PATH + "/logout", headers=headers)).status_code == 303
        assert "Вход владельца" in (await client.get(PATH)).text


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        with make_server(("127.0.0.1", 0), directory / "kupasok.sqlite3", BRIDGE,
                         owner=NAME, agent_token=AGENT) as core:
            worker = threading.Thread(target=core.serve_forever, daemon=True)
            worker.start()
            try:
                asyncio.run(run(directory, f"http://127.0.0.1:{core.server_port}/kupasok"))
            finally:
                core.shutdown()
                worker.join()
    print("Kupasok agent sign-in and OAuth integration passed")
