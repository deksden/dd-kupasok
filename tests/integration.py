"""Run in a disposable Linux container with an isolated SQLite database."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from kupasok import FRESH_FOR, make_server

BRIDGE = "test-bridge-token-" * 3
OWNER = "sample-owner-token"
CLIENT = "fixture-client"
LOGIN = "fixture-owner"


class ShoppingFlow(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "kupasok.sqlite3"
        self.start()

    def start(self, client_id=CLIENT):
        self.server = make_server(
            ("127.0.0.1", 0), self.db, BRIDGE, client_id, LOGIN,
            verifier=lambda token, client, owner: (token, client, owner) == (OWNER, CLIENT, LOGIN),
        )
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()

    def stop(self):
        self.server.shutdown()
        self.worker.join()
        self.server.server_close()

    def tearDown(self):
        self.stop()

    def post(self, path, body, token=""):
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/kupasok/{path}",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )
        try:
            with urlopen(request, timeout=4) as reply:
                return reply.status, json.load(reply)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def alice(self, command, message=1, token=OWNER):
        return self.post("alice", {
            "version": "1.0", "request": {"command": command},
            "session": {"session_id": "fixture", "message_id": message},
            "meta": {"interfaces": {"account_linking": {}}},
        }, token)[1]

    def test_offline_queue_restart_and_ack(self):
        self.assertIn("ещё не получил", self.alice("что в списке")["response"]["text"])
        self.assertIn("Записала: молоко", self.alice("добавить молоко")["response"]["text"])
        self.assertIn("молоко", self.alice("добавить другой товар")["response"]["text"])
        self.stop()
        self.start()

        commands = self.post("sync/pull", {}, BRIDGE)[1]["commands"]
        [command] = commands
        self.assertEqual(command["title"], "молоко")
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], commands)
        body = {"items": ["семейное изменение", "молоко"], "applied": [command["id"]]}
        self.assertEqual(self.post("sync/push", body, BRIDGE)[0], 200)
        self.assertEqual(self.post("sync/push", body, BRIDGE)[0], 200)
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], [])
        text = self.alice("что в списке")["response"]["text"]
        self.assertIn("семейное изменение, молоко", text)
        self.assertIn("Последнее обновление", text)
        self.assertNotIn("молоко", self.alice("список актуален")["response"]["text"])

    def test_stale_snapshot_survives_bad_uploads(self):
        self.server.store.receive(["хлеб"], [], int(time.time()) - FRESH_FOR - 1)
        rejected = {"items": [], "applied": ["11111111-1111-1111-1111-111111111111"]}
        self.assertEqual(self.post("sync/push", rejected, BRIDGE)[0], 400)
        self.assertEqual(self.post("sync/push", {"applied": []}, BRIDGE)[0], 400)
        text = self.alice("что в списке")["response"]["text"]
        self.assertIn("мог устареть", text)
        self.assertIn("хлеб", text)
        self.assertEqual(self.post("sync/push", {"items": [], "applied": []}, BRIDGE)[0], 200)
        self.assertIn("пуст", self.alice("что в списке")["response"]["text"])

    def test_authentication(self):
        self.assertIn("start_account_linking", self.alice("что в списке", token=""))
        self.assertIn("start_account_linking", self.alice("добавь хлеб", token="wrong"))
        self.assertEqual(self.post("sync/pull", {}, OWNER)[0], 401)
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], [])
        from_body = {
            "version": "1.0", "request": {"command": "список актуален"},
            "session": {"user": {"access_token": OWNER}},
            "meta": {"interfaces": {"account_linking": {}}},
        }
        self.assertIn("ещё не получил", self.post("alice", from_body)[1]["response"]["text"])
        self.assertIn("start_account_linking", self.post("alice", from_body, "wrong")[1])
        self.stop()
        self.start(client_id="")
        self.assertIn("настраивается", self.alice("добавь хлеб")["response"]["text"])
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], [])

    def test_voice_phrase_inside_skill(self):
        purchases = (
            ("добавь в Купасок молоко", "молоко"),
            ("запиши в список покупок хлеб", "хлеб"),
            ("внеси Сыр Гауда в список покупок", "Сыр Гауда"),
        )
        for message, (phrase, title) in enumerate(purchases, start=1):
            with self.subTest(phrase=phrase):
                self.assertIn(f"Записала: {title}.", self.alice(phrase, message)["response"]["text"])
        for phrase in ("добавь", "добавь в список", "добавь в список покупок"):
            with self.subTest(phrase=phrase):
                self.assertIn("Назовите товар", self.alice(phrase, 10)["response"]["text"])
        commands = self.post("sync/pull", {}, BRIDGE)[1]["commands"]
        self.assertEqual([command["title"] for command in commands], ["молоко", "хлеб", "Сыр Гауда"])

    def test_list_and_status_aliases(self):
        self.server.store.receive(["хлеб"], [], int(time.time()))
        list_response = self.alice("Что в списке?")["response"]
        self.assertIn("хлеб", list_response["text"])
        self.assertIn("Последнее обновление", list_response["text"])
        for phrase in ("Что купить?", "Покажи мой список покупок", "Озвучь список покупок",
                       "Что в моём списке?", "Что в списке? И актуален ли он?"):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.alice(phrase)["response"], list_response)
        status_response = self.alice("список актуален")["response"]
        self.assertIn("Последнее обновление", status_response["text"])
        self.assertNotIn("хлеб", status_response["text"])
        for phrase in ("Свежий ли список?", "Когда последнее обновление?"):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.alice(phrase)["response"], status_response)

    def test_finish_session(self):
        for phrase in (
            "Всё!", "все", "закончили", "Всё, закончили.", "все закончили", "на этом всё", "выход",
            "Выйди!", "выйти", "пожалуйста, выйди из Купаска", "Всё, спасибо", "закончи разговор",
        ):
            with self.subTest(phrase=phrase):
                response = self.alice(phrase)["response"]
                self.assertEqual(response, {"text": "До свидания!", "end_session": True})
        self.assertFalse(self.alice("что в списке")["response"]["end_session"])
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], [])

    def test_welcome_and_help(self):
        self.assertEqual(
            self.alice("")["response"], {"text": "Вы в списке покупок", "end_session": False},
        )
        general_help = self.alice("помощь")["response"]
        for command in ("Добавь молоко", "Что в списке?", "Список актуален?", "Всё"):
            self.assertIn(command, general_help["text"])
        for phrase in ("Справка", "Что ты умеешь?", "Какие есть команды?", "Как пользоваться Купаском?"):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.alice(phrase)["response"], general_help)
        for phrase, example in (
            ("как добавить", "Добавь молоко"),
            ("Как добавить кефир?", "Добавь молоко"),
            ("как в Купасок записать хлеб", "Добавь молоко"),
            ("Как узнать, что в списке?", "Что в списке?"),
            ("как проверить актуальность списка", "Список актуален?"),
            ("Как закончить разговор?", "Закончили"),
            ("Как выйти?", "Закончили"),
        ):
            with self.subTest(phrase=phrase):
                response = self.alice(phrase)["response"]
                self.assertIn(example, response["text"])
                self.assertFalse(response["end_session"])
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1]["commands"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
