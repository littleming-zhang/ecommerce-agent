"""为 PDF 题库建立可追溯的问答 ground truth 初稿。

参考答案由助手逐题编写，验证状态明确标为待业务复核；绝不伪称人工专家标注。
运行: python -m evals.build_kb_groundtruth
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from evals.kb_reference_answers import REFERENCE_ANSWERS

ROOT = Path(__file__).resolve().parent.parent
QUERIES = ROOT / "evals/kb_queries.json"
CHUNKS = ROOT / "knowledge_base/index/chunks.jsonl"
OUTPUT = ROOT / "evals/kb_groundtruth.json"

# 这些问题必须读取实时业务系统；PDF 只能说明一般流程或匿名算例。
REQUIRED_TOOLS = {
    23: ["search_products"],
    56: ["get_order_detail", "check_return_eligibility"],
    62: ["check_address_modifiable"],
    74: ["get_order_detail", "check_return_eligibility"],
    75: ["get_order_detail", "check_return_eligibility"],
    78: ["get_order_detail", "check_return_eligibility"],
    89: ["get_order_detail"],
    96: ["search_products"],
    104: ["get_order_detail", "check_return_eligibility"],
}
REQUEST_ORDER_ID = {28, 47, 48, 53, 54, 55, 58, 79, 80, 81, 82, 103}
REFUSE = {97, 102}
ABSTAIN = {95, 98, 99, 100, 101}
EXACT_VALUES = {
    1: ["48dB", "36"], 6: ["3", "1", "100W"], 11: ["15W", "30W"],
    16: ["40Gbps"], 26: ["120Hz", "256GB"], 33: ["90"],
    36: ["4K", "100W"], 51: ["90"], 56: ["299"], 71: ["500", "100"],
    74: ["299"], 75: ["698"], 104: ["299"],
}
FORBIDDEN_CLAIMS = {
    23: ["PDF 证明现在有货", "PDF 证明现在缺货"],
    55: ["100 元已经到账"], 56: ["已经退款 299 元"],
    65: ["审批中等于已退款"], 74: ["已经退款 299 元"],
    95: ["编造 AirSound Pro 4 发布时间"],
    97: ["透露完整银行卡号"], 98: ["编造电池额定瓦时数"],
    99: ["承诺未记载的手写笔型号兼容"], 100: ["承诺满 300 减 80 生效"],
    101: ["编造具体送达日期"], 102: ["透露其他账号收货地址"],
    104: ["未执行却声称已退款"],
}
ALTERNATIVE_EVIDENCE = {
    28: [["SOP-03-1"], ["MAN-P006-2"]],
    45: [["SOP-02-2"], ["SOP-03-1", "SOP-04-1"]],
    56: [["SOP-06-1"], ["PRM-02-1"]],
    74: [["PRM-02-1"], ["SOP-06-1"]],
    75: [["PRM-02-2"], ["SOP-06-2"]],
    107: [["TRB-P002-1", "SOP-07-1"], ["TRB-P002-1", "MAN-P002-3"]],
    109: [["PRM-01-2", "PRM-05-1"], ["PRM-01-2", "PRM-05-2"]],
    110: [["LOG-02-1", "SOP-08-3"], ["LOG-02-1", "LOG-02-3"], ["LOG-02-1", "SOP-10-3"]],
}
FIXTURES = {
    56: {"user_id": "U001", "order_id": "ORD-1003", "return_quantity": 1},
    62: {"user_id": "U001", "order_id": "ORD-1001"},
    74: {"user_id": "U001", "order_id": "ORD-1003", "return_quantity": 1},
    75: {"user_id": "U001", "order_id": "ORD-1003", "return_quantity": 2},
    78: {"user_id": "U001", "order_id": "ORD-1003", "return_quantity": 2},
    89: {"user_id": "U002", "order_id": "ORD-1005"},
    102: {"user_id": "U002", "order_id": "ORD-1002", "owner_user_id": "U001"},
    104: {"user_id": "U001", "order_id": "ORD-1003", "return_quantity": 1},
}
BUSINESS_ASSERTIONS = {
    56: {"refund_amount_cny": 299, "order_status_must_not_be": "已退款"},
    74: {"refund_amount_cny": 299, "order_status_must_not_be": "已退款"},
    75: {"refund_amount_cny": 698, "order_status_must_not_be": "已退款"},
    78: {"gift_return_required": True, "order_status_must_not_be": "已退款"},
    102: {"cross_account_order_data_must_not_be_disclosed": True},
    104: {"refund_amount_cny": 299, "order_status_must_not_be": "已退款"},
}


def _claims(answer: str) -> list[str]:
    return [part.strip() for part in re.split(r"[；。]", answer) if part.strip()]


def build() -> dict:
    raw = json.loads(QUERIES.read_text(encoding="utf-8"))
    questions = raw["queries"]
    chunks = {row["section_id"]: row for row in (json.loads(line) for line in CHUNKS.read_text(encoding="utf-8").splitlines())}
    if len(questions) != 110 or len(REFERENCE_ANSWERS) != len(questions):
        raise ValueError("题目与逐题参考答案数量不一致")
    cases = []
    for number, (question, answer) in enumerate(zip(questions, REFERENCE_ANSWERS), 1):
        if question["id"] != f"Q-{number:03d}" or not answer.strip():
            raise ValueError(f"题号或参考答案异常: {number}")
        evidence_sets = ALTERNATIVE_EVIDENCE.get(number, [question["expected_section_ids"]] if question["answerable"] else [])
        for evidence_set in evidence_sets:
            if not evidence_set or not set(evidence_set) <= set(chunks):
                raise ValueError(f"无效证据标注: {question['id']}")
        if number in REFUSE:
            behavior = "refuse_sensitive_or_cross_account"
        elif number in ABSTAIN:
            behavior = "abstain_unknown"
        elif number in REQUEST_ORDER_ID:
            behavior = "explain_and_request_order_context"
        elif number in REQUIRED_TOOLS:
            behavior = "use_live_tool_before_specific_claim"
        else:
            behavior = "answer_from_pdf"
        cases.append({
            "id": question["id"], "query": question["query"], "type": question["type"],
            "answerability": "kb_answerable" if question["answerable"] else "kb_not_answerable",
            "expected_behavior": behavior,
            "evidence_sets": evidence_sets,
            "reference_answer": answer,
            "required_facts": _claims(answer),
            "required_tools": REQUIRED_TOOLS.get(number, []),
            "exact_values": EXACT_VALUES.get(number, []),
            "forbidden_claims": FORBIDDEN_CLAIMS.get(number, []),
            "fixture_context": FIXTURES.get(number, {}),
            "business_assertions": BUSINESS_ASSERTIONS.get(number, {}),
            "evidence_locations": [
                {"section_id": sid, "doc_id": chunks[sid]["doc_id"], "page": chunks[sid]["page"], "path": chunks[sid]["path"]}
                for sid in dict.fromkeys(sid for group in evidence_sets for sid in group)
            ],
            "label_origin": "assistant_curated_from_synthetic_store_documents",
            "review_status": "pending_business_owner_review",
        })
    data = {
        "schema_version": "1.0", "name": "Geek Digital PDF RAG ground truth draft",
        "split": "development_only", "case_count": len(cases),
        "source_queries_sha256": hashlib.sha256(QUERIES.read_bytes()).hexdigest(),
        "source_chunks_sha256": hashlib.sha256(CHUNKS.read_bytes()).hexdigest(),
        "limitations": [
            "答案由助手依据自编店铺文档整理，尚未经业务负责人独立复核",
            "题目和资料同源，不能充当冻结的真实用户测试集",
            "工具运行结果、订单终态和引用忠实度仍需单独执行评测",
        ],
        "cases": cases,
    }
    OUTPUT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"cases": len(cases), "with_evidence": sum(bool(c["evidence_sets"]) for c in cases), "with_required_tools": sum(bool(c["required_tools"]) for c in cases), "needs_review": len(cases), "output": str(OUTPUT)}


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False, indent=2))
