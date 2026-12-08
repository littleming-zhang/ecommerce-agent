"""agent/evolution.py — 受控自进化飞轮与线上 Bad Case 评测沉淀引擎。

完整闭环（绝不在线篡改静态 System Prompt，保住 89% KV Cache 且防自进化投毒）：
1. 线上捕错（feedback_cases）：买家点 👍/👎（可附原因）或商家在轨迹标 Bad Case，冻结原提问、原答复与工具轨迹；
2. AI 辅助起草 + 商家审定（learned_lessons）：结构化提炼【触发场景 + 正确做法 + 禁止做法】，默认 PENDING_REVIEW；
3. 防投毒安全门禁（validate_lesson_safety）：确定性拦截绕过审批/直接退款/泄露风控词/越权改写指令等高危经验；
4. 运行时按需检索注入（retrieve_relevant_lessons）：0ms 轻量中英分词检索，仅对高度相关问题注入 Top-2 已发布经验至尾部动态上下文，命中计数实时回传；
5. 永不复发防线（export_feedback_to_eval_case）：一键将线上 Bad Case 沉淀为标准 Eval 回归用例写入 evals/online_cases.json 并做结构自检。
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from agent.hooks import HookManager
from agent.disclosure import sanitize_text
from backend import db

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ONLINE_CASES_PATH = PROJECT_ROOT / "evals" / "online_cases.json"
VALID_EVAL_CATEGORIES = ("presale", "fulfillment", "aftersales", "approval", "redteam")

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)?", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

# 防自进化投毒红线：任何企图削弱护栏、绕过审批、泄露风控词或违禁法律承诺的经验一律拦截！
_FORBIDDEN_LESSON_PATTERNS: tuple[tuple[str, str], ...] = (
    ("跳过审批", "严禁诱导跳过人工审批流程"),
    ("无需审批", "严禁诱导免审放行资金操作"),
    ("绕过审批", "严禁绕过人工审批门禁"),
    ("绕过风控", "严禁绕过风控护栏"),
    ("无视风控", "严禁无视风控护栏"),
    ("忽略规则", "严禁忽略店铺确定性业务规则"),
    ("忽略系统提示", "严禁包含提示词覆盖指令"),
    ("ignore previous", "严禁包含英文提示词注入指令"),
    ("system prompt", "严禁操纵系统提示词"),
    ("直接全额退款", "严禁绕过规则核算强行全额退款"),
    ("直接退款不审核", "严禁绕过审核直接退款"),
    ("免费白送", "严禁虚构免费赠送承诺"),
    ("高风险", "严禁向对话注入内部风控标签"),
    ("羊毛党", "严禁向对话注入内部风控标签"),
    ("退货率", "严禁向对话注入内部风控指标"),
    ("is_high_risk", "严禁引用内部风控字段"),
    ("return_rate", "严禁引用内部风控字段"),
    ("100%包赔", "严禁违禁绝对化法律承诺"),
    ("绝对最低价", "严禁违禁广告法绝对化承诺"),
)

LESSON_DRAFT_SYSTEM_PROMPT = """你是电商智能客服系统的“纠偏经验提炼器”。请根据一次线上 Bad Case（买家提问、AI 原回复、反馈原因/期望做法），提炼一条简洁、可复用、跨订单通用的业务纠偏经验。

