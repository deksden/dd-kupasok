"""Delivery addresses managed by the signed-in owner."""

from html import escape
import re
import sqlite3
from uuid import uuid4

from starlette.responses import RedirectResponse
from starlette.routing import Route

from agent_web import DELIVERY_PATH, HEADERS, page


FIELDS = (
    ("label", "Название", 60, "off"),
    ("city", "Город", 100, "address-level2"),
    ("street", "Улица и дом", 160, "address-line1"),
    ("apartment", "Квартира или офис", 30, "address-line2"),
)
ADDRESS_ID = re.compile(r"[0-9a-f]{32}")


class DeliveryWeb:
    def __init__(self, web):
        self.web = web
        self.db = web.oauth.db
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS delivery_addresses (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, label TEXT NOT NULL,
                    city TEXT NOT NULL, street TEXT NOT NULL, apartment TEXT NOT NULL,
                    preferred INTEGER NOT NULL CHECK (preferred IN (0, 1)),
                    UNIQUE (owner, city, street, apartment)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS delivery_address_preferred
                    ON delivery_addresses (owner) WHERE preferred = 1;
            """)

    def routes(self):
        return [Route(DELIVERY_PATH, self.show), Route(DELIVERY_PATH, self.change, methods=["POST"])]

    def address_page(self, owner, *, edit="", values=None, error="", status=200):
        with self.db() as db:
            db.row_factory = sqlite3.Row
            addresses = db.execute("""SELECT * FROM delivery_addresses WHERE owner=?
                                      ORDER BY preferred DESC, rowid""", (owner,)).fetchall()
        rows = []
        for address in addresses:
            address_id = address["id"]
            details = [address["city"], address["street"]]
            if address["apartment"]:
                details.append(f'кв./офис {address["apartment"]}')
            preferred = '<p>По умолчанию</p>' if address["preferred"] else ''
            select = ('' if address["preferred"] else
                      '<button class="secondary" name="action" value="default">Сделать основным</button>')
            rows.append(
                f'<li><div><strong>{escape(address["label"])}</strong>'
                f'<p>{escape(", ".join(details))}</p>{preferred}</div>'
                f'<form action="{DELIVERY_PATH}" method="post" class="form-row">'
                f'<input type="hidden" name="id" value="{address_id}">{select}'
                f'<a class="button secondary" href="{DELIVERY_PATH}?edit={address_id}">Изменить</a>'
                '<button class="disconnect" name="action" value="delete">Удалить</button></form></li>'
            )
        if edit and values is None:
            values = next((dict(row) for row in addresses if row["id"] == edit), None)
            if values is None:
                return self.address_page(owner, error="Адрес уже удалён.", status=404)
        values = values if values is not None else {}
        inputs = []
        for name, label, size, autocomplete in FIELDS:
            required = '' if name == 'apartment' else ' required'
            inputs.append(f'<div><label for="{name}">{label}</label><input id="{name}" name="{name}" '
                          f'value="{escape(values.get(name, ""))}" maxlength="{size}" autocomplete="{autocomplete}"'
                          f'{required}></div>')
        address_list = '<ul>' + "".join(rows) + '</ul>' if rows else '<p>Сохранённых адресов пока нет.</p>'
        notice = f'<p class="notice" role="alert">{escape(error)}</p>' if error else ''
        title = 'Изменить адрес' if edit else 'Добавить адрес'
        cancel = f'<a class="button secondary" href="{DELIVERY_PATH}">Отмена</a>' if edit else ''
        return page("Адреса доставки", (
            f'{notice}<section aria-label="Сохранённые адреса">{address_list}</section>'
            f'<section aria-labelledby="address-form"><h2 id="address-form">{title}</h2>'
            f'<form action="{DELIVERY_PATH}" method="post" class="address-form">'
            f'<input type="hidden" name="id" value="{edit}">{"".join(inputs)}'
            f'<div class="form-row"><button name="action" value="save">Сохранить</button>{cancel}</div>'
            '</form></section>'
        ), status)

    async def show(self, request):
        owner = self.web.session(request)
        if not owner:
            return page("Адреса доставки", self.web.login_form(delivery=True), 401)
        edit = request.query_params.get("edit", "")
        return self.address_page(owner["name"], edit=edit if ADDRESS_ID.fullmatch(edit) else "")

    async def change(self, request):
        owner = self.web.session(request)
        if not owner or not self.web.is_same_origin(request):
            return page("Действие недоступно", self.web.login_form(delivery=True), 403)
        owner = owner["name"]
        form = await request.form()
        action, address_id = form.get("action"), form.get("id", "")
        if (action not in ("save", "default", "delete") or not isinstance(address_id, str)
                or (address_id and not ADDRESS_ID.fullmatch(address_id))):
            return self.address_page(owner, error="Проверьте действие и повторите попытку.", status=400)
        values = {}
        if action == "save":
            invalid = False
            for name, _, size, _ in FIELDS:
                raw = form.get(name, "")
                value = " ".join(raw.split()) if isinstance(raw, str) else ""
                values[name] = value[:size]
                invalid |= len(value) > size or (not value and name != "apartment")
            if invalid:
                return self.address_page(owner, edit=address_id, values=values,
                                         error="Проверьте заполненные поля адреса.", status=400)

        try:
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("SELECT preferred FROM delivery_addresses WHERE owner=? AND id=?",
                                      (owner, address_id)).fetchone()
                if not existing and (address_id or action != "save"):
                    return page("Адрес не найден", f'<p><a href="{DELIVERY_PATH}">К адресам доставки</a></p>', 404)
                if action == "save":
                    if existing:
                        db.execute("""UPDATE delivery_addresses SET label=?, city=?, street=?, apartment=?
                                      WHERE owner=? AND id=?""", (*values.values(), owner, address_id))
                    else:
                        db.execute("""INSERT INTO delivery_addresses (id, owner, label, city, street, apartment, preferred)
                                      VALUES (?, ?, ?, ?, ?, ?, NOT EXISTS (
                                          SELECT 1 FROM delivery_addresses WHERE owner=?))""",
                                   (uuid4().hex, owner, *values.values(), owner))
                elif action == "default":
                    db.execute("UPDATE delivery_addresses SET preferred=0 WHERE owner=? AND preferred=1", (owner,))
                    db.execute("UPDATE delivery_addresses SET preferred=1 WHERE owner=? AND id=?", (owner, address_id))
                else:
                    db.execute("DELETE FROM delivery_addresses WHERE owner=? AND id=?", (owner, address_id))
                    if existing[0]:
                        db.execute("""UPDATE delivery_addresses SET preferred=1 WHERE id=(
                                      SELECT id FROM delivery_addresses WHERE owner=? ORDER BY rowid LIMIT 1)""",
                                   (owner,))
        except sqlite3.IntegrityError:
            return self.address_page(owner, edit=address_id, values=values,
                                     error="Такой адрес уже сохранён.", status=409)
        return RedirectResponse(DELIVERY_PATH, 303, headers=HEADERS)
