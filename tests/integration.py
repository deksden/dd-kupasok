"""Run in a disposable Linux container with an isolated SQLite database."""

import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import AsyncMock, call, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from alice_import import UnrecognizedList, clean_alice_duplicates, clear_bought_from_alice, compare_lists, parse_list, sync_once
from kupasok import FRESH_FOR, LOCAL_TIME, make_server
from classification import Classifier, decorated
from list_sync import Entry
from mobile import ATTEMPT_WINDOW, CODE_ALPHABET, MAX_FAILED_ATTEMPTS
from shopping_rules import BUILTIN_RULES, literal_purchase_key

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

    def test_sync_status_reports_upload_read_reconciliation_and_queues_separately(self):
        self.server.alice_enabled = True
        store = self.server.store
        body = {"items": ["Хлеб"], "applied": [], "includeSyncStatus": True}
        path = "sync/push"
        self.assertEqual(self.post(path, body, OWNER)[0], 401)
        with patch("kupasok.time.time", return_value=100):
            first = self.post(path, body, BRIDGE)[1]["syncStatus"]
            self.assertEqual(first, {"icloudAt": 100, "aliceEnabled": True, "aliceReadAt": None,
                                     "aliceComparedAt": None, "aliceFailedAt": None, "waitingForICloud": 0,
                                     "waitingForAlice": 0, "aliceDifferenceCount": 0,
                                     "aliceMissingTitles": [], "icloudMissingTitles": [],
                                     "aliceComparisonCount": 0,
                                     "needsAliceComparison": True})
            store.record_alice_poll(101)
            self.assertEqual(store.reconcile_shopping(["Сыр"], 102), (1, 1))

        status = store.sync_status(True)
        self.assertEqual((status["aliceReadAt"], status["aliceComparedAt"]), (101, 102))
        self.assertEqual((status["waitingForICloud"], status["waitingForAlice"]), (1, 1))
        self.assertFalse(status["needsAliceComparison"])
        store.record_alice_poll(103, failed=True)
        self.assertEqual(store.sync_status(True)["aliceFailedAt"], 103)
        store.record_alice_poll(104)
        self.assertIsNone(store.sync_status(True)["aliceFailedAt"])
        with patch("kupasok.time.time", return_value=105):
            status = self.post(path, dict(body, items=["Хлеб", "Молоко"]), BRIDGE)[1]["syncStatus"]
        self.assertTrue(status["needsAliceComparison"])
        self.assertEqual((status["icloudAt"], status["aliceReadAt"], status["aliceComparedAt"]), (105, 104, 102))

    def test_manual_sync_wakes_mac_and_alice_then_waits_for_import_confirmation(self):
        store = self.server.store
        manual = self.server.manual_sync
        self.server.alice_enabled = True
        path = "mobile/v1/sync"
        code = self.post("mobile/v1/pairing/issue", {}, BRIDGE)[1]["code"]
        phone = self.post("mobile/v1/pairing/redeem", {"code": code})[1]["token"]
        self.assertEqual(self.post(path, {}, OWNER)[0], 401)
        self.assertEqual(self.post("sync/wake", {}, phone)[0], 401)
        job = self.post(path, {}, phone)[1]
        self.assertEqual(job["phase"], "icloud")
        self.assertEqual(self.post(path, {}, BRIDGE)[1], job)
        self.assertEqual(self.post("sync/wake", {}, BRIDGE), (200, {"sync": True}))

        status_query = {"id": job["id"]}
        snapshot = {"items": ["Хлеб"], "applied": [], "snapshotComplete": False}
        self.post("sync/push", snapshot, BRIDGE)
        self.assertEqual(self.post(path, status_query, phone)[1]["phase"], "icloud")
        self.post("sync/push", dict(snapshot, snapshotComplete=True), BRIDGE)
        self.assertEqual(manual.begin_alice(mac_timeout=0), job["id"])
        dialog = AsyncMock()
        with patch("alice_import.fetch_list", side_effect=[["Яблоки"], ["Яблоки", "Хлеб"], ["Яблоки", "Хлеб"]]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
            manual.finish_alice(job["id"], failed=False)
            self.assertEqual(self.post(path, status_query, phone)[1]["phase"], "apply")
            self.assertEqual(self.post("sync/wake", {}, BRIDGE), (200, {"sync": True}))
            commands = self.post("sync/pull", {}, BRIDGE)[1]["commands"]
            self.assertEqual([item["title"] for item in commands], ["Яблоки"])
            self.post("sync/push", {"items": ["Хлеб", "Яблоки"], "applied": [commands[0]["id"]]}, BRIDGE)
            self.assertEqual(manual.begin_alice(mac_timeout=0), job["id"])
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
            manual.finish_alice(job["id"], failed=False)
        dialog._send.assert_awaited_once_with("Добавь в список покупок Хлеб", timeout=16)
        result = self.post(path, status_query, phone)[1]
        self.assertEqual(result["phase"], "done")
        self.assertEqual(result["syncStatus"]["waitingForICloud"], 0)
        self.assertEqual(result["syncStatus"]["waitingForAlice"], 0)

    def test_manual_sync_reports_unavailable_mac_or_alice(self):
        path = "mobile/v1/sync"
        manual = self.server.manual_sync
        self.server.alice_enabled = True
        job = self.post(path, {}, BRIDGE)[1]
        request = {"id": job["id"]}
        self.assertEqual(manual.begin_alice(mac_timeout=0), job["id"])
        manual.finish_alice(job["id"], failed=False)
        self.assertEqual(self.post(path, request, BRIDGE)[1]["phase"], "waitingForMac")

        job = self.post(path, {}, BRIDGE)[1]
        self.post("sync/push", {"items": [], "applied": []}, BRIDGE)
        self.assertEqual(manual.begin_alice(mac_timeout=0), job["id"])
        manual.finish_alice(job["id"], failed=True)
        self.assertEqual(self.post(path, {"id": job["id"]}, BRIDGE)[1]["phase"], "aliceError")

    def test_phone_uploads_purchases_and_gets_clearance_without_mac(self):
        start = int(datetime(2026, 12, 9, 15, tzinfo=LOCAL_TIME).timestamp())
        tomorrow = int(datetime(2026, 12, 10, tzinfo=LOCAL_TIME).timestamp())
        path = "mobile/v1/list"
        bread = {"id": "a" * 64, "localID": "b" * 64, "title": "Хлеб", "createdAt": start * 1000,
                 "updatedAt": start * 1000}
        milk = dict(bread, id="c" * 64, localID="d" * 64, title="Молоко")
        bought = dict(bread, updatedAt=(start + 1) * 1000, purchasedAt=start + 1)
        with patch("kupasok.time.time", return_value=start):
            code = self.post("mobile/v1/pairing/issue", {}, BRIDGE)[1]["code"]
            phone = self.post("mobile/v1/pairing/redeem", {"code": code})[1]["token"]
            self.assertEqual(self.post(path, {}, OWNER)[0], 401)
            self.post("sync/purchase-settings", {"autoClear": True}, BRIDGE)
            self.assertEqual(self.post(path, {"capturedAt": start * 1000, "items": [bread, milk]}, phone)[0], 200)
        with patch("kupasok.time.time", return_value=start + 2):
            update = {"capturedAt": (start + 2) * 1000, "items": [bought, milk], "actions": [bought]}
            self.assertEqual(self.post(path, update, phone)[1]["recorded"], [bread["localID"]])
            self.assertEqual(len(self.post(path, {}, phone)[1]["items"]), 2)
            self.assertEqual(self.server.store.read()[0], ["Молоко"])
            self.assertEqual(self.server.store.pending_alice_purchases(), [(bread["id"], "Хлеб", start + 1)])
        with patch("kupasok.time.time", return_value=tomorrow):
            self.assertEqual([item["title"] for item in self.post(path, {}, phone)[1]["items"]], ["Молоко"])
            result = self.post(path, dict(update, capturedAt=tomorrow * 1000), phone)[1]
            self.assertEqual((result["clearBefore"], result["recorded"]), (tomorrow, [bread["localID"]]))
            self.post(path, {"capturedAt": tomorrow * 1000 + 1, "items": [milk]}, phone)
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT title, purchased_at FROM purchase_history").fetchall(),
                             [("Хлеб", start + 1)])

    def test_phone_queue_keeps_latest_actions_and_rejects_stale_mac_state(self):
        now = int(time.time())
        path = "mobile/v1/list"
        code = self.post("mobile/v1/pairing/issue", {}, BRIDGE)[1]["code"]
        phone = self.post("mobile/v1/pairing/redeem", {"code": code})[1]["token"]
        bread = {"id": "a" * 64, "localID": "b" * 64, "title": "Хлеб", "createdAt": now * 1000 - 10000,
                 "updatedAt": now * 1000 - 9000}
        mac_entry = dict(bread, localID="c" * 64)
        completed = dict(bread, purchasedAt=now - 5, updatedAt=(now - 5) * 1000)
        sent = {"capturedAt": now * 1000 - 4000, "items": [completed], "actions": [completed]}
        self.assertEqual(self.post(path, sent, phone)[0], 200)
        push = {"items": ["Хлеб"], "applied": [], "reminders": {"capturedAt": now * 1000, "items": [mac_entry]}}
        self.assertEqual(self.post("sync/push", push, BRIDGE)[0], 200)
        self.assertEqual(self.server.store.read()[0], [])
        self.assertEqual(self.post(path, {}, phone)[1]["items"][0]["purchasedAt"], now - 5)

        reopened = dict(bread, updatedAt=now * 1000 + 10)
        self.assertEqual(self.post(path, {"capturedAt": now * 1000 + 11, "items": [reopened],
                                          "actions": [reopened]}, phone)[0], 200)
        self.post(path, sent, phone)  # An acknowledged offline batch may be replayed after a restart.
        self.assertEqual(self.server.store.read()[0], ["Хлеб"])
        self.assertIsNone(self.post(path, {}, phone)[1]["items"][0]["purchasedAt"])
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM purchase_history").fetchone()[0], 0)

        removed = dict(completed, updatedAt=now * 1000 + 20, removed=True)
        self.assertEqual(self.post(path, {"capturedAt": now * 1000 + 21, "items": [], "actions": [removed]}, phone)[0], 200)
        self.assertEqual(self.post(path, {}, phone)[1]["items"], [])
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT title FROM purchase_history").fetchall(), [("Хлеб",)])

    def test_purchase_history_survives_cleanup_and_excludes_unpurchased_items(self):
        now = int(datetime(2026, 12, 7, 12, tzinfo=LOCAL_TIME).timestamp())
        cutoff = int(datetime(2026, 12, 7, tzinfo=LOCAL_TIME).timestamp())
        deleted, kept, old_id = "a" * 64, "b" * 64, "c" * 64
        bought = {"id": kept, "localID": old_id, "title": "Хлеб", "purchasedAt": cutoff - 1}
        push = "sync/push"
        with patch("kupasok.time.time", return_value=now):
            self.assertEqual(self.post("sync/purchase-settings", {}, OWNER)[0], 401)
            self.assertEqual(self.post("sync/purchase-settings", {}, BRIDGE), (200, {"autoClear": False}))
            self.assertEqual(self.post("sync/purchase-settings", {"autoClear": 1}, BRIDGE)[0], 400)
            self.assertEqual(self.post("sync/purchase-settings", {"autoClear": True}, BRIDGE), (200, {"autoClear": True}))
            snapshot = {"items": ["Молоко"], "applied": [], "purchases": {"openIDs": [deleted], "completed": []}}
            self.assertEqual(self.post(push, snapshot, BRIDGE)[1]["clearBefore"], cutoff)
            snapshot.update(items=[], purchases={"openIDs": [], "completed": [bought]})
            self.assertEqual(self.post(push, snapshot, BRIDGE), (200, {"ok": True, "purchasesSaved": True, "clearBefore": cutoff}))
            self.assertEqual(self.post(push, snapshot, BRIDGE)[0], 200)
            self.assertEqual(self.post(push, dict(snapshot, purchases={"openIDs": [old_id], "completed": [bought]}), BRIDGE)[0], 400)
            self.assertEqual(self.post(push, dict(snapshot, purchases={"openIDs": [], "completed": []}), BRIDGE)[0], 200)
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT id, title, purchased_at FROM purchase_history").fetchall(),
                             [(kept, "Хлеб", cutoff - 1)])
        snapshot["purchases"] = {"openIDs": [old_id], "completed": []}
        self.assertEqual(self.post(push, snapshot, BRIDGE)[0], 200)
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM purchase_history").fetchone()[0], 0)

    def test_only_new_completion_removes_matching_alice_purchase(self):
        store = self.server.store
        dialog = AsyncMock()
        past = {"id": "a" * 64, "localID": "a" * 64, "title": "Молоко", "purchasedAt": 40}
        latest = {"id": "b" * 64, "localID": "b" * 64, "title": "Йогурт Тёма", "purchasedAt": 55}
        store.receive([], [], 50, ([], [past]))
        self.assertEqual(store.pending_alice_purchases(), [])
        store.receive([], [], 60, ([], [past, latest]))
        with patch("alice_import.fetch_list", return_value=["молоко", "сыр"]):
            observed = asyncio.run(clear_bought_from_alice(dialog, store, ["молоко", "тема", "сыр"], 180, 100))
        self.assertEqual(observed, ["молоко", "сыр"])
        dialog._send.assert_awaited_once_with("Удали из списка покупок тема", timeout=16)
        self.assertEqual(store.pending_alice_purchases(), [])
        store.receive([], [], 65, ([], [past, latest]))
        self.assertEqual(store.pending_alice_purchases(), [])
        store.receive(["Тёма"], [], 70, ([], [dict(latest, purchasedAt=68)]))
        self.assertEqual(asyncio.run(clear_bought_from_alice(dialog, store, ["тема"], 180, 100)), ["тема"])
        self.assertEqual(dialog._send.await_count, 1)

    def test_alice_and_icloud_initial_union_then_new_purchases(self):
        store = self.server.store
        now = int(time.time())
        self.assertIsNone(store.reconcile_shopping(["хлеб", "молоко"], now))
        store.receive(["Молоко", "Макароны две пачки"], [], now)
        alice = ["молоко", "хлеб", "Тёртый сыр", "тертый  Сыр"]
        self.assertEqual(store.reconcile_shopping(alice, now), (2, 1))
        self.stop()
        self.start()
        store = self.server.store
        self.assertEqual(store.reconcile_shopping(alice, now), (0, 0))
        commands = self.post("sync/pull", {}, BRIDGE)[1]["commands"]
        self.assertEqual([command["title"] for command in commands], ["хлеб", "Тёртый сыр"])
        self.assertIs(commands[0]["skipExisting"], True)
        self.assertIs(commands[1]["skipExisting"], True)
        self.assertEqual(store.claim_alice_write(now), ("макароны 2 пачки", "Макароны две пачки"))
        self.assertIsNone(store.claim_alice_write(now + 1))
        store.receive(["Молоко", "Макароны две пачки", "Тёртый сыр", "хлеб"],
                      [command["id"] for command in commands], now + 1)
        self.assertEqual(store.reconcile_shopping(["молоко", "Тертый сыр", "макароны 2 пачки"], now + 1), (0, 0))
        store.receive(["Молоко", "хлеб"], [], now + 2)
        self.assertEqual(store.reconcile_shopping(["молоко", "Тертый сыр", "макароны 2 пачки"], now + 2), (0, 0))
        self.assertIsNone(store.claim_alice_write(now + 2))
        self.assertEqual(store.reconcile_shopping(["молоко", "макароны 2 пачки"], now + 3), (0, 0))
        self.assertEqual(store.reconcile_shopping(["молоко", "макароны 2 пачки", "Тёртый сыр"], now + 4), (1, 0))
        self.assertNotEqual(store.pending()[0]["id"], commands[1]["id"])

    def test_confirmed_icloud_removal_survives_restart_and_can_be_added_again(self):
        store = self.server.store
        now = int(time.time()) - 4
        milk = Entry("a" * 64, "a" * 64, "Молоко", (now - 1) * 1000, (now - 1) * 1000, None)
        bread = Entry("b" * 64, "b" * 64, "Хлеб", (now - 1) * 1000, (now - 1) * 1000, None)
        alice_titles = ["коровье молоко", "хлеб"]
        store.receive([], [], now, list_update=(now * 1000, [milk, bread], []))
        store.reconcile_shopping(alice_titles, now, aliases={("молоко", "коровье молоко")})
        store.receive([], [], now + 1, list_update=((now + 1) * 1000, [bread], []))
        self.assertEqual(store.pending_alice_removals(now + 1), [])
        store.reconcile_shopping(alice_titles, now + 1)
        store.receive([], [], now + 2, list_update=((now + 2) * 1000, [bread], []))
        self.assertEqual(store.sync_status(True)["waitingForAlice"], 1)
        self.stop()
        self.start()
        store = self.server.store
        dialog = AsyncMock()
        with patch("alice_import.fetch_list", side_effect=[alice_titles, ["хлеб"]]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
        dialog._send.assert_awaited_once_with("Удали из списка покупок коровье молоко", timeout=16)
        self.assertEqual(store.sync_status(True)["aliceDifferenceCount"], 0)
        self.assertEqual(store.sync_status(True)["waitingForAlice"], 0)
        self.assertEqual(store.pending(), [])
        with store.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM purchase_history").fetchone()[0], 0)
        self.assertEqual(store.reconcile_shopping(alice_titles, now + 10), (1, 0))
        self.assertEqual(store.reconcile_shopping(alice_titles, now + 11), (0, 0))

    def test_icloud_removal_cancels_if_purchase_is_open_again(self):
        store = self.server.store
        now = int(time.time()) - 4
        milk = Entry("a" * 64, "a" * 64, "Молоко", (now - 1) * 1000, (now - 1) * 1000, None)
        removed = Entry(milk.id, milk.local_id, milk.title, milk.created_at, (now + 1) * 1000, None, True)
        store.receive([], [], now, list_update=(now * 1000, [milk], []), source="phone")
        store.reconcile_shopping(["молоко"], now)
        store.receive([], [], now + 1, list_update=((now + 1) * 1000, [], [removed]), source="phone")
        self.assertEqual(store.sync_status(True)["waitingForAlice"], 1)
        restored = Entry("c" * 64, "c" * 64, "Молоко", (now + 2) * 1000, (now + 2) * 1000, None)
        store.receive([], [], now + 2, list_update=((now + 2) * 1000, [restored], []), source="phone")
        dialog = AsyncMock()
        with patch("alice_import.fetch_list", return_value=["молоко"]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
        dialog._send.assert_not_awaited()
        self.assertEqual(store.sync_status(True)["waitingForAlice"], 0)
        self.assertEqual(store.sync_status(True)["aliceDifferenceCount"], 0)

    def test_alice_removal_only_cancels_imports_the_mac_has_not_claimed(self):
        store = self.server.store
        now = int(time.time())
        store.receive([], [], now)
        store.reconcile_shopping(["Молоко"], now)
        claimed = self.post("sync/pull", {}, BRIDGE)[1]["commands"][0]
        store.reconcile_shopping(["Молоко", "Хлеб"], now + 1)
        self.assertEqual(len(store.pending()), 2)
        store.reconcile_shopping([], now + 2)
        self.assertEqual(store.pending(), [claimed])
        store.receive(["Молоко"], [claimed["id"]], now + 3)
        self.assertEqual(store.pending(), [])
        self.assertEqual(store.reconcile_shopping(["Хлеб"], now + 4), (1, 0))

    def test_alice_removal_requires_confirmed_absence_and_is_applied_to_the_linked_identity(self):
        now = int(time.time()) - 30
        store = self.server.store
        self.server.alice_enabled = True
        milk = Entry("a" * 64, "b" * 64, "Молоко", now * 1000, now * 1000, None)
        store.receive([], [], now, list_update=(now * 1000, [milk], []))
        store.reconcile_shopping(["молоко"], now)
        self.assertTrue(store.should_confirm_alice_removals([], now))
        store.observe_alice_removals([], now + 1, False)
        self.assertEqual(store.claim_icloud_removals(now + 2), [])
        store.observe_alice_removals([], now + 3, True)
        store.reconcile_shopping([], now + 3)
        self.assertEqual(store.claim_icloud_removals(now + 4), [])
        self.stop()
        self.start()
        self.server.alice_enabled = True
        store = self.server.store
        store.observe_alice_removals([], now + 15, True)
        store.reconcile_shopping([], now + 15)
        self.assertEqual(self.post("sync/pull", {}, BRIDGE)[1], {"commands": []})
        removals = self.post("sync/pull", {"acceptRemovals": True}, BRIDGE)[1]["removals"]
        self.assertEqual(len(removals), 1)
        command = removals[0]
        self.assertEqual((command["reminderID"], command["title"], command["updatedAt"]),
                         (milk.id, milk.title, milk.updated_at))
        ack = {"items": [], "applied": [], "appliedRemovals": [command["id"]],
               "reminders": {"capturedAt": (now + 20) * 1000, "items": []}, "includeSyncStatus": True}
        for _ in range(2):
            self.assertEqual(self.post("sync/push", ack, BRIDGE)[0], 200)
        self.assertEqual(store.read()[0], [])
        self.assertEqual(store.reconcile_shopping([], int(time.time())), (0, 0))
        self.assertEqual(store.sync_status(True)["aliceDifferenceCount"], 0)
        self.assertEqual(store.sync_status(True)["waitingForICloud"], 0)
        self.assertEqual(store.reconcile_shopping(["молоко"], int(time.time())), (1, 0))

    def test_alice_removal_does_not_apply_to_an_edited_icloud_reminder(self):
        now = int(time.time()) - 20
        store = self.server.store
        item = Entry("a" * 64, "b" * 64, "Молоко", now * 1000, now * 1000, None)
        store.receive([], [], now, list_update=(now * 1000, [item], []))
        store.reconcile_shopping(["молоко"], now)
        store.observe_alice_removals([], now + 1, True)
        store.observe_alice_removals([], now + 7, True)
        command = store.claim_icloud_removals(now + 7)[0]
        edited = Entry(item.id, item.local_id, "Молоко безлактозное", item.created_at, (now + 8) * 1000, None)
        store.receive([], [], now + 8, list_update=((now + 8) * 1000, [edited], []), source="phone")
        self.assertEqual(store.claim_icloud_removals(now + 9), [])
        store.receive([], [], now + 9, list_update=((now + 9) * 1000, [edited], []), skipped_removals=[command["id"]])
        self.assertEqual(store.read()[0], [edited.title])

    def test_alice_readd_after_issuing_a_removal_is_not_lost(self):
        now = int(time.time()) - 20
        store = self.server.store
        item = Entry("a" * 64, "b" * 64, "Молоко", now * 1000, now * 1000, None)
        store.receive([], [], now, list_update=(now * 1000, [item], []))
        store.reconcile_shopping(["молоко"], now)
        store.observe_alice_removals([], now + 1, True)
        store.observe_alice_removals([], now + 7, True)
        command = store.claim_icloud_removals(now + 8)[0]
        store.observe_alice_removals(["молоко"], now + 9, False)
        store.reconcile_shopping(["молоко"], now + 9)
        self.assertEqual(store.claim_icloud_removals(now + 10), [])
        store.receive([], [], now + 11, list_update=((now + 11) * 1000, [], []), applied_removals=[command["id"]])
        self.assertEqual(store.reconcile_shopping(["молоко"], now + 12), (1, 0))
        self.assertEqual(store.reconcile_shopping(["молоко"], now + 13), (0, 0))

    def test_destructive_alice_comparison_requires_a_complete_card(self):
        self.assertEqual(parse_list("В вашем списке покупок сейчас лежит 1 товар:\n1) сыр", 180, 100,
                                    require_count=True), ["сыр"])
        for reply in ("1) сыр", "В вашем списке покупок сейчас лежит 5 товаров:\n1) сыр"):
            with self.assertRaises(UnrecognizedList):
                parse_list(reply, 180, 100, require_count=True)

    def test_alice_write_timeout_is_checked_without_replay(self):
        store = self.server.store
        store.receive(["Мясо, 2 кг"], [], int(time.time()))
        dialog = AsyncMock()
        dialog._send.side_effect = TimeoutError
        with patch("alice_import.fetch_list", side_effect=[["молоко"], ["молоко"], ["мясо 2 кг", "молоко"]]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
        dialog._send.assert_awaited_once_with("Добавь в список покупок Мясо 2 кг", timeout=16)
        self.assertEqual([item["title"] for item in store.pending()], ["молоко"])
        self.assertEqual(store.shopping_comparison(int(time.time()))[3], {})

    def test_alice_write_replays_once_after_separated_reads_and_then_stays_in_icloud(self):
        store = self.server.store
        now = int(time.time())
        store.receive(["Хлеб", "Молоко"], [], now)
        store.reconcile_shopping([], now)
        self.assertEqual(store.claim_alice_write(now), ("хлеб", "Хлеб"))
        self.assertEqual(store.claim_alice_write(now), ("молоко", "Молоко"))
        store.reconcile_shopping(["Молоко"], now + 1)
        store.reconcile_shopping(["Молоко"], now + 29)
        self.assertIsNone(store.claim_alice_write(now + 29))
        store.reconcile_shopping(["Молоко"], now + 30)
        self.assertEqual(store.claim_alice_write(now + 30), ("хлеб", "Хлеб"))
        store.reconcile_shopping(["Молоко"], now + 31)
        store.reconcile_shopping(["Молоко"], now + 60)
        self.assertIsNone(store.claim_alice_write(now + 60))
        self.assertFalse(store.has_active_alice_writes(now + 60))
        status = store.sync_status(True)
        self.assertEqual(status["aliceMissingTitles"], ["Хлеб"])
        self.assertEqual(status["waitingForAlice"], 0)
        self.assertEqual(store.read()[0], ["Хлеб", "Молоко"])

    def test_alice_connect_failure_does_not_pause_other_writes(self):
        class ConnectFailure(Exception):
            pass

        store = self.server.store
        now = int(time.time())
        store.receive(["Хлеб", "Молоко"], [], now)
        dialog = AsyncMock()
        dialog._send.side_effect = [ConnectFailure, None]
        with patch("alice_import.fetch_list", side_effect=[[], ["Молоко"]]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100, (ConnectFailure,)))
        self.assertEqual(dialog._send.await_count, 2)
        self.assertTrue(store.has_active_alice_writes(now + 1))
        self.assertIsNone(store.claim_alice_write(now + 10))
        self.assertEqual(store.claim_alice_write(now + 20), ("хлеб", "Хлеб"))

    def test_alice_split_stays_local_and_unrelated_entries_are_imported(self):
        store = self.server.store
        store.receive(["Закуска к пиву"], [], int(time.time()))
        dialog = AsyncMock()
        split = ["закуска", "пиву", "яблоки"]
        with patch("alice_import.fetch_list", side_effect=[[], split]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
        dialog._send.assert_awaited_once_with("Добавь в список покупок Закуска к пиву", timeout=16)
        self.assertEqual([item["title"] for item in store.pending()], ["яблоки"])
        status = store.sync_status(True)
        self.assertEqual(status["aliceMissingTitles"], ["Закуска к пиву"])
        self.assertEqual(status["waitingForAlice"], 0)
        self.stop()
        self.start()
        store = self.server.store
        self.assertEqual(store.reconcile_shopping(split, int(time.time())), (0, 0))
        self.assertIsNone(store.claim_alice_write(int(time.time())))
        self.assertEqual(store.reconcile_shopping(split + ["закуска к пиву"], int(time.time())), (0, 0))
        self.assertEqual(store.sync_status(True)["aliceMissingTitles"], [])

    def test_old_exception_is_reconciled_using_an_alice_alias_without_restoring_deletions(self):
        store = self.server.store
        now = int(time.time()) - 4
        rules = store.shopping_rules().values.copy()
        rules["aliases"] += "\nЗакуска к пиву = Пивная закуска"
        store.update_shopping_rules(rules)
        store.receive(["Закуска к пиву", "Молоко"], [], now)
        store.reconcile_shopping(["Попкорн солёный", "Просекко", "Молоко"], now)
        with store.db() as db:
            db.execute("CREATE TABLE alice_local_only (title TEXT PRIMARY KEY)")
            db.execute("INSERT INTO alice_local_only VALUES ('Закуска к пиву')")
            db.execute("DELETE FROM alice_shopping_outbox")
        commands = store.pending()
        store.receive(["Закуска к пиву", "Молоко"], [item["id"] for item in commands], now + 1)
        self.stop()
        self.start()
        store = self.server.store
        dialog = AsyncMock()
        with patch("alice_import.fetch_list", side_effect=[["Молоко"], ["Молоко", "Пивная закуска"]]):
            asyncio.run(sync_once(dialog, store, self.server.mobile.classifier, 180, 100))
        dialog._send.assert_awaited_once_with("Добавь в список покупок пивная закуска", timeout=16)
        self.assertEqual(store.reconcile_shopping(["Молоко", "Пивная закуска"], now + 3), (0, 0))
        self.assertEqual(store.pending(), [])
        self.assertEqual(store.sync_status(True)["aliceDifferenceCount"], 0)

    def test_manual_sync_distinguishes_empty_queues_from_matching_lists(self):
        store = self.server.store
        now = int(time.time())
        store.receive(["Молоко", "Йогурт вишнёвый"], [], now)
        store.reconcile_shopping(["Молоко", "Йогурт вишневый", "Сыр"], now)
        command = store.pending()[0]
        store.receive(["Молоко", "Йогурт вишнёвый"], [command["id"]], now + 1)
        manual = self.server.manual_sync
        request = manual.request(None, True)
        manual.snapshot_received(True)
        manual.begin_alice(mac_timeout=0)
        store.reconcile_shopping(["Молоко", "Йогурт вишневый", "Сыр"], now + 2)
        manual.finish_alice(request["id"], failed=False)
        result = manual.request(request["id"], True)
        self.assertEqual(result["phase"], "differences")
        self.assertEqual(result["syncStatus"]["icloudMissingTitles"], ["Сыр"])
        self.assertEqual(result["syncStatus"]["waitingForICloud"], 0)

    def test_purchased_typo_is_removed_only_after_model_confirms_the_match(self):
        store = self.server.store
        classifier = self.server.mobile.classifier
        classifier.key = "fixture"
        bought = {"id": "a" * 64, "localID": "a" * 64, "title": "Попкорн соленный", "purchasedAt": 55}
        store.receive([], [], 50, ([], []))
        store.receive([], [], 60, ([], [bought]))
        dialog = AsyncMock()
        titles = ["попкорн соленый", "хлеб"]
        with patch.object(classifier, "judge_purchases", side_effect=URLError("offline")):
            asyncio.run(clear_bought_from_alice(dialog, store, titles, 180, 100, classifier=classifier))
        dialog._send.assert_not_awaited()
        self.assertEqual(len(store.pending_alice_purchases()), 1)
        with (patch.object(classifier, "judge_purchases", return_value=("same",)) as decision,
              patch("alice_import.fetch_list", return_value=["хлеб"])):
            remaining = asyncio.run(clear_bought_from_alice(dialog, store, titles, 180, 100, classifier=classifier))
        self.assertEqual(decision.call_args.args[-1], 0.98)
        self.assertEqual(remaining, ["хлеб"])
        dialog._send.assert_awaited_once_with("Удали из списка покупок попкорн соленый", timeout=16)
        self.assertEqual(store.pending_alice_purchases(), [])

    def test_shopping_normalization_keeps_amounts_and_dosages_distinct(self):
        self.assertEqual(literal_purchase_key("Молоко, 1,5 л"), literal_purchase_key("молоко 1500мл."))
        self.assertEqual(literal_purchase_key("Перец три штуки"), literal_purchase_key("перец 3 шт."))
        self.assertEqual(literal_purchase_key("Фарш 0,5 кг"), literal_purchase_key("фарш 500гр"))
        self.assertNotEqual(literal_purchase_key("Молоко 1 л"), literal_purchase_key("молоко 2 л"))
        self.assertNotEqual(literal_purchase_key("Творог 5%"), literal_purchase_key("творог 9 %"))

    def test_model_outage_defers_only_similar_purchases_and_recovers_after_restart(self):
        store = self.server.store
        classifier = self.server.mobile.classifier
        classifier.key = "fixture"
        now = int(time.time())
        store.receive(["Картофель"], [], now)
        self.assertEqual(store.reconcile_shopping([], now), (0, 1))
        dialog = AsyncMock()
        alice = ["картошка", "молоко"]
        with (patch("alice_import.fetch_list", return_value=alice),
              patch.object(classifier, "duplicate_plan", return_value=[]),
              patch.object(classifier, "judge_purchases", side_effect=URLError("offline"))):
            asyncio.run(sync_once(dialog, store, classifier, 180, 100))
        self.assertEqual(store.sync_status(True)["aliceComparisonCount"], 2)
        self.assertEqual([item["title"] for item in store.pending()], ["молоко"])
        self.assertIsNone(store.claim_alice_write(now))
        dialog._send.assert_not_awaited()

        self.stop()
        self.start()
        store, classifier = self.server.store, self.server.mobile.classifier
        classifier.key = "fixture"
        with (patch("alice_import.fetch_list", return_value=alice),
              patch.object(classifier, "duplicate_plan", return_value=[]),
              patch.object(classifier, "judge_purchases", return_value=("same",))):
            asyncio.run(sync_once(dialog, store, classifier, 180, 100))
        self.assertEqual(store.sync_status(True)["aliceComparisonCount"], 0)
        self.assertEqual(store.sync_status(True)["waitingForAlice"], 0)
        self.assertEqual([item["title"] for item in store.pending()], ["молоко"])
        dialog._send.assert_not_awaited()

    def test_comparison_holds_ambiguous_aliases_and_low_confidence(self):
        classifier = self.server.mobile.classifier
        classifier.key = "fixture"
        icloud = BUILTIN_RULES.index(["Картофель"])
        alice = BUILTIN_RULES.index(["Картошка", "Картофиль"])
        with patch.object(classifier, "judge_purchases", return_value=("same", "same")):
            comparison = compare_lists(classifier, alice, icloud, set(), set(), {})
        self.assertEqual(comparison.aliases, set())
        self.assertEqual(comparison.deferred_alice, alice.keys())
        self.assertEqual(comparison.deferred_icloud, icloud.keys())
        answer = {"answers": {"match": {"choice": "different", "probabilities": {"different": 0.66}}}}
        with patch.object(classifier, "openrouter", return_value=answer):
            verdict = classifier.judge_purchases((("Картофель", "Картошка"),), classifier.model_chain())
        self.assertEqual(verdict, ("uncertain",))

    def test_cpa_hub_uses_managed_auto_and_converts_value_questions(self):
        classifier = Classifier(self.server.store, "old-direct-token", "fixture/default",
                                cpa_url="https://gateway.example/v1", cpa_key="fixture-hub-token")
        self.addCleanup(classifier.close)
        self.assertEqual(classifier.model_chain(), ("auto",))
        self.assertTrue(classifier.settings({})[1]["managedByHub"])
        self.assertEqual(classifier.settings({"model": "fixture/other"})[0], 409)
        with patch("classification.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b'{"answers":{}}'
            classifier.openrouter("extractions", {"state": "Вода 2 л", "fields": {"x": {"type": "text"}}}, "auto")
            request = opener.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://gateway.example/v1/decisions")
        self.assertEqual(request.headers["Authorization"], "Bearer fixture-hub-token")
        self.assertEqual(json.loads(request.data), {"model": "auto", "state": "Вода 2 л",
                                                   "questions": {"x": {"type": "extract_text"}}})

    def test_cpa_text_fallback_accepts_only_literal_extraction(self):
        classifier = Classifier(self.server.store, "", "fixture/default",
                                cpa_url="https://gateway.example/v1", cpa_key="fixture-hub-token")
        self.addCleanup(classifier.close)
        capability = HTTPError("", 400, "capability not supported", None, None)
        extracted = {"quantity": {"value": "весом две пачки", "confidence": 0.99},
                     "note": {"value": "изобретённый текст", "confidence": 0.99}}
        completion = {"choices": [{"message": {"content": json.dumps(extracted)}}]}
        payload = {"state": "Печенье весом две пачки", "fields": {"quantity": {"type": "text"}, "note": {"type": "text"}}}
        with patch.object(classifier, "model_request", side_effect=[capability, completion]) as request:
            result = classifier.openrouter("extractions", payload, "auto")
        self.assertEqual(set(result["answers"]), {"quantity"})
        self.assertEqual(result["answers"]["quantity"]["span"], [8, len(payload["state"])])
        self.assertEqual([entry.args[0] for entry in request.call_args_list],
                         ["https://gateway.example/v1/decisions", "https://gateway.example/v1/chat/completions"])

    def test_decision_model_skips_high_confidence_alias_with_matching_amount(self):
        classifier = self.server.mobile.classifier
        classifier.key = "test-key"
        icloud = BUILTIN_RULES.index(["картофель", "молоко 2 л"])
        alice = BUILTIN_RULES.index(["картошка", "молоко 1 л"])
        self.server.store.receive(list(icloud.values()), [], 10)
        with patch.object(classifier, "openrouter", return_value={"answers": {"match": {
            "choice": "same", "probabilities": {"same": 0.97},
        }}}) as decide:
            aliases = compare_lists(classifier, alice, icloud, set(), set(), {}).aliases
            decide.assert_called_once()
            self.assertEqual(decide.call_args.args[-1], classifier.selected_model())
        self.assertEqual(aliases, {("картофель", "картошка")})
        self.assertEqual(self.server.store.reconcile_shopping(list(alice.values()), 10, aliases), (1, 1))
        self.assertEqual(self.server.store.claim_alice_write(10), ("молоко 2000 мл", "молоко 2 л"))
        self.assertEqual([item["title"] for item in self.server.store.pending()], ["молоко 1 л"])
        with patch.object(classifier, "openrouter", return_value={"answers": {"match": {
            "choice": "same", "probabilities": {"same": 0.89},
        }}}):
            self.assertFalse(classifier.same_purchase("огурец", "огурец свежий", classifier.selected_model()))

    def test_alice_native_list_rejects_unrecognized_and_partial_replies(self):
        self.assertEqual(parse_list("В списке покупок:\n1) хлеб\n2) молоко\n", 180, 100), ["хлеб", "молоко"])
        self.assertEqual(parse_list("Ваш список покупок пока пуст.", 180, 100), [])
        for reply in ("Окей, поехали.", "Пусто?", "2) хлеб", "1) молоко\n3) молоко", "1) " + "х" * 181):
            with self.subTest(reply=reply), self.assertRaises(UnrecognizedList):
                parse_list(reply, 180, 100)

    def test_deduplication_preserves_protected_icloud_items(self):
        payload = {"titles": ["Тёма", "Йогурт Тёма", "Молоко 1 л", "Молоко 2 л"],
                   "protected": [True, False, False, False]}
        endpoint = "sync/deduplicate"
        self.assertEqual(self.post(endpoint, payload, OWNER)[0], 401)
        self.assertEqual(self.post(endpoint, payload, BRIDGE), (200, {"duplicates": [{"keep": 0, "remove": 1}]}))
        self.assertEqual(self.post(endpoint, dict(payload, protected=[1, 0, 0, 0]), BRIDGE)[0], 400)
        payload["protected"][1] = True
        self.assertEqual(self.post(endpoint, payload, BRIDGE), (200, {"duplicates": []}))

    def test_duplicate_model_checks_whole_list_first_and_validates_the_pair(self):
        classifier = self.server.mobile.classifier
        classifier.key = "test-key"
        titles = ["Картошка", "Картофель", "Молоко 1 л", "Молоко 2 л"]
        no = {"answers": {"duplicates": {"choice": "no"}}}
        yes = {"answers": {"duplicates": {"choice": "yes"}}}
        def result(name, probability):
            return {"answers": {name: {"choice": "same", "probabilities": {"same": probability}}}}

        with patch.object(classifier, "openrouter", return_value=no) as router:
            self.assertEqual(classifier.duplicate_plan(titles, BUILTIN_RULES), [])
            self.assertEqual(classifier.duplicate_plan(titles, BUILTIN_RULES), [])
            router.assert_called_once()
            self.assertEqual(router.call_args.args[1]["state"]["покупки"], titles)
        for response, expected in ((result("pair_3_4", 0.999), []),
                                   (result("pair_1_2", 0.97), []),
                                   (result("pair_1_2", 0.99), [(1, 0)])):
            classifier.has_duplicates.cache_clear()
            classifier.locate_duplicate.cache_clear()
            with patch.object(classifier, "openrouter", side_effect=[yes, response]) as router:
                self.assertEqual(classifier.duplicate_plan(titles, BUILTIN_RULES), expected)
                self.assertEqual(router.call_count, 2)
                questions = router.call_args.args[1]["questions"]
                self.assertIn(BUILTIN_RULES.values["instructions"], questions["pair_1_2"]["instructions"])
                self.assertNotIn("pair_3_4", questions)

    def test_alice_duplicate_removal_restores_one_item_if_yandex_removes_both(self):
        store = self.server.store
        classifier = self.server.mobile.classifier
        dialog = AsyncMock()
        titles = ["хлеб", "хлеб", "сыр"]
        with patch("alice_import.fetch_list", side_effect=[titles, ["сыр"], ["сыр", "хлеб"]]):
            remaining = asyncio.run(clean_alice_duplicates(dialog, store, classifier, titles, 180, 100))
        self.assertEqual(remaining, ["сыр", "хлеб"])
        self.assertEqual(dialog._send.await_args_list, [call("Удали из списка покупок хлеб", timeout=16),
                                                       call("Добавь в список покупок хлеб", timeout=16)])
        self.assertIsNone(store.alice_duplicate_keeper())

    def test_alice_duplicate_cleanup_after_interruption_and_concurrent_edit(self):
        store = self.server.store
        classifier = self.server.mobile.classifier
        dialog = AsyncMock()
        titles = ["Тёма", "йогурт тема"]
        with patch("alice_import.fetch_list", return_value=["Тёма", "сыр"]):
            remaining = asyncio.run(clean_alice_duplicates(dialog, store, classifier, titles, 180, 100))
        self.assertEqual(remaining, ["Тёма", "сыр"])
        dialog._send.assert_not_awaited()
        store.begin_alice_deduplication("йогурт тема")
        self.stop()
        self.start()
        store = self.server.store
        with patch("alice_import.fetch_list", return_value=["сыр", "йогурт тема"]):
            remaining = asyncio.run(clean_alice_duplicates(dialog, store, classifier, ["сыр"], 180, 100))
        self.assertEqual(remaining, ["сыр", "йогурт тема"])
        dialog._send.assert_awaited_once_with("Добавь в список покупок йогурт тема", timeout=16)

    def test_shopping_rules_apply_to_classification_and_pairing_without_model(self):
        base = "mobile/v1/"
        endpoint = base + "shopping/rules"
        self.assertEqual(self.post(endpoint, {}, OWNER)[0], 401)
        _, issued = self.post(base + "pairing/issue", {}, BRIDGE)
        _, device = self.post(base + "pairing/redeem", {"code": issued["code"]})
        self.assertEqual(self.post(endpoint, {}, device["token"])[0], 401)
        _, default = self.post(endpoint, {}, BRIDGE)
        _, catalog = self.post(base + "groups", {}, BRIDGE)
        foam = "Пенка для умывания mixit"
        store = self.server.store
        store.receive(["йогурт тема"], [], 20)
        self.assertEqual(store.reconcile_shopping(["Тёма"], 20), (0, 0))
        self.assertEqual(BUILTIN_RULES.index(["Тёма", "йогурт Тёма"]), {"йогурт тема": "йогурт Тёма"})
        titles = {"titles": [foam, "Тёма"]}
        self.assertEqual([item["groupID"] for item in self.post(base + "classify", titles, BRIDGE)[1]["items"]],
                         ["household", "dairy"])
        updated = dict(default, aliases=default["aliases"] + "\nБатон = белый хлеб",
                       categories=default["categories"] + "\nБытовая химия и хозяйственные товары = бальзам для губ")
        self.assertEqual(self.post(endpoint, dict(updated, aliases="Молоко 1 л = молоко 2 л"), BRIDGE)[0], 400)
        self.assertEqual(self.post(endpoint, updated, BRIDGE), (200, updated))
        self.assertNotEqual(self.post(base + "groups", {}, BRIDGE)[1]["revision"], catalog["revision"])
        self.stop()
        self.start()
        self.assertEqual(self.post(endpoint, {}, BRIDGE), (200, updated))
        store = self.server.store
        store.receive(["Батон"], [], 25)
        self.assertEqual(store.reconcile_shopping(["белый хлеб"], 25), (0, 0))
        result = self.post(base + "classify", {"titles": ["Бальзам для губ"]}, BRIDGE)[1]
        self.assertEqual(result["items"][0]["groupID"], "household")

    def test_mobile_pairing_and_scope(self):
        v1 = "mobile/v1/"
        self.assertEqual(self.post(v1 + "pairing/issue", {}, OWNER)[0], 401)
        self.assertEqual(self.post(v1 + "groups", {}, BRIDGE)[0], 200)
        self.assertEqual(self.post(v1 + "groups", {}, OWNER)[0], 401)
        self.assertEqual(self.post(v1 + "logout", {}, BRIDGE)[0], 401)
        status, pairing = self.post(v1 + "pairing/issue", {}, BRIDGE)
        self.assertEqual(status, 200)
        self.assertRegex(pairing["code"], rf"^[{CODE_ALPHABET}]{{3}}-[{CODE_ALPHABET}]{{3}}$")
        status, session = self.post(v1 + "pairing/redeem", {"code": pairing["code"].replace("-", " ").lower()})
        self.assertEqual(status, 200)
        self.assertEqual(self.post(v1 + "pairing/redeem", {"code": pairing["code"]})[0], 401)
        token = session["token"]
        self.assertEqual(self.post("sync/pull", {}, token)[0], 401)
        self.assertEqual(self.post(v1 + "pairing/issue", {}, token)[0], 401)
        self.assertEqual(self.post(v1 + "groups", {}, token)[1]["groups"][0]["id"], "produce")
        status, result = self.post(v1 + "classify", {"titles": ["Молоко 2 бут", "Рис 1 уп", "Хлеб — без изюма"]}, token)
        self.assertEqual(status, 200)
        self.assertEqual([row["groupID"] for row in result["items"]], ["dairy", "pantry", "bakery"])
        self.assertEqual(result["items"][0]["quantity"], "2 бут")
        self.assertEqual(result["items"][2]["note"], "без изюма")
        self.assertEqual(self.post(v1 + "classify", {"titles": ["Молоко 2 бут", "Рис 1 уп", "Хлеб — без изюма"]}, BRIDGE),
                         (200, result))
        self.assertEqual(self.post(v1 + "classify", {"titles": ["x"] * 25}, token)[0], 400)
        self.stop()
        self.start()
        self.assertEqual(self.post(v1 + "groups", {}, token)[0], 200)
        self.assertEqual(self.post(v1 + "logout", {}, token)[0], 200)
        self.assertEqual(self.post(v1 + "groups", {}, token)[0], 401)

    def test_mobile_expiry_and_literal_title(self):
        mobile = self.server.mobile
        code = mobile.issue(0)["code"]
        self.assertIsNone(mobile.redeem(code, 600))
        self.assertEqual(decorated("Молоко 3,2%")["title"], "Молоко 3,2%")
        self.assertEqual(decorated("Сок 1,5 л — без сахара")["quantity"], "1,5 л")
        self.assertEqual(decorated("Сок 1,5 л — без сахара")["note"], "без сахара")
        self.assertEqual(decorated("Гель для посуды")["groupID"], "household")

    def test_classification_settings_owner_only_and_persistent(self):
        prefix = "mobile/v1/"
        route = prefix + "classification/settings"
        _, pairing = self.post(prefix + "pairing/issue", {}, BRIDGE)
        _, session = self.post(prefix + "pairing/redeem", {"code": pairing["code"]})
        self.assertEqual(self.post(route, {}, session["token"])[0], 401)
        model = "typesafe/jev-fixture"
        with patch("classification.Classifier.available_models", return_value={model: "Jev"}):
            status, initial = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertEqual(initial["model"], initial["defaultModel"])
            self.assertEqual(self.post(route, {"model": "invalid"}, BRIDGE)[0], 400)
            self.assertEqual(self.post(route, {"model": model}, BRIDGE)[1]["model"], model)
            self.stop()
            self.start()
            self.assertEqual(self.post(route, {}, BRIDGE)[1]["model"], model)
            self.assertEqual(self.post(route, {"model": None}, BRIDGE)[1]["model"], initial["defaultModel"])

    def test_classification_fallbacks_keep_order_and_change_revision(self):
        route = "mobile/v1/classification/settings"
        primary, first, second = "fixture/main", "fixture/first", "fixture/second"
        catalog = {model: model for model in (primary, first, second)}
        with patch("classification.Classifier.available_models", return_value=catalog):
            settings = {"model": primary, "fallbackModels": [second, first]}
            self.assertEqual(self.post(route, settings, BRIDGE)[1]["fallbackModels"], [second, first])
            self.assertEqual(self.post(route, dict(settings, fallbackModels=[first, first]), BRIDGE)[0], 400)
            self.assertEqual(self.post(route, dict(settings, fallbackModels=[primary]), BRIDGE)[0], 400)
            self.stop()
            self.start()
            self.assertEqual(self.post(route, {}, BRIDGE)[1]["fallbackModels"], [second, first])
            classifier = self.server.mobile.classifier
            classifier.key = "test"
            revision = classifier.revision_for(classifier.model_chain())
            self.assertEqual(self.post(route, {"fallbackModels": [first, second]}, BRIDGE)[0], 200)
            self.assertNotEqual(classifier.revision_for(classifier.model_chain()), revision)
            self.assertEqual(self.post(route, {"model": first}, BRIDGE)[1]["fallbackModels"], [second])

    def test_rate_limit_uses_next_model_and_auth_errors_stop_fallback(self):
        classifier = self.server.mobile.classifier
        models = ("fixture/main", "fixture/fallback")
        throttled = HTTPError("", 429, "rate limited", {"Retry-After": "120"}, None)
        ok = {"answers": {"match": {"choice": "same", "probabilities": {"same": 0.99}}}}
        with patch.object(classifier, "openrouter", side_effect=[throttled, ok, ok]) as request:
            self.assertTrue(classifier.same_purchase("яблоко", "яблоки", models))
            self.assertTrue(classifier.same_purchase("груша", "груши", models))
        self.assertEqual([call.args[-1] for call in request.call_args_list], [models[0], models[1], models[1]])
        denied = HTTPError("", 401, "unauthorized", None, None)
        with patch.object(classifier, "openrouter", side_effect=denied) as request:
            with self.assertRaises(HTTPError):
                classifier.same_purchase("банан", "бананы", ("fixture/other", models[1]))
        self.assertEqual(request.call_count, 1)

    def test_classification_catalog_uses_last_successful_fetch(self):
        route = "mobile/v1/classification/settings"
        model = "typesafe/jev-fixture"
        other = "liquid/fixture"
        remote_catalog = "classification.Classifier.available_models"
        with patch(remote_catalog, side_effect=URLError("offline")):
            status, initial = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertTrue(initial["catalogUnavailable"])
            self.assertEqual([item["id"] for item in initial["models"]], [initial["defaultModel"]])
        with patch(remote_catalog, return_value={model: "Jev", other: "Liquid"}):
            status, online = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertFalse(online["catalogUnavailable"])
        self.stop()
        self.start()
        with patch(remote_catalog, side_effect=URLError("offline")):
            status, offline = self.post(route, {"model": model}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertEqual(offline["model"], model)
            self.assertTrue(offline["catalogUnavailable"])
            self.assertEqual(offline["models"], online["models"])
        with patch(remote_catalog, return_value={}):
            status, empty = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertTrue(empty["catalogUnavailable"])
            self.assertEqual(empty["models"], online["models"])
        with patch(remote_catalog, return_value={model: "Updated Jev"}):
            status, fresh = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertFalse(fresh["catalogUnavailable"])
        with patch(remote_catalog, side_effect=URLError("offline")):
            status, cached = self.post(route, {}, BRIDGE)
            self.assertEqual(status, 200)
            self.assertEqual(cached["models"], fresh["models"])
            self.assertEqual({item["id"]: item["name"] for item in cached["models"]}[model], "Updated Jev")
            self.assertNotIn(other, {item["id"] for item in cached["models"]})

    def test_extraction_optional_for_decision_models(self):
        classifier = self.server.mobile.classifier
        decision = {"answers": {
            "group": {"choice": "dairy", "probabilities": {"dairy": 0.98}},
            "suffix": {"probabilities": {"name": 0.1, "quantity": 0.9}},
        }}
        not_supported = HTTPError("", 400, "unsupported model", None, None)
        with patch.object(classifier, "openrouter", side_effect=[decision, not_supported]) as router:
            result = classifier.infer(decorated("Творожки три пачки"), "typesafe/jev-fixture")
        self.assertEqual(result["groupID"], "dairy")
        self.assertNotIn("pending", result)
        self.assertEqual([call.args[-1] for call in router.call_args_list], ["typesafe/jev-fixture"] * 2)

    def test_colon_detail_and_title_commas(self):
        prefix = "mobile/v1/"
        _, issued = self.post(prefix + "pairing/issue", {}, BRIDGE)
        _, device = self.post(prefix + "pairing/redeem", {"code": issued["code"]})
        raw = "Вода, минеральная 1,5 л: без газа"
        batch = {"titles": [raw, "Сыр,гауда: нарезка, тонко", "Молоко 3,2%:"], "rightColumnDetail": True}
        status, result = self.post(prefix + "classify", batch, device["token"])
        self.assertEqual(status, 200)
        water, cheese, milk = result["items"]
        self.assertEqual((water["raw"], water["title"], water["quantity"], water["detail"], water["note"]),
                         (raw, "Вода минеральная", "1,5 л", "без газа", None))
        self.assertEqual((cheese["title"], cheese["detail"], cheese["groupID"]),
                         ("Сыр гауда", "нарезка, тонко", "dairy"))
        self.assertEqual((milk["title"], milk["detail"]), ("Молоко 3,2%", None))
        status, legacy = self.post(prefix + "classify", {"titles": [raw]}, device["token"])
        self.assertEqual(status, 200)
        self.assertEqual(legacy["items"][0]["note"], "без газа")

    def test_pairing_attempt_limit_survives_restart(self):
        route = "mobile/v1/pairing/"
        with patch("mobile.time.time", return_value=600):
            status, issued = self.post(route + "issue", {}, BRIDGE)
            self.assertEqual(status, 200)
            code = issued["code"]
            wrong = "AAA-AAA" if code != "AAA-AAA" else "BBB-BBB"
            for _ in range(MAX_FAILED_ATTEMPTS):
                self.assertEqual(self.post(route + "redeem", {"code": wrong})[0], 401)
            self.stop()
            self.start()
            self.assertEqual(self.post(route + "redeem", {"code": code})[0], 429)
        with patch("mobile.time.time", return_value=600 + ATTEMPT_WINDOW):
            self.assertEqual(self.post(route + "redeem", {"code": code})[0], 200)

    def test_model_uses_only_literal_suffix(self):
        item = decorated("Яблоки три коробочки")
        decision = {"answers": {
            "group": {"choice": "produce", "probabilities": {"produce": 0.98}},
            "suffix": {"probabilities": {"name": 0.1, "quantity": 0.9, "note": 0, "both": 0}},
        }}
        classifier = self.server.mobile.classifier
        quantity = {"confidence": 0.92, "span": [7, 20], "value": "три коробочки"}
        with patch.object(classifier, "openrouter", side_effect=[decision, {"answers": {"quantity": quantity}}]):
            result = classifier.infer(item)
        self.assertEqual(result["title"], "Яблоки")
        self.assertEqual(result["quantity"], "три коробочки")
        self.assertEqual(result["residualProbability"], 0.9)
        quantity["value"] = "3 коробочки"
        with patch.object(classifier, "openrouter", side_effect=[decision, {"answers": {"quantity": quantity}}]):
            result = classifier.infer(item)
        self.assertEqual(result["title"], item["raw"])
        self.assertIsNone(result["quantity"])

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
            ("добавь в список молоко", "молоко"),
            ("Добавь в список, Сыр Гауда", "Сыр Гауда"),
            ("добавь в список покупок: кефир, 2 бутылки", "кефир, 2 бутылки"),
            ("добавь в мой список — яблоки", "яблоки"),
            ("добавь в Купасок молоко", "молоко"),
            ("запиши в список покупок хлеб", "хлеб"),
            ("внеси Сыр Гауда в список покупок", "Сыр Гауда"),
        )
        for message, (phrase, title) in enumerate(purchases, start=1):
            with self.subTest(phrase=phrase):
                self.assertIn(f"Записала: {title}.", self.alice(phrase, message)["response"]["text"])
        for phrase in ("добавь", "добавь в список", "добавь в список покупок", "добавь в список:"):
            with self.subTest(phrase=phrase):
                self.assertIn("Назовите товар", self.alice(phrase, 10)["response"]["text"])
        commands = self.post("sync/pull", {}, BRIDGE)[1]["commands"]
        self.assertEqual([command["title"] for command in commands], [title for _, title in purchases])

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
