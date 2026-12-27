import sqlite3
import unittest

from preferences import choose, initialize, ranked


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


if __name__ == "__main__":
    unittest.main()
