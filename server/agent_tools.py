"""The private agent operations backed by the existing reminders queue."""

from datetime import UTC, datetime
import re
import uuid


PREFIX = "mcp:"
MAX_BATCH = 20
MAX_PAGE_SIZE = 100
MAX_OFFSET = 4000
REQUEST_ID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")


def stamp(value):
    return datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None


def batch_result(request_id, rows):
    return {
        "request_id": request_id,
        "items": [{"command_id": key, "title": title,
                   "status": "applied" if applied is not None else "queued",
                   "applied_at": stamp(applied)} for key, title, applied in rows],
        "all_applied": all(applied is not None for _, _, applied in rows),
    }


def route(store, tool, body, now, *, max_title, fresh_for):
    if tool == "list_items":
        limit, offset = body.get("limit", 50), body.get("offset", 0)
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE or type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
            return 400, {"error": "invalid_pagination"}
        items, updated, pending = store.read()
        return 200, {
            "list": "Купить", "items": items[offset:offset + limit], "total": len(items),
            "next_offset": offset + limit if offset + limit < len(items) else None,
            "last_device_sync_at": stamp(updated), "pending_count": pending,
            "freshness": "unavailable" if updated is None else "recent" if 0 <= now - updated <= fresh_for else "stale",
        }
    if tool not in {"add_items", "get_icloud_status"}:
        return 404, {"error": "not_found"}
    request_id = body.get("request_id")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return 400, {"error": "invalid_request_id"}
    key_prefix = f"{PREFIX}{request_id}:"
    titles = body.get("titles")
    if tool == "add_items":
        if (not isinstance(titles, list) or not 1 <= len(titles) <= MAX_BATCH
                or any(not isinstance(title, str) or not title.strip() or len(title.strip()) > max_title for title in titles)):
            return 400, {"error": "invalid_titles"}
        titles = [title.strip() for title in titles]

    with store.db() as db:
        if tool == "add_items":
            db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            "SELECT id, title, applied_at FROM additions WHERE request_key >= ? AND request_key < ? ORDER BY sequence",
            (key_prefix, key_prefix + "~"),
        ).fetchall()
        if tool == "get_icloud_status":
            return (200, batch_result(request_id, rows)) if rows else (404, {"error": "request_not_found"})
        if rows:
            if titles != [title for _, title, _ in rows]:
                return 409, {"error": "request_id_already_used_for_other_items"}
        else:
            rows = [(str(uuid.uuid4()), title, None) for title in titles]
            db.executemany("INSERT INTO additions (request_key, id, title) VALUES (?, ?, ?)",
                           [(key_prefix + str(index), key, title) for index, (key, title, _) in enumerate(rows)])
        return 200, batch_result(request_id, rows)
