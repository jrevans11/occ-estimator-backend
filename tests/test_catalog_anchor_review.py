"""Tests for catalog_anchor_review.py (offline catalog vs rate-anchor match)."""
import csv
import os
import tempfile
import unittest

import catalog_anchor_review as car
import rate_anchors as ra


def _item(name, cost, unit="Each", code="Framing", kind="M", item_id="X1"):
    return {"id": item_id, "name": name, "unit_cost": str(cost), "unit": unit, "cost_code": code, "type": kind}


def _row(**kw):
    base = {"anchor_id": "R999", "trade": "t", "cost_code": "Framing", "scope_item": "Thing (material)",
            "kind": ra.UNIT_RATE, "source": "supplier", "unit": "EA", "low": 10.0, "high": 20.0,
            "typical": 15.0, "recent": 15.0, "lines": 5, "recent_date": "2026-01-01", "recent_vendor": "84 Lumber"}
    base.update(kw)
    return base


class CatalogNamesClassifyTests(unittest.TestCase):
    def test_catalog_board_names_reach_the_board_anchors(self):
        self.assertEqual(ra.classify("lumber_building_materials", "2x4x8 PT", "supplier")[0], "Treated lumber (material)")
        self.assertEqual(ra.classify("lumber_building_materials", "2x6x16 ft. PT", "supplier")[0], "Treated lumber (material)")
        self.assertEqual(ra.classify("lumber_building_materials", "2x4x10 Dimensional Lumber", "supplier")[0],
                         "Studs / KD dimensional lumber (material)")
        self.assertEqual(ra.classify("finish_carpentry", "1x6x8 Primed PFJ Board", "supplier")[0],
                         "Primed finger-joint board (material)")


class MatchTests(unittest.TestCase):
    def test_pt_board_priced_from_its_own_per_foot_anchor(self):
        rows = ra.load_anchors()
        m = car.match(_item("2x4x8 PT", 6.19), rows)
        self.assertIsNotNone(m)
        r, suggested, note = m
        self.assertEqual(r["unit"], "LF")
        self.assertIn("2x4", r["scope_item"])
        self.assertIn("Treated", r["scope_item"])
        self.assertAlmostEqual(suggested, r["recent"] * 8, places=2)
        self.assertTrue(note.startswith("Per-LF"))

    def test_box_roll_and_bag_units_are_skipped(self):
        rows = ra.load_anchors()
        for unit in ("Box", "Roll", "Bag"):
            self.assertIsNone(car.match(_item("Deck screws", 40, unit=unit), rows))


class ConfidenceTests(unittest.TestCase):
    def test_more_than_three_times_off_is_left_out(self):
        self.assertIsNone(car.confidence(_row(), 100.0, 20.0, ""))
        self.assertIsNone(car.confidence(_row(), 5.0, 20.0, ""))

    def test_generic_buckets_are_left_out(self):
        self.assertIsNone(car.confidence(_row(scope_item="Plumbing parts (material)"), 15.0, 15.0, ""))

    def test_strong_needs_lines_tight_range_and_close_price(self):
        self.assertEqual(car.confidence(_row(), 15.0, 14.0, ""), "Strong")
        self.assertEqual(car.confidence(_row(lines=2), 15.0, 14.0, ""), "Check")
        self.assertEqual(car.confidence(_row(low=5.0, high=50.0), 15.0, 14.0, ""), "Check")
        self.assertEqual(car.confidence(_row(kind=ra.JOB_COMPARABLE), 15.0, 14.0, ""), "Check")
        self.assertEqual(car.confidence(_row(), 15.0, 0.0, ""), "Check")

    def test_per_foot_board_match_is_strong_when_close(self):
        self.assertEqual(car.confidence(_row(), 10.0, 12.0, "Per-LF anchor x 8 ft"), "Strong")
        self.assertEqual(car.confidence(_row(), 10.0, 25.0, "Per-LF anchor x 8 ft"), "Check")


class HeadWordTests(unittest.TestCase):
    def test_head_word_must_be_in_the_anchor(self):
        self.assertTrue(car.shares_a_word("Double Pane Window", "Window unit (material)"))
        self.assertTrue(car.shares_a_word("Crown 45 PFJ Moulding", "Molding - base, shoe, casing, crown, stool (material)"))
        self.assertFalse(car.shares_a_word("Window Well Cover", "Window unit (material)"))


class MainTests(unittest.TestCase):
    def test_writes_review_and_marks_reno_items(self):
        with tempfile.TemporaryDirectory() as d:
            src, dest, reno = (os.path.join(d, n) for n in ("c.tsv", "r.csv", "reno.txt"))
            with open(src, "w", encoding="utf-8") as f:
                f.write("A1\t2x4x8 PT\t6.19\tEach\tFraming\tM\n")
                f.write("A1\t2x4x8 PT\t6.19\tEach\tFraming\tM\n")   # duplicate page row
                f.write("B2\t2x6x8 PT\t9.68\tEach\tFraming\tM\n")
            with open(reno, "w", encoding="utf-8") as f:
                f.write("B2\n")
            car.main(src, dest, reno)
            with open(dest, newline="", encoding="utf-8") as f:
                out = list(csv.DictReader(f))
        self.assertEqual(sorted(r["item_id"] for r in out), ["A1", "B2"])
        self.assertEqual({r["item_id"]: r["in_reno_template"] for r in out}, {"A1": "", "B2": "yes"})


if __name__ == "__main__":
    unittest.main()
