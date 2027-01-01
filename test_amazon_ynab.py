"""Tests for matching, splitting and what gets written to YNAB.

Run with: uv run python -m unittest
No network access; databases live in a temporary directory.
"""

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import amazon_ynab as ay


def txn(id="t1", amount=-20000, date="2026-07-10", **extra):
    return {
        "id": id,
        "amount": amount,
        "date": date,
        "account_id": "acc",
        "payee_name": "Amazon",
        **extra,
    }


def order(id="o1", total=20.0, date="2026-07-08", items=(("Strings", 20.0),)):
    return {
        "order_id": id,
        "date": date,
        "total": total,
        "items": [{"name": n, "price": p} for n, p in items],
    }


def close_databases(test):
    """The script leaves its databases open until it exits; close them after
    the test."""
    connect = sqlite3.connect

    def tracked(*args, **kwargs):
        db = connect(*args, **kwargs)
        test.addCleanup(db.close)
        return db

    patcher = mock.patch.object(sqlite3, "connect", tracked)
    patcher.start()
    test.addCleanup(patcher.stop)


def pairs(matched):
    return {t["id"]: o["order_id"] for t, o in matched}


class MatchTest(unittest.TestCase):
    def test_amount_must_be_equal(self):
        matched, unmatched = ay.match([txn()], [order(total=20.01)])
        self.assertEqual(matched, [])
        self.assertEqual([t["id"] for t in unmatched], ["t1"])

    def test_float_totals_match_milliunits(self):
        for total in (0.1 + 0.2, 23.49, 153.59, 1234.56):
            with self.subTest(total=total):
                t = txn(amount=-round(total * 1000))
                self.assertEqual(len(ay.match([t], [order(total=total)])[0]), 1)

    def test_date_window_boundaries(self):
        cases = {
            "2026-07-12": False,  # two days after the charge
            "2026-07-11": True,  # one day after is tolerated
            "2026-07-10": True,
            "2026-06-10": True,  # exactly 30 days
            "2026-06-09": False,
        }
        for day, expected in cases.items():
            with self.subTest(order_date=day):
                matched, _ = ay.match([txn()], [order(date=day)])
                self.assertEqual(bool(matched), expected)

    def test_custom_window(self):
        matched, _ = ay.match([txn()], [order(date="2026-07-01")], day_window=5)
        self.assertEqual(matched, [])

    def test_closest_order_wins(self):
        orders = [order("far", date="2026-07-01"), order("near", date="2026-07-09")]
        self.assertEqual(pairs(ay.match([txn()], orders)[0]), {"t1": "near"})

    def test_order_before_charge_wins_tie(self):
        orders = [order("after", date="2026-07-11"), order("before", date="2026-07-09")]
        self.assertEqual(pairs(ay.match([txn()], orders)[0]), {"t1": "before"})

    def test_closest_pair_wins_regardless_of_transaction_order(self):
        txns = [txn("late", date="2026-07-20"), txn("early", date="2026-07-10")]
        orders = [order("o1", date="2026-07-09")]
        matched, unmatched = ay.match(txns, orders)
        self.assertEqual(pairs(matched), {"early": "o1"})
        self.assertEqual([t["id"] for t in unmatched], ["late"])

    def test_same_amounts_get_different_orders(self):
        txns = [txn("t1", date="2026-07-10"), txn("t2", date="2026-07-15")]
        orders = [order("o1", date="2026-07-09"), order("o2", date="2026-07-14")]
        self.assertEqual(pairs(ay.match(txns, orders)[0]), {"t1": "o1", "t2": "o2"})

    def test_confirmed_order_is_used_and_reserved(self):
        orders = [order("old", date="2026-01-01"), order("near")]
        matched, _ = ay.match([txn()], orders, confirmed={"t1": "old"})
        self.assertEqual(pairs(matched), {"t1": "old"})

        txns = [txn("t1"), txn("t2")]
        matched, unmatched = ay.match(txns, [order("o1")], confirmed={"t2": "o1"})
        self.assertEqual(pairs(matched), {"t2": "o1"})
        self.assertEqual([t["id"] for t in unmatched], ["t1"])

    def test_confirmed_order_that_is_not_loaded_is_ignored(self):
        matched, _ = ay.match([txn()], [order("o1")], confirmed={"t1": "gone"})
        self.assertEqual(pairs(matched), {"t1": "o1"})


