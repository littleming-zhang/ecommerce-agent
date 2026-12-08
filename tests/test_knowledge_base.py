"""PDF 知识库与业务安全边界的离线回归。"""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.tools import ToolContext, execute_tool, get_tools_schema, get_tool_risk_level
from backend import db
from backend.kb_retriever import search_knowledge_base
from evals.kb_retrieval_eval import evaluate
from knowledge_base.build import BASE, ROOT, _load_seed_products


class KnowledgeBaseTests(unittest.TestCase):
    def test_pdf_manifest_and_extractable_index(self):
        try:
            from pypdf import PdfReader
        except ImportError:
            self.skipTest("pypdf 是构建知识库的可选依赖")

        manifest = json.loads((BASE / "index/manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["document_count"], 34)
        self.assertEqual(manifest["page_count"], 94)
        self.assertEqual(sum(manifest["category_counts"].values()), 34)
        product_docs = {pid for d in manifest["documents"] for pid in d["product_ids"]}
        self.assertEqual(product_docs, {p["product_id"] for p in _load_seed_products()})
        for doc in manifest["documents"]:
            path = BASE / doc["path"]
            self.assertTrue(path.read_bytes().startswith(b"%PDF"))
            self.assertEqual(len(PdfReader(str(path)).pages), doc["pages"])
        chunks = [json.loads(line) for line in (BASE / "index/chunks.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(chunks), 94)
        self.assertEqual(len({c["section_id"] for c in chunks}), 94)
        forbidden = ("高风险", "羊毛党", "退货率", "is_high_risk")
        for chunk in chunks:
            self.assertFalse(any(word in chunk["text"] for word in forbidden))
            self.assertIsNone(re.search(r"ORD-\d{4}", chunk["text"]), "公开 PDF 不能泄露具体买家订单号")

    def test_query_labels_have_real_pdf_evidence_and_no_question_leakage(self):
        cases = json.loads((ROOT / "evals/kb_queries.json").read_text(encoding="utf-8"))["queries"]
        chunks = {json.loads(line)["section_id"]: json.loads(line)["text"] for line in (BASE / "index/chunks.jsonl").read_text(encoding="utf-8").splitlines()}
        self.assertEqual(len(cases), 110)
        for case in cases:
            self.assertTrue(set(case["expected_section_ids"]) <= set(chunks))
            if case["type"] == "single":
                self.assertNotIn(case["query"], chunks[case["expected_section_ids"][0]])

    def test_l1_tool_returns_cited_pdf_and_no_cross_account_data(self):
        schema = next(t["function"] for t in get_tools_schema() if t["function"]["name"] == "search_knowledge_base")
        self.assertNotIn("user_id", schema["parameters"]["properties"])
        self.assertEqual(get_tool_risk_level("search_knowledge_base"), "L1")
        with tempfile.TemporaryDirectory() as tmp, patch("backend.kb_retriever._embed_query", side_effect=RuntimeError("offline")):
            result = execute_tool("search_knowledge_base", json.dumps({"query": "AirSound Pro 3 首次怎么和手机配对？", "product_id": "P001"}, ensure_ascii=False), ToolContext(user_id="U001", db_path=Path(tmp) / "missing.db"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["results"][0]["section_id"], "MAN-P001-2")
        self.assertIn("第2页", result["data"]["results"][0]["citation"])
        self.assertFalse((Path(tmp) / "missing.db").exists())

    def test_retrieval_filters_and_baseline(self):
        result = search_knowledge_base("三模键盘蓝牙 2.4G 怎么连接", category="manual", product_id="P005")
        self.assertTrue(result["found"])
        self.assertTrue(all(r["doc_id"] == "MAN-P005" for r in result["results"]))
        self.assertFalse(search_knowledge_base("", top_k=3)["found"])
        report = evaluate()
        self.assertEqual(report["single_count"], 94)
        self.assertGreaterEqual(report["single_recall_at_3"], 0.70)
        self.assertEqual(report["unanswerable_count"], 8)

    def test_explicit_product_in_query_corrects_wrong_optional_filter(self):
        result = search_knowledge_base(
            "PadPro 平板手写笔无反应怎样排查", category="troubleshooting", product_id="P001", top_k=3,
        )
        self.assertTrue(result["found"])
        self.assertTrue(all("P006" in row["product_ids"] for row in result["results"]))
        self.assertIn("TRB-P006-1", [row["section_id"] for row in result["results"]])

    def test_hybrid_evidence_and_fallback_without_api(self):
        vectors = json.loads((ROOT / "evals/kb_query_embeddings.json").read_text(encoding="utf-8"))["vectors"]
        query = "GaN 100W 四个接口分别是什么？"
        lexical = search_knowledge_base(query, top_k=3)
        self.assertTrue(lexical["results"])
        hybrid = search_knowledge_base(query, top_k=3, use_dense=True, query_vector=vectors["Q-006"])
        self.assertIn("MAN-P002-1", [r["section_id"] for r in hybrid["results"]])
        self.assertTrue(hybrid["retrieval_mode"].startswith("pdf_hybrid:"))
        with patch("backend.kb_retriever._embed_query", side_effect=RuntimeError("offline")):
            fallback = search_knowledge_base(query, top_k=3, use_dense=True)
        self.assertEqual(fallback["retrieval_mode"], "pdf_bm25_fallback")
        self.assertEqual([r["section_id"] for r in fallback["results"]], [r["section_id"] for r in lexical["results"]])

    def test_complex_query_retains_both_evidence_types(self):
        vectors = json.loads((ROOT / "evals/kb_query_embeddings.json").read_text(encoding="utf-8"))["vectors"]
        query = "ORD-1003 只退一个扩展坞，金额和赠品要怎么说明？"
        result = search_knowledge_base(query, use_dense=True, query_vector=vectors["Q-104"])
        sections = {r["section_id"] for r in result["results"]}
        self.assertIn("SOP-06-1", sections)
        self.assertIn("PRM-03-3", sections)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), 4000)

    def test_stock_lookup_does_not_hide_out_of_stock_exact_match(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"EMBEDDING_OFFLINE_ONLY": "1"}):
            path = Path(tmp) / "stock.db"
            db.init_db(path)
            result = execute_tool("search_products", json.dumps({"keyword": "键盘", "in_stock_only": True}, ensure_ascii=False), ToolContext("U001", db_path=path))
        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["out_of_stock_exact_matches"][0]["product_id"], "P005")
        self.assertEqual(result["data"]["out_of_stock_exact_matches"][0]["availability"], "OUT_OF_STOCK")
        self.assertNotIn("stock", result["data"]["out_of_stock_exact_matches"][0])


if __name__ == "__main__":
    unittest.main()
