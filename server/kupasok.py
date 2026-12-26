import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo
import agent_tools
import alice_reminders
from classification import CATEGORY_IDS
import list_sync
from mobile import Mobile, PREFIX as MOBILE_PREFIX
from shopping_rules import BUILTIN_RULES, ShoppingRules, literal_purchase_key, split_fragments

LIST_COMMANDS = {
    "список", "список покупок", "мой список покупок",
    "что в списке", "что сейчас в списке", "что в списке покупок", "что сейчас в списке покупок",
    "что в моем списке", "что у меня в списке", "что у нас в списке", "какие покупки в списке",
    "покажи список", "покажи список покупок", "покажи мой список покупок", "покажи покупки",
    "прочитай список", "прочитай список покупок", "прочитай мой список покупок",
    "озвучь список", "озвучь список покупок", "огласи список",
    "что купить", "что нужно купить", "что надо купить", "что нам купить",
}
LIST_CONJUNCTION = re.compile(r"[, ]+и ")
DESTINATION = r"в (?:купасок|мой купасок|(?:мой )?список(?: покупок| купить)?)"
ADD_DESTINATION = re.compile(rf"^{DESTINATION}(?: *[,:–—-] *| |$)| {DESTINATION}$", re.IGNORECASE)
ADD = re.compile(
    r"(?:добавь(?:те)?|добавить|запиши(?:те)?|записать|внеси(?:те)?|внести)(?: (.+))?",
    re.IGNORECASE,
)
STATUS_COMMANDS = {
    "список актуален", "актуален ли список", "когда обновлялся список",
    "когда список обновлялся", "когда обновился список", "когда синхронизирован список",
    "когда была последняя синхронизация", "когда список синхронизировался",
    "когда синхронизировался список", "когда список обновился", "когда обновилась копия",
    "когда последний раз обновлялся список", "когда последнее обновление",
    "список свежий", "свежий ли список",
}
EXIT_COMMANDS = {
    "выход", "выйди", "выйти", "выйди из навыка", "выйти из навыка",
    "выйди из купаска", "выйти из купаска", "закрой навык", "закрыть навык",
    "все", "закончили", "все закончили", "все, закончили", "на этом все",
    "закончи", "закончить", "закончи разговор", "закончить разговор",
    "заверши навык", "завершить навык", "до свидания", "пока", "стоп", "хватит",
    "все спасибо", "все, спасибо",
}
WELCOME = "Вы в списке покупок"
HELP_COMMANDS = {
    "помощь", "справка", "помоги", "команды", "подскажи команды", "какие команды",
    "какие есть команды", "что ты умеешь", "что умеешь", "что можно сказать",
    "как пользоваться", "как пользоваться навыком", "как пользоваться купаском",
    "справка о навыке", "что ты можешь",
}
HELP = (
    "Скажите «Добавь молоко» или «Добавь в список молоко». "
    "Спросите «Что в списке?», чтобы услышать покупки, или «Список актуален?», "
    "чтобы узнать время обновления. Чтобы выйти, скажите «Всё»."
)
HELP_TOPICS = (
    (
        re.compile(r"как (?:в (?:купасок|список(?: покупок)?) )?(?:добавить|записать|внести)(?: .+)?"),
        "Скажите «Добавь молоко» или «Добавь в список молоко», подставив название покупки.",
    ),
    (
        re.compile(
            r"как (?:(?:посмотреть|услышать|прочитать) (?:мой )?список(?: покупок)?"
            r"|(?:узнать|посмотреть),? что (?:сейчас )?в списке(?: покупок)?)"
        ),
        "Спросите «Что в списке?». Я прочитаю покупки.",
    ),
    (
        re.compile(
            r"как (?:(?:проверить|узнать) (?:актуальность|свежесть) списка|узнать,? когда "
            r"(?:обновился список|список обновлялся|список синхронизировался|была последняя синхронизация))"
        ),
        "Спросите «Список актуален?». Я скажу, когда обновилась копия.",
    ),
    (
        re.compile(
            r"как (?:выйти(?: из (?:навыка|купаска|моего купаска))?"
            r"|(?:закрыть|завершить|закончить)(?: (?:навык|разговор|диалог|купасок))?)"
        ),
        "Чтобы закончить разговор, скажите «Всё» или «Закончили».",
    ),
)
FRESH_FOR = 15 * 60
LOCAL_TIME = ZoneInfo("Europe/Kaliningrad")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MAX_SNAPSHOT_ITEMS = 2000
MAX_BODY = 2 * 1024 * 1024
MAX_LIST_BODY = 12 * 1024 * 1024
MAX_ITEM = 180
USERINFO_URL = "https://login.yandex.ru/info?format=json"
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9._~+/-]+={0,2}")
PULL_LIMIT = 20
ALICE_IMPORT_PREFIX = "alice-shopping:"
SHOPPING_MAX_AGE = 90
ALICE_RETRY_DELAY = 15
ALICE_CONFIRM_DELAY = 30
ALICE_MAX_SENDS = 2
ALICE_ABSENCE_DELAY = 5
REMINDER_KEY = re.compile(r"[a-f0-9]{64}")


class InvalidRequest(Exception):
    pass


