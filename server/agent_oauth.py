"""OAuth for the private ChatGPT plugin. The VM owner approves each new link."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
from html import escape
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
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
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
        self.resource_metadata_path = "/.well-known/oauth-protected-resource" + mcp_path
        self.challenge = f'Bearer resource_metadata="{origin}{self.resource_metadata_path}", scope="{SCOPE}"'
        self.client = None
        self.client_checked_at = 0
        with self.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS oauth (
                digest TEXT PRIMARY KEY, kind TEXT NOT NULL, family TEXT NOT NULL,
                payload TEXT NOT NULL, expires_at INTEGER NOT NULL, approved INTEGER NOT NULL DEFAULT 0
            )""")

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

    def approve(self, consent):
        if not SECRET.fullmatch(consent):
            return False
        with self.db() as db:
            return db.execute("UPDATE oauth SET approved=1 WHERE digest=? AND kind='consent' AND expires_at>?",
                              (key(consent), time())).rowcount == 1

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
            used = db.execute("DELETE FROM oauth WHERE digest=? AND kind=? AND expires_at>? RETURNING family",
                              (key(secret), kind, now)).fetchone()
            if not used:
                raise TokenError("invalid_grant", "Authorization already used or expired")
            family, = used
            db.execute("DELETE FROM oauth WHERE family=?", (family,))
            data = {"client_id": CLIENT_ID, "scopes": [SCOPE], "resource": self.resource, "subject": OWNER}
            self.save(db, access, "access", family, dict(data, expires_at=now + ACCESS_SECONDS), now + ACCESS_SECONDS)
            self.save(db, refresh, "refresh", family, dict(data, expires_at=now + REFRESH_SECONDS), now + REFRESH_SECONDS)
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=ACCESS_SECONDS, scope=SCOPE)

    async def exchange_authorization_code(self, client, authorization_code):
        return self.exchange(authorization_code.code, "code")

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        return self.exchange(refresh_token.token, "refresh")

    def routes(self):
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

        async def resource_metadata(request):
            return JSONResponse({
                "resource": self.resource, "resource_name": "Купасок", "authorization_servers": [self.issuer],
                "scopes_supported": [SCOPE], "bearer_methods_supported": ["header"],
            })

        async def authorize(request):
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
                    db.execute("""DELETE FROM oauth WHERE family=(
                        SELECT family FROM oauth WHERE digest=? AND kind IN ('access', 'refresh')
                    )""", (key(value),))
            return Response(headers=headers)

        return [
            Route(METADATA_PATH, issuer_metadata),
            Route(self.resource_metadata_path, resource_metadata),
            Route(PREFIX + "/authorize", authorize),
            Route(PREFIX + "/token", token, methods=["POST"]),
            Route(PREFIX + "/consent", self.consent, methods=["GET", "POST"]),
            Route(PREFIX + "/revoke", revoke, methods=["POST"]),
        ]

    async def consent(self, request):
        consent = request.query_params.get("request", "")
        # Keep Origin on the form POST and suppress the referrer on the callback to ChatGPT.
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
                   "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; form-action 'self' https://chatgpt.com"}
        if request.method == "POST" and request.headers.get("origin") != self.origin:
            return HTMLResponse("Недопустимый источник запроса.", 403, headers=headers)
        if not self.load(consent, "consent"):
            return HTMLResponse("Срок подключения истёк. Начните подключение заново в ChatGPT.", 410, headers=headers)
        if request.method == "POST":
            with self.db() as db:
                row = db.execute("""DELETE FROM oauth WHERE digest=? AND kind='consent' AND approved=1
                                    AND expires_at>? RETURNING payload, family""", (key(consent), time())).fetchone()
                if row:
                    payload, family = row
                    data = json.loads(payload)
                    params = AuthorizationParams.model_validate(data["params"])
                    code = token_urlsafe(32)
                    now = int(time())
                    authorization = AuthorizationCode(
                        code=code, client_id=data["client_id"], subject=OWNER, scopes=[SCOPE],
                        expires_at=now + 120, code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                        redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=self.resource,
                    )
                    self.save(db, code, "code", family, authorization.model_dump(mode="json", exclude={"code"}), now + 120)
            if row:
                location = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state, iss=self.issuer)
                return RedirectResponse(location, 303, headers=headers)

        message = "Подключение ещё ждёт подтверждения. " if request.method == "POST" else ""
        return HTMLResponse(
            '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>Подключение Купаска</title><h1>Подключить Купасок к ChatGPT</h1>'
            '<p>ChatGPT сможет смотреть покупки, добавлять их и проверять синхронизацию списка «Купить».</p>'
            f'<p>{message}Владелец сервера подтверждает запрос по коду.</p><p><code>{escape(consent)}</code></p>'
            '<form method="post"><button type="submit">Продолжить подключение</button></form></html>',
            headers=headers,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Approve a pending Kupasok ChatGPT connection.")
    parser.add_argument("database", type=Path)
    parser.add_argument("origin")
    parser.add_argument("request")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("OAuth database does not exist")
    if not AgentOAuth(args.database, args.origin, "/kupasok/mcp").approve(args.request):
        parser.error("The request does not exist or has expired")
    print("Approved. Continue in the browser.")
