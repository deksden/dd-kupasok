"""Device pairing, shopping metadata and manual list synchronization."""

import hashlib
import hmac
import re
import secrets
import time

from classification import GROUPS, Classifier

PREFIX = "/kupasok/mobile/v1/"
ROUTES = frozenset(("pairing/issue", "pairing/redeem", "groups", "classify", "classification/settings",
                    "shopping/rules", "logout", "sync", "list"))
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
CODE_TTL = 10 * 60
ATTEMPT_WINDOW = 60
MAX_FAILED_ATTEMPTS = 12
DEVICE_TTL = 180 * 86400
DENIED = {"error": "unauthorized"}
INVALID = {"error": "invalid_request"}


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class PairingLimited(Exception):
    pass


class Mobile:
    def __init__(self, store, bridge_token, openrouter_key, model, *, manual_sync, cpa_url="", cpa_key=""):
        self.store = store
        self.manual_sync = manual_sync
        self.pairing_key = bridge_token.encode()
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
                CREATE TABLE IF NOT EXISTS mobile_pairing_failure (
                    occurred_at INTEGER NOT NULL
                );
            """)
        self.classifier = Classifier(store, openrouter_key, model, cpa_url=cpa_url, cpa_key=cpa_key)

    def code_digest(self, code):
        return hmac.new(self.pairing_key, code.encode("ascii"), hashlib.sha256).hexdigest()

    def issue(self, now):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM mobile_pairing WHERE expires_at <= ?", (now,))
            db.execute("DELETE FROM mobile_device WHERE expires_at <= ?", (now,))
            while True:
                code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
                inserted = db.execute(
                    "INSERT OR IGNORE INTO mobile_pairing VALUES (?, ?)",
                    (self.code_digest(code), now + CODE_TTL),
                ).rowcount
                if inserted:
                    break
        return {"code": code[:3] + "-" + code[3:], "expiresIn": CODE_TTL}

    def redeem(self, code, now):
        if not isinstance(code, str) or len(code) > 32:
            return None
        code = re.sub(r"[-\s]", "", code).upper()
        if not re.fullmatch(f"[{CODE_ALPHABET}]{{{CODE_LENGTH}}}", code):
            return None
        token = "kp1_" + secrets.token_urlsafe(32)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM mobile_pairing_failure WHERE occurred_at <= ?", (now - ATTEMPT_WINDOW,))
            attempts = db.execute("SELECT count(*) FROM mobile_pairing_failure").fetchone()[0]
            if attempts >= MAX_FAILED_ATTEMPTS:
                raise PairingLimited
            removed = db.execute(
                "DELETE FROM mobile_pairing WHERE hash = ? AND expires_at > ?", (self.code_digest(code), now)
            ).rowcount
            if removed != 1:
                db.execute("INSERT INTO mobile_pairing_failure VALUES (?)", (now,))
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
            try:
                result = self.redeem(read_body().get("code"), now)
            except PairingLimited:
                return 429, {"error": "too_many_attempts"}
            return (200, result) if result else (401, DENIED)

        if path in {"classification/settings", "shopping/rules"}:
            if not token or not hmac.compare_digest(token, bridge_token):
                return 401, DENIED
            if path == "shopping/rules":
                return 200, self.store.update_shopping_rules(read_body())
            return self.classifier.settings(read_body())

        is_bridge = path in {"groups", "classify", "sync"} and bool(token) and hmac.compare_digest(token, bridge_token)
        if not is_bridge and not re.fullmatch(r"kp1_[A-Za-z0-9_-]{43}", token):
            return 401, DENIED
        token_hash = digest(token)
        with self.store.db() as db:
            if path == "logout":
                db.execute("DELETE FROM mobile_device WHERE hash = ?", (token_hash,))
                return 200, {"ok": True}
            if not is_bridge and not db.execute(
                "SELECT 1 FROM mobile_device WHERE hash = ? AND expires_at > ?", (token_hash, now)
            ).fetchone():
                return 401, DENIED

        if path == "groups":
            return 200, {"groups": GROUPS, "revision": self.classifier.revision_for(self.classifier.model_chain())}
        payload = read_body()
        if path == "list":
            return 200, self.store.mobile_list(payload, token_hash, now)
        if path == "sync":
            request_id = payload.get("id")
            if request_id is not None and (not isinstance(request_id, str)
                                           or not re.fullmatch(r"[0-9a-f-]{36}", request_id)):
                return 400, INVALID
            return 200, self.manual_sync(request_id)
        titles = payload.get("titles")
        if (not isinstance(titles, list) or len(titles) > 24
                or any(not isinstance(title, str) or not title.strip() or len(title) > 180 for title in titles)):
            return 400, INVALID
        results, revision = self.classifier.classify(dict.fromkeys(titles), now)
        if payload.get("rightColumnDetail") is not True:
            for item in results:
                if item["detail"]:
                    item["note"] = "\n".join(filter(None, (item["note"], item["detail"])))
        return 200, {"items": results, "revision": revision}
