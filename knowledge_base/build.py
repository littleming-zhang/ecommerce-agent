"""从隔离的 SQLite 种子生成中文 PDF、逐页索引和检索评测集。

运行: python -m knowledge_base.build。仅构建时需要 reportlab 和 pypdf。
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import zipfile
from collections import Counter
from datetime import date
from pathlib import Path

from backend import db
from knowledge_base.source_data import (
    MULTIHOP_QUESTIONS,
    UNANSWERABLE_QUESTIONS,
    build_documents,
)

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "knowledge_base"
FONT = Path("C:/Windows/Fonts/simhei.ttf")
NOTICE = "自编模拟资料，仅用于极客数码演示。订单资格、金额、实时价格和库存以业务系统为准。"
CATEGORY_LABELS = {
    "manual": "商品使用说明", "troubleshooting": "商品故障排查",
    "sop": "售后 SOP", "promotion": "活动规则", "logistics": "物流与履约",
}


def _json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _load_seed_products() -> list[dict]:
    # 绝不重置用户的运行数据库。
    with tempfile.TemporaryDirectory(prefix="kb-seed-") as tmp:
        path = Path(tmp) / "seed.db"
        db.init_db(path)
        with db.get_connection(path) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM products ORDER BY product_id")]


def _make_pdf(doc: dict, target: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak

    if not FONT.exists():
        raise FileNotFoundError(f"缺少中文字体：{FONT}")
    if "KBHei" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("KBHei", str(FONT)))
    target.parent.mkdir(parents=True, exist_ok=True)
    style_title = ParagraphStyle("title", fontName="KBHei", fontSize=20, leading=30, textColor=colors.HexColor("#12304B"), spaceAfter=13)
    style_sub = ParagraphStyle("sub", fontName="KBHei", fontSize=12, leading=21, textColor=colors.HexColor("#237D8D"), spaceAfter=12)
    style_body = ParagraphStyle("body", fontName="KBHei", fontSize=10.5, leading=19, spaceAfter=10)
    style_note = ParagraphStyle("note", parent=style_body, fontSize=8.5, leading=15, textColor=colors.HexColor("#596A79"), alignment=TA_CENTER)
    pdf = SimpleDocTemplate(str(target), pagesize=A4, leftMargin=24*mm, rightMargin=24*mm, topMargin=22*mm, bottomMargin=21*mm, title=doc["title"], author="极客数码演示知识库")
    story = []
    for i, sec in enumerate(doc["sections"], 1):
        if i > 1:
            story.append(PageBreak())
        story.extend([
            Paragraph(CATEGORY_LABELS[doc["category"]] + " · " + doc["id"], style_sub),
            Paragraph(doc["title"], style_title),
            Paragraph(f"{i:02d} / {len(doc['sections']):02d}　{sec['heading']}", style_sub),
            Paragraph(sec["lead"], style_body),
        ])
        for j, bullet in enumerate(sec["bullets"], 1):
            story.append(Paragraph(f"{j}. {bullet}", style_body))
            story.append(Spacer(1, 3*mm))
        story.append(Spacer(1, 10*mm))
        story.append(Paragraph(NOTICE, style_note))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("KBHei", 8)
        canvas.setFillColor(colors.HexColor("#7A8995"))
        canvas.drawString(24*mm, 13*mm, f"{doc['id']}  |  自编模拟资料  |  v1")
        canvas.drawRightString(A4[0]-24*mm, 13*mm, f"第 {document.page} 页")
        canvas.restoreState()

    pdf.build(story, onFirstPage=footer, onLaterPages=footer)


def build() -> dict:
    from pypdf import PdfReader

    products = _load_seed_products()
    docs = build_documents(products)
    counts = Counter(d["category"] for d in docs)
    if len(docs) != 34 or sum(len(d["sections"]) for d in docs) != 94:
        raise ValueError("知识库源稿数量与预期不符")
    chunks = []
    manifest_docs = []
    queries = []
    for doc in docs:
        relative = f"pdfs/{doc['category']}/{doc['id']}.pdf"
        target = BASE / relative
        _make_pdf(doc, target)
        reader = PdfReader(str(target))
        if len(reader.pages) != len(doc["sections"]):
            raise ValueError(f"PDF 页数与章节不符: {doc['id']}")
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        manifest_docs.append({"doc_id": doc["id"], "title": doc["title"], "category": doc["category"], "product_ids": doc["product_ids"], "path": relative, "pages": len(reader.pages), "sha256": sha, "provenance": "self_authored_synthetic"})
        for page_num, (page, sec) in enumerate(zip(reader.pages, doc["sections"]), 1):
            extracted = page.extract_text()
            if sec["heading"] not in extracted or sec["lead"][:12] not in extracted:
                raise ValueError(f"PDF 文本抽取失败: {doc['id']} 第 {page_num} 页")
            sid = f"{doc['id']}-{page_num}"
            chunks.append({"section_id": sid, "doc_id": doc["id"], "title": doc["title"], "category": doc["category"], "product_ids": doc["product_ids"], "page": page_num, "heading": sec["heading"], "path": relative, "text": extracted})
            queries.append({"id": f"Q-{len(queries)+1:03d}", "type": "single", "query": sec["question"], "expected_section_ids": [sid], "answerable": True})

    for query in UNANSWERABLE_QUESTIONS:
        queries.append({"id": f"Q-{len(queries)+1:03d}", "type": "unanswerable", "query": query, "expected_section_ids": [], "answerable": False})
    for query, expected in MULTIHOP_QUESTIONS:
        queries.append({"id": f"Q-{len(queries)+1:03d}", "type": "multihop", "query": query, "expected_section_ids": expected, "answerable": True})
    if len(queries) != 110:
        raise ValueError("评测问题数量与预期不符")
    known = {c["section_id"] for c in chunks}
    for item in queries:
        if not set(item["expected_section_ids"]) <= known:
            raise ValueError(f"评测问题引用不存在: {item['id']}")

    manifest = {"version": "v1", "as_of": date.today().isoformat(), "provenance": "self_authored_synthetic", "source_of_truth": "backend/policy.py and live SQLite business tools", "document_count": len(docs), "page_count": len(chunks), "category_counts": dict(counts), "documents": manifest_docs}
    _json(BASE / "index/manifest.json", manifest)
    chunk_path = BASE / "index/chunks.jsonl"
    chunk_path.write_text("".join(json.dumps(c, ensure_ascii=False) + "\n" for c in chunks), encoding="utf-8")
    from knowledge_base.access import write_access_indexes
    manifest["audience_counts"] = write_access_indexes(chunk_path)
    _json(BASE / "index/manifest.json", manifest)
    _json(BASE / "catalog/products_seed_snapshot.json", {"as_of": date.today().isoformat(), "warning": "价格和库存仅为隔离种子快照，实时值必须查询业务数据库", "products": products})
    _json(ROOT / "evals/kb_queries.json", {"version": "v1", "source": "self_authored_synthetic", "queries": queries})
    from evals.build_kb_groundtruth import build as build_groundtruth
    build_groundtruth()
    vector_index = BASE / "index/embeddings.json"
    valid_vector_index = (
        vector_index.is_file()
        and json.loads(vector_index.read_text(encoding="utf-8")).get("source_sha256") == hashlib.sha256(chunk_path.read_bytes()).hexdigest()
    )
    bundle = BASE / "knowledge_base_bundle.zip"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for item in sorted((BASE / "pdfs").rglob("*.pdf")):
            archive.write(item, item.relative_to(ROOT))
        for item in (BASE / "README.md", BASE / "index/manifest.json", chunk_path, BASE / "catalog/products_seed_snapshot.json", ROOT / "evals/kb_queries.json", ROOT / "evals/kb_groundtruth.json", ROOT / "evals/PUBLIC_RAG_DATASETS.md"):
            archive.write(item, item.relative_to(ROOT))
        if valid_vector_index:
            archive.write(vector_index, vector_index.relative_to(ROOT))
    return {"documents": len(docs), "pages": len(chunks), "queries": len(queries), "categories": dict(counts), "bundle": str(bundle)}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
