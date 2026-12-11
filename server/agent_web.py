"""Browser consent and owner controls for Kupasok's agent connections."""

from base64 import b64encode
from datetime import datetime
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
from secrets import choice, token_urlsafe
from time import time

import httpx
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from agent_oauth import PREFIX, SECRET, key
from kupasok import LOCAL_TIME
from mobile import CODE_ALPHABET


PATH = "/kupasok/agents"
DELIVERY_PATH = PATH + "/delivery"
COOKIE = "__Secure-kupasok-agents"
CODE_LENGTH = 10
CODE_SECONDS = 300
TICKET_SECONDS = 60
SESSION_SECONDS = 8 * 3600
GRANT_ID = re.compile(r"[0-9a-f]{64}")

HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; "
                               "frame-ancestors 'none'; form-action 'self' https://chatgpt.com; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
}


# The fragment stays in the browser. Submit it once and clear it from the address bar.
OPEN_SCRIPT = """const ticket = location.hash.slice(1);
history.replaceState(null, "", location.pathname);
if (/^[A-Za-z0-9_-]{43}$/.test(ticket)) {
    document.getElementById("ticket").value = ticket;
    document.getElementById("browser-login").submit();
}"""
OPEN_SCRIPT_HASH = b64encode(sha256(OPEN_SCRIPT.encode()).digest()).decode()
OPEN_HEADERS = dict(HEADERS, **{
    "Content-Security-Policy": HEADERS["Content-Security-Policy"] + f"; script-src 'sha256-{OPEN_SCRIPT_HASH}'",
})


def page(title, body, status=200, *, headers=HEADERS):
    heading = escape(title)
    return HTMLResponse(
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{heading} · Купасок</title><link rel="stylesheet" href="{PATH}/style.css"></head><body>'
        f'<header><a href="{PATH}">Купасок</a></header><main><h1>{heading}</h1>{body}</main></body></html>',
        status, headers=headers,
    )


