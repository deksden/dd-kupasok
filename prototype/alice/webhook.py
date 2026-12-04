"""Stateless test webhook for Yandex Dialogs. The list lives in the chat session."""

import json
import re
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import time
from zoneinfo import ZoneInfo

PATH = "/alice/kupit-demo"
HELP = "Это тестовый список покупок. Скажите «добавь молоко», «что в списке» или «список актуален?»."
ADD = re.compile(
    r"^(?:добавь(?:те)?|добавить|запиши(?:те)?|записать)\s+(?:в купасок\s+)?(.+)$",
    re.IGNORECASE,
)
LIST_COMMANDS = {
    "что в списке", "что сейчас в списке", "что в списке покупок",
    "покажи список", "прочитай список", "что нужно купить", "список",
}
STATUS_COMMANDS = {
    "список актуален", "актуален список", "актуален ли список",
    "актуальный ли список", "когда обновлялся список", "когда список обновлялся",
    "когда обновился список", "когда список обновился", "когда он обновлялся",
    "когда список синхронизировался", "когда синхронизировался список",
    "когда синхронизирован список", "когда была последняя синхронизация",
}
FRESH_FOR = 15 * 60
LOCAL_TIME = ZoneInfo("Europe/Kaliningrad")
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
MAX_ITEMS = 8
MAX_ITEM_LENGTH = 40
MAX_BODY = 32 * 1024


def reply(message, *, state=None, end=False):
    answer = {"version": "1.0", "response": {"text": message, "end_session": end}}
    if state is not None:
        answer["session_state"] = state
    return answer


def demo_status(updated_at, now):
    if updated_at is None:
        return "Время обновления тестовой копии неизвестно."

    updated = datetime.fromtimestamp(updated_at, LOCAL_TIME)
    today = datetime.fromtimestamp(now, LOCAL_TIME).date()
    day = updated.date()
    if day == today:
        date_label = "сегодня"
    elif day == today - timedelta(days=1):
        date_label = "вчера"
    else:
        date_label = f"{day.day} {MONTHS[day.month - 1]}"
        if day.year != today.year:
            date_label += f" {day.year} года"

    status = ("Тестовая копия свежая." if now - updated_at <= FRESH_FOR else
              "Тестовая копия могла устареть.")
    return f"{status} Последнее обновление {date_label} в {updated:%H:%M} по Калининграду."


def handle(payload):
    request = payload.get("request")
    if payload.get("version") != "1.0" or not isinstance(request, dict):
        raise ValueError("Expected a Dialogs 1.0 request")
    if request.get("original_utterance") == "ping":
        return reply("pong", end=True)
    command = request.get("command", "")
    if not isinstance(command, str):
        raise ValueError("Expected a command string")
    command = " ".join(command.split()).rstrip(" .!?")
    normalized = command.casefold().replace("ё", "е")
    state = payload.get("state") or {}
    session_state = state.get("session") or {}
    items = session_state.get("items", [])
    if not isinstance(items, list) or len(items) > MAX_ITEMS or any(
        not isinstance(item, str) or not item or len(item) > MAX_ITEM_LENGTH
        for item in items
    ):
        raise ValueError("Invalid list state")

    now = int(time())
    updated_at = session_state.get("demo_updated_at")
    if not session_state:
        updated_at = now
    if type(updated_at) is not int or not 1 <= updated_at <= now:
        updated_at = None
    demo_state = {"items": items, "demo_updated_at": updated_at}

    if normalized in {"выход", "закрой навык", "до свидания"}:
        return reply("До свидания!", end=True)
    list_command = re.split(r"\s*(?:,\s*|\s+и\s+)", normalized, maxsplit=1)[0]
    if list_command in LIST_COMMANDS:
        listing = f"В тестовом списке: {', '.join(items)}." if items else "Тестовый список пока пуст."
        return reply(f"{listing} {demo_status(updated_at, now)}", state=demo_state)
    if normalized in STATUS_COMMANDS:
        return reply(demo_status(updated_at, now), state=demo_state)
    if match := ADD.fullmatch(command):
        title = match[1].strip()
        if len(title) > MAX_ITEM_LENGTH:
            return reply("Назовите товар покороче.", state=demo_state)
        if title.casefold().replace("ё", "е") in {
            item.casefold().replace("ё", "е") for item in items
        }:
            return reply(f"Уже есть в тестовом списке: {title}.", state=demo_state)
        next_state = {**demo_state, "items": [*items, title]}
        if len(items) == MAX_ITEMS or len(json.dumps(next_state)) > 1000:
            return reply("Тестовый список заполнен. Откройте навык заново.", state=demo_state)
        return reply(f"Добавила в тестовый список: {title}.", state=next_state)
    if normalized in {"добавь", "добавьте", "запиши", "запишите"}:
        return reply("Скажите, например, «добавь молоко».", state=demo_state)
    return reply(HELP, state=demo_state)


class Webhook(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != PATH:
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("Invalid body length")
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError("Invalid request")
            result = handle(payload)
        except (ValueError, AttributeError, RecursionError, TimeoutError):
            self.send_error(400)
            return
        data = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8794), Webhook).serve_forever()
