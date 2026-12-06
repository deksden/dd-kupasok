import asyncio
import json
import logging
import re
import time
import unicodedata
from difflib import SequenceMatcher
from threading import Thread
from urllib.error import URLError

from classification import decorated


LOG = logging.getLogger(__name__)
QUERIES = ("Покажи список покупок", "Что в моём списке покупок")
ENTRY = re.compile(r"^\s*([1-9][0-9]*)\)\s+(.+?)\s*$")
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
EMPTY = re.compile(
    r"(?:\bсписок покупок (?:пока )?пуст\b|\bв (?:вашем |твоём |моём )?списке покупок "
    r"(?:пока )?(?:пусто|ничего нет|нет ни одного (?:товара|пункта)|0 товаров)\b)",
    re.IGNORECASE,
)


class UnrecognizedList(Exception):
    pass


def alice_title(title):
    return " ".join(SEPARATORS.sub(" ", DECIMAL_COMMA.sub(".", title)).split())


def purchase_key(title):
    words = alice_title(unicodedata.normalize("NFC", title)).lower().replace("ё", "е").split()
    return " ".join(NUMBERS.get(word, UNITS.get(word, word)) for word in words)


def purchase_index(titles):
    purchases = {}
    for title in titles:
        if key := purchase_key(title):
            purchases.setdefault(key, title)
    return purchases


def find_aliases(classifier, alice, icloud, seen_alice, seen_icloud, outbox):
    if not classifier.key:
        return set()
    model = classifier.selected_model()
    local = icloud | outbox
    new_alice = alice.keys() - seen_alice
    new_icloud = (icloud.keys() - seen_icloud) | outbox.keys()
    if not (new_alice or new_icloud):
        return set()
    titles = alice | local
    groups = {key: decorated(title)["groupID"] for key, title in titles.items()}
    numerals = {key: DIGITS.findall(key) for key in groups}
    candidates = {}
    for target, changed in ((local, new_alice), (alice, new_icloud)):
        for key in changed - target.keys():
            matches = []
            for other in target:
                if numerals[key] != numerals[other]:
                    continue
                similarity = SequenceMatcher(None, key, other, autojunk=False).ratio()
                if similarity >= 0.55 or groups[key] == groups[other] != "unknown":
                    matches.append((similarity, other))
            for similarity, other in sorted(matches, reverse=True)[:3]:
                pair = tuple(sorted((key, other)))
                candidates[pair] = similarity
    aliases = set()
    for first, second in sorted(candidates, key=candidates.get, reverse=True)[:16]:
        try:
            if classifier.same_purchase(titles[first], titles[second], model):
                aliases.add((first, second))
        except (URLError, OSError, ValueError, KeyError, TypeError, AttributeError):
            LOG.warning("Shopping comparison model unavailable")
            break
    return aliases


def parse_list(text, max_item, max_items):
    entries = [match.groups() for line in text.splitlines() if (match := ENTRY.fullmatch(line))]
    if entries:
        if len(entries) <= max_items and all(
            number == str(index) and len(title) <= max_item and title.strip()
            for index, (number, title) in enumerate(entries, 1)
        ):
            return [title for _, title in entries]
    elif EMPTY.search(text):
        return []
    raise UnrecognizedList()


async def fetch_list(dialog, max_item, max_items):
    from alice_vendor.yandex_dialog import YandexDialogError

    for query in QUERIES:
        try:
            return parse_list(await dialog.send(query, timeout=16), max_item, max_items)
        except (UnrecognizedList, YandexDialogError):
            continue
    raise UnrecognizedList()


async def sync_once(dialog, store, classifier, max_item, max_items, not_sent=()):
    async def reconcile():
        titles = await fetch_list(dialog, max_item, max_items)
        state = store.shopping_comparison(int(time.time()))
        if not state:
            return len(titles), None
        icloud, seen_icloud, seen_alice, outbox = state
        aliases = await asyncio.to_thread(find_aliases, classifier, purchase_index(titles), icloud,
                                          seen_alice, seen_icloud, outbox)
        return len(titles), store.reconcile_shopping(titles, int(time.time()), aliases, expected_icloud=icloud)

    count, queued = await reconcile()
    incoming, outgoing = queued or (0, 0)
    for _ in range(5):
        if queued is None or not (job := store.claim_alice_write(int(time.time()))):
            break
        key, title = job
        try:
            # Use the pinned transport without its automatic reconnect and replay of text commands.
            await dialog._send(f"Добавь в список покупок {alice_title(title)}", timeout=16)
        except not_sent:
            store.retry_alice_write(key)
            raise
        except Exception as error:
            LOG.warning("Alice shopping write not acknowledged (%s)", type(error).__name__)
        count, queued = await reconcile()
        if queued:
            incoming += queued[0]
            outgoing += queued[1]
    return count, incoming, outgoing


async def poll(credential, store, classifier, max_item, max_items):
    from aiohttp import ClientConnectorError, ClientSession, ClientTimeout
    from alice_vendor.yandex_dialog import YandexDialog
    from alice_vendor.yandex_session import YandexSession

    logging.getLogger("alice_vendor").disabled = True
    logging.getLogger("alice_vendor.yandex_session").disabled = True
    config = json.loads(credential.read_text())
    token = config["x_token"]
    async with ClientSession(timeout=ClientTimeout(total=25)) as http:
        session = YandexSession(http, x_token=token)
        dialog = YandexDialog(session, config["device_id"], config["platform"])
        healthy = False
        failures = 0
        while True:
            try:
                if not healthy and not await session.login_token(token):
                    raise PermissionError()
                count, incoming, outgoing = await sync_once(dialog, store, classifier, max_item, max_items,
                                                            not_sent=(ClientConnectorError,))
                if not healthy or incoming or outgoing:
                    LOG.info("Alice shopping sync read %d items, queued %d for iCloud and %d for Alice",
                             count, incoming, outgoing)
                healthy = True
                failures = 0
            except Exception as error:
                healthy = False
                failures += 1
                if failures == 1 or failures % 10 == 0:
                    LOG.warning("Alice shopping import failed (%s)", type(error).__name__)
            await asyncio.sleep(60 if failures < 3 else 300)


def start(credential, store, classifier, max_item, max_items):
    def run():
        try:
            asyncio.run(poll(credential, store, classifier, max_item, max_items))
        except Exception as error:
            LOG.error("Alice shopping import could not start (%s)", type(error).__name__)

    Thread(target=run, name="alice-shopping-import", daemon=True).start()
