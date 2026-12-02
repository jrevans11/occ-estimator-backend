"""Tests for scope_tagging.py (Scope Type / Scope Tags on new leads)."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scope_tagging as st


class FakeJT:
    """Records updateJob calls; serves a job's current Scope fields."""

    def __init__(self, scope_type=None, tags=None, fail_tags=False):
        self.scope_type = scope_type
        self.tags = list(tags or [])
        self.fail_tags = fail_tags
        self.updates = []

    def __call__(self, query):
        if "job" in query:
            nodes = []
            if self.scope_type:
                nodes.append({"value": self.scope_type, "customField": {"id": st.SCOPE_TYPE_FIELD}})
            for t in self.tags:
                nodes.append({"value": t, "customField": {"id": st.SCOPE_TAGS_FIELD}})
            return {"job": {"customFieldValues": {"nodes": nodes}}}
        if "updateJob" in query:
            cfv = query["updateJob"]["$"]["customFieldValues"]
            if self.fail_tags and st.SCOPE_TAGS_FIELD in cfv:
                raise RuntimeError("bad tag format")
            self.updates.append(cfv)
            return {}
        raise AssertionError(f"unexpected query {query}")


class TestLists(unittest.TestCase):
    def test_counts_match_jobtread_fields(self):
        self.assertEqual(len(st.SCOPE_TAGS), 18)
        self.assertEqual(len(st.SCOPE_TYPES), 20)
        self.assertEqual(len(set(st.SCOPE_TYPES)), 20)


class TestKeywords(unittest.TestCase):
    def test_crawlspace(self):
        self.assertEqual(st.keyword_tags("Sagging floor, crawlspace is wet, need a vapor barrier")[0],
                         "Crawlspace & Moisture")

    def test_nothing(self):
        self.assertEqual(st.keyword_tags("call me back please"), [])


class TestClassify(unittest.TestCase):
    def test_claude_answer_used(self):
        reply = json.dumps({"scope_type": "Decks, Porches, Fences & Railings",
                            "tags": ["Decks, Porches, Fences & Railings", "Painting & Staining", "Made Up"]})
        s, tags, how = st.classify("Home Repair", "rebuild deck and stain it", lambda p: reply)
        self.assertEqual(s, "Decks, Porches, Fences & Railings")
        self.assertEqual(tags, ["Decks, Porches, Fences & Railings", "Painting & Staining"])
        self.assertEqual(how, "claude")

    def test_closing_job_type_forces_bucket(self):
        reply = json.dumps({"scope_type": "Roofing", "tags": ["Roofing"]})
        s, tags, _ = st.classify("Closing Repair", "roof boots", lambda p: reply)
        self.assertEqual(s, st.CLOSING_SCOPE)
        self.assertEqual(tags, ["Roofing"])

    def test_home_repair_never_closing_bucket(self):
        reply = json.dumps({"scope_type": st.CLOSING_SCOPE, "tags": ["Siding"]})
        s, _, _ = st.classify("Home Repair", "inspection items", lambda p: reply)
        self.assertEqual(s, "Siding")

    def test_claude_failure_falls_back_to_keywords(self):
        def boom(p):
            raise RuntimeError("timeout")
        s, tags, how = st.classify("Home Repair", "rotted fascia and soffit by the gutter", boom)
        self.assertEqual(how, "keywords")
        self.assertEqual(s, "Exterior Wood Rot & Trim")

    def test_garbage_reply(self):
        self.assertEqual(st.parse_classification("no idea"), (None, []))


class TestAutoTag(unittest.TestCase):
    def test_fills_blank_job(self):
        jt = FakeJT()
        reply = json.dumps({"scope_type": "Roofing", "tags": ["Roofing", "Gutters & Drainage"]})
        out = st.auto_tag_job(jt, "J1", "Home Repair", "roof leak", ask_claude=lambda p: reply)
        self.assertTrue(out["written"])
        self.assertEqual(jt.updates, [{st.SCOPE_TYPE_FIELD: "Roofing",
                                       st.SCOPE_TAGS_FIELD: ["Roofing", "Gutters & Drainage"]}])

    def test_never_overwrites_persons_scope_type(self):
        jt = FakeJT(scope_type="Kitchen Remodel", tags=["Kitchen Remodel"])
        reply = json.dumps({"scope_type": "Flooring", "tags": ["Flooring"]})
        st.auto_tag_job(jt, "J1", "Remodel", "new floors", ask_claude=lambda p: reply)
        self.assertEqual(jt.updates, [{st.SCOPE_TAGS_FIELD: ["Kitchen Remodel", "Flooring"]}])

    def test_tag_format_failure_keeps_scope_type(self):
        jt = FakeJT(fail_tags=True)
        reply = json.dumps({"scope_type": "Siding", "tags": ["Siding"]})
        st.auto_tag_job(jt, "J1", "Home Repair", "siding", ask_claude=lambda p: reply)
        self.assertEqual(jt.updates, [{st.SCOPE_TYPE_FIELD: "Siding"}])

    def test_never_raises(self):
        def broken(q):
            raise RuntimeError("JobTread down")
        out = st.auto_tag_job(broken, "J1", "Home Repair", "x")
        self.assertIn("error", out)

    def test_handle_endpoint_needs_job_id(self):
        jt = FakeJT()
        st.handle_auto_scope_tag("{}", jt)
        self.assertEqual(jt.updates, [])


class TestEstimateTags(unittest.TestCase):
    ESTIMATE = {"cost_groups": [
        {"title": "Electrical Repairs", "cost_code": "Electrical", "description": ""},
        {"title": "Plumbing Repairs", "cost_code": "Plumbing", "description": ""},
        {"title": "Crawlspace Repairs", "cost_code": "Crawlspace Work", "description": ""},
        {"title": "Bathroom Repairs", "cost_code": "", "description": "Re-caulk tub"},
        {"title": "Exterior Repairs", "cost_code": "", "description": "Replace rotted fascia board"},
    ]}

    def test_group_tags(self):
        tags = st.estimate_group_tags(self.ESTIMATE)
        self.assertEqual(tags[0], "Electrical / Plumbing / HVAC Service")
        self.assertIn("Crawlspace & Moisture", tags)
        self.assertNotIn("Bathroom Remodel", tags)

    def test_tag_from_estimate_sets_closing_bucket(self):
        jt = FakeJT()
        st.tag_from_estimate(jt, "J1", self.ESTIMATE)
        self.assertEqual(jt.updates[0][st.SCOPE_TYPE_FIELD], st.CLOSING_SCOPE)


if __name__ == "__main__":
    unittest.main()