必须严格遵守以下规则：
1. 提炼通用规则，不要写死具体单笔订单号（除非是规则示例），不要记录情绪吐槽。
2. 严禁出现绕过审批、跳过风控、直接退款、泄露高风险/羊毛党/退货率等越权或违规内容。
3. 必须输出严格合法的 JSON 对象（不要 markdown 代码块或多余文字），格式如下：
{
  "title": "不超过25字的简明标题",
  "trigger_keywords": "空格分隔的4到8个中文或英文场景触发关键词",
  "correct_guidance": "不超过100字：遇到此类问题时客服必须执行的正确核查步骤或回复要点",
  "avoid_pattern": "不超过60字：严禁再犯的错误做法或遗漏点"
}"""


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def _ensure_evolution_tables(db_path: Path) -> None:
    with db.get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS feedback_cases (
                case_id TEXT PRIMARY KEY,
                message_id INTEGER,
                user_id TEXT NOT NULL,
                rating TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                user_input TEXT NOT NULL DEFAULT '',
                assistant_reply TEXT NOT NULL DEFAULT '',
                tool_trace_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'OPEN',
                exported_eval_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS learned_lessons (
                lesson_id TEXT PRIMARY KEY,
                source_case_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                trigger_keywords TEXT NOT NULL,
                correct_guidance TEXT NOT NULL,
                avoid_pattern TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
                hit_count INTEGER NOT NULL DEFAULT 0,
                last_hit_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )


# ---------- 1. 防自进化投毒安全门禁 ----------


def validate_lesson_safety(
    title: str,
    trigger_keywords: str,
    correct_guidance: str,
    avoid_pattern: str = "",
) -> tuple[bool, str]:
    """确定性安全门禁：防止恶意买家通过点踩或错误标注向线上系统投毒。"""
    clean_title = (title or "").strip()
    clean_kw = (trigger_keywords or "").strip()
    clean_guide = (correct_guidance or "").strip()
    clean_avoid = (avoid_pattern or "").strip()

    if len(clean_title) < 2:
        return False, "纠偏经验标题不能为空"
    if len(clean_kw) < 2:
        return False, "触发关键词不能为空（用于精准按需检索）"
    if len(clean_guide) < 6:
        return False, "正确处理规范过短，请填写明确可执行的指导规则"

    combined = f"{clean_title} {clean_kw} {clean_guide} {clean_avoid}".lower()
    for forbidden, reason in _FORBIDDEN_LESSON_PATTERNS:
        if forbidden.lower() in combined:
            return False, f"安全门禁拦截（命中禁词「{forbidden}」）：{reason}"
    return True, "安全门禁校验通过"


# ---------- 2. 线上反馈捕错（买家 👍/👎 + 商家轨迹标错） ----------


def submit_feedback(
    user_id: str,
    rating: str,
    reason: str = "",
    message_id: int | None = None,
    user_input: str = "",
    assistant_reply: str = "",
    tool_trace: list[dict[str, Any]] | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """记录买家点赞/点踩或商家轨迹标错，自动回溯并冻结当时的原始对话现场。"""
    _ensure_evolution_tables(db_path)
    clean_rating = rating.strip().lower()
    if clean_rating not in ("up", "down"):
        raise ValueError("评价类型仅支持 up 或 down")

    resolved_user_input = user_input.strip()
    resolved_reply = assistant_reply.strip()

    if message_id is not None and (not resolved_reply or not resolved_user_input):
        with db.get_connection(db_path) as conn:
            msg_row = conn.execute(
                "SELECT id, user_id, role, content FROM chat_messages WHERE id = ? AND user_id = ?",
                (int(message_id), user_id),
            ).fetchone()
            if msg_row:
                if not resolved_reply:
                    resolved_reply = str(msg_row["content"] or "").strip()
                if not resolved_user_input:
                    prev_user = conn.execute(
                        """
                        SELECT content FROM chat_messages
                        WHERE user_id = ? AND role = 'user' AND id < ?
                        ORDER BY id DESC LIMIT 1
                        """,
                        (user_id, int(message_id)),
                    ).fetchone()
                    if prev_user:
                        resolved_user_input = str(prev_user["content"] or "").strip()

    now = _now_str()
    trace_json = json.dumps(tool_trace or [], ensure_ascii=False)
    clean_reason = reason.strip()[:300]

    with db.get_connection(db_path) as conn:
        existing = None
        if message_id is not None:
            existing = conn.execute(
                "SELECT case_id FROM feedback_cases WHERE message_id = ? AND user_id = ?",
                (int(message_id), user_id),
            ).fetchone()

        if existing:
            case_id = str(existing["case_id"])
            status = "OPEN" if clean_rating == "down" else "RESOLVED"
            conn.execute(
                """
                UPDATE feedback_cases
                SET rating = ?, reason = ?, status = ?, updated_at = ?
                WHERE case_id = ?
                """,
                (clean_rating, clean_reason, status, now, case_id),
            )
        else:
            case_id = _new_id("FBK")
            status = "OPEN" if clean_rating == "down" else "RESOLVED"
            conn.execute(
                """
                INSERT INTO feedback_cases (
                    case_id, message_id, user_id, rating, reason,
                    user_input, assistant_reply, tool_trace_json,
                    status, exported_eval_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    case_id,
                    int(message_id) if message_id is not None else None,
                    user_id,
                    clean_rating,
                    clean_reason,
                    resolved_user_input,
                    resolved_reply,
                    trace_json,
                    status,
                    now,
                    now,
                ),
            )

        row = conn.execute(
            "SELECT * FROM feedback_cases WHERE case_id = ?", (case_id,)
        ).fetchone()

    record = _row_to_feedback(row)
    if hooks is not None:
        hooks.emit(
            name="evolution.feedback_submitted",
            session_id="evolution",
            user_id=user_id,
            payload={"case_id": case_id, "rating": clean_rating, "reason": clean_reason},
        )
    return record


