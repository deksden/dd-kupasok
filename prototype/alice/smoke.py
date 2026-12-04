"""Exercise the webhook as Yandex Dialogs would."""

import json
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo


def send(command, original=None, state=None, message_id=0):
    payload = {
        "version": "1.0",
        "request": {
            "type": "SimpleUtterance",
            "command": command,
            "original_utterance": command if original is None else original,
        },
        "session": {"new": message_id == 0, "message_id": message_id, "session_id": "smoke"},
        "state": {"session": state or {}},
    }
    request = urllib.request.Request(
        sys.argv[1], json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    start = time.monotonic()
    with urllib.request.urlopen(request, timeout=4.5) as response:
        assert response.status == 200
        assert response.headers.get_content_type() == "application/json"
        answer = json.load(response)
    elapsed = time.monotonic() - start
    assert answer["version"] == "1.0"
    assert elapsed < 4.5, elapsed
    print(f"{elapsed:.2f}s {command or original or '(запуск)'} → {answer['response']['text']}")
    return answer


assert send("", "ping")["response"] == {"text": "pong", "end_session": True}
assert "тестовый список" in send("")["response"]["text"].lower()
assert "пуст" in send("что в списке")["response"]["text"]
added = send("добавить молоко", original="попроси Мой Купасок добавить молоко")
assert added["session_state"]["items"] == ["молоко"]
assert not added["response"]["end_session"]
listed = send("что в списке", state=added["session_state"], message_id=1)
assert "молоко" in listed["response"]["text"]
assert "свежая" in listed["response"]["text"]
assert "по Калининграду" in listed["response"]["text"]
assert listed["session_state"] == added["session_state"]
assert send("добавь Молоко", state=added["session_state"], message_id=2)["session_state"] == added["session_state"]
assert send("выход", state=added["session_state"], message_id=3)["response"]["end_session"]
assert send("что в списке")["session_state"]["items"] == []

timestamp = int(time.time()) - 2 * 24 * 60 * 60
expected_time = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Kaliningrad"))
older = {"items": ["хлеб"], "demo_updated_at": timestamp}
stale = send("что в списке и актуален ли он", state=older, message_id=1)
assert "хлеб" in stale["response"]["text"]
assert "могла устареть" in stale["response"]["text"]
assert f"{expected_time:%H:%M} по Калининграду" in stale["response"]["text"]
assert send("список актуален?", state=older, message_id=2)["response"]["text"].startswith("Тестовая копия могла устареть.")
assert send("добавь чай", state=older, message_id=3)["session_state"]["demo_updated_at"] == timestamp
assert "неизвестно" in send("актуален ли список?", state={"items": ["хлеб"]}, message_id=1)["response"]["text"]
