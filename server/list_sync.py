"""Merge EventKit observations from Mac and iPhone without replaying old snapshots."""

import json
import re
from dataclasses import dataclass, replace

KEY = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True)
class Entry:
    id: str
    local_id: str
    title: str
    created_at: int
    updated_at: int
    purchased_at: int | None
    removed: bool = False
    missing_from: str | None = None

    def matches(self, other):
        return (not self.removed and self.title == other.title and self.purchased_at == other.purchased_at)

    @classmethod
    def parse(cls, value, *, now, max_title, action):
        if not isinstance(value, dict):
            raise ValueError("Invalid reminder")
        keys = [value.get(key) for key in ("id", "localID")]
        title = value.get("title")
        created, updated, bought = (value.get(key) for key in ("createdAt", "updatedAt", "purchasedAt"))
        removed = value.get("removed", False)
        if (any(not isinstance(key, str) or not KEY.fullmatch(key) for key in keys)
                or not isinstance(title, str) or not title.strip() or len(title) > max_title
                or any(type(stamp) is not int or not 0 <= stamp <= (now + 300) * 1000 for stamp in (created, updated))
                or (bought is not None and (type(bought) is not int or not 0 < bought <= now + 300))
                or type(removed) is not bool or (removed and not action)):
            raise ValueError("Invalid reminder fields")
        return cls(*keys, title, created, updated, bought, removed)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS reminder_list (
            id TEXT PRIMARY KEY,
            local_id TEXT NOT NULL,
            title TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            purchased_at INTEGER,
            removed INTEGER NOT NULL,
            missing_from TEXT
        );
        CREATE TABLE IF NOT EXISTS reminder_clients (
            source TEXT PRIMARY KEY,
            captured_at INTEGER NOT NULL,
            observations TEXT NOT NULL
        );
    """)


def parse_snapshot(value, now, max_items, max_title):
    if not isinstance(value, dict):
        raise ValueError("Invalid reminder snapshot")
    captured = value.get("capturedAt")
    if type(captured) is not int or not 0 < captured <= (now + 300) * 1000:
        raise ValueError("Invalid snapshot time")
    result = []
    for name in ("items", "actions"):
        values = value.get(name, [])
        if not isinstance(values, list) or len(values) > max_items or (name == "items" and name not in value):
            raise ValueError("Invalid reminder collection")
        entries = [Entry.parse(row, now=now, max_title=max_title, action=name == "actions") for row in values]
        if len({entry.id for entry in entries}) != len(entries) or len({entry.local_id for entry in entries}) != len(entries):
            raise ValueError("Repeated reminder identity")
        result.append(entries)
    return captured, *result


def merge(db, source, payload):
    captured, snapshot, actions = payload
    last = db.execute("SELECT captured_at, observations FROM reminder_clients WHERE source = ?", (source,)).fetchone()
    if last and captured <= last[0]:
        return [], [], []

    previous = json.loads(last[1]) if last else {}
    current = {row[0]: Entry(*row) for row in db.execute("SELECT * FROM reminder_list")}
    # A reminder can acquire its iCloud identifier after its first local save.
    for entry in snapshot + actions:
        if entry.id == entry.local_id or previous.get(entry.local_id, [None])[0] != entry.local_id:
            continue
        if local := current.pop(entry.local_id, None):
            cloud = current.get(entry.id)
            if not cloud or local.updated_at > cloud.updated_at:
                current[entry.id] = replace(local, id=entry.id)
                save(db, current[entry.id])
            db.execute("DELETE FROM reminder_list WHERE id = ?", (entry.local_id,))

    previously_open = {entry.id: entry for entry in current.values() if not entry.removed and entry.purchased_at is None}
    changed = {}
    observations = {}
    identities = {entry.local_id: entry.id for entry in snapshot}
    for entry in actions + snapshot:
        entry = replace(entry, id=identities.get(entry.local_id, entry.id))
        old = current.get(entry.id)
        returned_to_source = (old is not None and old.missing_from == source and not entry.removed
                              and replace(old, removed=False).matches(entry))
        if old is None or entry.updated_at > old.updated_at or returned_to_source:
            save(db, entry)
            current[entry.id] = entry
            changed[entry.id] = entry
        elif old.matches(entry) and not entry.removed:
            # Match the history written by older Mac versions and by devices with another local ID.
            changed[entry.id] = entry

    for entry in snapshot:
        latest = current[entry.id]
        version = latest.updated_at if latest.matches(entry) else entry.updated_at
        observations[entry.local_id] = [entry.id, version]

    visible_ids = {entry.id for entry in snapshot}
    confirmed_missing = []
    # macOS and native Reminders can delete items without sending an explicit action.
    # Absence only removes an item whose current version this device already saw.
    for local_id, (id, version) in previous.items():
        if local_id in observations or id in visible_ids:
            continue
        row = current.get(id)
        if row is None or row.updated_at != version or captured <= version:
            continue
        if not row.removed:
            current[id] = replace(row, updated_at=captured, removed=True, missing_from=source)
            save(db, current[id])
            if row.purchased_at is None:
                observations[local_id] = [id, captured]
        elif row.missing_from == source and row.purchased_at is None:
            # Confirm a missing open reminder on the next fresh upload before changing another service.
            confirmed_missing.append(row.title)
    for action in actions:
        id = identities.get(action.local_id, action.id)
        row = changed.get(id)
        if id not in visible_ids and row and not row.removed and row.updated_at <= action.updated_at:
            current[id] = replace(row, updated_at=max(captured, row.updated_at), removed=True)
            save(db, current[id])

    db.execute("INSERT INTO reminder_clients VALUES (?, ?, ?) ON CONFLICT(source) DO UPDATE SET "
               "captured_at = excluded.captured_at, observations = excluded.observations",
               (source, captured, json.dumps(observations)))
    opened = [key for row in changed.values() if row.purchased_at is None for key in {row.id, row.local_id}]
    completed = [{"id": row.id, "localID": row.local_id, "title": row.title, "purchasedAt": row.purchased_at}
                 for row in changed.values() if row.purchased_at is not None]
    removed_open_titles = confirmed_missing + [
        entry.title for id, entry in previously_open.items()
        if current[id].removed and current[id].missing_from is None and current[id].purchased_at is None
    ]
    return opened, completed, removed_open_titles


def save(db, row):
    db.execute("INSERT INTO reminder_list VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
               "local_id = excluded.local_id, title = excluded.title, created_at = excluded.created_at, "
               "updated_at = excluded.updated_at, purchased_at = excluded.purchased_at, removed = excluded.removed, "
               "missing_from = excluded.missing_from",
               (row.id, row.local_id, row.title, row.created_at, row.updated_at, row.purchased_at, row.removed,
                row.missing_from))


def recorded(db, snapshot):
    saved = {row[0]: row[1:] for row in db.execute(
        "SELECT purchase_history.id, purchase_history.title, purchase_history.purchased_at "
        "FROM purchase_history JOIN reminder_list USING (id) WHERE reminder_list.removed = 0 "
        "AND reminder_list.purchased_at = purchase_history.purchased_at AND reminder_list.title = purchase_history.title"
    )}
    return [entry.local_id for entry in snapshot if entry.purchased_at is not None
            and saved.get(entry.id) == (entry.title, entry.purchased_at)]