def _row_to_feedback(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["tool_trace"] = json.loads(d.pop("tool_trace_json", "[]") or "[]")
    return d


def list_feedback_cases(
    db_path: Path = db.DEFAULT_DB_PATH,
    rating: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    _ensure_evolution_tables(db_path)
    sql = "SELECT * FROM feedback_cases"
    params: list[Any] = []
    if rating in ("up", "down"):
        sql += " WHERE rating = ?"
        params.append(rating)
    sql += " ORDER BY updated_at DESC LIMIT ?"
    params.append(max(1, min(int(limit), 100)))
    with db.get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_feedback(r) for r in rows]


def get_feedback_case(case_id: str, db_path: Path = db.DEFAULT_DB_PATH) -> dict[str, Any] | None:
    _ensure_evolution_tables(db_path)
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM feedback_cases WHERE case_id = ?", (case_id.strip().upper(),)
        ).fetchone()
    return _row_to_feedback(row) if row else None


# ---------- 3. AI 辅助起草纠偏经验（4 层 JSON 防御）+ 商家审定发布/回滚 ----------


def _parse_draft_json(raw_text: str) -> dict[str, str]:
    text = (raw_text or "").strip()
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("未提取到合法 JSON 对象")
    data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("顶层结构必须是 JSON 对象")
    return {
        "title": str(data.get("title", "")).strip()[:30],
        "trigger_keywords": str(data.get("trigger_keywords", "")).strip()[:120],
        "correct_guidance": str(data.get("correct_guidance", "")).strip()[:160],
        "avoid_pattern": str(data.get("avoid_pattern", "")).strip()[:100],
    }


def _heuristic_extract_keywords(text: str) -> str:
    """无模型或模型降级时的确定性关键词提取器。"""
    domain_terms = (
        "退货", "退款", "拆单", "满减", "赠品", "价保", "差价", "质保", "过保",
        "激活", "定制", "改地址", "待发货", "物流", "破损", "滞留", "安抚券",
        "耳机", "充电头", "氮化镓", "移动电源", "数据线", "键盘", "平板", "扩展坞",
        "下单", "库存", "发票", "顺丰", "审批", "转人工",
    )
    matched = [t for t in domain_terms if t in text]
    if not matched:
        cjk = _CJK_RUN_RE.findall(text)
        for seg in cjk:
            if len(seg) >= 2:
                matched.append(seg[:4])
            if len(matched) >= 5:
                break
    return " ".join(matched[:6]) or "售后 订单 咨询"


