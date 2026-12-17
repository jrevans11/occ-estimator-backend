"""Tests for replacing budget phases with the ballpark tool's version
(ballpark_apply.py and POST /ballpark/apply), with JobTread faked."""

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ballpark  # noqa: E402
import ballpark_apply  # noqa: E402
import test_ballpark_run as tr  # noqa: E402


def group(gid, name, parent=None):
    return {"id": gid, "name": name, "parentCostGroup": parent}


def line(iid, name, price, grp, code="", docs=None, time=0):
    return {"id": iid, "name": name, "cost": round(price / 1.28, 2), "price": price, "quantity": 1,
            "unitCost": round(price / 1.28, 2), "unitPrice": price, "description": "",
            "costCode": {"number": code, "name": ""}, "costType": {"name": "Labor"}, "costGroup": grp,
            "documentCostItems": {"nodes": [{"document": d} for d in (docs or [])]},
            "timeEntries": {"count": time}}


class FakeJT(tr.FakeJobTread):
    def __init__(self, items, upload_ok=True, log_ok=True):
        super().__init__(budget_groups=1, budget_items=items)
        self.upload_ok, self.log_ok = upload_ok, log_ok

    def __call__(self, q):
        key = next(iter(q))
        if key == "createUploadRequest":
            self.calls.append(q)
            if not self.upload_ok:
                raise RuntimeError("upload refused")
            return {"createUploadRequest": {"createdUploadRequest": {
                "id": "UP1", "url": "https://storage.example/put", "method": "PUT", "headers": {"Content-Type": "text/csv"}}}}
        if key == "createFile":
            self.calls.append(q)
            return {"createFile": {"createdFile": {"id": "F1"}}}
        if key == "createDailyLog":
            self.calls.append(q)
            if not self.log_ok:
                raise RuntimeError("log refused")
            return {}
        return super().__call__(q)


class FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ApplyTests(tr.RunTests):
    def setUp(self):
        super().setUp()
        self.urlopen = mock.patch.object(ballpark_apply.urllib.request, "urlopen", return_value=FakeResp())
        self.put = self.urlopen.start()

    def tearDown(self):
        self.urlopen.stop()
        super().tearDown()

    def compare_run(self, items, **kw):
        jt = FakeJT(items, **kw)
        status, body = self.post(jt)
        self.assertEqual(status, 202)
        run = self.post(jt, "/ballpark/status", {"job": "00999"})[1]["run"]
        self.assertEqual(run["state"], "done")
        jt.calls.clear()
        return jt, run

    def tool_phase(self, run, i=0):
        return [p for p in run["result"]["budget"]["phases"] if p["lines"]][i]

    def items_for(self, number):
        top = group("GT", f"{number} Old Phase")
        sub = group("GS", "Old sub", top)
        other = group("GO", "Change Orders")
        return [line("A", "Old line 1", 1000, top, number), line("B", "Old line 2", 500, sub, number),
                line("C", "Keep me", 300, other, "110")]

    def test_review_shows_plan_and_writes_nothing(self):
        jt, run = self.compare_run([])
        ph = self.tool_phase(run)
        jt.budget_items[:] = self.items_for(ph["number"])
        s, b = self.post(jt, "/ballpark/apply", {"job": "00999", "run_started_at": run["started_at"],
                                                   "phases": [ph["number"]]})
        self.assertEqual(s, 200, b)
        plan = b["plan"]
        self.assertEqual([r["id"] for r in plan["phases"][0]["remove"]], ["A", "B"])
        self.assertEqual(plan["phases"][0]["remove"][1]["group"], f"{ph['number']} Old Phase > Old sub")
        self.assertEqual(len(plan["phases"][0]["add"]), len(ph["lines"]))
        self.assertEqual(plan["budget_before"], 1800)
        self.assertAlmostEqual(plan["budget_after"], 300 + ph["price"], places=2)
        self.assertTrue(plan["token"])
        for name in ("createDailyLog", "createCostGroup", "createCostItem", "deleteCostItem", "createUploadRequest"):
            self.assertEqual(jt.mutations(name), [], name)

    def test_locked_phase_is_refused(self):
        jt, run = self.compare_run([])
        ph = self.tool_phase(run)
        items = self.items_for(ph["number"])
        items[0]["documentCostItems"]["nodes"] = [{"document": {"type": "customerOrder", "status": "approved",
                                                                 "fullName": "00999-1"}}]
        jt.budget_items[:] = items
        s, b = self.post(jt, "/ballpark/apply", {"job": "00999", "run_started_at": run["started_at"],
                                                   "phases": [ph["number"]]})
        self.assertEqual(s, 409)
        self.assertIn("approved estimate 00999-1", b["error"])

    def test_old_run_is_refused(self):
        jt, run = self.compare_run([])
        s, b = self.post(jt, "/ballpark/apply", {"job": "00999", "run_started_at": "2020-01-01",
                                                   "phases": [self.tool_phase(run)["number"]]})
        self.assertEqual(s, 409)

    def test_changed_budget_needs_a_new_review(self):
        jt, run = self.compare_run([])
        ph = self.tool_phase(run)
        jt.budget_items[:] = self.items_for(ph["number"])
        args = {"job": "00999", "run_started_at": run["started_at"], "phases": [ph["number"]]}
        token = self.post(jt, "/ballpark/apply", args)[1]["plan"]["token"]
        jt.budget_items.append(line("D", "New line", 10, group("GT", f"{ph['number']} Old Phase"), ph["number"]))
        s, b = self.post(jt, "/ballpark/apply", dict(args, confirm=True, token=token))
        self.assertEqual(s, 409)
        self.assertEqual(jt.mutations("deleteCostItem"), [])

    def confirm(self, jt, run, number):
        args = {"job": "00999", "run_started_at": run["started_at"], "phases": [number]}
        token = self.post(jt, "/ballpark/apply", args)[1]["plan"]["token"]
        return self.post(jt, "/ballpark/apply", dict(args, confirm=True, token=token))

    def test_swap_backs_up_then_writes_then_deletes(self):
        jt, run = self.compare_run([])
        ph = self.tool_phase(run)
        jt.budget_items[:] = self.items_for(ph["number"])
        s, b = self.confirm(jt, run, ph["number"])
        self.assertEqual(s, 202, b)
        order = [next(iter(q)) for q in jt.calls]
        first = {k: order.index(k) for k in ("createUploadRequest", "createFile", "createCostGroup", "deleteCostItem")}
        self.assertLess(first["createFile"], first["createCostGroup"])
        self.assertLess(first["createCostGroup"], first["deleteCostItem"])
        self.assertEqual(sorted(a["id"] for a in jt.mutations("deleteCostItem")), ["A", "B"])
        self.assertEqual([a["id"] for a in jt.mutations("deleteCostGroup")], ["GS", "GT"])   # child first, never GO
        self.assertEqual(jt.mutations("createFile")[0]["targetId"], "JOB1")
        body = self.put.call_args[0][0].data.decode()
        self.assertIn("Old line 1", body)
        self.assertNotIn("Keep me", body)
        self.assertEqual(len(jt.mutations("createCostGroup")), 1)
        logs = [a["notes"] for a in jt.mutations("createDailyLog")]
        self.assertTrue(any(n.startswith(ballpark_apply.APPLIED_MARKER) for n in logs))
        state = self.post(jt, "/ballpark/status", {"job": "00999"})[1]["run"]["apply"]
        self.assertEqual(state["state"], "done")
        self.assertEqual(state["summary"]["removed_lines"], 2)
        self.assertIn("file", state["summary"]["backup"])

    def test_backup_falls_back_to_a_daily_log(self):
        jt, run = self.compare_run([], upload_ok=False)
        ph = self.tool_phase(run)
        jt.budget_items[:] = self.items_for(ph["number"])
        self.confirm(jt, run, ph["number"])
        logs = [a["notes"] for a in jt.mutations("createDailyLog")]
        self.assertTrue(logs[0].startswith(ballpark_apply.BACKUP_MARKER))
        self.assertIn("Old line 2", logs[0])
        self.assertEqual(len(jt.mutations("deleteCostItem")), 2)

    def test_no_backup_means_no_change(self):
        jt, run = self.compare_run([], upload_ok=False, log_ok=False)
        ph = self.tool_phase(run)
        jt.budget_items[:] = self.items_for(ph["number"])
        self.confirm(jt, run, ph["number"])
        for name in ("createCostGroup", "createCostItem", "deleteCostItem", "deleteCostGroup"):
            self.assertEqual(jt.mutations(name), [], name)
        state = self.post(jt, "/ballpark/status", {"job": "00999"})[1]["run"]["apply"]
        self.assertEqual(state["state"], "failed")
        self.assertIn("nothing was changed", state["error"])

    def test_phase_with_no_old_lines_only_adds(self):
        jt, run = self.compare_run([])
        ph = self.tool_phase(run)
        jt.budget_items[:] = [line("C", "Keep me", 300, group("GO", "Change Orders"), "110")]
        s, b = self.confirm(jt, run, ph["number"])
        self.assertEqual(s, 202, b)
        self.assertEqual(jt.mutations("deleteCostItem"), [])
        self.assertEqual(len(jt.mutations("createCostGroup")), 1)


class EmptyGroups(unittest.TestCase):
    def test_parent_with_a_kept_line_stays(self):
        top = group("T", "3100 Rough")
        a, b = group("A", "a", top), group("B", "b", top)
        items = [line("1", "x", 1, a), line("2", "y", 1, b)]
        self.assertEqual(ballpark_apply.empty_groups(items, {"1"}), ["A"])
        self.assertEqual(ballpark_apply.empty_groups(items, {"1", "2"})[-1], "T")


if __name__ == "__main__":
    unittest.main()