class LateOrderTest(unittest.TestCase):
    def setUp(self):
        close_databases(self)

    def test_candidates_boundaries_and_order(self):
        orders = [
            order("too-old", date="2025-07-09"),  # 366 days
            order("oldest", date="2025-07-10"),  # 365 days
            order("newest", date="2026-06-09"),  # 31 days
            order("automatic", date="2026-06-10"),  # 30 days
            order("used", date="2026-05-01"),
            order("other-amount", date="2026-05-01", total=5.0),
        ]
        found = ay.late_candidates(txn(), orders, {"used"}, 30)
        self.assertEqual(
            [(age, o["order_id"]) for age, o in found], [(31, "newest"), (365, "oldest")]
        )

    def confirm(self, txns, orders, answers):
        matched, log = [], ay.MatchLog(":memory:")
        with (
            mock.patch("builtins.input", side_effect=answers),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rest = ay.confirm_late(matched, txns, orders, 30, log)
        return pairs(matched), [t["id"] for t in rest], log.all()

    def test_confirmed_order_is_remembered_and_not_offered_again(self):
        result = self.confirm(
            [txn("t1"), txn("t2")], [order("old", date="2026-05-01")], ["y"]
        )
        self.assertEqual(result, ({"t1": "old"}, ["t2"], {"t1": "old"}))

    def test_default_answer_is_no(self):
        result = self.confirm([txn()], [order("old", date="2026-05-01")], [""])
        self.assertEqual(result, ({}, ["t1"], {}))


class ScraperTest(unittest.TestCase):
    """Checks our use of the installed amazon-orders version, without a login."""

    def test_orders_are_converted(self):
        from amazonorders.orders import AmazonOrders

        def amazon_order(number, day, total):
            return SimpleNamespace(
                order_number=number,
                order_placed_date=day,
                grand_total=total,
                items=[
                    SimpleNamespace(title="LP", price=15.0),
                    SimpleNamespace(title="Gift", price=None),
                ],
            )

        year = date.today().year
        found = [
            amazon_order("o1", date(year, 1, 2), 16.5),
            amazon_order("no-total", date(year, 1, 1), None),
            amazon_order("too-old", date(year - 1, 12, 31), 16.5),
        ]
        cfg = {"amazon": {"username": "u", "password": "p"}}
        with (
            mock.patch("amazonorders.session.AmazonSession", autospec=True),
            mock.patch.object(AmazonOrders, "__init__", return_value=None),
            # autospec fails if the method or its parameters no longer exist
            mock.patch.object(
                AmazonOrders, "get_orders", autospec=True, return_value=found
            ),
        ):
            orders = ay.orders_from_scraper(cfg, date(year, 1, 1))

        items = [{"name": "LP", "price": 15.0}, {"name": "Gift", "price": 0.0}]
        self.assertEqual(
            orders,
            [
                {"order_id": "o1", "date": f"{year}-01-02", "total": 16.5, "items": items},
                {"order_id": "no-total", "date": f"{year}-01-01", "total": 15.0, "items": items},
            ],
        )


CAT_IDS = {"Music": "c-music", "Home": "c-home", "Books": "c-books"}


class SplitTest(unittest.TestCase):
    def split(self, amount, items):
        """items: (name, price, category)"""
        o = order(items=[(n, p) for n, p, _ in items])
        cats = {n: c for n, _, c in items}
        return ay.build_subtransactions(txn(amount=amount), o, cats, CAT_IDS)

    def test_tax_is_divided_in_proportion_to_prices(self):
        subs = self.split(-44000, [("LP", 30.0, "Music"), ("Mop", 10.0, "Home")])
        self.assertEqual(
            subs,
            [
                {"amount": -33000, "category_id": "c-music", "memo": "LP"},
                {"amount": -11000, "category_id": "c-home", "memo": "Mop"},
            ],
        )

    def test_amounts_are_whole_cents_and_add_up(self):
        for amount in (-10000, -9990, -23490, -100010, -123456780):
            with self.subTest(amount=amount):
                subs = self.split(
                    amount, [("a", 1.0, "Music"), ("b", 1.0, "Home"), ("c", 1.0, "Books")]
                )
                self.assertEqual(sum(s["amount"] for s in subs), amount)
                for s in subs:
                    self.assertLess(s["amount"], 0)
                    self.assertEqual(s["amount"] % 10, 0)

    def test_items_of_one_category_are_combined(self):
        subs = self.split(
            -40000,
            [("LP", 10.0, "Music"), ("Mop", 20.0, "Home"), ("Strings", 10.0, "Music")],
        )
        self.assertEqual([s["amount"] for s in subs], [-20000, -20000])
        self.assertEqual([s["memo"] for s in subs], ["LP; Strings", "Mop"])

    def test_repeated_item_counts_twice_but_is_named_once(self):
        subs = self.split(
            -30000, [("LP", 10.0, "Music"), ("LP", 10.0, "Music"), ("Mop", 10.0, "Home")]
        )
        self.assertEqual([s["amount"] for s in subs], [-20000, -10000])
        self.assertEqual(subs[0]["memo"], "LP")

    def test_memo_is_limited_to_200_characters(self):
        subs = self.split(-20000, [("x" * 300, 1.0, "Music"), ("Mop", 1.0, "Home")])
        self.assertEqual(len(subs[0]["memo"]), 200)

    def test_no_split_possible(self):
        cases = {
            "uncategorized item": [("LP", 1.0, "Music"), ("Mop", 1.0, None)],
            "single category": [("LP", 1.0, "Music"), ("CD", 1.0, "Music")],
            "no prices": [("LP", 0.0, "Music"), ("Mop", 0.0, "Home")],
            "no items": [],
        }
        for name, items in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.split(-20000, items))


