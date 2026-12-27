import sqlite3
import unittest

from preferences import choose, initialize, ranked, save_family_rule


def offer(code, sku, product, *, available=True, properties=()):
    return dict(code=code, sku=sku, product=product, available=available, properties=properties)


class PreferenceTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.lamber = offer("C1", "11", "lamber-classic-230g")
        self.other = offer("C2", "12", "russian-cheese-200g")
        self.position = dict(intent="сыр", offers=[self.other, self.lamber])
        self.catalog = dict(retailer="5ka", positions=[self.position])

    def test_retailer_choice_overrides_family_choice_for_that_retailer(self):
        choose(self.db, self.catalog, "C1", "all")
        choose(self.db, self.catalog, "C2", "retailer")
        self.assertEqual(ranked(self.db, "5ka", self.position), [self.other, self.lamber])
        same_product = dict(self.lamber, sku="882")
        elsewhere = dict(self.position, offers=[self.other, same_product])
        self.assertEqual(ranked(self.db, "another-retailer", elsewhere), [same_product, self.other])

    def test_once_and_unavailable_do_not_change_preferences(self):
        choose(self.db, self.catalog, "C1", "once")
        self.assertEqual(ranked(self.db, "5ka", self.position), [self.other, self.lamber])
        choose(self.db, self.catalog, "C1", "retailer")
        without_stock = dict(self.position, offers=[self.other, dict(self.lamber, available=False)])
        self.assertEqual(ranked(self.db, "5ka", without_stock), [self.other])
        self.assertEqual(ranked(self.db, "5ka", self.position), [self.lamber, self.other])

    def test_choice_preserves_required_properties_and_lower_priorities(self):
        lactose_free = offer("L1", "21", "verified-lactose-free", properties=["lactose-free"])
        self.position.update(requires=["lactose-free"], offers=[self.other, lactose_free])
        self.assertEqual(ranked(self.db, "5ka", self.position), [lactose_free])
        with self.assertRaises(ValueError):
            choose(self.db, self.catalog, "C2", "retailer")
        another = offer("L2", "22", "another-lactose-free", properties=["lactose-free"])
        self.position["offers"].append(another)
        for code in ("L1", "L2", "L1"):
            choose(self.db, self.catalog, code, "all")
        self.assertEqual(ranked(self.db, "5ka", self.position), [lactose_free, another])

    def test_family_ingredients_override_an_older_store_choice(self):
        plain = offer("P1", "31", "p1", properties=["children-puree", "banana-free"])
        banana = offer("P2", "32", "p2", properties=["children-puree", "banana"])
        unknown = offer("P3", "33", "p3", properties=["children-puree"])
        position = dict(intent="детское пюре", offers=[banana, plain, unknown])
        catalog = dict(retailer="5ka", positions=[position])
        choose(self.db, catalog, "P2", "retailer")
        save_family_rule(self.db, position["intent"], requires=["children-puree", "banana-free"])
        self.assertEqual(ranked(self.db, "5ka", position), [plain])
        with self.assertRaises(ValueError):
            choose(self.db, catalog, "P2", "once")

    def test_family_alternatives_apply_in_order_across_catalogs(self):
        chips = offer("B1", "1", "chips", properties=["preferred-chips"])
        meat = offer("B2", "2", "meat", properties=["meat-snack"])
        squid = offer("B3", "3", "squid", properties=["squid-snack"])
        nuts = offer("B4", "4", "nuts", properties=["nuts"])
        position = dict(intent="закуска", offers=[nuts, squid, meat, chips])
        save_family_rule(self.db, position["intent"], alternatives=["preferred-chips", "meat-snack", "squid-snack"])
        self.assertEqual(ranked(self.db, "5ka", position), [chips, meat, squid])
        elsewhere = dict(position, offers=[squid, meat, dict(chips, available=False)])
        self.assertEqual(ranked(self.db, "another-retailer", elsewhere), [meat, squid])


if __name__ == "__main__":
    unittest.main()
