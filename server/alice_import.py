import asyncio
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from threading import Thread
from urllib.error import URLError

from classification import decorated
from shopping_rules import BUILTIN_RULES, literal_purchase_key, purchase_signature


LOG = logging.getLogger(__name__)
QUERIES = ("Покажи список покупок", "Что в моём списке покупок")
ENTRY = re.compile(r"^\s*([1-9][0-9]*)\)\s+(.+?)\s*$")
ITEM_COUNT = re.compile(r"\b(\d+)\s+товар(?:ов|а)?\s*:", re.IGNORECASE)
ALICE_SINGLE_ITEM = re.compile(r"[\w .%()×+\-–—]+")
EMPTY = re.compile(
    r"(?:\bсписок покупок (?:пока )?пуст\b|\bв (?:вашем |твоём |моём )?списке покупок "
    r"(?:пока )?(?:пусто|ничего нет|нет ни одного (?:товара|пункта)|0 товаров)\b)",
    re.IGNORECASE,
)


class UnrecognizedList(Exception):
    pass


@dataclass
class ShoppingComparison:
    aliases: set = field(default_factory=set)
    deferred_alice: set = field(default_factory=set)
    deferred_icloud: set = field(default_factory=set)


def compare_lists(classifier, alice, icloud, seen_alice, seen_icloud, outbox, rules=BUILTIN_RULES):
    if not classifier.key:
        return ShoppingComparison()
    model = classifier.model_chain()
    local = icloud | outbox
    new_alice = alice.keys() - seen_alice - local.keys()
    new_icloud = ((icloud.keys() - seen_icloud) | outbox.keys()) - alice.keys()
    if not (new_alice or new_icloud):
        return ShoppingComparison()
    titles = alice | local
    groups = {key: decorated(title, rules)["groupID"] for key, title in titles.items()}
    signatures = {key: purchase_signature(title) for key, title in titles.items()}
    candidates = {}
    for target, changed, from_alice in ((local, new_alice, True), (alice, new_icloud, False)):
        for key in changed:
            matches = []
            for other in target:
                if signatures[key] != signatures[other]:
                    continue
                similarity = SequenceMatcher(None, key, other, autojunk=False).ratio()
                if similarity >= 0.55 or (similarity >= 0.45 and groups[key] == groups[other] != "unknown"):
                    matches.append((similarity, other))
            for similarity, other in sorted(matches, reverse=True)[:3]:
                pair = (other, key) if from_alice else (key, other)
                candidates[pair] = similarity
    ordered = sorted(candidates, key=lambda pair: (-candidates[pair], pair))
    matches, uncertain = set(), set()
    for offset in range(0, len(ordered), 16):
        batch = ordered[offset:offset + 16]
        pairs = tuple((titles[first], titles[second]) for first, second in batch)
        try:
            verdicts = classifier.judge_purchases(pairs, model, rules.model_guidance)
        except (URLError, OSError, ValueError, KeyError, TypeError, AttributeError):
            LOG.warning("Shopping comparison model unavailable")
            uncertain.update(ordered[offset:])
            break
        for edge, verdict in zip(batch, verdicts, strict=True):
            if verdict == "same":
                matches.add(edge)
            elif verdict == "uncertain":
                uncertain.add(edge)

    counts_icloud = Counter(first for first, _ in matches)
    counts_alice = Counter(second for _, second in matches)
    aliases = {edge for edge in matches if counts_icloud[edge[0]] == counts_alice[edge[1]] == 1}
    unresolved = uncertain | (matches - aliases)
    return ShoppingComparison(aliases,
                              ({second for _, second in unresolved} - {second for _, second in aliases}) & new_alice,
                              ({first for first, _ in unresolved} - {first for first, _ in aliases}) & new_icloud)