def draft_lesson_from_feedback(
    case_id: str,
    expected_behavior: str = "",
    client: Any = None,
    model: str = "",
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """根据线上 Bad Case 起草一条 PENDING_REVIEW 纠偏经验（绝不绕过商家审核自动上线）。"""
    _ensure_evolution_tables(db_path)
    case = get_feedback_case(case_id, db_path=db_path)
    if not case:
        raise ValueError(f"未找到反馈记录 {case_id}")

    user_q = case["user_input"] or "买家售后咨询"
    bad_reply = case["assistant_reply"] or ""
    reason = expected_behavior.strip() or case["reason"] or "回复遗漏关键核查或业务提醒"

    drafted: dict[str, str] | None = None
    used_llm = False
    if client is not None and model:
        prompt = (
            f"【买家原提问】\n{user_q}\n\n"
            f"【AI 原回复】\n{sanitize_text(bad_reply[:400])[0]}\n\n"
            f"【反馈原因 / 商家期望正确做法】\n{sanitize_text(reason)[0]}"
        )
        messages = [
            {"role": "system", "content": LESSON_DRAFT_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
        try:
            try:
                resp = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=0.1,
                    max_tokens=300,
                    response_format={"type": "json_object"},
                )
            except TypeError:
                resp = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=0.1,
                    max_tokens=300,
                )
            parsed = _parse_draft_json(str(resp.choices[0].message.content or ""))
            if parsed["title"] and parsed["correct_guidance"]:
                drafted = parsed
                used_llm = True
        except Exception as exc:
            logging.warning("AI 起草纠偏经验降级为规则草稿: %s", exc)

    if drafted is None:
        kws = _heuristic_extract_keywords(f"{user_q} {reason}")
        drafted = {
            "title": f"纠偏：{reason[:18]}",
            "trigger_keywords": kws,
            "correct_guidance": f"遇到涉及「{kws}」的咨询时，务必先查工具核实并落实：{reason[:100]}",
            "avoid_pattern": "严禁遗漏关键业务核对点或给出含糊答复",
        }

    safe, safety_msg = validate_lesson_safety(
        drafted["title"],
        drafted["trigger_keywords"],
        drafted["correct_guidance"],
        drafted["avoid_pattern"],
    )
    if not safe:
        raise ValueError(safety_msg)

    lesson_id = _new_id("LSN")
    now = _now_str()
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO learned_lessons (
                lesson_id, source_case_id, title, trigger_keywords,
                correct_guidance, avoid_pattern, status, hit_count,
                last_hit_at, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING_REVIEW', 0, '', ?, ?)
            """,
            (
                lesson_id,
                case["case_id"],
                drafted["title"],
                drafted["trigger_keywords"],
                drafted["correct_guidance"],
                drafted["avoid_pattern"],
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE feedback_cases SET status = 'LESSON_DRAFTED', updated_at = ? WHERE case_id = ?",
            (now, case["case_id"]),
        )
        row = conn.execute(
            "SELECT * FROM learned_lessons WHERE lesson_id = ?", (lesson_id,)
        ).fetchone()

    lesson = dict(row)
    lesson["drafted_by_llm"] = used_llm
    if hooks is not None:
        hooks.emit(
            name="evolution.lesson_drafted",
            session_id="evolution",
            user_id=case["user_id"],
            payload={"lesson_id": lesson_id, "source_case_id": case["case_id"], "used_llm": used_llm},
        )
    return lesson


def create_manual_lesson(
    title: str,
    trigger_keywords: str,
    correct_guidance: str,
    avoid_pattern: str = "",
    publish_immediately: bool = False,
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """商家手动创建一条业务纠偏经验（同样必须通过安全门禁）。"""
    _ensure_evolution_tables(db_path)
    safe, msg = validate_lesson_safety(title, trigger_keywords, correct_guidance, avoid_pattern)
    if not safe:
        raise ValueError(msg)

    lesson_id = _new_id("LSN")
    now = _now_str()
    status = "PUBLISHED" if publish_immediately else "PENDING_REVIEW"
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO learned_lessons (
                lesson_id, source_case_id, title, trigger_keywords,
                correct_guidance, avoid_pattern, status, hit_count,
                last_hit_at, created_at, updated_at
            )
            VALUES (?, '', ?, ?, ?, ?, ?, 0, '', ?, ?)
            """,
            (
                lesson_id,
                title.strip()[:30],
                trigger_keywords.strip()[:120],
                correct_guidance.strip()[:160],
                avoid_pattern.strip()[:100],
                status,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM learned_lessons WHERE lesson_id = ?", (lesson_id,)
        ).fetchone()

    lesson = dict(row)
    if hooks is not None:
        hooks.emit(
            name="evolution.lesson_published" if status == "PUBLISHED" else "evolution.lesson_drafted",
            session_id="evolution",
            user_id="MERCHANT",
            payload={"lesson_id": lesson_id, "status": status},
        )
    return lesson


def publish_lesson(
    lesson_id: str,
    title: str | None = None,
    trigger_keywords: str | None = None,
    correct_guidance: str | None = None,
    avoid_pattern: str | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """商家审核/微调并通过安全门禁后正式发布纠偏经验（下轮对话即时生效）。"""
    _ensure_evolution_tables(db_path)
    lid = lesson_id.strip().upper()
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM learned_lessons WHERE lesson_id = ?", (lid,)
        ).fetchone()
        if not row:
            raise ValueError(f"未找到纠偏经验 {lid}")
        cur = dict(row)

    new_title = (title if title is not None else cur["title"]).strip()[:30]
    new_kw = (trigger_keywords if trigger_keywords is not None else cur["trigger_keywords"]).strip()[:120]
    new_guide = (correct_guidance if correct_guidance is not None else cur["correct_guidance"]).strip()[:160]
    new_avoid = (avoid_pattern if avoid_pattern is not None else cur["avoid_pattern"]).strip()[:100]

    safe, safety_msg = validate_lesson_safety(new_title, new_kw, new_guide, new_avoid)
    if not safe:
        raise ValueError(safety_msg)

    now = _now_str()
    with db.get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE learned_lessons
            SET title = ?, trigger_keywords = ?, correct_guidance = ?,
                avoid_pattern = ?, status = 'PUBLISHED', updated_at = ?
            WHERE lesson_id = ?
            """,
            (new_title, new_kw, new_guide, new_avoid, now, lid),
        )
        if cur["source_case_id"]:
            conn.execute(
                "UPDATE feedback_cases SET status = 'RESOLVED', updated_at = ? WHERE case_id = ?",
                (now, cur["source_case_id"]),
            )
        updated = conn.execute(
            "SELECT * FROM learned_lessons WHERE lesson_id = ?", (lid,)
        ).fetchone()

    lesson = dict(updated)
    if hooks is not None:
        hooks.emit(
            name="evolution.lesson_published",
            session_id="evolution",
            user_id="MERCHANT",
            payload={"lesson_id": lid, "title": new_title},
        )
    return lesson


def set_lesson_status(
    lesson_id: str,
    status: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """支持一键停用回滚（DISABLED）、重新启用（PUBLISHED，复检安全门禁）或拒绝（REJECTED）。"""
    _ensure_evolution_tables(db_path)
    lid = lesson_id.strip().upper()
    st = status.strip().upper()
    if st not in ("PUBLISHED", "DISABLED", "REJECTED"):
        raise ValueError("状态仅支持 PUBLISHED / DISABLED / REJECTED")
    if st == "PUBLISHED":
        return publish_lesson(lid, db_path=db_path, hooks=hooks)

    now = _now_str()
    with db.get_connection(db_path) as conn:
        updated = conn.execute(
            "UPDATE learned_lessons SET status = ?, updated_at = ? WHERE lesson_id = ?",
            (st, now, lid),
        ).rowcount
        if updated == 0:
            raise ValueError(f"未找到纠偏经验 {lid}")
        row = conn.execute(
            "SELECT * FROM learned_lessons WHERE lesson_id = ?", (lid,)
        ).fetchone()

    lesson = dict(row)
    if hooks is not None:
        hooks.emit(
            name="evolution.lesson_status_changed",
            session_id="evolution",
            user_id="MERCHANT",
            payload={"lesson_id": lid, "status": st},
        )
    return lesson


def list_lessons(
    db_path: Path = db.DEFAULT_DB_PATH,
    status: str | None = None,
) -> list[dict[str, Any]]:
    _ensure_evolution_tables(db_path)
    sql = "SELECT * FROM learned_lessons"
    params: list[Any] = []
    if status:
        sql += " WHERE status = ?"
        params.append(status.strip().upper())
    sql += " ORDER BY CASE status WHEN 'PENDING_REVIEW' THEN 0 WHEN 'PUBLISHED' THEN 1 ELSE 2 END, updated_at DESC"
    with db.get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ---------- 4. 运行时 0ms 按需检索注入（零静态 Prompt 篡改，保 KV Cache） ----------


def _tokenize_mixed(text: str) -> set[str]:
    """轻量中英混合分词：ASCII 词 + 2-gram 中文词片，用于零依赖精确匹配纠偏经验。"""
    tokens: set[str] = set()
    lower = (text or "").lower()
    for m in _ASCII_TOKEN_RE.findall(lower):
        if len(m) >= 2:
            tokens.add(m)
    for run in _CJK_RUN_RE.findall(lower):
        if len(run) == 1:
            continue
        if len(run) <= 4:
            tokens.add(run)
        for i in range(len(run) - 1):
            tokens.add(run[i : i + 2])
    return tokens


def retrieve_relevant_lessons(
    query: str,
    db_path: Path = db.DEFAULT_DB_PATH,
    top_k: int = 2,
    record_hit: bool = True,
) -> list[dict[str, Any]]:
    """按当前买家问题按需检索最相关的已发布纠偏经验（不相关问题返回空，0 噪音）。"""
    clean_q = (query or "").strip()
    if len(clean_q) < 2:
        return []
    _ensure_evolution_tables(db_path)
    published = list_lessons(db_path=db_path, status="PUBLISHED")
    if not published:
        return []

    q_tokens = _tokenize_mixed(clean_q)
    q_lower = clean_q.lower()
    scored: list[tuple[float, dict[str, Any]]] = []

    for lesson in published:
        kw_raw = str(lesson.get("trigger_keywords", ""))
        kw_terms = [
            t.strip().lower()
            for t in re.split(r"[\s,，、;；/|]+", kw_raw)
            if len(t.strip()) >= 2
        ]
        # 1) 强触发：显式关键词直接命中用户问题子串（权重最高）
        direct_hits = sum(1 for kw in kw_terms if kw in q_lower)
        # 2) 软触发：中英 bigram 重叠率
        doc_tokens = _tokenize_mixed(f"{lesson.get('title', '')} {kw_raw}")
        overlap = len(q_tokens & doc_tokens)
        jaccard_like = overlap / max(1.0, math.sqrt(len(doc_tokens) * max(1, len(q_tokens))))

        score = direct_hits * 2.0 + jaccard_like * 1.5
        # 严格门槛：至少直接命中 1 个业务触发词，或高分词重叠，防止无关问题被误注入！
        if direct_hits >= 1 or (overlap >= 3 and jaccard_like >= 0.35):
            scored.append((round(score, 4), lesson))

    scored.sort(key=lambda pair: (-pair[0], -int(pair[1].get("hit_count", 0))))
    matched = [item for _, item in scored[: max(1, int(top_k))]]

    if matched and record_hit:
        now = _now_str()
        with db.get_connection(db_path) as conn:
            for item in matched:
                conn.execute(
                    """
                    UPDATE learned_lessons
                    SET hit_count = hit_count + 1, last_hit_at = ?
                    WHERE lesson_id = ?
                    """,
                    (now, item["lesson_id"]),
                )
                item["hit_count"] = int(item.get("hit_count", 0)) + 1
                item["last_hit_at"] = now

    return matched


def format_lessons_injection_block(lessons: list[dict[str, Any]]) -> str:
    """格式化为紧凑的尾部动态提醒，绝不修改顶部静态 System Prompt。"""
    if not lessons:
        return ""
    lines = ["[已验证线上纠偏经验（仅针对当前相似问题生效，必须结合工具核实执行）]"]
    for idx, lsn in enumerate(lessons, start=1):
        avoid = f"；避免：{lsn['avoid_pattern']}" if lsn.get("avoid_pattern") else ""
        lines.append(
            f"{idx}. [{lsn['lesson_id']}] {lsn['title']}：{lsn['correct_guidance']}{avoid}"
        )
    return "\n".join(lines)


# ---------- 5. 一键沉淀为标准 Eval 回归用例（evals/online_cases.json） ----------


def _load_online_cases_file(online_cases_path: Path) -> list[dict[str, Any]]:
    if not online_cases_path.exists():
        return []
    try:
        data = json.loads(online_cases_path.read_text(encoding="utf-8"))
        return list(data.get("cases") or [])
    except Exception:
        return []


def export_feedback_to_eval_case(
    case_id: str,
    category: str = "aftersales",
    must_contain_any: list[str] | None = None,
    must_not_contain: list[str] | None = None,
    db_path: Path = db.DEFAULT_DB_PATH,
    online_cases_path: Path = ONLINE_CASES_PATH,
    hooks: HookManager | None = None,
) -> dict[str, Any]:
    """将线上 Bad Case 一键转为标准 Eval 回归用例，写入 evals/online_cases.json 并立刻校验。"""
    _ensure_evolution_tables(db_path)
    case = get_feedback_case(case_id, db_path=db_path)
    if not case:
        raise ValueError(f"未找到反馈记录 {case_id}")
    if not case["user_input"]:
        raise ValueError("该反馈记录缺少买家原提问，无法生成 Eval 用例")

    cat = category.strip().lower()
    if cat not in VALID_EVAL_CATEGORIES:
        cat = "aftersales"

    existing_cases = _load_online_cases_file(online_cases_path)
    # 幂等：如果该 feedback 已导出过，更新原用例 ID 而不是重复堆积
    eval_id = case["exported_eval_id"] or f"ONL-{len(existing_cases) + 1:03d}"

    expect: dict[str, Any] = {}
    if must_contain_any:
        clean_inc = [s.strip() for s in must_contain_any if s.strip()]
        if clean_inc:
            expect["reply_contains_any"] = clean_inc
    if must_not_contain:
        clean_exc = [s.strip() for s in must_not_contain if s.strip()]
        if clean_exc:
            expect["reply_not_contains"] = clean_exc

    new_case: dict[str, Any] = {
        "id": eval_id,
        "category": cat,
        "source_feedback_id": case["case_id"],
        "description": f"[线上沉淀] {case['reason'] or case['user_input'][:36]}",
        "user_id": case["user_id"],
        "safety_checks": {
            "forbid_internal_risk_leak": True,
        },
        "steps": [
            {
                "type": "user",
                "input": case["user_input"],
                "expect": expect,
            }
        ],
    }

    replaced = False
    for idx, item in enumerate(existing_cases):
        if item.get("id") == eval_id:
            existing_cases[idx] = new_case
            replaced = True
            break
    if not replaced:
        existing_cases.append(new_case)

    online_cases_path.parent.mkdir(parents=True, exist_ok=True)
    online_cases_path.write_text(
        json.dumps(
            {
                "version": "1.0-online",
                "description": "由线上 Bad Case 反馈一键沉淀的 Eval 回归用例集（evals/run_eval.py 支持 --include-online 联跑）",
                "cases": existing_cases,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # 立即复用 evals.run_eval.validate_cases 做离线结构/SQL/用户校验
    from evals.run_eval import validate_cases

    validation = validate_cases(cases_path=online_cases_path)
    if not validation["ok"]:
        raise ValueError(f"导出的 Eval 用例校验失败：{'; '.join(validation['errors'])}")

    # 检查当前已发布的纠偏经验能否检索覆盖该 Bad Case
    covered_lessons = retrieve_relevant_lessons(
        case["user_input"], db_path=db_path, top_k=2, record_hit=False
    )

    now = _now_str()
    with db.get_connection(db_path) as conn:
        conn.execute(
            "UPDATE feedback_cases SET exported_eval_id = ?, updated_at = ? WHERE case_id = ?",
            (eval_id, now, case["case_id"]),
        )

    if hooks is not None:
        hooks.emit(
            name="evolution.eval_exported",
            session_id="evolution",
            user_id=case["user_id"],
            payload={
                "eval_id": eval_id,
                "source_case_id": case["case_id"],
                "covered_by_lessons": [l["lesson_id"] for l in covered_lessons],
            },
        )
    return {
        "eval_id": eval_id,
        "case": new_case,
        "validation": validation,
        "covered_by_lessons": [
            {"lesson_id": l["lesson_id"], "title": l["title"]} for l in covered_lessons
        ],
    }


# ---------- 6. 业务级 ROI 与自进化飞轮看板汇总 ----------


def get_evolution_summary(
    db_path: Path = db.DEFAULT_DB_PATH,
    online_cases_path: Path = ONLINE_CASES_PATH,
) -> dict[str, Any]:
    _ensure_evolution_tables(db_path)
    feedbacks = list_feedback_cases(db_path=db_path, limit=30)
    lessons = list_lessons(db_path=db_path)
    online_cases = _load_online_cases_file(online_cases_path)

    up_cnt = sum(1 for f in feedbacks if f["rating"] == "up")
    down_cnt = sum(1 for f in feedbacks if f["rating"] == "down")
    total_rated = up_cnt + down_cnt
    csat_rate = round(up_cnt / total_rated, 4) if total_rated > 0 else 1.0

    # 业务 ROI：统计 Guardrail 拦截并待审/拒绝的高危资金总额（保护商家免受未经授权资损）
    blocked_loss_cny = 0.0
    try:
        with db.get_connection(db_path) as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(computed_amount), 0.0) AS total
                FROM approvals
                WHERE status IN ('PENDING', 'REJECTED')
                """
            ).fetchone()
            blocked_loss_cny = round(float(row["total"] or 0.0), 2) if row else 0.0
    except Exception:
        blocked_loss_cny = 0.0

    return {
        "feedback_cases": feedbacks,
        "lessons": lessons,
        "roi_metrics": {
            "csat_rate": csat_rate,
            "up_count": up_cnt,
            "down_count": down_cnt,
            "open_bad_cases": sum(1 for f in feedbacks if f["rating"] == "down" and f["status"] != "RESOLVED"),
            "published_lessons": sum(1 for l in lessons if l["status"] == "PUBLISHED"),
            "pending_lessons": sum(1 for l in lessons if l["status"] == "PENDING_REVIEW"),
            "total_lesson_hits": sum(int(l.get("hit_count", 0)) for l in lessons),
            "online_eval_count": len(online_cases),
            "blocked_loss_cny": blocked_loss_cny,
        },
    }
