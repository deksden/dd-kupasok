"""Track the identity of reminders mirrored to Alice and verify deletions."""

from collections import Counter
import uuid


CONFIRM_AFTER = 6
FRESH_FOR = 90


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS alice_reminder_links (
            reminder_id TEXT PRIMARY KEY,
            updated_at INTEGER NOT NULL,
            title TEXT NOT NULL,
            alice_title TEXT NOT NULL,
            rules_revision TEXT NOT NULL,
            absent_at INTEGER,
            confirmed_at INTEGER,
            command_id TEXT UNIQUE,
            issued_at INTEGER,
            cancelled INTEGER NOT NULL DEFAULT 0
        );
    """)


def live_links(db, rules):
    return db.execute("""SELECT link.reminder_id, link.alice_title, link.absent_at,
                                link.command_id, link.issued_at, link.cancelled
                         FROM alice_reminder_links AS link JOIN reminder_list AS item ON item.id=link.reminder_id
                         WHERE item.removed=0 AND item.purchased_at IS NULL AND item.title=link.title
                           AND item.updated_at=link.updated_at AND link.rules_revision=?""", (rules.revision,)).fetchall()


def needs_confirmation(db, titles, rules):
    present = rules.index(titles)
    return any(rules.key(title) not in present for _, title, *_ in live_links(db, rules))


def observe(db, titles, rules, now, corroborated):
    present = rules.index(titles)
    for reminder_id, title, absent_at, command_id, issued_at, cancelled in live_links(db, rules):
        if rules.key(title) in present:
            if issued_at is not None and now - issued_at < FRESH_FOR:
                db.execute("UPDATE alice_reminder_links SET cancelled=1 WHERE reminder_id=?", (reminder_id,))
            elif absent_at is not None:
                db.execute("""UPDATE alice_reminder_links SET absent_at=NULL, confirmed_at=NULL,
                              command_id=NULL, issued_at=NULL, cancelled=0 WHERE reminder_id=?""", (reminder_id,))
        elif corroborated and not cancelled:
            if absent_at is None:
                db.execute("UPDATE alice_reminder_links SET absent_at=? WHERE reminder_id=?", (now, reminder_id))
            elif now - absent_at >= CONFIRM_AFTER:
                db.execute("""UPDATE alice_reminder_links
                              SET command_id=coalesce(command_id, ?), confirmed_at=? WHERE reminder_id=?""",
                           (command_id or str(uuid.uuid4()), now, reminder_id))
        elif cancelled and issued_at is not None and now - issued_at >= FRESH_FOR:
            db.execute("""UPDATE alice_reminder_links SET absent_at=NULL, confirmed_at=NULL,
                          command_id=NULL, issued_at=NULL, cancelled=0 WHERE reminder_id=?""", (reminder_id,))
        elif not cancelled:
            db.execute("UPDATE alice_reminder_links SET confirmed_at=NULL WHERE reminder_id=?", (reminder_id,))


def bind(db, titles, rules):
    db.execute("""DELETE FROM alice_reminder_links WHERE NOT EXISTS (
                    SELECT 1 FROM reminder_list WHERE id=reminder_id AND removed=0 AND purchased_at IS NULL
                      AND title=alice_reminder_links.title AND updated_at=alice_reminder_links.updated_at
                  ) OR rules_revision<>?""", (rules.revision,))
    items = db.execute("""SELECT id, title, updated_at, id<>local_id FROM reminder_list
                          WHERE removed=0 AND purchased_at IS NULL""").fetchall()
    local_counts = Counter(rules.key(title) for _, title, _, _ in items)
    alice_counts = Counter(rules.key(title) for title in titles)
    alice = rules.index(titles)
    for reminder_id, title, updated_at, shared in items:
        key = rules.key(title)
        if shared and local_counts[key] == alice_counts[key] == 1 and key in alice:
            db.execute("""INSERT OR IGNORE INTO alice_reminder_links
                          (reminder_id, updated_at, title, alice_title, rules_revision) VALUES (?, ?, ?, ?, ?)""",
                       (reminder_id, updated_at, title, alice[key], rules.revision))


def has_pending(db):
    return bool(db.execute("SELECT 1 FROM alice_reminder_links WHERE absent_at IS NOT NULL AND cancelled=0 LIMIT 1").fetchone())


def queued_count(db):
    return db.execute("SELECT count(*) FROM alice_reminder_links WHERE command_id IS NOT NULL AND cancelled=0").fetchone()[0]


def claim(db, now, rules, limit):
    rows = db.execute("""SELECT link.command_id, link.reminder_id, link.updated_at, link.title
                         FROM alice_reminder_links AS link JOIN reminder_list AS item ON item.id=link.reminder_id
                         WHERE link.cancelled=0 AND link.confirmed_at>=? AND link.rules_revision=?
                           AND item.removed=0 AND item.purchased_at IS NULL AND item.title=link.title
                           AND item.updated_at=link.updated_at
                         ORDER BY link.confirmed_at, link.reminder_id LIMIT ?""",
                      (now - FRESH_FOR, rules.revision, limit)).fetchall()
    db.executemany("UPDATE alice_reminder_links SET issued_at=? WHERE command_id=?",
                   ((now, command_id) for command_id, *_ in rows))
    return [{"id": command_id, "reminderID": reminder_id, "updatedAt": updated_at, "title": title}
            for command_id, reminder_id, updated_at, title in rows]


def acknowledge(db, applied, skipped, snapshot, captured_at):
    visible = {entry.id for entry in snapshot}
    reappeared = []
    rows = db.execute("""SELECT command_id, reminder_id, updated_at, title, alice_title, cancelled
                         FROM alice_reminder_links WHERE issued_at IS NOT NULL""").fetchall()
    for command_id, reminder_id, updated_at, title, alice_title, cancelled in rows:
        if command_id in applied and reminder_id not in visible:
            db.execute("""UPDATE reminder_list SET removed=1, missing_from=NULL, updated_at=max(updated_at, ?)
                          WHERE id=? AND title=? AND purchased_at IS NULL AND (updated_at=? OR removed=1)""",
                       (max(captured_at, updated_at + 1), reminder_id, title, updated_at))
            if cancelled:
                reappeared.append(alice_title)
        elif command_id not in skipped:
            continue
        db.execute("DELETE FROM alice_reminder_links WHERE command_id=?", (command_id,))
    return reappeared