def parse_list(text, max_item, max_items, *, require_count=False):
    lines = text.splitlines()
    entries = [match.groups() for line in lines if (match := ENTRY.fullmatch(line))]
    counts = {int(match[1]) for line in lines if not ENTRY.fullmatch(line)
              for match in ITEM_COUNT.finditer(line)}
    if entries:
        complete = counts == {len(entries)} if counts or require_count else True
        if complete and len(entries) <= max_items and all(
            number == str(index) and len(title) <= max_item and title.strip()
            for index, (number, title) in enumerate(entries, 1)
        ):
            return [title for _, title in entries]
    elif not counts - {0} and EMPTY.search(text):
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


async def corroborate_removals(dialog, titles, max_item, max_items):
    from alice_vendor.yandex_dialog import YandexDialogError

    expected = Counter(titles)
    for query in QUERIES:
        try:
            snapshot = parse_list(await dialog.send(query, timeout=16), max_item, max_items, require_count=True)
        except (UnrecognizedList, YandexDialogError, OSError, TimeoutError):
            return False
        if Counter(snapshot) != expected:
            return False
    return True


async def clean_alice_duplicates(dialog, store, classifier, titles, max_item, max_items):
    async def verify_keeper(keeper, current):
        key = literal_purchase_key(keeper)
        if not any(literal_purchase_key(title) == key for title in current):
            try:
                await dialog._send(f"Добавь в список покупок {keeper}", timeout=16)
            except Exception as error:
                LOG.warning("Alice duplicate recovery write not acknowledged (%s)", type(error).__name__)
            current = await fetch_list(dialog, max_item, max_items)
            if not any(literal_purchase_key(title) == key for title in current):
                raise UnrecognizedList()
        store.finish_alice_deduplication()
        return current

    if keeper := store.alice_duplicate_keeper():
        return await verify_keeper(keeper, titles)
    rules = store.shopping_rules()
    pairs = await asyncio.to_thread(classifier.duplicate_plan, titles, rules)
    for keep, remove in pairs:
        keeper, duplicate = titles[keep], titles[remove]
        if not all(ALICE_SINGLE_ITEM.fullmatch(title) and not re.search(r"\bи\b", title, re.IGNORECASE)
                   for title in (keeper, duplicate)):
            continue
        latest = await fetch_list(dialog, max_item, max_items)
        if Counter(latest) != Counter(titles) or store.shopping_rules().revision != rules.revision:
            return latest
        # Name-based deletion can remove every identical row. Keep enough state to restore one on restart.
        store.begin_alice_deduplication(keeper)
        try:
            await dialog._send(f"Удали из списка покупок {duplicate}", timeout=16)
        except Exception as error:
            LOG.warning("Alice duplicate removal not acknowledged (%s)", type(error).__name__)
        after = await fetch_list(dialog, max_item, max_items)
        confirmed = await verify_keeper(keeper, after)
        if Counter(confirmed) != Counter(latest):
            LOG.info("Alice shopping duplicates reconciled")
        return confirmed
    return titles


def possible_purchase_matches(title, others, rules):
    key = rules.key(title)
    signature = purchase_signature(title)
    return [other for other in rules.index(others).values()
            if purchase_signature(other) == signature
            and (sorted(key.split()) == sorted(rules.key(other).split())
                 or SequenceMatcher(None, key, rules.key(other), autojunk=False).ratio() >= 0.80)]


async def apply_icloud_removals(dialog, store, titles, max_item, max_items):
    rules = store.shopping_rules()
    for job_id, target in store.pending_alice_removals(int(time.time())):
        key = literal_purchase_key(target)
        matches = [title for title in titles if literal_purchase_key(title) == key]
        if not matches:
            continue
        name = matches[0]
        phrase = re.compile(r"(?<!\w)" + re.escape(key) + r"(?!\w)")
        unsafe = (not ALICE_SINGLE_ITEM.fullmatch(name) or re.search(r"\bи\b", name, re.IGNORECASE)
                  or any(phrase.search(literal_purchase_key(title))
                         for title in titles if literal_purchase_key(title) != key))
        if not store.claim_alice_removal(job_id, int(time.time()), rules.revision, 60 if unsafe else 15) or unsafe:
            continue
        before = Counter(titles)
        try:
            await dialog._send(f"Удали из списка покупок {name}", timeout=16)
        except Exception as error:
            LOG.warning("Alice reminder removal not acknowledged (%s)", type(error).__name__)
        titles = await fetch_list(dialog, max_item, max_items)
        after = Counter(titles)
        if before - after == Counter(matches) and not any(literal_purchase_key(title) == key for title in titles):
            store.finish_alice_removal(job_id)
        elif (before - after) - Counter(matches):
            LOG.warning("Alice removal also changed other shopping rows")
            break
    return titles


