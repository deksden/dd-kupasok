"""OAuth for the private ChatGPT plugin. The VM owner approves each new link."""

from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
from secrets import token_urlsafe
import sqlite3
from time import time

import httpx
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, TokenError, construct_redirect_uri,
)
from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


PREFIX = "/kupasok/oauth"
METADATA_PATH = "/.well-known/oauth-authorization-server" + PREFIX
SCOPE = "shopping"
CLIENT_ID = "https://chatgpt.com/oauth/client.json"
REDIRECT_URI = "https://chatgpt.com/connector_platform_oauth_redirect"
ACCESS_SECONDS = 3600
REFRESH_SECONDS = 30 * 86400
OWNER = "kupasok-owner"
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


def key(secret):
    return sha256(secret.encode()).hexdigest()


class AgentOAuth:
    def __init__(self, database, origin, mcp_path):
        self.database = Path(database)
        self.origin = origin
        self.issuer = origin + PREFIX
        self.resource = origin + mcp_path
        self.resource_url = AnyHttpUrl(self.resource)
        self.resource_metadata_url = build_resource_metadata_url(self.resource_url)
        self.challenge = f'Bearer resource_metadata="{self.resource_metadata_url}", scope="{SCOPE}"'
        self.client = None
        self.client_checked_at = 0
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS oauth (
                    digest TEXT PRIMARY KEY, kind TEXT NOT NULL, family TEXT NOT NULL,
                    payload TEXT NOT NULL, expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_grants (
                    id TEXT PRIMARY KEY, subject TEXT NOT NULL, client_id TEXT NOT NULL,
                    authorized_by TEXT, connected_at INTEGER, revoked_at INTEGER
                );
            """)
            # Grants from before the website have no trustworthy original timestamp.
            db.execute("""INSERT OR IGNORE INTO agent_grants (id, subject, client_id)
                          SELECT family, json_extract(payload, '$.subject'), json_extract(payload, '$.client_id')
                          FROM oauth WHERE kind='refresh' AND expires_at>?""", (time(),))

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=2)
        try:
            with db:
                yield db
        finally:
            db.close()

    def save(self, db, secret, kind, family, payload, expires):
        db.execute("INSERT INTO oauth (digest, kind, family, payload, expires_at) VALUES (?, ?, ?, ?, ?)",
                   (key(secret), kind, family, json.dumps(payload), expires))

    def load(self, secret, kind):
        if not SECRET.fullmatch(secret):
            return None
        with self.db() as db:
            row = db.execute("SELECT payload FROM oauth WHERE digest=? AND kind=? AND expires_at>?",
                             (key(secret), kind, time())).fetchone()
        return json.loads(row[0]) if row else None

    async def get_client(self, client_id):
        if client_id != CLIENT_ID:
            return None
        if time() - self.client_checked_at < ACCESS_SECONDS:
            return self.client
        try:
            async with httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
                response = await client.get(CLIENT_ID)
                response.raise_for_status()
            metadata = response.json()
            if (metadata["client_id"] != CLIENT_ID or REDIRECT_URI not in metadata["redirect_uris"]
                    or "none" not in metadata["token_endpoint_auth_methods_supported"]):
                return None
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return None
        self.client = OAuthClientInformationFull(
            client_id=CLIENT_ID, client_name="ChatGPT", redirect_uris=[REDIRECT_URI],
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            token_endpoint_auth_method="none", scope=SCOPE,
        )
        self.client_checked_at = time()
        return self.client

    async def authorize(self, client, params):
        if (params.resource != self.resource or not params.state or len(params.state) > 1024
                or not SECRET.fullmatch(params.code_challenge)):
            raise AuthorizeError("invalid_request", "A matching resource, state and S256 PKCE challenge are required")
        consent = token_urlsafe(32)
        with self.db() as db:
            db.execute("DELETE FROM oauth WHERE expires_at <= ?", (time(),))
            self.save(db, consent, "consent", key(consent),
                      {"client_id": client.client_id, "params": params.model_dump(mode="json")}, int(time()) + 600)
        return f"{self.issuer}/consent?request={consent}"

    def complete_consent(self, consent, owner, *, approved):
        with self.db() as db:
            row = db.execute("""DELETE FROM oauth WHERE digest=? AND kind='consent' AND expires_at>?
                                RETURNING payload, family""", (key(consent), time())).fetchone()
            if not row:
                return None
            payload, family = row
            data = json.loads(payload)
            params = AuthorizationParams.model_validate(data["params"])
            redirect = str(params.redirect_uri)
            if not approved:
                return construct_redirect_uri(redirect, error="access_denied", state=params.state, iss=self.issuer)
            code = token_urlsafe(32)
            now = int(time())
            authorization = AuthorizationCode(
                code=code, client_id=data["client_id"], subject=OWNER, scopes=[SCOPE],
                expires_at=now + 120, code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.resource,
            )
            payload = authorization.model_dump(mode="json", exclude={"code"})
            payload["authorized_by"] = owner
            payload["authorized_at"] = now
            self.save(db, code, "code", family, payload, now + 120)
        return construct_redirect_uri(redirect, code=code, state=params.state, iss=self.issuer)

    def connections(self):
        with self.db() as db:
            rows = db.execute("""SELECT g.id, g.authorized_by, g.connected_at
                                 FROM agent_grants g JOIN oauth o ON o.family=g.id AND o.kind='refresh'
                                 WHERE g.subject=? AND g.revoked_at IS NULL AND o.expires_at>?
                                 ORDER BY g.connected_at DESC, g.id""", (OWNER, time())).fetchall()
        return [{"id": identity, "agent": "ChatGPT", "list": "Купить",
                 "authorizedBy": owner or "Владелец Купаска", "connectedAt": connected}
                for identity, owner, connected in rows]

    def disconnect(self, identity):
        with self.db() as db:
            return self.revoke_family(db, identity)

    def revoke_family(self, db, identity):
        revoked = db.execute("""UPDATE agent_grants SET revoked_at=coalesce(revoked_at, ?)
                                WHERE id=? AND subject=?""", (time(), identity, OWNER)).rowcount
        if revoked:
            db.execute("DELETE FROM oauth WHERE family=?", (identity,))
        return revoked > 0

    async def load_authorization_code(self, client, code):
        data = self.load(code, "code")
        return AuthorizationCode(code=code, **data) if data else None

    async def load_refresh_token(self, client, token):
        data = self.load(token, "refresh")
        return RefreshToken(token=token, **data) if data else None

    async def load_access_token(self, token):
        data = self.load(token, "access")
        if data and data["resource"] == self.resource and data["scopes"] == [SCOPE] and data["subject"] == OWNER:
            return AccessToken(token=token, **data)
        return None

    def exchange(self, secret, kind):
        now = int(time())
        access, refresh = token_urlsafe(32), token_urlsafe(32)
        with self.db() as db:
            used = db.execute("DELETE FROM oauth WHERE digest=? AND kind=? AND expires_at>? RETURNING family, payload",
                              (key(secret), kind, now)).fetchone()
            if not used:
                raise TokenError("invalid_grant", "Authorization already used or expired")
            family, payload = used
            if kind == "code":
                approved = json.loads(payload)
                db.execute("""INSERT INTO agent_grants (id, subject, client_id, authorized_by, connected_at)
                              VALUES (?, ?, ?, ?, ?)""",
                           (family, OWNER, CLIENT_ID, approved.get("authorized_by"), approved.get("authorized_at", now)))
            db.execute("DELETE FROM oauth WHERE family=?", (family,))
            data = {"client_id": CLIENT_ID, "scopes": [SCOPE], "resource": self.resource, "subject": OWNER}
            self.save(db, access, "access", family, dict(data, expires_at=now + ACCESS_SECONDS), now + ACCESS_SECONDS)
            self.save(db, refresh, "refresh", family, dict(data, expires_at=now + REFRESH_SECONDS), now + REFRESH_SECONDS)
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_SECONDS, scope=SCOPE)

    async def exchange_authorization_code(self, client, authorization_code):
        return self.exchange(authorization_code.code, "code")

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return self.exchange(refresh_token.token, "refresh")

    def routes(self, consent):
        authorizer = AuthorizationHandler(self)
        authenticator = ClientAuthenticator(self)
        tokens = TokenHandler(self, authenticator)

        async def issuer_metadata(request):
            return JSONResponse({
                "issuer": self.issuer, "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token", "revocation_endpoint": f"{self.issuer}/revoke",
                "authorization_response_iss_parameter_supported": True,
                "client_id_metadata_document_supported": True, "token_endpoint_auth_methods_supported": ["none"],
                "revocation_endpoint_auth_methods_supported": ["none"], "code_challenge_methods_supported": ["S256"],
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "scopes_supported": [SCOPE],
            })

        async def authorize(request):
            if request.query_params.getlist("code_challenge_method") != ["S256"]:
                return JSONResponse({"error": "invalid_request", "error_description": "S256 PKCE is required"},
                                    400, headers={"Cache-Control": "no-store"})
            response = await authorizer.handle(request)
            location = response.headers.get("location", "")
            if location.startswith(REDIRECT_URI + "?"):
                response.headers["location"] = construct_redirect_uri(location, iss=self.issuer)
            response.headers["Referrer-Policy"] = "no-referrer"
            return response

        async def token(request):
            form = await request.form()
            if form.getlist("resource") != [self.resource]:
                return JSONResponse({"error": "invalid_target"}, 400, headers={"Cache-Control": "no-store"})
            return await tokens.handle(request)

        async def revoke(request):
            form = await request.form()
            value = form.get("token")
            headers = {"Cache-Control": "no-store"}
            if form.get("client_id") != CLIENT_ID or not isinstance(value, str) or not value:
                return JSONResponse({"error": "invalid_request"}, 400, headers=headers)
            if SECRET.fullmatch(value):
                with self.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT family FROM oauth WHERE digest=? AND kind IN ('access', 'refresh')",
                                     (key(value),)).fetchone()
                    if row:
                        self.revoke_family(db, row[0])
            return Response(headers=headers)

        return [
            Route(METADATA_PATH, issuer_metadata),
            *create_protected_resource_routes(self.resource_url, [AnyHttpUrl(self.issuer)], [SCOPE], "Купасок"),
            Route(PREFIX + "/authorize", authorize),
            Route(PREFIX + "/token", token, methods=["POST"]),
            Route(PREFIX + "/consent", consent, methods=["GET", "POST"]),
            Route(PREFIX + "/revoke", revoke, methods=["POST"]),
        ]
