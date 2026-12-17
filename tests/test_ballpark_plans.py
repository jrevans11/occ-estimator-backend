"""Plan reading for the Preliminary Ballpark Tool (ballpark_plans.py)."""

import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ballpark_plans as plans  # noqa: E402
import ballpark_scope  # noqa: E402

try:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    HAVE_REPORTLAB = True
except ImportError:      # reportlab is only a test helper
    HAVE_REPORTLAB = False


def make_plan_pdf(pages):
    """pages: [(width_in, height_in, [text lines])] -> PDF bytes."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for w, h, lines in pages:
        c.setPageSize((w * 72, h * 72))
        y = h * 72 - 72
        for line in lines:
            c.setFont("Helvetica", 9)
            c.drawString(72, y, line)
            y -= 14
        # a "floor plan": walls and dimension strings
        c.rect(144, 144, w * 72 - 432, h * 72 - 432)
        for i in range(40):
            c.drawString(150 + i * 40 % int(w * 72 - 500), 160 + (i * 37) % int(h * 72 - 500), f"12'-{i % 12}\"")
        c.showPage()
    c.save()
    return buf.getvalue()


def M(v, method="dimension", sheet="A1.1", note=""):
    return {"value": v, "method": method, "sheet": sheet, "note": note}


class PickFiles(unittest.TestCase):
    def test_skips_paperwork_and_duplicates(self):
        files = [
            {"id": "1", "name": "LA GRACE_PLANS.pdf", "size": 100, "type": "application/pdf", "createdAt": "2026-12-17T01"},
            {"id": "2", "name": "LA GRACE_PLANS.pdf", "size": 100, "type": "application/pdf", "createdAt": "2026-12-17T02"},
            {"id": "3", "name": "Home Inspection Report.pdf", "size": 50, "type": "application/pdf"},
            {"id": "4", "name": "photo.jpg", "size": 50, "type": "image/jpeg"},
            {"id": "5", "name": "Design (1).pdf", "size": 70, "type": "application/pdf", "createdAt": "2026-12-17T00"},
        ]
        chosen, skipped = plans.pick_plan_files(files)
        self.assertEqual([f["id"] for f in chosen], ["2", "5"])
        self.assertTrue(any("duplicate" in s for s in skipped))
        self.assertTrue(any("Inspection" in s for s in skipped))

    def test_job_files_merges_job_and_location(self):
        f1 = {"id": "a", "name": "a.pdf"}
        f2 = {"id": "b", "name": "b.pdf"}
        q = lambda query: {"job": {"files": {"nodes": [f1]}, "location": {"files": {"nodes": [f1, f2]}}}}
        self.assertEqual([f["id"] for f in plans.job_files(q, "J")], ["a", "b"])


class PageReading(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(plans.classify("FIRST FLOOR PLAN  SCALE: 1/4\" = 1'-0\"  A1.1"), "floor_plan")
        self.assertEqual(plans.classify("WINDOW SCHEDULE  MARK SIZE TYPE"), "schedule")
        self.assertEqual(plans.classify("FRONT ELEVATION  REAR ELEVATION"), "elevation")
        self.assertEqual(plans.classify("ELECTRICAL PLAN"), "mep")
        self.assertEqual(plans.classify(""), "no_text")

    def test_scales(self):
        found = plans.scales("SCALE: 1/4\" = 1'-0\"   DETAIL 3/4\"=1'-0\"   SITE SCALE: 1:240")
        labels = [s for s, _ in found]
        self.assertIn('1/4" = 1\'-0"', labels)
        self.assertIn('3/4" = 1\'-0"', labels)
        self.assertIn("1:240", labels)
        self.assertAlmostEqual(dict(found)['1/4" = 1\'-0"'], 0.25)

    def test_sheet_number(self):
        self.assertEqual(plans.sheet_number("FIRST FLOOR PLAN ... SHEET A1.1"), "A1.1")

    def test_tile_grid_covers_page(self):
        cols, rows, dpi, tw, th = plans.tile_grid(36, 24, 150)
        self.assertGreaterEqual(cols * tw * (1 - plans.OVERLAP) + tw * plans.OVERLAP, 36 * 150)
        self.assertGreaterEqual(rows * th * (1 - plans.OVERLAP) + th * plans.OVERLAP, 24 * 150)
        cols, rows, *_ = plans.tile_grid(17, 11, 150)
        self.assertEqual((cols, rows), (2, 2))
        self.assertEqual(plans.tile_grid(11, 8.5, 100)[:2], (1, 1))


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab not installed")
class Rendering(unittest.TestCase):
    def test_renders_tiles_within_limits(self):
        import pypdfium2 as pdfium
        pdf_bytes = make_plan_pdf([
            (36, 24, ["FIRST FLOOR PLAN", "SCALE: 1/4\" = 1'-0\"", "HEATED: 1,240 SF", "A1.1"]),
            (36, 24, ["FRONT ELEVATION", "A2.1"]),
            (17, 11, ["WINDOW SCHEDULE", "W1 3060 DH 6", "A3.1"]),
            (36, 24, ["GENERAL NOTES", "G0.1"]),
        ])
        doc = {"name": "plans.pdf", "pdf": pdfium.PdfDocument(pdf_bytes)}
        pages, blocks, not_shown = plans.plan_images([doc])
        doc["pdf"].close()
        images = [b for b in blocks if b["type"] == "image"]
        self.assertEqual(not_shown, [])
        self.assertEqual(pages[0]["kind"], "floor_plan")
        self.assertIn("tiles at 150 dpi", pages[0]["shown"])
        self.assertIn("whole sheet", pages[3]["shown"])
        self.assertLessEqual(len(images), plans.MAX_IMAGES)
        from PIL import Image
        import base64
        for b in images:
            img = Image.open(io.BytesIO(base64.b64decode(b["source"]["data"])))
            self.assertLessEqual(max(img.size), 2000)
        text = "\n".join(b["text"] for b in blocks if b["type"] == "text")
        self.assertIn("HEATED: 1,240 SF", text)
        self.assertIn("1 ft is about 38 px", text)

    def test_too_many_sheets_fall_back_to_overviews(self):
        import pypdfium2 as pdfium
        pdf_bytes = make_plan_pdf([(36, 24, ["FLOOR PLAN", f"A1.{i}"]) for i in range(12)])
        doc = {"name": "big.pdf", "pdf": pdfium.PdfDocument(pdf_bytes)}
        with mock.patch.object(plans, "MAX_IMAGES", 20):
            pages, blocks, not_shown = plans.plan_images([doc])
        doc["pdf"].close()
        self.assertLessEqual(sum(1 for b in blocks if b["type"] == "image"), 20)
        self.assertTrue(all(p.get("shown") for p in pages))
        self.assertEqual(not_shown, [])

    def test_heavy_page_kills_only_the_child_and_goes_in_as_text(self):
        """A page that blows the memory cap is dropped to text; the rest still render."""
        import tempfile
        pdf_bytes = make_plan_pdf([(36, 24, ["FIRST FLOOR PLAN", f"A1.{i}"]) for i in range(3)])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.pdf")
            with open(path, "wb") as fh:
                fh.write(pdf_bytes)
            head, pages, reason = plans._scan_in_children(path, "p.pdf", 0, tmp, [], {})
            self.assertIsNotNone(head, reason)
            self.assertEqual(len(pages), 3)
            plans.plan_layout(pages)
            real = plans._run_child
            calls = []

            def flaky(cmd, job, tmpdir, timeout=60):
                calls.append(job["start"])
                result = real(cmd, job, tmpdir, timeout)
                if job["start"] == 0:            # the child "dies" on page 2, after page 1 was written
                    with open(job["out"]) as fh:
                        first = fh.read().splitlines()[0]
                    with open(job["out"], "w") as fh:
                        fh.write(first + "\n" + '{"n": 1, "ima')
                    return False, "it needed more than 180 MB of memory", 190.0
                return result
            warnings, stats = [], {}
            with mock.patch.object(plans, "_run_child", flaky):
                rendered, failed = plans._render_in_children([path], pages, tmp, warnings, stats)
        self.assertEqual(failed, {1})
        self.assertEqual(calls, [0, 2])
        self.assertTrue(rendered[0][0] and rendered[2][0])
        self.assertIn("A1.1", warnings[0])
        self.assertIn("read as the PDF page instead", warnings[0])
        blocks, not_shown = plans.build_blocks(pages, rendered, failed)
        self.assertEqual(len(not_shown), 1)
        self.assertIn("too heavy to render", pages[1]["shown"])

    def test_child_over_memory_cap_is_killed(self):
        import tempfile
        pdf_bytes = make_plan_pdf([(36, 24, ["FLOOR PLAN", "A1.1"])])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.pdf")
            with open(path, "wb") as fh:
                fh.write(pdf_bytes)
            with mock.patch.object(plans, "CHILD_RSS_MB", 1):
                ok, reason, _ = plans._run_child("scan", {"path": path, "name": "p", "fi": 0,
                                                          "out": os.path.join(tmp, "o.json")}, tmp)
        self.assertFalse(ok)
        self.assertIn("more than 1 MB", reason)

    def test_read_for_job_end_to_end(self):
        pdf_bytes = make_plan_pdf([(24, 18, ["FIRST FLOOR PLAN", "SCALE: 1/4\" = 1'-0\"", "A1.1"])])
        q = lambda query: {"job": {"files": {"nodes": [
            {"id": "f1", "name": "House Plans.pdf", "size": len(pdf_bytes), "type": "application/pdf",
             "url": "https://cdn.example/f1", "createdAt": "2026-12-17"}]}, "location": {"files": {"nodes": []}}}}
        takeoff = {"buildings": [{"name": "House", "heated_sf": M(1000, "printed")}],
                   "rooms": [{"name": "Kitchen", "length_ft": M(12), "width_ft": M(14), "sf": M(168)},
                             {"name": "Den", "length_ft": M(20), "width_ft": M(15), "sf": M(300)}],
                   "windows": {"count": M(9, "count")}}
        seen = {}

        def fake_call(blocks):
            seen["images"] = sum(1 for b in blocks if b["type"] == "image")
            return json.dumps(takeoff), "end_turn", {"input_tokens": 1000, "output_tokens": 100}, "claude-opus-5-5"

        warnings = []
        out = plans.read_for_job("J", q, warnings, download_fn=lambda url: pdf_bytes, call_fn=fake_call)
        self.assertTrue(out["used"])
        self.assertGreater(seen["images"], 1)
        self.assertEqual(out["files"][0]["pages"], 1)
        # rooms 468 SF of 1000 heated -> flagged
        self.assertTrue(any("add up to 468 SF" in w for w in warnings))
        self.assertIsNotNone(out["cost_usd"])
        block = plans.scope_text(out)
        self.assertIn("PLAN TAKEOFF", block)
        self.assertIn("House Plans.pdf (1 pages)", block)


@unittest.skipUnless(HAVE_REPORTLAB, "reportlab not installed")
class LargeFiles(unittest.TestCase):
    """Plan sets too heavy for pdfium within the cap go to Claude as the PDF itself."""

    def _job(self, name, pdf_bytes):
        return lambda query: {"job": {"files": {"nodes": [
            {"id": "f1", "name": name, "size": len(pdf_bytes), "type": "application/pdf",
             "url": "https://cdn.example/f1", "createdAt": "2026-12-17"}]}, "location": {"files": {"nodes": []}}}}

    def test_scan_skips_a_page_that_kills_the_child(self):
        import tempfile
        pdf_bytes = make_plan_pdf([(36, 24, ["FIRST FLOOR PLAN", f"A1.{i}"]) for i in range(4)])
        real = plans._run_child

        def flaky(cmd, job, tmpdir, timeout=60):
            result = real(cmd, job, tmpdir, timeout)
            if cmd == "scan" and job["start"] == 0:      # dies on page 3 after pages 1-2 were written
                with open(job["out"]) as fh:
                    lines = fh.read().splitlines()
                with open(job["out"], "w") as fh:
                    fh.write("\n".join(lines[:3]) + "\n" + '{"fi": 0, "ind')
                return False, "it needed more than 300 MB of memory", 310.0
            return result
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "p.pdf")
            with open(path, "wb") as fh:
                fh.write(pdf_bytes)
            warnings = []
            with mock.patch.object(plans, "_run_child", flaky):
                head, pages, _ = plans._scan_in_children(path, "p.pdf", 0, tmp, warnings, {})
        self.assertEqual(head["pages_total"], 4)
        self.assertEqual([p["index"] for p in pages], [0, 1, 2, 3])
        self.assertEqual([bool(p.get("heavy")) for p in pages], [False, False, True, False])
        self.assertTrue(any("A3" not in w and "too heavy" in w for w in warnings))
        plans.plan_layout(pages)
        self.assertEqual(pages[2]["plan"][0], "skip")

    def test_heavy_page_goes_in_as_a_pdf_cut(self):
        pdf_bytes = make_plan_pdf([(36, 24, ["FIRST FLOOR PLAN", f"A1.{i}"]) for i in range(3)])
        real = plans._run_child

        def flaky(cmd, job, tmpdir, timeout=60):
            result = real(cmd, job, tmpdir, timeout)
            if cmd == "scan" and job["start"] == 0:       # page 2 kills the scan
                with open(job["out"]) as fh:
                    lines = fh.read().splitlines()
                with open(job["out"], "w") as fh:
                    fh.write("\n".join(lines[:2]) + "\n")
                return False, "it needed more than 300 MB of memory", 310.0
            return result
        uploaded, deleted, seen = [], [], {}

        def fake_upload(path, name):
            from pypdf import PdfReader
            uploaded.append(len(PdfReader(path).pages))
            return "file_abc"

        def fake_call(blocks):
            seen["docs"] = [b for b in blocks if b["type"] == "document"]
            seen["text"] = " ".join(b.get("text", "") for b in blocks)
            return json.dumps({"rooms": []}), "end_turn", {"input_tokens": 10, "output_tokens": 10}, "claude-opus-5-5"
        warnings = []
        with mock.patch.object(plans, "_run_child", flaky):
            out = plans.read_for_job("J", self._job("Plans.pdf", pdf_bytes), warnings,
                                     download_fn=lambda url: pdf_bytes, call_fn=fake_call,
                                     upload_fn=fake_upload, delete_fn=deleted.append)
        self.assertTrue(out["used"])
        self.assertEqual(uploaded, [1])                  # only the heavy page was cut out
        self.assertEqual(seen["docs"][0]["source"], {"type": "file", "file_id": "file_abc"})
        self.assertIn("page(s) 2 of the original file", seen["text"])
        self.assertEqual(deleted, ["file_abc"])
        shown = {p["page"]: p["shown"] for p in out["pages"]}
        self.assertEqual(shown[2], "sent as PDF (too heavy to render here)")
        self.assertNotIn("Plans.pdf p.2", out["not_shown"])

    def test_sheet_too_heavy_to_render_goes_in_as_a_pdf_cut(self):
        pdf_bytes = make_plan_pdf([(36, 24, ["SITE PLAN", f"A1.0{i}"]) for i in range(3)])
        real = plans._run_child

        def flaky(cmd, job, tmpdir, timeout=60):
            result = real(cmd, job, tmpdir, timeout)
            if cmd == "render" and job["start"] == 0:     # dies on page 1 before writing anything
                open(job["out"], "w").close()
                return False, "it needed more than 300 MB of memory", 310.0
            return result
        uploaded, seen = [], {}

        def fake_upload(path, name):
            from pypdf import PdfReader
            uploaded.append(len(PdfReader(path).pages))
            return "file_r"

        def fake_call(blocks):
            seen["docs"] = sum(1 for b in blocks if b["type"] == "document")
            seen["images"] = sum(1 for b in blocks if b["type"] == "image")
            return json.dumps({"rooms": []}), "end_turn", {"input_tokens": 10, "output_tokens": 10}, "claude-opus-5-5"
        warnings = []
        with mock.patch.object(plans, "_run_child", flaky):
            out = plans.read_for_job("J", self._job("Plans.pdf", pdf_bytes), warnings,
                                     download_fn=lambda url: pdf_bytes, call_fn=fake_call,
                                     upload_fn=fake_upload, delete_fn=lambda f: None)
        self.assertEqual(uploaded, [1])
        self.assertEqual(seen["docs"], 1)
        self.assertGreater(seen["images"], 0)
        self.assertEqual({p["page"]: p["shown"] for p in out["pages"]}[1], "sent as PDF (too heavy to render here)")

    def test_file_that_wont_open_goes_in_whole(self):
        pdf_bytes = make_plan_pdf([(36, 24, ["COVER", "A0.0"])])
        real = plans._run_child

        def flaky(cmd, job, tmpdir, timeout=60):
            if cmd == "scan":
                return False, "it needed more than 300 MB of memory", 310.0
            return real(cmd, job, tmpdir, timeout)
        seen = {}

        def fake_call(blocks):
            seen["blocks"] = blocks
            return json.dumps({"rooms": []}), "end_turn", {"input_tokens": 10, "output_tokens": 10}, "claude-opus-5-5"
        warnings = []
        with mock.patch.object(plans, "_run_child", flaky):
            out = plans.read_for_job("J", self._job("LA GRACE_COMMUNITY COTTAGES.pdf", pdf_bytes), warnings,
                                     download_fn=lambda url: pdf_bytes, call_fn=fake_call,
                                     upload_fn=lambda p, n: "file_x", delete_fn=lambda f: None)
        self.assertTrue(out["used"])
        self.assertEqual([b["type"] for b in seen["blocks"]], ["text", "document"])
        self.assertTrue(out["files"][0]["sent_as_pdf"])
        self.assertIn("(? pages)", plans.scope_text(out))

    def test_takeoff_retries_without_the_pdf(self):
        pdf_bytes = make_plan_pdf([(36, 24, ["FIRST FLOOR PLAN", f"A1.{i}"]) for i in range(2)])
        real = plans._run_child
        calls = []

        def flaky(cmd, job, tmpdir, timeout=60):
            result = real(cmd, job, tmpdir, timeout)
            if cmd == "scan" and job["start"] == 0:       # page 2 kills the scan
                with open(job["out"]) as fh:
                    lines = fh.read().splitlines()
                with open(job["out"], "w") as fh:
                    fh.write("\n".join(lines[:2]) + "\n")
                return False, "it needed more than 300 MB of memory", 310.0
            return result

        def fake_call(blocks):
            calls.append(sum(1 for b in blocks if b["type"] == "document"))
            if len(calls) == 1:
                raise plans.PlanError("HTTP 400 bad document")
            return json.dumps({"rooms": []}), "end_turn", {"input_tokens": 10, "output_tokens": 10}, "claude-opus-5-5"
        warnings, deleted = [], []
        with mock.patch.object(plans, "_run_child", flaky):
            out = plans.read_for_job("J", self._job("Cottage Plans.pdf", pdf_bytes), warnings,
                                     download_fn=lambda url: pdf_bytes, call_fn=fake_call,
                                     upload_fn=lambda p, n: "file_x", delete_fn=deleted.append)
        self.assertEqual(calls, [1, 0])
        self.assertTrue(any("retried without them" in w for w in warnings))
        self.assertTrue(out["used"])
        self.assertEqual(deleted, ["file_x"])


class Checks(unittest.TestCase):
    def test_room_dimension_mismatch_and_bad_size(self):
        t = {"rooms": [{"name": "Bed 2", "length_ft": M(12), "width_ft": M(11), "sf": M(200)},
                       {"name": "Hall", "length_ft": M(2), "width_ft": M(40)}]}
        flags = plans.check(t)
        self.assertTrue(any("Bed 2 is 12 x 11" in f for f in flags))
        self.assertTrue(any("Hall length of 2 ft" in f for f in flags))
        self.assertEqual(t["checks"], flags)

    def test_room_sum_matches_heated(self):
        t = {"buildings": [{"name": "Cottage", "heated_sf": M(500, "printed")}],
             "rooms": [{"name": "Living", "sf": M(250)}, {"name": "Bed", "sf": M(180)}]}
        self.assertEqual(plans.check(t), [])

    def test_level_bigger_than_box(self):
        t = {"buildings": [{"name": "A", "levels": [{"name": "Main", "printed_sf": M(900, "printed"),
                                                     "overall_length_ft": M(20), "overall_width_ft": M(30)}]}]}
        self.assertTrue(any("prints 900 SF" in f for f in plans.check(t)))

    def test_scaled_and_estimated_are_flagged(self):
        t = {"roof": {"area_sf": M(1400, "scaled", "A2.1", "against the 32'-0\" overall")},
             "kitchen": {"cabinet_lf_base": M(18, "estimated")},
             "windows": {"count": M(9, "count")},
             "conflicts": ["The two sets show different porch depths."], "unreadable": ["A4.2 notes"]}
        flags = plans.check(t)
        self.assertTrue(any("Roof area SF: about 1400 (measured off the drawing on A2.1)" in f for f in flags))
        self.assertTrue(any("Kitchen cabinet LF base: about 18 (estimated on A1.1)" in f for f in flags))
        self.assertFalse(any("windows" in f for f in flags))
        self.assertTrue(any(f.startswith("Plans conflict") for f in flags))
        self.assertTrue(any(f.startswith("Plans unreadable") for f in flags))


class Switches(unittest.TestCase):
    def test_off_switch(self):
        with mock.patch.dict(os.environ, {"BALLPARK_PLANS": "off"}):
            out = plans.read_for_job("J", lambda q: self.fail("should not query"), [])
        self.assertFalse(out["used"])

    def test_no_files_is_quiet(self):
        warnings = []
        out = plans.read_for_job("J", lambda q: {"job": {"files": {"nodes": []}}}, warnings)
        self.assertFalse(out["used"])
        self.assertEqual(warnings, [])

    def test_takeoff_failure_is_a_warning_not_an_error(self):
        if not HAVE_REPORTLAB:
            self.skipTest("reportlab not installed")
        pdf_bytes = make_plan_pdf([(24, 18, ["FLOOR PLAN"])])
        q = lambda query: {"job": {"files": {"nodes": [{"id": "f", "name": "plans.pdf", "size": 1,
                                                         "type": "application/pdf", "url": "u"}]}}}

        def boom(blocks):
            raise plans.PlanError("plan takeoff call failed: overloaded")
        warnings = []
        out = plans.read_for_job("J", q, warnings, download_fn=lambda u: pdf_bytes, call_fn=boom)
        self.assertFalse(out["used"])
        self.assertTrue(any("couldn't be read" in w for w in warnings))

    def test_letter_size_pdf_without_plan_name_is_skipped(self):
        if not HAVE_REPORTLAB:
            self.skipTest("reportlab not installed")
        pdf_bytes = make_plan_pdf([(8.5, 11, ["Scope letter"])])
        q = lambda query: {"job": {"files": {"nodes": [{"id": "f", "name": "Notes.pdf", "size": 1,
                                                         "type": "application/pdf", "url": "u"}]}}}
        out = plans.read_for_job("J", q, [], download_fn=lambda u: pdf_bytes,
                                 call_fn=lambda b: self.fail("no call"))
        self.assertFalse(out["used"])
        self.assertTrue(any("letter-size" in s for s in out["skipped"]))


class ScopeHook(unittest.TestCase):
    def test_takeoff_goes_into_scope_text_before_tier_table(self):
        context = {"job": {"number": "00965"}, "plans": {
            "used": True, "files": [{"name": "plans.pdf", "pages": 3}], "flags": ["Plans: check A1.1"],
            "takeoff": {"buildings": [{"name": "Cottage", "heated_sf": M(640, "printed")}]}}}
        text = ballpark_scope.build_user_content(context, {}, {})
        self.assertIn("PLAN TAKEOFF", text)
        self.assertIn("Plans: check A1.1", text)
        self.assertLess(text.index("PLAN TAKEOFF"), text.index("TIER TABLE ITEMS"))
        self.assertIn("PLANS (the PLAN TAKEOFF block", ballpark_scope.system_prompt())

    def test_no_plans_no_block(self):
        text = ballpark_scope.build_user_content({"job": {}}, {}, {})
        self.assertNotIn("PLAN TAKEOFF", text)


if __name__ == "__main__":
    unittest.main()
