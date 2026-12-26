from collections import Counter
from decimal import Decimal
import hashlib
import json
import re
import unicodedata


DEFAULT_SHOPPING_RULES = {
    "aliases": "йогурт Тёма = Тёма\nйогурт Тёма = Тёма йогурт",
    "categories": "Бытовая химия и хозяйственные товары = для умывания",
    "instructions": "Средства для ухода за кожей и личной гигиены относятся к бытовой химии и хозяйственным товарам.",
}
NUMBERS = dict(zip(
    "один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать тринадцать "
    "четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать двадцать".split(),
    map(str, range(1, 21)),
))
NUMBERS.update(одна="1", одну="1", две="2")
UNIT_FORMS = {
    "г": (1, "г"), "гр": (1, "г"), "грамм": (1, "г"), "грамма": (1, "г"), "граммов": (1, "г"),
    "кг": (1000, "г"), "килограмм": (1000, "г"), "килограмма": (1000, "г"), "килограммов": (1000, "г"),
    "мл": (1, "мл"), "л": (1000, "мл"), "литр": (1000, "мл"), "литра": (1000, "мл"), "литров": (1000, "мл"),
    "бут": (1, "бут"), "бутылка": (1, "бут"), "бутылки": (1, "бут"), "бутылок": (1, "бут"),
    "шт": (1, "шт"), "штука": (1, "шт"), "штуки": (1, "шт"), "штук": (1, "шт"),
    "пач": (1, "пачки"), "пачка": (1, "пачки"), "пачки": (1, "пачки"), "пачек": (1, "пачки"),
    "уп": (1, "уп"), "упаковка": (1, "уп"), "упаковки": (1, "уп"), "упаковок": (1, "уп"),
    "%": (1, "%"),
}
DECIMAL_COMMA = re.compile(r"(?<=\d),(?=\d)")
SEPARATORS = re.compile(r"[,;:]")
DIGITS = re.compile(r"\d+(?:\.\d+)?")
QUANTITY = re.compile(r"(?<![\w.])(\d{1,10}(?:\.\d{1,9})?)\s*("
                      + "|".join(sorted(UNIT_FORMS, key=len, reverse=True)) + r")(?![\w])(?:\.(?!\d))?")
NOTE = re.compile(r"\s*:\s*|\s+[—–]\s+")
RESTRICTION = re.compile(r"\b(?:без|не|кроме)\s+[\w-]+")
FRAGMENT_WORDS = re.compile(r"[\w%]+")
ALICE_SPLIT_WORD = re.compile(r"\b(?:и|к|с|для)\b", re.IGNORECASE)


def alice_title(title):
    return " ".join(SEPARATORS.sub(" ", DECIMAL_COMMA.sub(".", title)).split())


def literal_purchase_key(title):
    words = alice_title(unicodedata.normalize("NFC", title)).casefold().replace("ё", "е").split()
    normalized = " ".join(NUMBERS.get(word, word) for word in words)

    def quantity(match):
        amount, unit = match.groups()
        factor, canonical_unit = UNIT_FORMS[unit]
        return f"{(Decimal(amount) * factor).normalize():f} {canonical_unit}"

    return QUANTITY.sub(quantity, normalized)


def purchase_signature(title):
    key = literal_purchase_key(title)
    note = NOTE.split(title, maxsplit=1)
    return (tuple(DIGITS.findall(key)), tuple(QUANTITY.findall(key)), tuple(RESTRICTION.findall(key)),
            literal_purchase_key(note[1]) if len(note) == 2 else "")


def split_fragments(original, additions, rules):
    words = FRAGMENT_WORDS.findall(rules.key(original))
    expected = Counter(words)
    candidates = {}
    for title in additions:
        key = rules.key(title)
        fragment = Counter(FRAGMENT_WORDS.findall(key))
        if fragment and fragment < expected:
            candidates[key] = fragment
    combined = sum(candidates.values(), Counter())
    remainder = expected - combined
    if len(candidates) >= 2 and combined <= expected and all(word in {"к", "для", "и", "с"} for word in remainder):
        return set(candidates)
    return set()


def pairs(text):
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.split("=")]
        if len(parts) != 2 or any(not part or len(part) > 180 for part in parts):
            raise ValueError("Expected two values separated by =")
        yield parts


class ShoppingRules:
    def __init__(self, values):
        if (not isinstance(values, dict) or values.keys() != DEFAULT_SHOPPING_RULES.keys()
                or any(not isinstance(value, str) or len(value) > 4000 for value in values.values())):
            raise ValueError("Invalid shopping rules")
        self.values = values
        self.serialized = json.dumps(values, ensure_ascii=False, sort_keys=True)
        self.revision = hashlib.sha256(self.serialized.encode()).hexdigest()[:16]
        self.aliases = {}
        for canonical, alias in pairs(values["aliases"]):
            target, key = literal_purchase_key(canonical), literal_purchase_key(alias)
            if not target or not key or DIGITS.findall(target) != DIGITS.findall(key):
                raise ValueError("Alias must use the same quantity")
            if key != target and self.aliases.setdefault(key, target) != target:
                raise ValueError("One alias has multiple targets")
        if any(target in self.aliases for target in self.aliases.values()):
            raise ValueError("Alias targets must be canonical names")
        self.categories = []
        for category, phrase in pairs(values["categories"]):
            normalized = literal_purchase_key(phrase)
            if not normalized:
                raise ValueError("Invalid category phrase")
            self.categories.append((literal_purchase_key(category), re.compile(r"(?<!\w)" + re.escape(normalized) + r"(?!\w)")))
        notes = values["instructions"].strip()
        self.model_guidance = "\nПравила пользователя для списка покупок:\n" + notes if notes else ""

    def key(self, title):
        literal = literal_purchase_key(title)
        return self.aliases.get(literal, literal)

    def index(self, titles):
        purchases = {}
        for title in titles:
            literal = literal_purchase_key(title)
            key = self.aliases.get(literal, literal)
            if key and (key not in purchases or (literal == key and literal_purchase_key(purchases[key]) != key)):
                purchases[key] = title
        return purchases

    def alice_add_title(self, title):
        text = alice_title(title)
        if not ALICE_SPLIT_WORD.search(text):
            return text
        literal = literal_purchase_key(title)
        signature = purchase_signature(title)
        for alternative, canonical in self.aliases.items():
            if (canonical == literal and not ALICE_SPLIT_WORD.search(alternative)
                    and purchase_signature(alternative) == signature):
                return alternative
        return text

    def group(self, title, groups):
        literal = literal_purchase_key(title)
        return next((groups[category] for category, pattern in self.categories if pattern.search(literal)), None)


BUILTIN_RULES = ShoppingRules(DEFAULT_SHOPPING_RULES)
