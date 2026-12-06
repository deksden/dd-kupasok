import asyncio
import json
import logging
import re
from threading import Thread


LOG = logging.getLogger(__name__)
QUERIES = ("Покажи список покупок", "Что в моём списке покупок")
ENTRY = re.compile(r"^\s*([1-9][0-9]*)\)\s+(.+?)\s*$")
EMPTY = re.compile(
    r"(?:\bсписок покупок (?:пока )?пуст\b|\bв (?:вашем |твоём |моём )?списке покупок "
    r"(?:пока )?(?:пусто|ничего нет|нет ни одного (?:товара|пункта)|0 товаров)\b)",
    re.IGNORECASE,
)


class UnrecognizedList(Exception):
    pass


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


async def poll(credential, store, max_item, max_items):
    from aiohttp import ClientSession, ClientTimeout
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
                titles = await fetch_list(dialog, max_item, max_items)
                added = store.import_alice_shopping(titles)
                if not healthy or added:
                    LOG.info("Alice shopping import read %d items, queued %d", len(titles), added)
                healthy = True
                failures = 0
            except Exception as error:
                healthy = False
                failures += 1
                if failures == 1 or failures % 10 == 0:
                    LOG.warning("Alice shopping import failed (%s)", type(error).__name__)
            await asyncio.sleep(60 if failures < 3 else 300)


def start(credential, store, max_item, max_items):
    def run():
        try:
            asyncio.run(poll(credential, store, max_item, max_items))
        except Exception as error:
            LOG.error("Alice shopping import could not start (%s)", type(error).__name__)

    Thread(target=run, name="alice-shopping-import", daemon=True).start()
