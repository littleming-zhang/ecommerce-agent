"""tests/test_retriever.py — 双路 Hybrid RAG（SQL硬过滤 + BM25 + 向量缓存 + RRF + 优雅降级）离线单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import db, retriever


class _MockDenseEmbedder:
    """模拟通义 DashScope text-embedding-v3 的确定性语义向量器，用来测缓存、哈希失效与语义召回。"""

    model_name = "mock-text-embedding-v3:512"
    is_dense_remote = True

    def __init__(self) -> None:
        self.call_batches: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.call_batches.append(list(texts))
        out: list[list[float]] = []
        for t in texts:
            # 4 维概念空间：[音频降噪, 笔记本快充, 便携移动电源, 线材扩展]
            v = [0.05, 0.05, 0.05, 0.05]
            if any(k in t for k in ("耳机", "降噪", "高铁", "噪音", "听歌")):
                v[0] = 1.0
            if any(k in t for k in ("快充", "氮化镓", "MacBook", "笔记本", "充电头")):
                v[1] = 1.0
            if any(k in t for k in ("移动电源", "充电宝", "磁吸", "上飞机", "出差")):
                v[2] = 1.0
            if any(k in t for k in ("数据线", "扩展坞", "HDMI", "40Gbps")):
                v[3] = 1.0
            out.append(v)
        return out


class _BrokenRemoteEmbedder:
    model_name = "broken-remote-embedder"
    is_dense_remote = True

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("模拟 DashScope 网络抖动")


class TestHybridRAGRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_rag.db"
        db.init_db(db_path=self.db_path, reset=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sql_hard_filters_strictly_applied_before_ranking(self) -> None:
        # 预算 250 + 仅有货：绝不能把 ¥699 缺货键盘或 ¥1899 耳机召回
        mock_emb = _MockDenseEmbedder()
        res = retriever.retrieve_products_hybrid(
            keyword="出差坐飞机充电",
            max_price=250.0,
            in_stock_only=True,
            db_path=self.db_path,
            embedder=mock_emb,
        )
        self.assertTrue(res["products"])
        for p in res["products"]:
            self.assertLessEqual(p["price"], 250.0)
            self.assertGreater(p["stock"], 0)
        # 首位应命中磁吸移动电源（可上飞机）或氮化镓快充头
        top_ids = [p["product_id"] for p in res["products"][:2]]
        self.assertIn("P003", top_ids)

    def test_semantic_vector_rescues_zero_lexical_overlap_query(self) -> None:
        # “坐高铁隔绝噪音” 与商品文案几乎零关键词重叠，依赖语义向量路召回降噪耳机 P001
        mock_emb = _MockDenseEmbedder()
        res = retriever.retrieve_products_hybrid(
            keyword="坐高铁隔绝噪音",
            db_path=self.db_path,
            embedder=mock_emb,
        )
        self.assertTrue(res["products"])
        self.assertEqual(res["products"][0]["product_id"], "P001")
        self.assertEqual(res["mode"], "hybrid:mock-text-embedding-v3:512")

    def test_sqlite_embedding_cache_hit_and_content_hash_invalidation(self) -> None:
        mock_emb = _MockDenseEmbedder()

        # 第 1 次检索：计算 8 个商品向量（batch 1）+ 1 个 query 向量（batch 2）
        retriever.retrieve_products_hybrid(
            keyword="氮化镓充电头", db_path=self.db_path, embedder=mock_emb
        )
        self.assertEqual(len(mock_emb.call_batches), 2)
        self.assertEqual(len(mock_emb.call_batches[0]), 8)
        self.assertEqual(len(mock_emb.call_batches[1]), 1)

        # 第 2 次检索：8 个商品全部命中 SQLite 缓存！只调 1 次 query embedding
        mock_emb.call_batches.clear()
        retriever.retrieve_products_hybrid(
            keyword="坐高铁听歌", db_path=self.db_path, embedder=mock_emb
        )
        self.assertEqual(len(mock_emb.call_batches), 1)
        self.assertEqual(mock_emb.call_batches[0], ["坐高铁听歌"])

        # 修改 P002 商品文案 -> content_hash 自动失效，下一次只重算 P002 这 1 个商品！
        with db.get_connection(self.db_path) as conn:
            conn.execute("UPDATE products SET specs = specs || ' / 新增旅行收纳袋' WHERE product_id = 'P002'")

        mock_emb.call_batches.clear()
        retriever.retrieve_products_hybrid(
            keyword="笔记本快充", db_path=self.db_path, embedder=mock_emb
        )
        self.assertEqual(len(mock_emb.call_batches), 2)
        self.assertEqual(len(mock_emb.call_batches[0]), 1)
        self.assertIn("P002", mock_emb.call_batches[0][0])

    def test_bm25_exact_spec_and_graceful_fallback_on_remote_error(self) -> None:
        # 远程 Embedding 宕机时自动降级到本地向量 + BM25，依然精准命中精确参数 PD3.1 / 40Gbps
        with patch("backend.retriever.logging.warning") as mock_warn:
            res = retriever.retrieve_products_hybrid(
                keyword="40Gbps 雷电数据线",
                db_path=self.db_path,
                embedder=_BrokenRemoteEmbedder(),
            )
        self.assertEqual(mock_warn.call_count, 1)
        self.assertTrue(res["mode"].startswith("hybrid_fallback:"))
        self.assertTrue(res["products"])
        self.assertEqual(res["products"][0]["product_id"], "P004")


if __name__ == "__main__":
    unittest.main(verbosity=2)
