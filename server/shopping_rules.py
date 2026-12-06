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
UNITS = {"бутылка": "бут", "бутылки": "бут", "бутылок": "бут", "штука": "шт", "штуки": "шт", "штук": "шт"}
DECIMAL_COMMA = re.compile(r"(?<=\d),(?=\d)")
SEPARATORS = re.compile(r"[,;:]")
DIGITS = re.compile(r"\d+(?:\.\d+)?")


def alice_title(title):
    return " ".join(SEPARATORS.sub(" ", DECIMAL_COMMA.sub(".", title)).split())


def literal_purchase_key(title):
    words = alice_title(unicodedata.normalize("NFC", title)).lower().replace("ё", "е").split()
    return " ".join(NUMBERS.get(word, UNITS.get(word, word)) for word in words)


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

    def group(self, title, groups):
        literal = literal_purchase_key(title)
        return next((groups[category] for category, pattern in self.categories if pattern.search(literal)), None)


BUILTIN_RULES = ShoppingRules(DEFAULT_SHOPPING_RULES)
