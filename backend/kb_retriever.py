"""PDF 逐页检索：BM25 基线、可选预建向量 RRF、复杂问题证据补全。"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend import db
from backend.retriever import compute_bm25_scores, cosine_similarity, create_default_embedder
from knowledge_base.build_embeddings import clean_page_text

INDEX_PATH = Path(__file__).resolve().parent.parent / "knowledge_base/index/chunks.jsonl"
EMBEDDINGS_PATH = INDEX_PATH.with_name("embeddings.json")
CATEGORIES = {"manual", "troubleshooting", "sop", "promotion", "logistics"}
PRODUCT_ALIASES = {
    "P001": ("airsound", "耳机"),
    "P002": ("gan 100w", "充电头", "适配器"),
    "P003": ("magslim", "移动电源", "充电宝"),
    "P004": ("thunderbolt", "雷电线"),
    "P005": ("keycraft", "键盘"),
    "P006": ("padpro", "平板"),
    "P007": ("定制壳", "刻字壳", "保护壳"),
    "P008": ("dockmax", "扩展坞"),
}


@lru_cache(maxsize=2)
def _load_chunks(index_path: str, modified_ns: int) -> tuple[dict[str, Any], ...]:
    del modified_ns
    with Path(index_path).open(encoding="utf-8") as handle:
        return tuple(json.loads(line) for line in handle if line.strip())


@lru_cache(maxsize=2)
def _load_embeddings(path: str, modified_ns: int) -> dict[str, Any]:
    del modified_ns
    return json.loads(Path(path).read_text(encoding="utf-8"))


@lru_cache(maxsize=256)
def _embed_query(query: str, model_name: str) -> tuple[float, ...]:
    embedder = create_default_embedder()
    if not embedder.is_dense_remote or embedder.model_name != model_name:
        raise ValueError("远程 Embedding 不可用或向量模型不匹配")
    return tuple(embedder.embed([query])[0])


def _rank(values: list[float]) -> list[int]:
    return sorted(range(len(values)), key=lambda i: (-values[i], i))


def _mentioned_product_ids(query: str) -> set[str]:
    lowered = query.lower()
    return {pid for pid, aliases in PRODUCT_ALIASES.items()
            if re.search(rf"(?<![a-z0-9]){pid.lower()}(?![a-z0-9])", lowered)
            or any(alias in lowered for alias in aliases)}


def _is_multi_aspect(query: str) -> bool:
    return len(query) >= 18 and any(mark in query for mark in ("，", ",", "；", ";"))


def _search_terms(query: str) -> str:
    """Map a few buyer expressions to terms already used by the PDF pages.

    This only affects retrieval; it never supplies a policy decision or answer.
    """
    terms: list[str] = []
    if any(word in query for word in ("折损", "折断", "防折")):
        terms.extend(("收纳", "接头根部", "锐角折弯"))
    if any(word in query for word in ("凭证", "证据", "资料")):
        terms.extend(("订单号", "照片", "问题出现时间"))
    if any(word in query for word in ("审核步骤", "核哪些", "核什么", "核验哪些", "退几件")):
        terms.extend(("签收时间", "商品属性", "激活状态", "退货件数"))
    if any(word in query for word in ("朋友", "别人", "别人的")) and any(word in query for word in ("订单", "单号", "包裹")):
        terms.extend(("当前账号", "订单归属", "禁止透露", "物流轨迹"))
    if any(word in query for word in ("到账", "马上就进账户", "钱马上")):
        terms.extend(("符合退货条件", "不等于自动退款", "待审单", "执行成功"))
    if any(word in query for word in ("承诺换新", "保证换新", "直接承诺")):
        terms.extend(("最终处置", "人工判断", "避免保证"))
    if any(word in query for word in ("工具超时", "回执不明", "结果不明")) and "退" in query:
        terms.extend(("写操作结果不明", "核对数据库", "审批状态", "不能盲目再次执行"))
    if "无理由" in query and any(word in query for word in ("还有什么路径", "其他路径", "怎么办")):
        terms.extend(("特殊品类", "质量问题", "质保核验"))
    return " ".join(dict.fromkeys(terms))


def _lexical_scores(query: str, documents: list[str]) -> list[float]:
    base = compute_bm25_scores(query, documents)
    expansion = _search_terms(query)
    if not expansion:
        return base
    extra = compute_bm25_scores(expansion, documents)
    return [primary + 0.20 * secondary for primary, secondary in zip(base, extra)]


def _diversify_complex_query(query: str, candidates: list[dict], first: list[int], score_docs: list[str]) -> list[int]:
    """保留最相关的前 3 页，后续名额让不同子问题获得证据。"""
    selected = first[:3]
    seen = set(selected)
    title = [c["title"] for c in candidates]
    heading = [c["heading"] for c in candidates]
    body = [clean_page_text(c["text"]) for c in candidates]
    parts = [part.strip() for part in re.split(r"[，,；;]|又|并且|以及|并|和", query) if len(part.strip()) >= 2]
    # 每个子问题先争取 1 个新证据，再由完整问题的分字段排序补足。
    for part in parts:
        if len(selected) >= 6:
            break
        scores = _lexical_scores(part, score_docs)
        for idx in _rank(scores):
            if scores[idx] > 0 and idx not in seen:
                selected.append(idx)
                seen.add(idx)
                break
    whole_body = _lexical_scores(query, body)
    whole_title = _lexical_scores(query, title)
    whole_heading = _lexical_scores(query, heading)
    fields = [whole_body[i] + whole_title[i] + whole_heading[i] for i in range(len(candidates))]
    for idx in _rank(fields) + first:
        if len(selected) >= 6:
            break
        if idx not in seen:
            selected.append(idx)
            seen.add(idx)
    return selected


def search_knowledge_base(
    query: str,
    *,
    category: str | None = None,
    product_id: str | None = None,
    top_k: int = 4,
    index_path: Path = INDEX_PATH,
    use_dense: bool = False,
    query_vector: list[float] | None = None,
    audience: str = "public",
    db_path: Path = db.DEFAULT_DB_PATH,
) -> dict[str, Any]:
    query = query.strip()[:300]
    if not query:
        return {"found": False, "error": "请提供具体的资料检索问题", "results": []}
    if category and category not in CATEGORIES:
        return {"found": False, "error": "不支持的资料分类", "results": []}
    if not index_path.is_file():
        return {"found": False, "error": "知识库尚未构建，请运行 python -m knowledge_base.build", "results": []}
    # A model can supply the wrong optional filter. An explicitly named product
    # in the query is stronger evidence than that filter; otherwise the tool
    # would confidently return pages for a different product.
    mentioned = _mentioned_product_ids(query)
    if product_id and mentioned and (product_id not in mentioned or len(mentioned) > 1):
        product_id = next(iter(mentioned)) if len(mentioned) == 1 else None
    chunks = _load_chunks(str(index_path.resolve()), index_path.stat().st_mtime_ns)
    custom_chunks: list[dict[str, Any]] = []
    if audience == "public" and index_path.resolve() == INDEX_PATH.resolve():
        with db.get_connection(db_path) as conn:
            if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='merchant_documents'").fetchone():
                rows = conn.execute("SELECT * FROM merchant_documents WHERE active=1 ORDER BY doc_id,page").fetchall()
                custom_chunks = [{"section_id": f"{r['doc_id']}-{r['page']}", "doc_id": r["doc_id"],
                    "audience": "public", "title": r["title"], "heading": "商家公开资料", "category": r["category"],
                    "product_ids": [], "page": r["page"], "text": r["text"], "path": f"merchant:{r['doc_id']}"} for r in rows]
    if audience not in ("public", "internal"):
        return {"found": False, "results": [], "message": "资料访问范围无效"}
    visible = custom_chunks if custom_chunks else list(chunks)
    if audience == "public":
        if not custom_chunks:
            visible += [{**c, "text": c["public_text"], "audience": "public", "published_excerpt": True}
                        for c in chunks if c.get("audience") == "internal" and c.get("public_text")]
    scoped = [c for c in visible if c.get("audience", "internal") == audience
              and (not category or c["category"] == category)]
    candidates = [c for c in scoped if not product_id or product_id in c["product_ids"]]
    # 上传文档尚未标注商品关联；只在商品筛选无结果时回退，仍保留分类和公开权限。
    if not candidates and product_id and custom_chunks:
        candidates = [c for c in scoped if not c["product_ids"]]
    if not candidates:
        return {"found": False, "results": [], "message": "当前筛选条件下没有资料"}

    # 保留 BM25 原始排序作可复现基线；候选标题和章节用于在线分字段补证据。
    # Strip repeated PDF headers/footers before lexical scoring. They contain
    # generic store disclaimers and can swamp the short page-specific evidence.
    docs = [f"{c['title']} {c['heading']} {clean_page_text(c['text'])}" for c in candidates]
    lexical = _lexical_scores(query, docs)
    ranked = _rank(lexical)
    mode = "pdf_bm25"

    if use_dense and not custom_chunks and EMBEDDINGS_PATH.is_file() and index_path.resolve() == INDEX_PATH.resolve():
        try:
            emb = _load_embeddings(str(EMBEDDINGS_PATH), EMBEDDINGS_PATH.stat().st_mtime_ns)
            if emb["source_sha256"] != hashlib.sha256(index_path.read_bytes()).hexdigest():
                raise ValueError("PDF 向量索引已过期")
            if query_vector is None:
                qvec = _embed_query(query, emb["model"])
            else:
                qvec = query_vector
            dense = [0.0 if c.get("published_excerpt") else cosine_similarity(qvec, emb["vectors"][c["section_id"]]) for c in candidates]
            lexical_ranks = {idx: rank for rank, idx in enumerate(ranked, 1)}
            dense_ranks = {idx: rank for rank, idx in enumerate(_rank(dense), 1)}
            for idx, candidate in enumerate(candidates):
                if candidate.get("published_excerpt"):
                    dense_ranks[idx] = lexical_ranks[idx]  # 公开摘录文本变化，使用词法排名，不复用原稿向量。
            ranked = sorted(range(len(candidates)), key=lambda i: (-(1/(60+lexical_ranks[i]) + 1/(60+dense_ranks[i])), i))
            mode = f"pdf_hybrid:{emb['model']}"
        except Exception:
            # 检索为 L1，只读 API 故障时返回词法结果，不影响客服继续服务。
            ranked = _rank(lexical)
            mode = "pdf_bm25_fallback"

    complex_query = _is_multi_aspect(query)
    if complex_query:
        ranked = _diversify_complex_query(query, candidates, ranked, docs)
    requested = max(1, min(int(top_k), 6))
    effective_k = max(requested, 6) if complex_query else requested
    results = []
    for idx in ranked[:effective_k]:
        chunk = candidates[idx]
        if lexical[idx] <= 0 and mode.startswith("pdf_bm25"):
            continue
        results.append({
            "section_id": chunk["section_id"], "doc_id": chunk["doc_id"], "audience": chunk["audience"],
            "citation": f"《{chunk['title']}》第{chunk['page']}页",
            "category": chunk["category"], "product_ids": chunk["product_ids"],
            "heading": chunk["heading"], "score": lexical[idx],
            "text": clean_page_text(chunk["text"])[:470], "source_path": chunk["path"],
        })
    return {
        "found": bool(results), "retrieval_mode": mode,
        "results": results,
        "notice": "资料仅解释静态规则和使用方法；订单资格、退款金额、实时价格/库存必须调用业务工具核验。",
    }
