"""Test the private ChatGPT link without using the production list or ChatGPT account."""

import asyncio
from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp.shared.auth import OAuthClientInformationFull

from agent_mcp import MCP_PATH, create_app
from agent_oauth import AgentOAuth, CLIENT_ID, METADATA_PATH, PREFIX, REDIRECT_URI, SCOPE


async def run(directory):
    host = "kupasok.example.org"
    origin = "https://" + host
    resource = origin + MCP_PATH
    database = Path(directory) / "oauth.sqlite3"
    oauth = AgentOAuth(database, origin, MCP_PATH)

    async def fixture_client(self, client_id):
        if client_id == CLIENT_ID:
            return OAuthClientInformationFull(client_id=CLIENT_ID, redirect_uris=[REDIRECT_URI],
                                              scope=SCOPE, token_endpoint_auth_method="none",
                                              grant_types=["authorization_code", "refresh_token"])

    AgentOAuth.get_client = fixture_client
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(
        "fixture-agent-" * 4, host, oauth_database=database,
    )), base_url=origin) as client:
        headers = {"Content-Type": "application/json"}
        blocked = await client.post(MCP_PATH, json={}, headers=headers)
        assert blocked.status_code == 401
        assert oauth.resource_metadata_path in blocked.headers["www-authenticate"]
        metadata = (await client.get(oauth.resource_metadata_path)).json()
        assert metadata["resource"] == resource and metadata["authorization_servers"] == [oauth.issuer]
        issuer = (await client.get(METADATA_PATH)).json()
        assert issuer["issuer"] == oauth.issuer and issuer["code_challenge_methods_supported"] == ["S256"]

        verifier = token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI,
                  "resource": resource, "scope": SCOPE, "state": token_urlsafe(16),
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        auth = await client.get(PREFIX + "/authorize", params=dict(params, redirect_uri="https://example.net"))
        assert auth.status_code == 400
        auth = await client.get(PREFIX + "/authorize", params=dict(params, scope="other"))
        error = parse_qs(urlsplit(auth.headers["location"]).query)
        assert error["iss"] == [oauth.issuer] and error["error"] == ["invalid_scope"]
        auth = await client.get(PREFIX + "/authorize", params=params)
        consent_url = auth.headers["location"]
        request, = parse_qs(urlsplit(consent_url).query)["request"]
        assert (await client.get(consent_url)).status_code == 200
        assert (await client.post(consent_url, headers={"Origin": origin})).status_code == 200
        assert oauth.approve(request)
        assert (await client.post(consent_url, headers={"Origin": "https://example.net"})).status_code == 403
        callback = await client.post(consent_url, headers={"Origin": origin})
        assert callback.status_code == 303
        data = parse_qs(urlsplit(callback.headers["location"]).query)
        assert data["iss"] == [oauth.issuer] and data["state"] == [params["state"]]
        assert (await client.post(consent_url, headers={"Origin": origin})).status_code == 410
        code, = data["code"]
        form = {"client_id": CLIENT_ID, "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI,
                "code": code, "code_verifier": verifier, "resource": resource}
        endpoint = PREFIX + "/token"
        assert (await client.post(endpoint, data=dict(form, resource=origin))).json()["error"] == "invalid_target"
        assert (await client.post(endpoint, data=dict(form, code_verifier=token_urlsafe(32)))).json()["error"] == "invalid_grant"
        response, retry = await asyncio.gather(client.post(endpoint, data=form), client.post(endpoint, data=form))
        assert sorted([response.status_code, retry.status_code]) == [200, 400]
        credentials = response.json() if response.status_code == 200 else retry.json()
        assert credentials["token_type"].lower() == "bearer"

        async def initialize(token):
            return await client.post(MCP_PATH, headers={"Authorization": "Bearer " + token,
                                                        "Accept": "application/json, text/event-stream"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "test", "version": "1"}},
            })

        # A TokenHandler exchange must authorize only the access token.
        assert await oauth.load_access_token(credentials["access_token"])
        assert not await oauth.load_access_token(credentials["refresh_token"])
        assert (await initialize(credentials["refresh_token"])).status_code == 401

        refresh = {"client_id": CLIENT_ID, "grant_type": "refresh_token", "resource": resource,
                   "refresh_token": credentials["refresh_token"]}
        replacement = (await client.post(endpoint, data=refresh)).json()
        assert await oauth.load_access_token(replacement["access_token"])
        assert not await oauth.load_access_token(credentials["access_token"])
        assert (await client.post(endpoint, data=refresh)).json()["error"] == "invalid_grant"
        revocation = {"client_id": CLIENT_ID, "token": replacement["refresh_token"]}
        assert (await client.post(PREFIX + "/revoke", data=revocation)).status_code == 200
        assert not await oauth.load_access_token(replacement["access_token"])


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(run(directory))
    print("Kupasok OAuth integration passed")