class AgentWeb:
    def __init__(self, oauth, verify_owner):
        self.oauth = oauth
        self.verify_owner = verify_owner

    def routes(self):
        return [
            Route(PATH, self.dashboard),
            Route(PATH + "/style.css", self.style),
            Route(PATH + "/open", self.open_site),
            Route(PATH + "/login", self.login, methods=["POST"]),
            Route(PATH + "/logout", self.logout, methods=["POST"]),
            Route(PATH + "/disconnect", self.disconnect, methods=["POST"]),
            Route(PATH + "/api/{operation}", self.api, methods=["POST"]),
        ]

    async def style(self, request):
        return FileResponse(Path(__file__).with_name("agents.css"), media_type="text/css",
                            headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})

    def session(self, request):
        return self.oauth.load(request.cookies.get(COOKIE, ""), "browser_session")

    def is_same_origin(self, request):
        return request.headers.get("origin") == self.oauth.origin

    def login_form(self, consent="", error="", *, delivery=False):
        status = f'<p class="notice" role="alert">{escape(error)}</p>' if error else ""
        destination = '<input type="hidden" name="next" value="delivery">' if delivery else ''
        return (
            '<section aria-labelledby="sign-in"><h2 id="sign-in">Вход владельца</h2>'
            '<p>Чтобы войти автоматически, в Купаске на Mac выберите Настройки → Агенты → Открыть сайт.</p>'
            '<p>Для входа в этом браузере получите код в том же разделе.</p>'
            f'{status}<form action="{PATH}/login" method="post">'
            f'<input type="hidden" name="request" value="{escape(consent)}">{destination}'
            '<label for="code">Код из Купаска</label>'
            '<div class="form-row"><input id="code" name="code" placeholder="ABCDE-FG234" '
            'autocapitalize="characters" spellcheck="false" autocomplete="one-time-code" required maxlength="16">'
            '<button type="submit">Войти</button></div></form></section>'
        )

    def setup(self):
        return (
            '<section aria-labelledby="setup"><h2 id="setup">Подключить ChatGPT</h2>'
            '<p>Откройте плагины ChatGPT, выберите «Add custom MCP server» и укажите адрес Купаска.</p>'
            f'<label for="endpoint">Адрес MCP</label><input id="endpoint" readonly value="{escape(self.oauth.resource)}">'
            '<p>Выберите OAuth и продолжите подключение. Купасок откроет страницу подтверждения доступа.</p>'
            '<a class="button" href="https://chatgpt.com/plugins">Открыть плагины ChatGPT</a></section>'
        )

    async def dashboard(self, request):
        owner = self.session(request)
        if not owner:
            return page("Агенты", self.login_form() + self.setup())
        rows = []
        for grant in self.oauth.connections():
            when = grant["connectedAt"]
            date = (f'<time>{datetime.fromtimestamp(when, LOCAL_TIME):%d.%m.%Y в %H:%M}</time>'
                    if when is not None else "Дата подключения неизвестна")
            rows.append(
                '<li><div><strong>' + escape(grant["agent"]) + '</strong><p>Список «Купить»</p>'
                f'<p>Доступ выдал {escape(grant["authorizedBy"])}<br>{date}</p></div>'
                f'<form action="{PATH}/disconnect" method="post">'
                f'<input type="hidden" name="id" value="{escape(grant["id"])}">'
                '<button type="submit" class="disconnect">Отключить</button></form></li>'
            )
        connections = '<ul>' + "".join(rows) + '</ul>' if rows else '<p>Подключённых агентов пока нет.</p>'
        notice = ('<p class="notice" role="status">Доступ агента отключён.</p>'
                  if request.query_params.get("changed") == "disconnected" else "")
        return page("Агенты", (
            f'<section aria-labelledby="active"><div class="section-heading"><div>'
            f'<h2 id="active">Подключения</h2><p>Вы вошли как {escape(owner["name"])}</p></div>'
            f'<form action="{PATH}/logout" method="post"><button class="secondary">Выйти</button></form></div>'
            f'{notice}{connections}</section>' + self.setup() +
            f'<section><a href="{DELIVERY_PATH}">Адреса доставки</a></section>'
        ))

    async def open_site(self, request):
        return page("Вход в Купасок", (
            f'<form id="browser-login" action="{PATH}/login" method="post">'
            '<input id="ticket" type="hidden" name="ticket"></form>'
            '<p>Если вход не завершился, откройте сайт из Купаска ещё раз.</p>'
            f'<a href="{PATH}">Перейти к входу по коду</a>'
            f'<script>{OPEN_SCRIPT}</script>'
        ), headers=OPEN_HEADERS)

    async def login(self, request):
        if not self.is_same_origin(request):
            return page("Действие недоступно", '<p>Откройте страницу Купаска и попробуйте снова.</p>', 403)
        form = await request.form()
        delivery = form.get("next") == "delivery"
        consent = form.get("request")
        consent = consent if isinstance(consent, str) and SECRET.fullmatch(consent) else ""
        if "ticket" in form:
            supplied = form.get("ticket")
            secret = supplied if isinstance(supplied, str) and SECRET.fullmatch(supplied) else ""
            kind = "browser_ticket"
            error = "Срок ссылки истёк. Откройте сайт из Купаска ещё раз."
        else:
            supplied = form.get("code")
            code = re.sub(r"[-\s]", "", supplied).upper() if isinstance(supplied, str) and len(supplied) <= 16 else ""
            secret = code if re.fullmatch(f"[{CODE_ALPHABET}]{{{CODE_LENGTH}}}", code) else ""
            kind = "browser_code"
            error = "Код неверный или истёк. Получите новый код на Mac."

        if not secret:
            return page("Вход в Купасок", self.login_form(consent, error, delivery=delivery), 401)

        session = token_urlsafe(32)
        now = int(time())
        with self.oauth.db() as db:
            row = db.execute("""DELETE FROM oauth WHERE digest=? AND kind=? AND expires_at>?
                                RETURNING payload""", (key(secret), kind, now)).fetchone()
            if not row:
                return page("Вход в Купасок", self.login_form(consent, error, delivery=delivery), 401)
            owner = json.loads(row[0])
            db.execute("DELETE FROM oauth WHERE digest=? AND kind='browser_session'",
                       (key(request.cookies.get(COOKIE, "")),))
            self.oauth.save(db, session, "browser_session", key(session), owner, now + SESSION_SECONDS)
        target = DELIVERY_PATH if delivery else PATH
        if consent:
            target = f"{PREFIX}/consent?request={consent}"
        response = RedirectResponse(target, 303, headers=HEADERS)
        response.set_cookie(COOKIE, session, max_age=SESSION_SECONDS, path="/kupasok", secure=True,
                            httponly=True, samesite="lax")
        return response

    async def logout(self, request):
        if not self.is_same_origin(request):
            return page("Действие недоступно", '<p>Откройте страницу Купаска и попробуйте снова.</p>', 403)
        with self.oauth.db() as db:
            db.execute("DELETE FROM oauth WHERE digest=? AND kind='browser_session'",
                       (key(request.cookies.get(COOKIE, "")),))
        response = RedirectResponse(PATH, 303, headers=HEADERS)
        response.delete_cookie(COOKIE, path="/kupasok", secure=True, httponly=True, samesite="lax")
        return response

    async def disconnect(self, request):
        if not self.is_same_origin(request) or not self.session(request):
            return page("Войдите в Купасок", self.login_form(), 403)
        grant = (await request.form()).get("id")
        if not isinstance(grant, str) or not GRANT_ID.fullmatch(grant) or not self.oauth.disconnect(grant):
            return page("Подключение недоступно", f'<p><a href="{PATH}">Вернуться к подключениям</a></p>', 404)
        return RedirectResponse(PATH + "?changed=disconnected", 303, headers=HEADERS)

    async def consent(self, request):
        consent = request.query_params.get("request", "")
        if not self.oauth.load(consent, "consent"):
            return page("Запрос истёк", '<p>Начните подключение заново в ChatGPT.</p>', 410)
        owner = self.session(request)
        if request.method == "POST":
            if not self.is_same_origin(request) or not owner:
                return page("Войдите в Купасок", self.login_form(consent), 403)
            action = (await request.form()).get("action")
            if action not in {"allow", "deny"}:
                return page("Выберите действие", '<p>Вернитесь на страницу запроса и повторите попытку.</p>', 400)
            target = self.oauth.complete_consent(consent, owner["name"], approved=action == "allow")
            if target:
                return RedirectResponse(target, 303, headers=HEADERS)
            return page("Запрос истёк", '<p>Начните подключение заново в ChatGPT.</p>', 410)
        if not owner:
            return page("Подключить ChatGPT", self.login_form(consent))
        return page("Подключить ChatGPT", (
            '<section aria-labelledby="scope"><h2 id="scope">Список «Купить»</h2>'
            '<p>ChatGPT сможет смотреть список, добавлять покупки и проверять, появились ли они в iCloud.</p>'
            f'<p class="account">Вы вошли как {escape(owner["name"])}</p>'
            '<form method="post" class="form-row">'
            '<button name="action" value="allow" type="submit">Разрешить доступ</button>'
            '<button name="action" value="deny" type="submit" class="secondary">Отказать</button>'
            '</form></section>'
        ))

    async def api(self, request):
        operation = request.path_params["operation"]
        if operation not in {"list", "code", "open", "disconnect"}:
            return JSONResponse({"error": "not_found"}, 404, headers=HEADERS)
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        try:
            owner = await self.verify_owner(credential) if scheme.lower() == "bearer" else None
        except httpx.HTTPError:
            return JSONResponse({"error": "temporarily_unavailable"}, 503, headers=HEADERS)
        if not owner:
            return JSONResponse({"error": "unauthorized"}, 401, headers=HEADERS)
        if operation == "list":
            return JSONResponse({"connections": self.oauth.connections()}, headers=HEADERS)
        if operation == "open":
            ticket = token_urlsafe(32)
            now = int(time())
            with self.oauth.db() as db:
                db.execute("DELETE FROM oauth WHERE kind='browser_ticket' AND expires_at<=?", (now,))
                self.oauth.save(db, ticket, "browser_ticket", key(ticket), {"name": owner}, now + TICKET_SECONDS)
            return JSONResponse({"ticket": ticket}, headers=HEADERS)
        if operation == "code":
            code = "".join(choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            now = int(time())
            with self.oauth.db() as db:
                db.execute("DELETE FROM oauth WHERE kind='browser_code' AND expires_at<=?", (now,))
                self.oauth.save(db, code, "browser_code", key(code), {"name": owner}, now + CODE_SECONDS)
            return JSONResponse({"code": code[:5] + "-" + code[5:], "expiresIn": CODE_SECONDS}, headers=HEADERS)
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError):
            data = None
        grant = data.get("id") if isinstance(data, dict) else None
        if not isinstance(grant, str) or not GRANT_ID.fullmatch(grant) or not self.oauth.disconnect(grant):
            return JSONResponse({"error": "not_found"}, 404, headers=HEADERS)
        return JSONResponse({"connections": self.oauth.connections()}, headers=HEADERS)
