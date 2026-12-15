"""Rate anchors: the builder (build_rate_anchors.py), the shared rules and
prompt text (rate_anchors.py) and the closing-repair range check."""
import csv
import os
import shutil
import tempfile
import unittest

import build_rate_anchors as build
import estimate_v2_draft as v2
import rate_anchors as ra

SOURCE_FIELDS = ["source_type", "qbo_txn_id", "vendor", "doc_date", "doc_number", "job_number", "job_address",
                 "line_no", "description", "qty", "unit", "unit_price", "amount", "doc_subtotal", "doc_discounts",
                 "doc_surcharges", "doc_delivery", "doc_tax", "doc_total", "doc_amount_paid", "doc_balance_due",
                 "attachment_name", "flags", "trade", "unit_type", "notes", "harvested_at"]


def src_line(**kw):
    row = {k: "" for k in SOURCE_FIELDS}
    row.update({k: str(v) for k, v in kw.items()})
    return row


def anchor(aid, trade, scope, cost_code, kind, source, unit, lines, low, high, recent):
    return {"anchor_id": aid, "trade": trade, "trade_label": ra.trade_label(trade), "scope_item": scope,
            "cost_code": cost_code, "kind": kind, "source": source, "unit": unit, "lines": lines, "jobs": lines,
            "low": low, "high": high, "typical": recent, "recent": recent, "recent_date": "2026-10-01",
            "recent_vendor": "Test Vendor", "vendors": "Test Vendor", "outliers_dropped": 0, "example": "example"}


ANCHORS = [
    anchor("R001", "electrical", "Receptacle / switch / device", "Electrical", ra.JOB_COMPARABLE, "sub", "LS",
           4, 100, 300, 250),
    anchor("R002", "electrical", ra.WHOLE_INVOICE, "Electrical", ra.JOB_COMPARABLE, "sub", "LS", 6, 300, 2000, 900),
    anchor("R003", "plumbing", "Kitchen faucet (material)", "Plumbing", ra.UNIT_RATE, "supplier", "EA",
           3, 150, 300, 220),
    anchor("R004", "plumbing", "Other plumbing", "Plumbing", ra.UNIT_RATE, "sub", "EA", 2, 50, 80, 60),
]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "rate_anchors.csv")
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=build.OUTPUT_FIELDS)
            w.writeheader()
            w.writerows(ANCHORS)
        ra.load_anchors.cache_clear()
        self.addCleanup(ra.load_anchors.cache_clear)


