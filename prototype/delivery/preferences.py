"""Rank checked catalog offers and remember explicit choices in a local test profile."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS preferences (
            intent TEXT NOT NULL,
            retailer TEXT NOT NULL,
            selector TEXT NOT NULL,
            priority INTEGER NOT NULL,
            PRIMARY KEY (intent, retailer, selector)
        );
        CREATE TABLE IF NOT EXISTS family_rules (
            intent TEXT PRIMARY KEY,
            rule TEXT NOT NULL
        );
    """)


def save_family_rule(db, intent, *, requires=(), alternatives=()):
    rule = json.dumps({"requires": list(requires), "alternatives": list(alternatives)})
    with db:
        db.execute("""
            INSERT INTO family_rules (intent, rule) VALUES (?, ?)
            ON CONFLICT(intent) DO UPDATE SET rule=excluded.rule
        """, (intent, rule))


def family_rule(db, intent):
    row = db.execute("SELECT rule FROM family_rules WHERE intent=?", (intent,)).fetchone()
    return json.loads(row[0]) if row else {}


def eligible(position, offer, rule):
    properties = set(offer.get("properties", ()))
    required = set(position.get("requires", ())) | set(rule.get("requires", ()))
    alternatives = rule.get("alternatives")
    return (offer["available"] and required <= properties
            and (not alternatives or not properties.isdisjoint(alternatives)))


def ranked(db, retailer, position):
    rule = family_rule(db, position["intent"])
    alternatives = rule.get("alternatives", ())
    priorities = dict(
        ((scope, selector), priority)
        for scope, selector, priority in db.execute(
            "SELECT retailer, selector, priority FROM preferences WHERE intent=? AND retailer IN ('', ?)",
            (position["intent"], retailer),
        )
    )

    def order(offer):
        store_priority = priorities.get((retailer, offer["sku"]))
        if store_priority is not None:
            return 0, -store_priority
        family_priority = priorities.get(("", offer["product"]))
        if family_priority is not None:
            return 1, -family_priority
        properties = offer.get("properties", ())
        return 2, next((i for i, tag in enumerate(alternatives) if tag in properties), 0)

    return sorted((offer for offer in position["offers"] if eligible(position, offer, rule)), key=order)


def choose(db, catalog, code, scope):
    matches = [(position, offer) for position in catalog["positions"] for offer in position["offers"]
               if offer["code"] == code]
    if len(matches) != 1:
        raise ValueError("Choose an available offer with all required properties.")
    position, offer = matches[0]
    if not eligible(position, offer, family_rule(db, position["intent"])):
        raise ValueError("Choose an available offer with all required properties.")
    if scope == "once":
        return offer
    if scope == "retailer":
        retailer, selector = catalog["retailer"], offer["sku"]
    elif scope == "all":
        retailer, selector = "", offer["product"]
    else:
        raise ValueError("Unknown preference scope.")
    if not selector:
        raise ValueError("This offer does not have a verified product identifier for the selected scope.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            INSERT INTO preferences (intent, retailer, selector, priority)
            VALUES (?, ?, ?, (SELECT COALESCE(MAX(priority), 0) + 1 FROM preferences
                             WHERE intent=? AND retailer=?))
            ON CONFLICT(intent, retailer, selector) DO UPDATE SET priority=excluded.priority
        """, (position["intent"], retailer, selector, position["intent"], retailer))
    return offer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("suggest")
    save = commands.add_parser("choose")
    save.add_argument("code")
    save.add_argument("scope", choices=("once", "retailer", "all"))
    args = parser.parse_args()
    catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
    with closing(sqlite3.connect(args.profile)) as db:
        initialize(db)
        if args.command == "choose":
            try:
                result = choose(db, catalog, args.code.upper(), args.scope)
            except ValueError as error:
                parser.error(str(error))
        else:
            result = [dict(position, offers=ranked(db, catalog["retailer"], position))
                      for position in catalog["positions"]]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
