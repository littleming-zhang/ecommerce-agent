"""固定开发集上的真实旧版/新版证据召回对比，无需 API。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from backend.kb_retriever import search_knowledge_base
from evals.kb_retrieval_eval import evaluate, legacy_search

ROOT = Path(__file__).resolve().parent.parent


class KBRetrievalComparisonTests(unittest.TestCase):
    def test_hybrid_improves_evidence_recall_without_external_calls(self):
        cache = json.loads((ROOT / "evals/kb_query_embeddings.json").read_text(encoding="utf-8"))["vectors"]
        cases = json.loads((ROOT / "evals/kb_groundtruth.json").read_text(encoding="utf-8"))["cases"]
        vectors_by_query = {case["query"]: cache[case["id"]] for case in cases if case["id"] in cache}
        baseline = evaluate(search_fn=legacy_search)
        improved = evaluate(search_fn=lambda query, top_k: search_knowledge_base(query, top_k=top_k, use_dense=True, query_vector=vectors_by_query[query]))
        self.assertGreater(improved["single_recall_at_3"], baseline["single_recall_at_3"])
        self.assertGreaterEqual(improved["multihop_all_evidence_at_6"], baseline["multihop_all_evidence_at_6"])
        self.assertEqual(improved["single_count"], baseline["single_count"])

    def test_new_buyer_phrasings_recover_policy_and_cross_account_evidence(self):
        cases = {c["id"]: c for c in json.loads((ROOT / "evals/kb_annotation_candidates.json").read_text(encoding="utf-8"))["cases"]}
        vectors = json.loads((ROOT / "evals/kb_candidate_query_embeddings.json").read_text(encoding="utf-8"))["vectors"]
        for case_id in ("H-083", "H-241", "H-242"):
            case = cases[case_id]
            got = {row["section_id"] for row in search_knowledge_base(
                case["query"], top_k=6, use_dense=True, query_vector=vectors[case_id]
            )["results"]}
            self.assertTrue(any(set(group) <= got for group in case["evidence_sets"]), case_id)


if __name__ == "__main__":
    unittest.main()