class RulesTests(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(ra.classify("electrical", "Replace 2 receptacles", "sub")[0], "Receptacle / switch / device")
        self.assertEqual(ra.classify("plumbing", "Kitchen faucet Moen 7594", "supplier")[0],
                         "Kitchen faucet (material)")
        self.assertTrue(ra.classify("electrical", "Something nobody wrote a rule for", "sub")[0].startswith("Other "))

    def test_board_dims(self):
        self.assertEqual(ra.board_dims("2X6X16 TRT"), ("2x6", 16))
        self.assertEqual(ra.board_dims("1x10 in. x 8 ft primed board"), ("1x10", 8))
        self.assertEqual(ra.board_dims("8-1/4X12' SMOOTH"), (None, None))

    def test_detect_cost_codes(self):
        codes = ra.detect_cost_codes("Replace GFCI receptacle at kitchen. Toilet runs constantly.")
        self.assertIn("Electrical", codes)
        self.assertIn("Plumbing", codes)


class PromptTests(Base):
    def test_filtered_block_has_only_those_trades(self):
        text = ra.prompt_block({"Electrical"}, path=self.path)
        self.assertIn("RATE ANCHORS (for this job's trades: Electrical)", text)
        self.assertIn("R001", text)
        self.assertNotIn("R003", text)
        self.assertIn("MOST RECENT", text)

    def test_other_rows_and_one_line_rows_are_left_out_of_the_compact_form(self):
        text = ra.prompt_block(None, path=self.path, examples=False, min_lines=4)
        self.assertNotIn("R004", text)   # "Other plumbing"
        self.assertNotIn("R003", text)   # only 3 lines
        self.assertNotIn("e.g.", text)

    def test_missing_file(self):
        self.assertEqual(ra.prompt_block(None, path=os.path.join(self.dir, "nope.csv")), "")
        self.assertEqual(ra.check_estimate({"cost_groups": [{"cost_code": "Electrical", "sub_scope_price": 1}]},
                                           path=os.path.join(self.dir, "nope.csv")), 0)


class RangeCheckTests(Base):
    def check(self, *groups):
        est = {"cost_groups": list(groups)}
        return ra.check_estimate(est, path=self.path), est

    def test_sub_price_inside_the_range_is_quiet(self):
        n, est = self.check({"title": "Electrical", "cost_code": "Electrical", "sub_scope_price": 200,
                             "description": "Scope Includes:\n- Replace one receptacle at the kitchen"})
        self.assertEqual(n, 0)
        self.assertEqual(est["cost_groups"][0]["anchor_review_notes"], [])

    def test_sub_price_outside_the_range_gets_a_note(self):
        n, est = self.check({"title": "Electrical", "cost_code": "Electrical", "sub_scope_price": 2000,
                             "description": "Scope Includes:\n- Replace one receptacle at the kitchen"})
        self.assertEqual(n, 1)
        note = est["cost_groups"][0]["anchor_review_notes"][0]
        self.assertIn("above the anchor range", note)
        self.assertIn("R001", note)

    def test_bundled_sub_visit_compares_to_whole_invoices(self):
        desc = "Scope Includes:\n- Replace receptacle\n- Add GFCI\n- Secure panel cover"
        n, est = self.check({"title": "Electrical", "cost_code": "Electrical", "sub_scope_price": 150,
                             "description": desc})
        self.assertEqual(n, 1)
        self.assertIn("R002", est["cost_groups"][0]["anchor_review_notes"][0])
        self.assertIn("below", est["cost_groups"][0]["anchor_review_notes"][0])

    def test_material_lines(self):
        n, est = self.check({"title": "Plumbing", "cost_code": "Plumbing", "material_lines": [
            {"item": "Kitchen faucet, single handle", "qty": 1, "unit": "EA", "unit_cost": 600},
            {"item": "Kitchen faucet allowance", "qty": 1, "unit": "EA", "unit_cost": 900},
            {"item": "Kitchen faucet, pull-down", "qty": 1, "unit": "EA", "unit_cost": 200}]})
        self.assertEqual(n, 1)
        self.assertIn("Kitchen faucet, single handle", est["cost_groups"][0]["anchor_review_notes"][0])

    def test_unknown_cost_code_and_rerun_do_not_stack(self):
        group = {"title": "Electrical", "cost_code": "Electrical", "sub_scope_price": 2000,
                 "description": "Scope Includes:\n- Replace one receptacle"}
        est = {"cost_groups": [group, {"title": "Gutters", "cost_code": "Gutters", "sub_scope_price": 5}]}
        ra.check_estimate(est, path=self.path)
        ra.check_estimate(est, path=self.path)
        self.assertEqual(len(group["anchor_review_notes"]), 1)
        self.assertEqual(est["cost_groups"][1]["anchor_review_notes"], [])

    def test_notes_reach_the_hidden_notes_item(self):
        group = {"title": "Electrical", "cost_code": "Electrical", "sub_scope_price": 2000,
                 "description": "Scope Includes:\n- Replace one receptacle"}
        ra.check_estimate({"cost_groups": [group]}, path=self.path)
        self.assertTrue(any("Rate anchor check" in f for f in v2._internal_note_flags(group)))


class JobTextTests(unittest.TestCase):
    def test_filters_to_the_addendum_trades(self):
        text = ("Buyer requests: replace GFCI receptacle at the kitchen counter and secure the loose "
                "receptacle cover in the garage. Repair the running toilet in the hall bath. " * 3)
        block = v2.job_rate_anchor_text(addendum_blocks=[{"type": "text", "text": text}])
        self.assertIn("for this job's trades", block)
        self.assertIn("Electrical", block.splitlines()[0])

    def test_no_text_sends_every_trade_compact(self):
        block = v2.job_rate_anchor_text()
        self.assertIn("(all trades)", block)
        self.assertNotIn(" | e.g. ", block)


class BuilderTests(unittest.TestCase):
    def run_build(self, rows):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src, dest = os.path.join(d, "in.csv"), os.path.join(d, "out.csv")
        with open(src, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SOURCE_FIELDS)
            w.writeheader()
            w.writerows(rows)
        return build.main(src, dest)

    def test_supplier_tax_negative_lines_and_lump_sums(self):
        anchors = self.run_build([
            # A Ferguson receipt: $200 faucet, 6% tax on the receipt -> $212 anchor.
            src_line(source_type="receipt", vendor="Ferguson", doc_date="2026-09-01", doc_number="F1", line_no=1,
                     description="Kitchen faucet Moen 7594", qty=1, unit="EA", unit_price=200, amount=200,
                     doc_subtotal=200, doc_tax=12, doc_total=212, flags="itemized", trade="plumbing",
                     unit_type="EA"),
            src_line(source_type="receipt", vendor="Ferguson", doc_date="2026-09-01", doc_number="F1", line_no=2,
                     description="Kitchen faucet return", qty=1, unit="EA", unit_price=-200, amount=-200,
                     doc_subtotal=200, doc_tax=12, doc_total=212, trade="plumbing", unit_type="EA"),
            # A sub's lump-sum line becomes a job comparable, not a unit rate.
            src_line(source_type="bill", vendor="Test Electric", doc_date="2026-10-01", doc_number="E1", line_no=1,
                     description="Replace 2 receptacles and one switch", qty=1, unit_price=350, amount=350,
                     doc_subtotal=350, doc_total=350, flags="itemized|lump_sum", trade="electrical",
                     unit_type="LS"),
        ])
        faucet = [a for a in anchors if a["scope_item"] == "Kitchen faucet (material)"]
        self.assertEqual(len(faucet), 1)
        self.assertAlmostEqual(faucet[0]["recent"], 212, places=2)
        self.assertEqual(faucet[0]["lines"], 1)
        elec = [a for a in anchors if a["trade"] == "electrical"]
        self.assertEqual(len(elec), 1)
        self.assertEqual(elec[0]["kind"], ra.JOB_COMPARABLE)
        self.assertEqual(elec[0]["recent"], 350)


if __name__ == "__main__":
    unittest.main()
