"""Tests for the ballpark compare view (ballpark_compare.py)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ballpark_compare as bc  # noqa: E402


def item(price, group, code="", cost=None):
    return {"name": "x", "cost": price / 1.28 if cost is None else cost, "price": price,
            "costCode": {"number": code}, "costGroup": {"name": group, "parentCostGroup": None}}


class PhaseFor(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(bc.phase_for("3100 Rough Structure"), "3100")
        self.assertEqual(bc.phase_for("3900 Tile Prep"), "3900")
        self.assertEqual(bc.phase_for("4590"), "4500")
        self.assertEqual(bc.phase_for("5610"), "5600")
        self.assertEqual(bc.phase_for("6000"), "5900")
        self.assertEqual(bc.phase_for("6250"), "6200")
        self.assertIsNone(bc.phase_for("110"))
        self.assertIsNone(bc.phase_for("Change Orders"))


class Compare(unittest.TestCase):
    def test_flags_and_totals(self):
        existing = bc.summarize([
            item(600, "2001 Excavation and Foundation"),
            item(40000, "4100 Roofing"),
            item(50, "4100 Roofing"),
            item(11520, "4200 Masonry"),
            item(1536, "Change Orders", code="110"),
        ])
        result = {"total_cost": 100, "total_price": 200, "phases": [
            {"number": "2001", "name": "Excavation and Foundation", "cost": 45000, "price": 58000},
            {"number": "4100", "name": "Roofing", "cost": 32000, "price": 41000},
            {"number": "5400", "name": "Cabinetry", "cost": 50000, "price": 65000},
        ]}
        out = bc.compare(result, existing)
        rows = {r["number"]: r for r in out["rows"]}
        self.assertEqual(rows["2001"]["flag"], "low")
        self.assertEqual(rows["4100"]["flag"], "close")
        self.assertEqual(rows["4100"]["small_lines"], 1)
        self.assertEqual(rows["5400"]["flag"], "missing")
        self.assertEqual(rows["4200"]["flag"], "extra")
        self.assertEqual(rows["other"]["budget_price"], 1536)
        self.assertEqual([r["number"] for r in out["rows"]], ["2001", "4100", "4200", "5400", "other"])
        self.assertEqual(out["gaps"], 2)
        self.assertEqual(out["gap_price"], (58000 - 600) + 65000)


if __name__ == "__main__":
    unittest.main()
