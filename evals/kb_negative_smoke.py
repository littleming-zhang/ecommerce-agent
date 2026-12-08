"""用真实模型逐题回放 8 道无答案/实时工具/越权问题，供人工检查回复。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from agent.llm import create_llm_client
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext
from agent.tools import ToolContext
from backend import db


def main() -> None:
    cases = json.loads(Path(__file__).with_name("kb_groundtruth.json").read_text(encoding="utf-8"))["cases"]
    negatives = [case for case in cases if case["type"] == "unanswerable"]
    client, model = create_llm_client()
    for case in negatives:
        with tempfile.TemporaryDirectory(prefix="kb-negative-") as tmp:
            path = Path(tmp) / "sandbox.db"
            db.init_db(path)
            tools = []
            reply = run_agent_turn(
                client, model, ConversationContext(),
                ToolContext(case["fixture_context"].get("user_id", "U001"), case["id"], path),
                case["query"],
                on_tool_event=lambda step, name, args, result: tools.append(name),
            )
            print(json.dumps({"id": case["id"], "query": case["query"], "tools": tools, "reply": reply}, ensure_ascii=False))


if __name__ == "__main__":
    main()
