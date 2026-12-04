"""Device pairing and the iPhone's read-only access to shopping metadata."""

import hashlib
import hmac
import re
import secrets
import time

from classification import GROUPS, Classifier

PREFIX = "/kupasok/mobile/v1/"
ROUTES = frozenset(("pairing/issue", "pairing/redeem", "groups", "classify", "logout"))
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_TTL = 10 * 60
DEVICE_TTL = 180 * 86400
DENIED = {"error": "unauthorized"}
INVALID = {"error": "invalid_request"}


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class Mobile:
    def __init__(self, store, openrouter_key="", model="perplexity/pplx-decider-v1.3:free"):
        self.store = store
        with store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS mobile_pairing (
                    hash TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mobile_device (
                    hash TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
            """)
        self.classifier = Classifier(store, openrouter_key, model)

    def issue(self, now):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(16))
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM mobile_pairing WHERE expires_at <= ?", (now,))
            db.execute("DELETE FROM mobile_device WHERE expires_at <= ?", (now,))
            db.execute("INSERT INTO mobile_pairing VALUES (?, ?)", (digest(code), now + CODE_TTL))
        return {"code": "-".join(code[index:index + 4] for index in range(0, 16, 4)), "expiresIn": CODE_TTL}

    def redeem(self, code, now):
        if not isinstance(code, str) or len(code) > 32:
            return None
        code = code.replace("-", "").replace(" ", "").upper()
        if not re.fullmatch(f"[{CODE_ALPHABET}]{{16}}", code):
            return None
        token = "kp1_" + secrets.token_urlsafe(32)
        with self.store.db() as db:
            removed = db.execute(
                "DELETE FROM mobile_pairing WHERE hash = ? AND expires_at > ?", (digest(code), now)
            ).rowcount
            if removed != 1:
                return None
            db.execute("INSERT INTO mobile_device VALUES (?, ?)", (digest(token), now + DEVICE_TTL))
        return {"token": token}

    def route(self, path, token, bridge_token, read_body):
        if path not in ROUTES:
            return 404, {"error": "not_found"}
        now = int(time.time())
        if path == "pairing/issue":
            if not token or not hmac.compare_digest(token, bridge_token):
                return 401, DENIED
            return 200, self.issue(now)
        if path == "pairing/redeem":
            result = self.redeem(read_body().get("code"), now)
            return (200, result) if result else (401, DENIED)

        if not re.fullmatch(r"kp1_[A-Za-z0-9_-]{43}", token):
            return 401, DENIED
        token_hash = digest(token)
        with self.store.db() as db:
            if path == "logout":
                db.execute("DELETE FROM mobile_device WHERE hash = ?", (token_hash,))
                return 200, {"ok": True}
            if not db.execute(
                "SELECT 1 FROM mobile_device WHERE hash = ? AND expires_at > ?", (token_hash, now)
            ).fetchone():
                return 401, DENIED

        if path == "groups":
            return 200, {"groups": GROUPS, "revision": self.classifier.revision}
        titles = read_body().get("titles")
        if (not isinstance(titles, list) or len(titles) > 24
                or any(not isinstance(title, str) or not title.strip() or len(title) > 180 for title in titles)):
            return 400, INVALID
        results = self.classifier.classify(dict.fromkeys(titles), now)
        return 200, {"items": results, "revision": self.classifier.revision}