async def clear_bought_from_alice(dialog, store, titles, max_item, max_items, *, classifier=None):
    rules = store.shopping_rules()
    changes = 0
    for item_id, title, purchased_at in store.pending_alice_purchases():
        key = rules.key(title)
        while changes < 5:
            opened, _, _ = store.read()
            if key in rules.index(opened):
                store.finish_alice_purchase(item_id, purchased_at)
                break
            matches = [item for item in titles if rules.key(item) == key]
            if not matches and classifier and classifier.key:
                candidates = possible_purchase_matches(title, titles, rules)
                if len(candidates) > 1:
                    break
                if candidates:
                    try:
                        verdicts = await asyncio.to_thread(
                            classifier.judge_purchases, tuple((title, candidate) for candidate in candidates),
                            classifier.model_chain(), rules.model_guidance, 0.98)
                    except (URLError, OSError, ValueError, KeyError, TypeError, AttributeError):
                        LOG.warning("Alice purchase comparison unavailable")
                        break
                    if "uncertain" in verdicts:
                        break
                    keys = {rules.key(candidate) for candidate, verdict in zip(candidates, verdicts, strict=True)
                            if verdict == "same"}
                    matches = [item for item in titles if rules.key(item) in keys]
            if not matches:
                store.finish_alice_purchase(item_id, purchased_at)
                break
            target = next((item for item in matches if ALICE_SINGLE_ITEM.fullmatch(item)
                           and not re.search(r"\bи\b", item, re.IGNORECASE)), None)
            if target is None:
                break
            # A fresh check also cancels work if the item was unchecked while the list was being read.
            opened, _, _ = store.read()
            if ((item_id, title, purchased_at) not in store.pending_alice_purchases()
                    or store.shopping_rules().revision != rules.revision):
                break
            if possible_purchase_matches(title, opened, rules) or possible_purchase_matches(target, opened, rules):
                store.finish_alice_purchase(item_id, purchased_at)
                break
            try:
                await dialog._send(f"Удали из списка покупок {target}", timeout=16)
            except Exception as error:
                LOG.warning("Alice purchased item removal not acknowledged (%s)", type(error).__name__)
            changes += 1
            fresh = await fetch_list(dialog, max_item, max_items)
            target_key = rules.key(target)
            remaining = sum(rules.key(item) == target_key for item in fresh)
            titles = fresh
            if remaining == 0:
                store.finish_alice_purchase(item_id, purchased_at)
                break
            if remaining >= len(matches):
                break
    if changes:
        LOG.info("Alice purchased items cleanup attempted %d changes", changes)
    return titles