class Store:
    def __init__(self, path):
        self.path = path
        self.on_shopping_change = None
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS additions (
                    sequence INTEGER PRIMARY KEY,
                    request_key TEXT NOT NULL UNIQUE,
                    id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    applied_at INTEGER,
                    pulled_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS snapshot (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    items TEXT NOT NULL,
                    received_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alice_shopping_snapshot (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    titles TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alice_sync_status (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    read_at INTEGER,
                    compared_at INTEGER,
                    failed_at INTEGER,
                    verified_aliases TEXT
                );
                CREATE TABLE IF NOT EXISTS icloud_shopping_snapshot (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    titles TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alice_shopping_outbox (
                    purchase TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    attempted_at INTEGER,
                    before_titles TEXT,
                    needs_review INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_try_at INTEGER,
                    absent_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS alice_comparison_pending (
                    source TEXT NOT NULL CHECK (source IN ('alice', 'icloud')),
                    title TEXT NOT NULL,
                    PRIMARY KEY (source, title)
                );
                CREATE TABLE IF NOT EXISTS alice_shopping_removals (
                    id TEXT PRIMARY KEY,
                    original TEXT NOT NULL,
                    target TEXT NOT NULL UNIQUE,
                    retry_at INTEGER NOT NULL,
                    absent_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS shopping_rules (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    rules TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS alice_duplicate_recovery (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    keeper TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS purchase_history (
                    id TEXT PRIMARY KEY,
                    local_id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    purchased_at INTEGER NOT NULL,
                    alice_pending INTEGER NOT NULL CHECK (alice_pending IN (0, 1))
                );
                CREATE INDEX IF NOT EXISTS purchase_history_by_date ON purchase_history(purchased_at);
                CREATE TABLE IF NOT EXISTS purchase_settings (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    auto_clear INTEGER NOT NULL CHECK (auto_clear IN (0, 1)),
                    initialized_at INTEGER
                );
            """)
            list_sync.initialize(db)
            alice_reminders.initialize(db)
            db.execute("BEGIN IMMEDIATE")
            if "pulled_at" not in {column[1] for column in db.execute("PRAGMA table_info(additions)")}:
                db.execute("ALTER TABLE additions ADD COLUMN pulled_at INTEGER")
                db.execute("UPDATE additions SET pulled_at=unixepoch() WHERE applied_at IS NULL")
            outbox_columns = {column[1] for column in db.execute("PRAGMA table_info(alice_shopping_outbox)")}
            if "before_titles" not in outbox_columns:
                db.execute("ALTER TABLE alice_shopping_outbox ADD COLUMN before_titles TEXT")
            if "needs_review" not in outbox_columns:
                db.execute("ALTER TABLE alice_shopping_outbox ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0")
            for column, definition in (("attempts", "INTEGER NOT NULL DEFAULT 0"),
                                       ("next_try_at", "INTEGER"), ("absent_at", "INTEGER")):
                if column not in outbox_columns:
                    db.execute(f"ALTER TABLE alice_shopping_outbox ADD COLUMN {column} {definition}")
            if "verified_aliases" not in {column[1] for column in db.execute("PRAGMA table_info(alice_sync_status)")}:
                db.execute("ALTER TABLE alice_sync_status ADD COLUMN verified_aliases TEXT")
            rules = self.shopping_rules(db)
            self.rekey_alice_outbox(db, rules)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='alice_local_only' AND type='table'").fetchone():
                titles = db.execute("SELECT title FROM alice_local_only").fetchall()
                db.executemany("INSERT OR IGNORE INTO alice_shopping_outbox (purchase, title) VALUES (?, ?)",
                               ((rules.key(title), title) for title, in titles))
                db.execute("DROP TABLE alice_local_only")

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=0.8)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def enqueue(self, request_key, title):
        with self.db() as db:
            db.execute(
                """INSERT INTO additions (request_key, id, title) VALUES (?, ?, ?)
                   ON CONFLICT(request_key) DO NOTHING""",
                (request_key, str(uuid.uuid4()), title),
            )
            return db.execute(
                "SELECT title FROM additions WHERE request_key = ?", (request_key,)
            ).fetchone()[0]

    def pending(self, *, claim_at=None):
        with self.db() as db:
            if claim_at is not None:
                db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT id, title, request_key FROM additions WHERE applied_at IS NULL
                   ORDER BY sequence LIMIT ?""", (PULL_LIMIT,)
            )
            rows = rows.fetchall()
            if claim_at is not None:
                db.executemany("UPDATE additions SET pulled_at=? WHERE id=? AND pulled_at IS NULL",
                               ((claim_at, item_id) for item_id, _, _ in rows))
            commands = []
            for item_id, title, key in rows:
                command = {"id": item_id, "title": title}
                if key.startswith((ALICE_IMPORT_PREFIX, agent_tools.PREFIX)):
                    command["skipExisting"] = True
                commands.append(command)
            return commands

    def shopping_rules(self, db=None):
        if db is None:
            with self.db() as connection:
                return self.shopping_rules(connection)
        row = db.execute("SELECT rules FROM shopping_rules WHERE singleton = 1").fetchone()
        return ShoppingRules(json.loads(row[0])) if row else BUILTIN_RULES

    def alice_duplicate_keeper(self):
        with self.db() as db:
            row = db.execute("SELECT keeper FROM alice_duplicate_recovery").fetchone()
        return row[0] if row else None

    def begin_alice_deduplication(self, keeper):
        with self.db() as db:
            db.execute("INSERT INTO alice_duplicate_recovery VALUES (1, ?)", (keeper,))

    def finish_alice_deduplication(self):
        with self.db() as db:
            db.execute("DELETE FROM alice_duplicate_recovery WHERE singleton = 1")

    def update_shopping_rules(self, payload):
        if not payload:
            return self.shopping_rules().values
        rules = ShoppingRules(payload)
        if any(category not in CATEGORY_IDS for category, _ in rules.categories):
            raise InvalidRequest("Unknown shopping category")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.shopping_rules(db)
            db.execute("INSERT INTO shopping_rules VALUES (1, ?) "
                       "ON CONFLICT(singleton) DO UPDATE SET rules = excluded.rules", (rules.serialized,))
            self.rekey_alice_outbox(db, rules)
            failed = db.execute("SELECT title FROM alice_shopping_outbox WHERE needs_review=1").fetchall()
            db.executemany("""UPDATE alice_shopping_outbox SET needs_review=0, attempts=0,
                              attempted_at=NULL, before_titles=NULL, absent_at=NULL, next_try_at=NULL WHERE title=?""",
                           ((title,) for title, in failed if previous.alice_add_title(title) != rules.alice_add_title(title)))
        if self.on_shopping_change:
            self.on_shopping_change()
        return rules.values

    @staticmethod
    def rekey_alice_outbox(db, rules):
        columns = "purchase, title, attempted_at, before_titles, needs_review, attempts, next_try_at, absent_at"
        rows = db.execute(f"SELECT {columns} FROM alice_shopping_outbox "
                          "ORDER BY needs_review DESC, attempted_at IS NULL, attempts DESC, rowid").fetchall()
        if any(rules.key(row[1]) != row[0] for row in rows):
            db.execute("DELETE FROM alice_shopping_outbox")
            db.executemany(f"INSERT OR IGNORE INTO alice_shopping_outbox ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           ((rules.key(row[1]), *row[1:]) for row in rows))

    def shopping_state(self, db, now):
        source = db.execute("SELECT items, received_at FROM snapshot WHERE singleton = 1").fetchone()
        if not source or not 0 <= now - source[1] <= SHOPPING_MAX_AGE:
            return None
        rules = self.shopping_rules(db)
        raw_icloud = json.loads(source[0])
        icloud = rules.index(raw_icloud)
        last_icloud = db.execute("SELECT titles FROM icloud_shopping_snapshot").fetchone()
        last_alice = db.execute("SELECT titles FROM alice_shopping_snapshot").fetchone() if last_icloud else None
        outbox = dict(db.execute("SELECT purchase, title FROM alice_shopping_outbox"))
        pending = {"icloud": set(), "alice": set()}
        for system, title in db.execute("SELECT source, title FROM alice_comparison_pending"):
            pending[system].add(rules.key(title))
        seen_icloud = set(rules.index(json.loads(last_icloud[0]))) if last_icloud else set()
        seen_alice = set(rules.index(json.loads(last_alice[0]))) if last_alice else set()
        return (icloud, seen_icloud - pending["icloud"], seen_alice - pending["alice"], outbox, rules, raw_icloud)

    def shopping_comparison(self, now):
        with self.db() as db:
            db.execute("BEGIN")
            return self.shopping_state(db, now)

    def should_confirm_alice_removals(self, titles, now):
        with self.db() as db:
            db.execute("BEGIN")
            state = self.shopping_state(db, now)
            return bool(state and alice_reminders.needs_confirmation(db, titles, state[4]))

    def observe_alice_removals(self, titles, now, corroborated):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.shopping_state(db, now)
            if state:
                alice_reminders.observe(db, titles, state[4], now, corroborated)

    def claim_icloud_removals(self, now):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.shopping_state(db, now)
            return alice_reminders.claim(db, now, state[4], PULL_LIMIT) if state else []

    def record_alice_poll(self, now, *, failed=False):
        try:
            with self.db() as db:
                if failed:
                    db.execute("INSERT INTO alice_sync_status (singleton, failed_at) VALUES (1, ?) "
                               "ON CONFLICT(singleton) DO UPDATE SET failed_at = excluded.failed_at", (now,))
                else:
                    db.execute("INSERT INTO alice_sync_status (singleton, read_at) VALUES (1, ?) "
                               "ON CONFLICT(singleton) DO UPDATE SET read_at = excluded.read_at, failed_at = NULL", (now,))
        except sqlite3.Error:
            logging.warning("Could not save Alice poll status")

    @staticmethod
    def verified_alice_aliases(db, rules):
        row = db.execute("SELECT verified_aliases FROM alice_sync_status WHERE singleton=1").fetchone()
        revision, aliases = json.loads(row[0]) if row and row[0] else (None, [])
        return {tuple(pair) for pair in aliases} if rules.revision == revision else set()

    def enqueue_alice_removals(self, db, removed, items, now):
        if not removed:
            return False
        snapshot = db.execute("SELECT titles FROM alice_shopping_snapshot").fetchone()
        if not snapshot:
            return False
        rules = self.shopping_rules(db)
        active = rules.index(items)
        aliases = dict(self.verified_alice_aliases(db, rules))
        targets = [(rules.key(target), target) for target in json.loads(snapshot[0])]
        queued = db.total_changes
        for original in removed:
            key = rules.key(original)
            if key in active:
                continue
            linked = {key, aliases.get(key)}
            db.executemany("""INSERT OR IGNORE INTO alice_shopping_removals (id, original, target, retry_at)
                              VALUES (?, ?, ?, ?)""",
                           ((str(uuid.uuid4()), original, target, now) for target_key, target in targets
                            if target_key in linked and target_key not in active))
        return db.total_changes > queued

    def pending_alice_removals(self, now):
        with self.db() as db:
            return db.execute("""SELECT id, target FROM alice_shopping_removals
                                 WHERE retry_at <= ? ORDER BY retry_at, id LIMIT 5""", (now,)).fetchall()

    def claim_alice_removal(self, job_id, now, revision, delay):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.shopping_state(db, now)
            if not state or state[4].revision != revision:
                return False
            row = db.execute("""SELECT original, target FROM alice_shopping_removals
                                WHERE id=? AND retry_at<=?""", (job_id, now)).fetchone()
            if not row or any(state[4].key(title) in state[0] for title in row):
                return False
            db.execute("UPDATE alice_shopping_removals SET retry_at=? WHERE id=?", (now + delay, job_id))
            return True

    def finish_alice_removal(self, job_id):
        with self.db() as db:
            db.execute("DELETE FROM alice_shopping_removals WHERE id=?", (job_id,))

    def sync_status(self, alice_enabled):
        with self.db() as db:
            db.execute("BEGIN")
            snapshot = db.execute("SELECT received_at, items FROM snapshot WHERE singleton = 1").fetchone()
            baseline = db.execute("SELECT titles FROM icloud_shopping_snapshot WHERE singleton = 1").fetchone()
            read_at, compared_at, failed_at = db.execute(
                "SELECT read_at, compared_at, failed_at FROM alice_sync_status WHERE singleton = 1"
            ).fetchone() or (None, None, None)
            to_icloud = db.execute("SELECT count(*) FROM additions WHERE applied_at IS NULL").fetchone()[0]
            to_icloud += alice_reminders.queued_count(db)
            to_alice = db.execute("SELECT (SELECT count(*) FROM alice_shopping_outbox WHERE needs_review=0) + "
                                  "(SELECT count(*) FROM alice_shopping_removals) + "
                                  "(SELECT count(*) FROM purchase_history WHERE alice_pending = 1)").fetchone()[0]
            alice = db.execute("SELECT titles FROM alice_shopping_snapshot").fetchone()
            rules = self.shopping_rules(db)
            only_icloud, only_alice = [], []
            if snapshot and alice:
                icloud, present = rules.index(json.loads(snapshot[1])), rules.index(json.loads(alice[0]))
                unmatched_icloud, unmatched_alice = icloud.keys() - present.keys(), present.keys() - icloud.keys()
                for left, right in self.verified_alice_aliases(db, rules):
                    if left in unmatched_icloud and right in unmatched_alice:
                        unmatched_icloud.remove(left)
                        unmatched_alice.remove(right)
                only_icloud = [icloud[key] for key in sorted(unmatched_icloud)]
                only_alice = [present[key] for key in sorted(unmatched_alice)]
            comparing = db.execute("SELECT count(*) FROM alice_comparison_pending").fetchone()[0]
            verifying_removal = alice_reminders.has_pending(db) and not alice_reminders.queued_count(db)
        return {"icloudAt": snapshot[0] if snapshot else None, "aliceEnabled": alice_enabled,
                "aliceReadAt": read_at, "aliceComparedAt": compared_at, "aliceFailedAt": failed_at,
                "waitingForICloud": to_icloud, "waitingForAlice": to_alice,
                "aliceDifferenceCount": len(only_icloud) + len(only_alice),
                "aliceMissingTitles": only_icloud[:5], "icloudMissingTitles": only_alice[:5],
                "aliceComparisonCount": comparing,
                "needsAliceComparison": (comparing > 0 or verifying_removal or not snapshot or not baseline or
                                         set(json.loads(snapshot[1])) != set(json.loads(baseline[0])))}

    def reconcile_shopping(self, titles, now, aliases=(), expected_icloud=None, expected_rules=None, *,
                           deferred_alice=(), deferred_icloud=()):
        equivalent = {}

        def contains(key, items, blocked=()):
            return key in items or any(alias in items and alias not in blocked for alias in equivalent.get(key, ()))

        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.shopping_state(db, now)
            if not state or (expected_icloud is not None and state[0] != expected_icloud):
                return None
            icloud, seen_icloud, seen_alice, outbox, rules, raw_icloud = state
            if expected_rules is not None and rules.revision != expected_rules:
                return None
            alice = rules.index(titles)
            alice_literal = {literal_purchase_key(title) for title in titles}
            held = set()
            for job_id, original, target, absent_at in db.execute(
                "SELECT id, original, target, absent_at FROM alice_shopping_removals"
            ).fetchall():
                key = rules.key(target)
                active_again = rules.key(original) in icloud or key in icloud
                present = literal_purchase_key(target) in alice_literal
                confirmed_absent = not present and absent_at is not None and now - absent_at >= ALICE_ABSENCE_DELAY
                if active_again or confirmed_absent:
                    db.execute("DELETE FROM alice_shopping_removals WHERE id=?", (job_id,))
                    continue
                held.add(key)
                if present and absent_at is not None:
                    db.execute("UPDATE alice_shopping_removals SET absent_at=NULL WHERE id=?", (job_id,))
                elif not present and absent_at is None:
                    db.execute("UPDATE alice_shopping_removals SET absent_at=? WHERE id=?", (now, job_id))
            icloud_only, alice_only = icloud.keys() - alice.keys(), alice.keys() - icloud.keys()
            verified = set()
            previous_aliases = self.verified_alice_aliases(db, rules)
            for left, right in sorted(previous_aliases) + sorted(aliases):
                if left in icloud_only and right in alice_only:
                    verified.add((left, right))
                    equivalent[left] = {right}
                    equivalent[right] = {left}
                    icloud_only.remove(left)
                    alice_only.remove(right)
            review_keys = {key for key, in db.execute("SELECT purchase FROM alice_shopping_outbox WHERE needs_review=1")}
            observed = Counter(rules.key(title) for title in titles)
            checks = db.execute("""SELECT purchase, title, before_titles, attempted_at, attempts, absent_at
                                   FROM alice_shopping_outbox WHERE attempted_at IS NOT NULL AND needs_review=0""").fetchall()
            for key, title, before, sent_at, attempts, absent_at in checks:
                if key not in icloud or key in alice:
                    continue
                before_counts = Counter(rules.key(item) for item in json.loads(before)) if before is not None else Counter()
                added = observed - before_counts
                fragments = (split_fragments(title, (alice[item] for item in added if item in alice), rules)
                             if before is not None else set())
                if not fragments and contains(key, alice):
                    continue
                # A second copy or an unfamiliar new title could be the write under a different name.
                unknown_addition = any(item not in icloud or before_counts[item] or count > 1
                                       for item, count in added.items())
                ambiguous = unknown_addition or key in deferred_icloud
                if (fragments or before is None or attempts == 0
                        or (ambiguous and now - sent_at >= ALICE_CONFIRM_DELAY)):
                    held.update(fragments)
                    review_keys.add(key)
                    db.execute("UPDATE alice_shopping_outbox SET needs_review=1 WHERE purchase=?", (key,))
                elif ambiguous:
                    db.execute("UPDATE alice_shopping_outbox SET absent_at=NULL WHERE purchase=?", (key,))
                elif absent_at is None:
                    db.execute("UPDATE alice_shopping_outbox SET absent_at=? WHERE purchase=?", (now, key))
                elif now - sent_at >= ALICE_CONFIRM_DELAY and now - absent_at >= ALICE_RETRY_DELAY:
                    if attempts >= ALICE_MAX_SENDS:
                        review_keys.add(key)
                        db.execute("UPDATE alice_shopping_outbox SET needs_review=1 WHERE purchase=?", (key,))
                    else:
                        db.execute("""UPDATE alice_shopping_outbox
                                      SET attempted_at=NULL, before_titles=NULL, absent_at=NULL, next_try_at=NULL
                                      WHERE purchase=?""", (key,))
            delayed_alice = (set(deferred_alice) & alice.keys()) - icloud.keys() - held
            delayed_icloud = (set(deferred_icloud) & icloud.keys()) - alice.keys() - review_keys
            db.execute("DELETE FROM alice_comparison_pending")
            db.executemany("INSERT INTO alice_comparison_pending VALUES (?, ?)",
                           [("alice", alice[key]) for key in delayed_alice] +
                           [("icloud", icloud[key]) for key in delayed_icloud])
            unclaimed = db.execute("""SELECT id, title FROM additions WHERE applied_at IS NULL AND pulled_at IS NULL
                                       AND request_key GLOB ?""", (ALICE_IMPORT_PREFIX + "*",)).fetchall()
            db.executemany("DELETE FROM additions WHERE id=?",
                           ((item_id,) for item_id, title in unclaimed
                            if rules.key(title) not in alice or rules.key(title) in held))
            waiting = {rules.key(row[0]) for row in db.execute(
                "SELECT title FROM additions WHERE applied_at IS NULL"
            )}
            to_icloud = 0
            to_alice = 0
            for key, title in alice.items():
                if (key in held or key in delayed_alice or key in seen_alice
                        or contains(key, icloud) or contains(key, outbox) or key in waiting):
                    continue
                item_id = str(uuid.uuid4())
                db.execute("INSERT INTO additions (request_key, id, title) VALUES (?, ?, ?)",
                           (ALICE_IMPORT_PREFIX + item_id, item_id, title))
                to_icloud += 1
            for key in outbox:
                if key not in icloud or key in alice or (key not in review_keys and contains(key, alice, held)):
                    db.execute("DELETE FROM alice_shopping_outbox WHERE purchase = ?", (key,))
            for key, title in icloud.items():
                if key in delayed_icloud or key in seen_icloud or key in outbox or contains(key, alice):
                    continue
                db.execute("INSERT INTO alice_shopping_outbox (purchase, title) VALUES (?, ?)", (key, title))
                to_alice += 1
            db.execute("INSERT INTO alice_shopping_snapshot VALUES (1, ?) "
                       "ON CONFLICT(singleton) DO UPDATE SET titles = excluded.titles",
                       (json.dumps(titles),))
            db.execute("INSERT INTO icloud_shopping_snapshot VALUES (1, ?) "
                       "ON CONFLICT(singleton) DO UPDATE SET titles = excluded.titles",
                       (json.dumps(raw_icloud),))
            # Keep the last verified spelling while one side confirms an observed removal.
            verified.update((left, right) for left, right in previous_aliases
                            if (left in icloud_only) != (right in alice_only)
                            and left not in alice and right not in icloud
                            and left not in equivalent and right not in equivalent)
            verified = sorted((left, right) for left, right in verified if right not in held and left not in review_keys)
            db.execute("""INSERT INTO alice_sync_status (singleton, compared_at, verified_aliases) VALUES (1, ?, ?)
                          ON CONFLICT(singleton) DO UPDATE SET compared_at=excluded.compared_at,
                          verified_aliases=excluded.verified_aliases""", (now, json.dumps([rules.revision, verified])))
            alice_reminders.bind(db, titles, rules)
            return to_icloud, to_alice

    def claim_alice_write(self, now):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.shopping_state(db, now)
            if not state:
                return None
            rules = state[4]
            held = {rules.key(title) for title, in db.execute(
                "SELECT title FROM alice_comparison_pending WHERE source='icloud'")}
            for key, title in db.execute("""SELECT purchase, title FROM alice_shopping_outbox
                                           WHERE attempted_at IS NULL AND needs_review=0 AND coalesce(next_try_at, 0)<=?
                                           ORDER BY rowid""", (now,)):
                if key in state[0] and key not in held:
                    db.execute("""UPDATE alice_shopping_outbox SET attempted_at=?, attempts=attempts+1, before_titles=(
                                  SELECT titles FROM alice_shopping_snapshot WHERE singleton=1)
                                  WHERE purchase=?""", (now, key))
                    return key, title
            return None

    def retry_alice_write(self, title, sent_at, now):
        with self.db() as db:
            db.execute("""UPDATE alice_shopping_outbox SET attempted_at=NULL, before_titles=NULL, absent_at=NULL,
                          attempts=attempts-1, next_try_at=? WHERE title=? AND attempted_at=?""",
                       (now + ALICE_RETRY_DELAY, title, sent_at))

    def has_active_alice_writes(self, now):
        with self.db() as db:
            db.execute("BEGIN")
            state = self.shopping_state(db, now)
            if not state:
                return False
            if alice_reminders.has_pending(db):
                return True
            if db.execute("""SELECT 1 FROM alice_shopping_removals
                             WHERE absent_at IS NOT NULL OR retry_at<=? LIMIT 1""",
                          (now + ALICE_RETRY_DELAY,)).fetchone():
                return True
            held = {state[4].key(title) for title, in db.execute(
                "SELECT title FROM alice_comparison_pending WHERE source='icloud'")}
            return any(key in state[0] and (attempted_at is not None or key not in held)
                       for key, attempted_at in db.execute(
                           "SELECT purchase, attempted_at FROM alice_shopping_outbox WHERE needs_review=0"))

    def read(self):
        with self.db() as db:
            db.execute("BEGIN")
            snapshot = db.execute("SELECT items, received_at FROM snapshot").fetchone()
            waiting = db.execute(
                "SELECT count(*) FROM additions WHERE applied_at IS NULL"
            ).fetchone()[0]
        return (json.loads(snapshot[0]), snapshot[1], waiting) if snapshot else ([], None, waiting)

    @staticmethod
    def automatic_clear(db):
        row = db.execute("SELECT auto_clear FROM purchase_settings WHERE singleton = 1").fetchone()
        return bool(row and row[0])

    def set_purchase_settings(self, payload):
        with self.db() as db:
            if payload:
                if set(payload) != {"autoClear"} or type(payload["autoClear"]) is not bool:
                    raise InvalidRequest("Invalid purchase settings")
                db.execute("INSERT INTO purchase_settings (singleton, auto_clear) VALUES (1, ?) "
                           "ON CONFLICT(singleton) DO UPDATE SET auto_clear = excluded.auto_clear",
                           (payload["autoClear"],))
            return {"autoClear": self.automatic_clear(db)}

    def pending_alice_purchases(self):
        with self.db() as db:
            return db.execute("SELECT id, title, purchased_at FROM purchase_history WHERE alice_pending = 1 "
                              "ORDER BY purchased_at").fetchall()

    def finish_alice_purchase(self, item_id, purchased_at):
        with self.db() as db:
            db.execute("UPDATE purchase_history SET alice_pending = 0 WHERE id = ? AND purchased_at = ?",
                       (item_id, purchased_at))

    @staticmethod
    def clear_before(now):
        return int(datetime.fromtimestamp(now, LOCAL_TIME).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

    @staticmethod
    def open_list_titles(db):
        return [row[0] for row in db.execute(
            "SELECT title FROM reminder_list WHERE removed = 0 AND purchased_at IS NULL ORDER BY created_at, id"
        )]

    def mobile_list(self, payload, source, now):
        if payload:
            update = list_sync.parse_snapshot(payload, now, 2 * MAX_SNAPSHOT_ITEMS, MAX_ITEM)
            return self.receive([], [], now, list_update=update, source=source)
        with self.db() as db:
            cutoff = self.clear_before(now) if self.automatic_clear(db) else 0
            return {"items": [{"id": key, "title": title, "purchasedAt": bought} for key, title, bought in db.execute(
                "SELECT id, title, purchased_at FROM reminder_list WHERE removed = 0 "
                "AND (purchased_at IS NULL OR purchased_at >= ?) ORDER BY created_at, id", (cutoff,)
            )]}

    def receive(self, items, applied, now, purchases=None, *, list_update=None, source="mac",
                applied_removals=(), skipped_removals=()):
        changed = False
        removal_queued = False
        reappeared = []
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            superseded = list_update is None and db.execute("SELECT 1 FROM reminder_clients LIMIT 1").fetchone()
            if list_update is not None:
                opened, completed, removed = list_sync.merge(db, source, list_update)
                purchases = opened, completed
                captured, snapshot, _ = list_update
                if applied_removals or skipped_removals:
                    latest = db.execute("SELECT captured_at FROM reminder_clients WHERE source=?", (source,)).fetchone()
                    if latest and latest[0] == captured:
                        reappeared = alice_reminders.acknowledge(db, applied_removals, skipped_removals, snapshot, captured)
                items = self.open_list_titles(db)
                removal_queued = self.enqueue_alice_removals(db, removed, items, now)
            elif superseded:
                items = self.open_list_titles(db)
                purchases = None
            imported = set()
            for item_id in applied:
                row = db.execute(
                    """UPDATE additions SET applied_at = coalesce(applied_at, ?)
                       WHERE id = ? RETURNING request_key, title""", (now, item_id)
                ).fetchone()
                if not row:
                    raise InvalidRequest("Unknown command")
                if row[0].startswith(ALICE_IMPORT_PREFIX):
                    imported.add(row[1])
            if imported:
                baseline = db.execute("SELECT titles FROM icloud_shopping_snapshot").fetchone()
                if baseline:
                    rules = self.shopping_rules(db)
                    confirmed = rules.index(imported).keys() & rules.index(items).keys()
                    known = set(json.loads(baseline[0])) | {item for item in items if rules.key(item) in confirmed}
                    db.execute("UPDATE icloud_shopping_snapshot SET titles = ?", (json.dumps(sorted(known)),))
            if reappeared:
                before = db.execute("SELECT titles FROM alice_shopping_snapshot").fetchone()
                if before:
                    rules = self.shopping_rules(db)
                    reopen = rules.index(reappeared)
                    db.execute("UPDATE alice_shopping_snapshot SET titles=?",
                               (json.dumps([title for title in json.loads(before[0]) if rules.key(title) not in reopen]),))
            if not superseded:
                previous = db.execute("SELECT items, received_at FROM snapshot WHERE singleton=1").fetchone()
                changed = (previous is None or now - previous[1] > SHOPPING_MAX_AGE
                           or Counter(json.loads(previous[0])) != Counter(items))
                db.execute(
                    """INSERT INTO snapshot VALUES (1, ?, ?)
                       ON CONFLICT(singleton) DO UPDATE SET
                       items=excluded.items, received_at=excluded.received_at""",
                    (json.dumps(items), now),
                )
            clear_before = None
            if purchases is not None:
                opened, completed = purchases
                db.execute("INSERT OR IGNORE INTO purchase_settings (singleton, auto_clear) VALUES (1, 0)")
                initialized_at, auto_clear = db.execute(
                    "SELECT initialized_at, auto_clear FROM purchase_settings WHERE singleton = 1"
                ).fetchone()
                db.executemany("DELETE FROM purchase_history WHERE id = ? OR local_id = ?",
                               ((key, key) for key in opened))
                for item in completed:
                    earlier = db.execute("SELECT purchased_at, alice_pending FROM purchase_history "
                                         "WHERE id = ? OR local_id = ?", (item["id"], item["localID"])).fetchone()
                    same_purchase = earlier and earlier[0] == item["purchasedAt"]
                    pending = earlier[1] if same_purchase else bool(
                        initialized_at is not None and item["purchasedAt"] >= initialized_at
                    )
                    db.execute("DELETE FROM purchase_history WHERE local_id = ? AND id <> ?",
                               (item["localID"], item["id"]))
                    db.execute("""INSERT INTO purchase_history VALUES (?, ?, ?, ?, ?)
                               ON CONFLICT(id) DO UPDATE SET local_id = excluded.local_id,
                               title = excluded.title, purchased_at = excluded.purchased_at, alice_pending = excluded.alice_pending""",
                               (item["id"], item["localID"], item["title"], item["purchasedAt"], pending))
                if initialized_at is None:
                    db.execute("UPDATE purchase_settings SET initialized_at = ? WHERE singleton = 1", (now,))
                if auto_clear:
                    clear_before = self.clear_before(now)
            result = ({"ok": True, "purchasesSaved": True, "clearBefore": clear_before,
                       "recorded": list_sync.recorded(db, list_update[1])} if list_update is not None else clear_before)
        if (changed or removal_queued or reappeared) and self.on_shopping_change:
            self.on_shopping_change()
        return result


def purchase_snapshot(payload):
    if not isinstance(payload, dict):
        raise InvalidRequest("Invalid purchase snapshot")
    opened, completed = payload.get("openIDs"), payload.get("completed")
    if (not isinstance(opened, list) or len(opened) > 2 * MAX_SNAPSHOT_ITEMS
            or not all(isinstance(key, str) and REMINDER_KEY.fullmatch(key) for key in opened)
            or not isinstance(completed, list) or len(completed) > MAX_SNAPSHOT_ITEMS):
        raise InvalidRequest("Invalid purchase snapshot")
    seen = set(opened)
    for row in completed:
        if (not isinstance(row, dict)
                or not all(isinstance(row.get(field), str) and REMINDER_KEY.fullmatch(row[field])
                           for field in ("id", "localID"))
                or not isinstance(row.get("title"), str) or not row["title"].strip() or len(row["title"]) > MAX_ITEM
                or type(row.get("purchasedAt")) is not int or not 0 < row["purchasedAt"] <= 253402300799):
            raise InvalidRequest("Invalid completed purchase")
        ids = {row["id"], row["localID"]}
        if seen & ids:
            raise InvalidRequest("Conflicting purchase states")
        seen.update(ids)
    return sorted(set(opened)), completed


def date_spoken(stamp, now):
    moment = datetime.fromtimestamp(stamp, LOCAL_TIME)
    today = datetime.fromtimestamp(now, LOCAL_TIME).date()
    day = moment.date()
    if day == today:
        label = "сегодня"
    elif day == today - timedelta(days=1):
        label = "вчера"
    else:
        label = f"{day.day} {MONTHS[day.month - 1]}"
        if day.year != today.year:
            label += f" {day.year} года"
    return f"{label} в {moment:%H:%M} по Калининграду"


def status_text(stamp, now):
    if stamp is None:
        return "Сервер ещё не получил список с Mac."
    freshness = (
        "Копия обновлялась недавно." if 0 <= now - stamp <= FRESH_FOR
        else "Список мог устареть."
    )
    return f"{freshness} Последнее обновление {date_spoken(stamp, now)}."


def join_items(items):
    displayed = ", ".join(items[:12])
    if len(displayed) > 560:
        displayed = displayed[:557].rsplit(" ", 1)[0] + "…"
    if len(items) > 12:
        displayed += f". Всего позиций {len(items)}"
    return displayed


def reply(message, end=False):
    return {"version": "1.0", "response": {"text": message, "end_session": end}}


def handle_command(payload, store, now):
    request = payload["request"]
    command = " ".join(request.get("command", "").split()).rstrip(" .!?")
    normalized = command.casefold().replace("ё", "е")
    normalized = normalized.removeprefix("пожалуйста, ").removeprefix("пожалуйста ")
    normalized = normalized.removesuffix(" пожалуйста").rstrip(" ,")
    if not normalized:
        return reply(WELCOME)
    if normalized in EXIT_COMMANDS:
        return reply("До свидания!", end=True)
    if normalized in HELP_COMMANDS:
        return reply(HELP)
    for pattern, guidance in HELP_TOPICS:
        if pattern.fullmatch(normalized):
            return reply(guidance)
    list_command = LIST_CONJUNCTION.split(normalized, maxsplit=1)[0].rstrip(" ,.!?")
    if list_command in LIST_COMMANDS or normalized in STATUS_COMMANDS:
        items, received_at, waiting = store.read()
        status = status_text(received_at, now)
        if normalized in STATUS_COMMANDS:
            return reply(status)
        if received_at is None:
            return reply(status + (" Есть покупки в очереди." if waiting else ""))
        content = f"В списке «Купить»: {join_items(items)}." if items else "Список «Купить» пуст."
        queue = " Есть покупки в очереди." if waiting else ""
        return reply(f"{content} {status}{queue}")
    if match := ADD.fullmatch(command):
        title = ADD_DESTINATION.sub("", match[1] or "").strip()
        if not title or len(title) > MAX_ITEM:
            return reply("Назовите товар, например «добавь молоко».")
        session = payload.get("session") or {}
        session_id, message_id = session.get("session_id"), session.get("message_id")
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 128 or type(message_id) is not int or message_id < 0:
            raise InvalidRequest("Invalid session")
        queued_title = store.enqueue(f"{session_id}:{message_id}", title)
        return reply(f"Записала: {queued_title}. Покупка добавится при синхронизации.")
    return reply("Не поняла команду. Скажите «Помощь», чтобы услышать команды.")


def bearer(headers):
    value = headers.get("Authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.casefold() == "bearer" and valid_token(token):
        return token
    return ""


def valid_token(token):
    return isinstance(token, str) and 0 < len(token) <= 2048 and TOKEN_FORMAT.fullmatch(token)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def yandex_verified(token, client_id, owner):
    if not (client_id and owner and token):
        return False
    request = Request(USERINFO_URL, headers={"Authorization": f"OAuth {token}"})
    try:
        with build_opener(NoRedirect).open(request, timeout=1.4) as response:
            identity = json.loads(response.read(8192))
    except HTTPError as error:
        if error.code in (401, 403):
            return False
        raise
    return (isinstance(identity, dict) and identity.get("client_id") == client_id
            and identity.get("login") == owner)


class ManualSync:
    active = {"icloud", "ready", "running", "apply"}

    def __init__(self, store):
        self.store = store
        self.changed = Condition()
        self.id = None
        self.phase = "interrupted"
        self.expires_at = 0
        self.uploaded = False
        self.rounds = 0
        self.alice_dirty = False
        self.mac_dirty = False

    def set_phase(self, phase):
        self.phase = phase
        self.changed.notify_all()

    def expire(self):
        if self.phase in self.active and time.monotonic() >= self.expires_at:
            self.set_phase("pending" if self.uploaded else "waitingForMac")

    def request(self, request_id, alice_enabled):
        with self.changed:
            self.expire()
            if request_id is None and self.phase not in self.active:
                self.id = str(uuid.uuid4())
                self.expires_at = time.monotonic() + 60
                self.uploaded = False
                self.rounds = 0
                self.set_phase("icloud")
            if request_id is not None and request_id != self.id:
                return {"id": request_id, "phase": "interrupted"}
            response = {"id": self.id, "phase": self.phase}
            if self.phase not in self.active:
                response["syncStatus"] = self.store.sync_status(alice_enabled)
            return response

    def wait_for_mac(self):
        def needs_mac():
            self.expire()
            return (self.mac_dirty or self.phase in {"icloud", "apply"}
                    or (self.phase == "running" and not self.uploaded))

        with self.changed:
            ready = self.changed.wait_for(needs_mac, timeout=15)
            self.mac_dirty = False
            return ready

    def snapshot_received(self, alice_enabled):
        with self.changed:
            self.expire()
            if self.phase in {"icloud", "running"}:
                self.uploaded = True
                if self.phase == "icloud":
                    self.set_phase("ready" if alice_enabled else "aliceUnavailable")
            elif self.phase == "apply" and self.store.sync_status(alice_enabled)["waitingForICloud"] == 0:
                self.set_phase("ready")

    def wait_for_alice(self, seconds):
        with self.changed:
            self.changed.wait_for(lambda: self.alice_dirty or self.phase in {"icloud", "ready"}, timeout=seconds)
            self.alice_dirty = False

    def wake_alice(self):
        with self.changed:
            self.alice_dirty = True
            self.changed.notify_all()

    def wake_mac(self):
        with self.changed:
            self.mac_dirty = True
            self.changed.notify_all()

    def begin_alice(self, mac_timeout=8):
        with self.changed:
            self.expire()
            self.changed.wait_for(lambda: self.phase != "icloud", timeout=mac_timeout)
            self.expire()
            if self.phase in {"icloud", "ready"}:
                self.rounds += 1
                self.set_phase("running")
                return self.id

    def finish_alice(self, request_id, failed):
        if request_id is None:
            return
        with self.changed:
            self.expire()
            if self.id != request_id or self.phase != "running":
                return
            if failed:
                self.set_phase("aliceError")
            elif not self.uploaded:
                self.set_phase("waitingForMac")
            else:
                status = self.store.sync_status(True)
                pending = status["waitingForICloud"] or status["waitingForAlice"] or status["needsAliceComparison"]
                if not pending:
                    self.set_phase("differences" if status["aliceDifferenceCount"] else "done")
                elif self.rounds >= 2:
                    self.set_phase("pending")
                else:
                    self.set_phase("apply" if status["waitingForICloud"] else "ready")


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *args):
        pass

    def send_json(self, status, response):
        body = json.dumps(response, ensure_ascii=True).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        limit = MAX_LIST_BODY if self.path in {"/kupasok/sync/push", MOBILE_PREFIX + "list"} else MAX_BODY
        if not 0 < length <= limit:
            raise InvalidRequest("Invalid length")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise InvalidRequest("Invalid JSON")
        return body

    def do_POST(self):
        try:
            status, result = self.route()
        except (InvalidRequest, ValueError, AttributeError, RecursionError):
            status, result = 400, {"error": "invalid_request"}
        except (sqlite3.Error, TimeoutError, URLError, OSError):
            if self.path == "/kupasok/alice":
                status, result = 200, reply("Не удалось связаться с Купаском. Попробуйте позже.", end=True)
            else:
                status, result = 503, {"error": "temporarily_unavailable"}
        try:
            self.send_json(status, result)
        except OSError:
            pass

    def route(self):
        token = bearer(self.headers)
        if self.path.startswith("/kupasok/agent/"):
            if not token or not self.server.agent_token or not hmac.compare_digest(token, self.server.agent_token):
                return 401, {"error": "unauthorized"}
            operation = self.path.removeprefix("/kupasok/agent/")
            body = self.read_json()
            if operation == "owner":
                credential = body.get("token")
                if not valid_token(credential) or not hmac.compare_digest(credential, self.server.bridge_token):
                    return 401, {"error": "unauthorized"}
                return 200, {"name": self.server.owner or "Владелец Купаска"}
            return agent_tools.route(self.server.store, operation, body, int(time.time()),
                                     max_title=MAX_ITEM, fresh_for=FRESH_FOR)
        if self.path.startswith(MOBILE_PREFIX):
            return self.server.mobile.route(
                self.path.removeprefix(MOBILE_PREFIX), token, self.server.bridge_token, self.read_json
            )
        if self.path in {"/kupasok/sync/pull", "/kupasok/sync/push", "/kupasok/sync/deduplicate",
                         "/kupasok/sync/purchase-settings", "/kupasok/sync/wake"}:
            if not token or not hmac.compare_digest(token, self.server.bridge_token):
                return 401, {"error": "unauthorized"}
            if self.path.endswith("/pull"):
                now = int(time.time())
                payload = self.read_json() if int(self.headers.get("Content-Length", "0")) else {}
                response = {"commands": self.server.store.pending(claim_at=now)}
                if payload.get("acceptRemovals") is True and self.server.alice_enabled:
                    response["removals"] = self.server.store.claim_icloud_removals(now)
                return 200, response
            if self.path.endswith("/wake"):
                self.read_json()
                return 200, {"sync": self.server.manual_sync.wait_for_mac()}
            payload = self.read_json()
            if self.path.endswith("/purchase-settings"):
                return 200, self.server.store.set_purchase_settings(payload)
            if self.path.endswith("/deduplicate"):
                titles, protected = payload.get("titles"), payload.get("protected")
                if (not isinstance(titles, list) or len(titles) > MAX_SNAPSHOT_ITEMS
                        or not all(isinstance(title, str) and 0 < len(title) <= MAX_ITEM for title in titles)
                        or not isinstance(protected, list) or len(protected) != len(titles)
                        or not all(type(flag) is bool for flag in protected)):
                    raise InvalidRequest("Invalid duplicate scan")
                rules = self.server.store.shopping_rules()
                pairs = self.server.mobile.classifier.duplicate_plan(titles, rules, protected)
                return 200, {"duplicates": [{"keep": keep, "remove": remove} for keep, remove in pairs]}
            items, applied = payload.get("items"), payload.get("applied")
            if (not isinstance(items, list) or len(items) > MAX_SNAPSHOT_ITEMS
                    or not all(isinstance(item, str) and 0 < len(item) <= MAX_ITEM for item in items)
                    or not isinstance(applied, list) or len(applied) > PULL_LIMIT
                    or not all(isinstance(key, str) and re.fullmatch(r"[a-f0-9-]{36}", key) for key in applied)):
                raise InvalidRequest("Invalid snapshot")
            purchases = purchase_snapshot(payload["purchases"]) if "purchases" in payload else None
            now = int(time.time())
            update = (list_sync.parse_snapshot(payload["reminders"], now, 2 * MAX_SNAPSHOT_ITEMS, MAX_ITEM)
                      if "reminders" in payload else None)
            applied_removals, skipped_removals = (payload.get(name, []) for name in ("appliedRemovals", "skippedRemovals"))
            for results in (applied_removals, skipped_removals):
                if (not isinstance(results, list) or len(results) > PULL_LIMIT
                        or not all(isinstance(key, str) and re.fullmatch(r"[a-f0-9-]{36}", key) for key in results)):
                    raise InvalidRequest("Invalid removal acknowledgments")
            if (applied_removals or skipped_removals) and (update is None or payload.get("snapshotComplete") is False):
                raise InvalidRequest("Removal acknowledgment requires a complete reminder snapshot")
            result = self.server.store.receive(items, applied, now, purchases, list_update=update,
                                               applied_removals=applied_removals, skipped_removals=skipped_removals)
            if payload.get("snapshotComplete") is not False:
                self.server.manual_sync.snapshot_received(self.server.alice_enabled)
            response = result if update is not None else {"ok": True}
            if update is None and purchases is not None:
                response.update(purchasesSaved=True, clearBefore=result)
            if payload.get("includeSyncStatus") is True:
                response["syncStatus"] = self.server.store.sync_status(self.server.alice_enabled)
            return 200, response

        if self.path == "/kupasok/alice":
            payload = self.read_json()
            request = payload.get("request") or {}
            if payload.get("version") != "1.0" or not isinstance(request, dict):
                raise InvalidRequest("Invalid Dialogs request")
            if request.get("original_utterance") == "ping":
                return 200, reply("pong", end=True)
            if not self.server.client_id:
                return 200, reply("Доступ к семейному списку пока настраивается.", end=True)
            if not self.headers.get("Authorization"):
                user = (payload.get("session") or {}).get("user") or {}
                body_token = user.get("access_token")
                if valid_token(body_token):
                    token = body_token
            if not self.server.verify(token, self.server.client_id, self.server.owner):
                interfaces = (payload.get("meta") or {}).get("interfaces") or {}
                if "account_linking" in interfaces:
                    return 200, {"version": "1.0", "start_account_linking": {}}
                return 200, reply("Откройте Купасок в приложении с Алисой и свяжите аккаунт.", end=True)
            if "account_linking_complete_event" in payload:
                return 200, reply("Аккаунт подключён. " + WELCOME)
            payload["request"] = request
            if not isinstance(request.get("command", ""), str):
                raise InvalidRequest("Invalid command")
            return 200, handle_command(payload, self.server.store, int(time.time()))

        return 404, {"error": "not_found"}


class KupasokServer(ThreadingHTTPServer):
    alice_enabled = False

    def server_close(self):
        super().server_close()
        if hasattr(self, "mobile"):
            self.mobile.classifier.close()


def make_server(address, db_path, bridge_token, client_id="", owner="", verifier=yandex_verified,
                openrouter_key="", mobile_model="perplexity/pplx-decider-v1.3:free", *, agent_token="",
                cpa_url="", cpa_key=""):
    if len(bridge_token) < 32 or (client_id and not owner):
        raise ValueError("Set a bridge token and configure an owner for OAuth")
    store = Store(db_path)
    server = KupasokServer(address, Handler)
    server.store = store
    server.bridge_token = bridge_token
    server.agent_token = agent_token
    server.client_id = client_id
    server.owner = owner
    server.verify = verifier
    server.manual_sync = ManualSync(store)
    store.on_shopping_change = server.manual_sync.wake_alice
    try:
        server.mobile = Mobile(store, bridge_token, openrouter_key, mobile_model, cpa_url=cpa_url, cpa_key=cpa_key,
                               manual_sync=lambda request_id: server.manual_sync.request(request_id, server.alice_enabled))
    except Exception:
        server.server_close()
        raise
    return server


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (credentials / "bridge-token").read_text().strip()
    agent_credential = credentials / "agent-token"
    cpa_credential = credentials / "cpa-inference-key"
    with make_server(
        ("127.0.0.1", 8795), Path(os.environ["STATE_DIRECTORY"]) / "kupasok.sqlite3",
        token, os.environ.get("KUPASOK_YANDEX_CLIENT_ID", ""), os.environ.get("KUPASOK_OWNER", ""),
        openrouter_key=os.environ.get("OPENROUTER_API_KEY", ""),
        mobile_model=os.environ.get("KUPASOK_MOBILE_MODEL", "perplexity/pplx-decider-v1.3:free"),
        cpa_url=os.environ.get("KUPASOK_CPA_BASE_URL", ""),
        cpa_key=cpa_credential.read_text().strip() if cpa_credential.is_file() else "",
        agent_token=agent_credential.read_text().strip() if agent_credential.is_file() else "",
    ) as server:
        alice_credential = credentials / "alice-shopping"
        server.alice_enabled = alice_credential.is_file()
        if server.alice_enabled:
            from alice_import import start

            start(alice_credential, server.store, server.mobile.classifier, MAX_ITEM, MAX_SNAPSHOT_ITEMS,
                  server.manual_sync)
        server.serve_forever()
