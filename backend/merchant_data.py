"""单店铺商家自带数据：严格校验后原子发布 CSV 商品与公开 PDF 页面。"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import math
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from backend import db

PRODUCT_COLUMNS = ("product_id", "name", "category", "price", "stock",
                   "supports_7day_no_reason", "activation_voids_return", "warranty_days", "specs")
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_PDF_BYTES = 8 * 1024 * 1024


def _decode(data_url: str, media: str, limit: int) -> bytes:
    if not isinstance(data_url, str) or "," not in data_url:
        raise ValueError("上传文件格式无效")
    header, encoded = data_url.split(",", 1)
    if not header.lower().startswith("data:") or "base64" not in header.lower():
        raise ValueError("请上传 base64 文件")
    if media == "pdf" and "pdf" not in header.lower():
        raise ValueError("请选择 PDF 文件")
    if len(encoded) > (limit * 4 // 3 + 16):
        raise ValueError("上传文件超过大小限制")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("上传文件内容无法解码") from exc
    if not raw or len(raw) > limit:
        raise ValueError("上传文件为空或超过大小限制")
    return raw


def parse_product_csv(data_url: str) -> list[dict[str, Any]]:
    raw = _decode(data_url, "csv", MAX_CSV_BYTES)
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV 请保存为 UTF-8 编码") from exc
    reader = csv.DictReader(io.StringIO(content))
    if not reader.fieldnames or not set(PRODUCT_COLUMNS) <= set(reader.fieldnames):
        raise ValueError("CSV 缺少必填列，请下载商品表模板")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line_no, source in enumerate(reader, 2):
        if len(rows) >= 500:
            raise ValueError("单次最多导入 500 件商品")
        pid = str(source["product_id"] or "").strip().upper()
        if not 1 <= len(pid) <= 40 or not all(c.isalnum() or c in "-_" for c in pid) or pid in seen:
            raise ValueError(f"第 {line_no} 行商品编号无效或重复")
        seen.add(pid)
        name = str(source["name"] or "").strip()
        category = str(source["category"] or "").strip()
        specs = str(source["specs"] or "").strip()
        if not name or len(name) > 120 or not category or len(category) > 60 or len(specs) > 1000:
            raise ValueError(f"第 {line_no} 行商品名称、分类或规格无效")
        try:
            price = float(source["price"])
            stock = int(source["stock"])
            warranty = int(source["warranty_days"])
            flags = [int(source[key]) for key in ("supports_7day_no_reason", "activation_voids_return")]
        except (ValueError, TypeError) as exc:
            raise ValueError(f"第 {line_no} 行价格、库存、质保天数或布尔值无效") from exc
        if not math.isfinite(price) or price <= 0 or round(price, 2) != price or stock < 0 or warranty < 0 or warranty > 3650 or any(v not in (0, 1) for v in flags):
            raise ValueError(f"第 {line_no} 行数值超出允许范围")
        rows.append(dict(zip(PRODUCT_COLUMNS, (pid, name, category, price, stock, *flags, warranty, specs))))
    if not rows:
        raise ValueError("CSV 没有商品数据")
    return rows


def import_products(data_url: str, db_path: Path, *, preview: bool = False) -> dict[str, Any]:
    rows = parse_product_csv(data_url)
    if preview:
        return {"count": len(rows), "sample": rows[:5], "preview": True}
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        db.ensure_columns(conn, "products", {"source": "TEXT NOT NULL DEFAULT 'demo'"})
        for row in rows:
            conn.execute("""INSERT INTO products
                (product_id,name,category,price,stock,supports_7day_no_reason,activation_voids_return,warranty_days,specs,source)
                VALUES (?,?,?,?,?,?,?,?,?,'merchant')
                ON CONFLICT(product_id) DO UPDATE SET
                name=excluded.name,category=excluded.category,price=excluded.price,stock=excluded.stock,
                supports_7day_no_reason=excluded.supports_7day_no_reason,
                activation_voids_return=excluded.activation_voids_return,warranty_days=excluded.warranty_days,
                specs=excluded.specs,source='merchant'""", tuple(row[c] for c in PRODUCT_COLUMNS))
        conn.execute("INSERT OR REPLACE INTO store_settings(key,value,updated_at) VALUES ('catalog_source','merchant',?)",
                     (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
    return {"count": len(rows), "sample": rows[:5], "preview": False}


def parse_pdf(data_url: str, title: str, category: str) -> list[dict[str, Any]]:
    raw = _decode(data_url, "pdf", MAX_PDF_BYTES)
    if not raw.startswith(b"%PDF-"):
        raise ValueError("PDF 文件头无效")
    if category not in ("sop", "manual"):
        raise ValueError("资料类型必须是售后政策或产品说明书")
    title = title.strip()
    if not 1 <= len(title) <= 100:
        raise ValueError("资料标题须为 1 至 100 个字符")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("请安装项目的 kb 可选依赖以支持 PDF 导入") from exc
    try:
        reader = PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError("不支持加密 PDF 或超过 100 页的文件")
        pages = []
        for number, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append({"page": number, "text": text[:12000]})
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("PDF 无法安全读取，请检查文件内容") from exc
    if not pages:
        raise ValueError("PDF 未提取到文字，请上传可复制文字的文件")
    return pages


def import_pdf(data_url: str, title: str, category: str, db_path: Path, *, preview: bool = False) -> dict[str, Any]:
    pages = parse_pdf(data_url, title, category)
    if preview:
        return {"pages": len(pages), "sample": pages[0]["text"][:300], "preview": True}
    doc_id = "MKB-" + uuid.uuid4().hex[:10].upper()
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS merchant_documents (
            doc_id TEXT NOT NULL, title TEXT NOT NULL, category TEXT NOT NULL,
            page INTEGER NOT NULL, text TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, PRIMARY KEY(doc_id,page))""")
        conn.execute("UPDATE merchant_documents SET active=0 WHERE title=? AND category=?", (title.strip(), category))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn.executemany("INSERT INTO merchant_documents VALUES (?,?,?,?,?,1,?)",
                         [(doc_id, title.strip(), category, p["page"], p["text"], now) for p in pages])
    return {"doc_id": doc_id, "pages": len(pages), "preview": False}