async def sync_once(dialog, store, classifier, max_item, max_items, not_sent=()):
    async def reconcile(clean=False):
        titles = await fetch_list(dialog, max_item, max_items)
        store.record_alice_poll(int(time.time()))
        if clean:
            observed = titles
            verify_deletion = store.should_confirm_alice_removals(titles, int(time.time()))
            corroborated = verify_deletion and await corroborate_removals(dialog, titles, max_item, max_items)
            try:
                titles = await clean_alice_duplicates(dialog, store, classifier, titles, max_item, max_items)
            except Exception as error:
                LOG.warning("Alice duplicate cleanup postponed (%s)", type(error).__name__)
                titles = await fetch_list(dialog, max_item, max_items)
            titles = await apply_icloud_removals(dialog, store, titles, max_item, max_items)
            titles = await clear_bought_from_alice(dialog, store, titles, max_item, max_items, classifier=classifier)
        state = store.shopping_comparison(int(time.time()))
        if not state:
            return len(titles), None
        icloud, seen_icloud, seen_alice, outbox, rules, _ = state
        comparison = await asyncio.to_thread(compare_lists, classifier, rules.index(titles), icloud,
                                             seen_alice, seen_icloud, outbox, rules)
        if clean:
            # A newly recognized spelling is evidence against a deletion. Only stable literal links can issue one.
            alternatives = [icloud[left] for left, _ in comparison.aliases if left in icloud]
            store.observe_alice_removals(observed + titles + alternatives, int(time.time()),
                                         corroborated and not comparison.deferred_alice)
        return len(titles), store.reconcile_shopping(
            titles, int(time.time()), comparison.aliases, expected_icloud=icloud, expected_rules=rules.revision,
            deferred_alice=comparison.deferred_alice, deferred_icloud=comparison.deferred_icloud)

    count, queued = await reconcile(clean=True)
    incoming, outgoing = queued or (0, 0)
    for _ in range(5):
        sent_at = int(time.time())
        if queued is None or not (job := store.claim_alice_write(sent_at)):
            break
        _, title = job
        try:
            # Use the pinned transport without its automatic reconnect and replay of text commands.
            await dialog._send(f"Добавь в список покупок {store.shopping_rules().alice_add_title(title)}", timeout=16)
        except not_sent:
            store.retry_alice_write(title, sent_at, int(time.time()))
            LOG.warning("Alice shopping write connection unavailable; retry scheduled")
            continue
        except Exception as error:
            LOG.warning("Alice shopping write not acknowledged (%s)", type(error).__name__)
        count, queued = await reconcile()
        if queued:
            incoming += queued[0]
            outgoing += queued[1]
    return count, incoming, outgoing


async def poll(credential, store, classifier, max_item, max_items, manual_sync):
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
            request_id = await asyncio.to_thread(manual_sync.begin_alice)
            draining = False
            try:
                if not healthy:
                    http.cookie_jar.clear()
                    if not await session.login_token(token):
                        raise PermissionError()
                pending_before = len(store.pending_alice_purchases())
                count, incoming, outgoing = await sync_once(dialog, store, classifier, max_item, max_items,
                                                            not_sent=(ClientConnectorError,))
                if incoming or store.sync_status(True)["waitingForICloud"]:
                    manual_sync.wake_mac()
                manual_sync.finish_alice(request_id, failed=False)
                draining = (0 < len(store.pending_alice_purchases()) < pending_before
                            or store.has_active_alice_writes(int(time.time())))
                if not healthy or incoming or outgoing:
                    LOG.info("Alice shopping sync read %d items, queued %d for iCloud and %d for Alice",
                             count, incoming, outgoing)
                healthy = True
                failures = 0
            except Exception as error:
                healthy = False
                failures += 1
                store.record_alice_poll(int(time.time()), failed=True)
                manual_sync.finish_alice(request_id, failed=True)
                if failures == 1 or failures % 10 == 0:
                    LOG.warning("Alice shopping import failed (%s)", type(error).__name__)
            delay = 5 if draining else 10 if failures == 1 else 30 if failures == 2 else 60
            await asyncio.to_thread(manual_sync.wait_for_alice, delay)


def start(credential, store, classifier, max_item, max_items, manual_sync):
    def run():
        try:
            asyncio.run(poll(credential, store, classifier, max_item, max_items, manual_sync))
        except Exception as error:
            LOG.error("Alice shopping import could not start (%s)", type(error).__name__)
            store.record_alice_poll(int(time.time()), failed=True)

    Thread(target=run, name="alice-shopping-import", daemon=True).start()