class FakeYnab(ay.Ynab):
    """Answers API requests from memory and records the writes."""

    def __init__(self, txns):
        super().__init__("token", "budget")
        self.txns = txns
        self.created = {}
        self.writes = []

    def _req(self, method, path, body=None):
        if method == "GET" and path == "/categories":
            cats = [{"name": n, "id": i} for n, i in CAT_IDS.items()]
            return {"data": {"category_groups": [{"name": "All", "categories": cats}]}}
        if method == "GET" and path.startswith("/transactions?"):
            return {"data": {"transactions": self.txns}}
        if method == "GET":
            split_id = path.removeprefix("/transactions/")
            if split_id not in self.created:
                raise ay.YnabError(404, "not found")
            return {"data": {"transaction": self.created[split_id]}}
        self.writes.append((method, path, body["transaction"]))
        if method == "POST":
            new = {"id": f"split-{len(self.writes)}", "deleted": False}
            self.created[new["id"]] = new
            return {"data": {"transaction": new, "transaction_ids": [new["id"]]}}
        return {"data": {}}


class MainTest(unittest.TestCase):
    """Runs the whole script with a fake YNAB and fixed LLM answers."""

    ANSWERS = {"LP": "Music", "Mop": "Home", "Mystery": None}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        close_databases(self)

    def run_main(self, ynab, orders, *args):
        path = self.dir / "orders.json"
        path.write_text(json.dumps(orders))
        cfg = {
            "ynab": {"token": "t", "budget_id": "b", "payee_patterns": ["amazon"]},
            "llm": {"url": "http://llm.invalid", "model": "m"},
        }
        out = io.StringIO()
        with (
            # main() keeps its databases next to the script
            mock.patch.object(ay, "__file__", str(self.dir / "amazon_ynab.py")),
            mock.patch.object(ay, "load_config", return_value=cfg),
            mock.patch.object(ay, "Ynab", return_value=ynab),
            mock.patch.object(
                ay.Categorizer,
                "_llm_batch",
                lambda _, items: {n: self.ANSWERS[n] for n in items},
            ),
            mock.patch("sys.argv", ["amazon_ynab.py", "--amazon-json", str(path), *args]),
            contextlib.redirect_stdout(out),
        ):
            ay.main()
        return out.getvalue()

    SINGLE = [order(items=[("LP", 20.0)])]
    SPLIT = [order(items=[("LP", 15.0), ("Mop", 5.0)])]

    def test_dry_run_writes_nothing(self):
        for orders in (self.SINGLE, self.SPLIT):
            ynab = FakeYnab([txn()])
            self.assertIn("Dry run", self.run_main(ynab, orders))
            self.assertEqual(ynab.writes, [])

    def test_single_category_updates_transaction_unapproved(self):
        ynab = FakeYnab([txn()])
        self.run_main(ynab, self.SINGLE, "--apply")
        self.assertEqual(
            ynab.writes,
            [
                (
                    "PUT",
                    "/transactions/t1",
                    {"category_id": "c-music", "memo": "LP", "approved": False},
                )
            ],
        )

    def test_split_is_created_unapproved(self):
        ynab = FakeYnab([txn()])
        self.run_main(ynab, self.SPLIT, "--apply")
        [(method, _, body)] = ynab.writes
        self.assertEqual(method, "POST")
        self.assertFalse(body["approved"])
        self.assertNotIn("import_id", body)
        self.assertEqual(body["amount"], -20000)
        self.assertEqual([s["amount"] for s in body["subtransactions"]], [-15000, -5000])

    def test_split_is_not_duplicated_until_deleted(self):
        ynab = FakeYnab([txn()])
        self.run_main(ynab, self.SPLIT, "--apply")
        self.assertIn("split already created", self.run_main(ynab, self.SPLIT, "--apply"))
        self.assertEqual(len(ynab.writes), 1)

        for split in ynab.created.values():
            split["deleted"] = True
        self.run_main(ynab, self.SPLIT, "--apply")
        self.assertEqual(len(ynab.writes), 2)

    def test_uncategorized_item_blocks_write(self):
        ynab = FakeYnab([txn()])
        orders = [order(items=[("LP", 15.0), ("Mystery", 5.0)])]
        self.assertIn("??", self.run_main(ynab, orders, "--apply"))
        self.assertEqual(ynab.writes, [])

    def test_late_order_is_only_suggested(self):
        ynab = FakeYnab([txn()])
        orders = [order(date="2026-05-01", items=[("LP", 20.0)])]
        self.assertIn("possible order", self.run_main(ynab, orders, "--apply"))
        self.assertEqual(ynab.writes, [])

    def test_refunds_and_other_payees_are_ignored(self):
        ynab = FakeYnab([txn("refund", amount=20000), txn("shop", payee_name="Grocer")])
        self.run_main(ynab, self.SINGLE, "--apply")
        self.assertEqual(ynab.writes, [])


if __name__ == "__main__":
    unittest.main()
