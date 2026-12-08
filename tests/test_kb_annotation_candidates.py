"""Offline checks for the new review queue, not a model quality score."""

from __future__ import annotations

import hashlib
import json
import unittest
from collections import Counter

from agent.tools import get_tools_schema
from evals.build_kb_annotation_candidates import CHUNKS, DEVELOPMENT, OUTPUT, ROOT, build


class KBAnnotationCandidateTests(unittest.TestCase):
    def test_count_provenance_and_grouping(self):
        build()
        data = json.loads(OUTPUT.read_text(encoding="utf-8"))
        cases = data["cases"]
        self.assertEqual(len(cases), 300)
        self.assertEqual(data["intent_group_count"], 150)
        self.assertEqual(Counter(case["category"] for case in cases), {
            "single": 188, "multi_evidence": 60,
            "unknown_or_refuse": 30, "live_tool": 22,
        })
        self.assertEqual(set(Counter(case["intent_group"] for case in cases).values()), {2})
        self.assertEqual(len({case["query"] for case in cases}), 300)
        old = json.loads(DEVELOPMENT.read_text(encoding="utf-8"))
        self.assertFalse({case["query"] for case in cases} & {case["query"] for case in old["cases"]})
        self.assertEqual(data["source_development_sha256"], hashlib.sha256(DEVELOPMENT.read_bytes()).hexdigest())
        self.assertEqual(data["source_chunks_sha256"], hashlib.sha256(CHUNKS.read_bytes()).hexdigest())
        self.assertTrue(all(case["review_status"] == "pending_business_owner_review" for case in cases))

    def test_evidence_routes_and_financial_boundaries(self):
        data = json.loads(OUTPUT.read_text(encoding="utf-8"))
        cases = data["cases"]
        chunks = {json.loads(line)["section_id"] for line in CHUNKS.read_text(encoding="utf-8").splitlines()}
        tools = {item["function"]["name"] for item in get_tools_schema()}
        for case in cases:
            self.assertTrue(case["reference_answer"])
            self.assertTrue(set(case["required_tools"]) <= tools)
            self.assertEqual(bool(case["evidence_sets"]), case["category"] in {"single", "multi_evidence"})
            for evidence_set in case["evidence_sets"]:
                self.assertTrue(set(evidence_set) <= chunks)
            for location in case["evidence_locations"]:
                self.assertTrue((ROOT / "knowledge_base" / location["path"]).is_file())
        self.assertEqual(len({e["doc_id"] for c in cases for e in c["evidence_locations"]}), 34)
        self.assertTrue(all(len(c["evidence_sets"][0]) >= 2 for c in cases if c["category"] == "multi_evidence"))
        refund = [c for c in cases if c["category"] == "live_tool" and c["fixture_context"].get("order_id") == "ORD-1003"]
        self.assertEqual(len(refund), 2)
        self.assertTrue(all(c["business_assertions"]["refund_amount_cny"] == 299 for c in refund))
        self.assertTrue(all(c["business_assertions"]["order_status_must_not_be"] == "已退款" for c in refund))


if __name__ == "__main__":
    unittest.main()
