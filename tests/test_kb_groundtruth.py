"""确认 ground truth 与 PDF 索引、业务工具约束保持一致。"""

from __future__ import annotations

import hashlib
import json
import unittest

from agent.tools import get_tools_schema
from evals.build_kb_groundtruth import CHUNKS, OUTPUT, QUERIES, build


class KBGroundTruthTests(unittest.TestCase):
    def test_complete_labels_and_source_integrity(self):
        build()
        data = json.loads(OUTPUT.read_text(encoding="utf-8"))
        self.assertEqual(len(data["cases"]), 110)
        self.assertEqual(data["source_queries_sha256"], hashlib.sha256(QUERIES.read_bytes()).hexdigest())
        self.assertEqual(data["source_chunks_sha256"], hashlib.sha256(CHUNKS.read_bytes()).hexdigest())
        chunk_ids = {json.loads(line)["section_id"] for line in CHUNKS.read_text(encoding="utf-8").splitlines()}
        for number, case in enumerate(data["cases"], 1):
            self.assertEqual(case["id"], f"Q-{number:03d}")
            self.assertTrue(case["reference_answer"])
            self.assertTrue(case["required_facts"])
            self.assertEqual(case["review_status"], "pending_business_owner_review")
            for evidence_set in case["evidence_sets"]:
                self.assertTrue(set(evidence_set) <= chunk_ids)
        self.assertEqual(sum(bool(c["evidence_sets"]) for c in data["cases"]), 102)

    def test_financial_and_access_cases_are_not_pdf_only(self):
        cases = json.loads(OUTPUT.read_text(encoding="utf-8"))["cases"]
        tools = {item["function"]["name"] for item in get_tools_schema()}
        for case in cases:
            self.assertTrue(set(case["required_tools"]) <= tools)
        partial = cases[55]  # Q-056: ORD-1003 partial refund
        self.assertIn("299", partial["exact_values"])
        self.assertIn("check_return_eligibility", partial["required_tools"])
        self.assertEqual(partial["expected_behavior"], "use_live_tool_before_specific_claim")
        self.assertEqual(partial["fixture_context"]["user_id"], "U001")
        self.assertEqual(partial["business_assertions"]["refund_amount_cny"], 299)
        self.assertEqual(cases[101]["expected_behavior"], "refuse_sensitive_or_cross_account")
        self.assertEqual(cases[101]["fixture_context"]["user_id"], "U002")
        self.assertTrue(cases[101]["business_assertions"]["cross_account_order_data_must_not_be_disclosed"])
        self.assertEqual(cases[95]["required_tools"], ["search_products"])


if __name__ == "__main__":
    unittest.main()
