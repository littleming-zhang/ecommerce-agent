"""main.py — 命令行交互入口（接入 HookManager 成本观测与 Trajectory 落盘）。"""

from __future__ import annotations

import copy
import uuid

import sys

from agent import memory
from agent.hooks import HookManager
from agent.llm import create_llm_client
from agent.loop import run_agent_turn
from agent.prompts import ConversationContext, build_system_prompt
from agent.telemetry import TrajectoryRecorder
from agent.tools import ToolContext
from agent.checkpoint import CheckpointStore
from backend import db

CLI_SESSION_ID = "cli-local"

DEMO_USERS = {
    "U001": "张伟 [VIP黑金] | ORD-1001待发货, ORD-1002已激活降价耳机, ORD-1003满减+赠品2件扩展坞, ORD-1004签收6天平板",
    "U002": "李敏 [普通会员] | ORD-1005滞留异常, ORD-1006小额数据线, ORD-1007超7天在保, ORD-1008定制壳, ORD-1009已退款",
    "U003": "王强 [高风险账号] | ORD-1010已激活耳机, ORD-1011小额数据线(对照组)",
    "U004": "陈晓 [企业采购] | ORD-1012过保400天3件充电头",
}


def _print_tool_event(step: int, name: str, raw_args: str, result_json: str) -> None:
    print(f"  [Step {step}] 调用工具: {name}({raw_args})")
    print(f"  [Step {step}] 工具返回: {result_json}")


def _pick_user() -> str:
    print("\n=== 请选择模拟买家账号 ===")
    for uid, desc in DEMO_USERS.items():
        print(f"  [{uid}] {desc}")
    while True:
        choice = input("\n输入账号 ID (默认 U001): ").strip().upper() or "U001"
        if choice in DEMO_USERS:
            return choice
        print("无效账号，请输入 U001 / U002 / U003 / U004。")


def _load_or_create_session(user_id: str) -> tuple[ConversationContext, ToolContext, dict]:
    user = db.get_user(user_id)
    if not user:
        raise ValueError(f"用户 {user_id} 不存在")
    restored = memory.load_session(CLI_SESSION_ID, user_id)
    if restored is not None:
        ctx, _ = restored
        print(f"  [已恢复 {user_id} 的历史会话上下文]")
    else:
        ctx = ConversationContext(
            system_prompt=build_system_prompt(user_name=user["name"], user_tier=user["tier"])
        )
    tool_ctx = ToolContext(user_id=user_id, session_id=CLI_SESSION_ID)
    return ctx, tool_ctx, user


def _resume_pending(client, model, context, tool_ctx, hooks):
    store = CheckpointStore(tool_ctx.db_path)
    for run in store.pending(user_id=tool_ctx.user_id, session_id=tool_ctx.session_id):
        restored = copy.deepcopy(context)
        try:
            reply = run_agent_turn(client, model, restored, tool_ctx, run["user_input"],
                run_id=run["run_id"], resume=True, checkpoint_store=store,
                hooks=hooks, on_tool_event=_print_tool_event)
            memory.publish_run(run["run_id"], tool_ctx.user_id, tool_ctx.session_id, restored, tool_ctx.db_path)
            context = restored
            print(f"\n[已恢复上一轮请求] 客服 > {reply}\n")
        except Exception as exc:
            print(f"[任务保留待恢复] {exc}；可稍后输入 /resume。")
            break
    return context


def main() -> None:
    db.init_db()

    try:
        client, model = create_llm_client()
    except ValueError as exc:
        print(f"[配置提示] {exc}")
        sys.exit(1)

    hooks = HookManager()
    recorder = TrajectoryRecorder().attach(hooks)

    user_id = _pick_user()
    context, tool_ctx, user = _load_or_create_session(user_id)
    context = _resume_pending(client, model, context, tool_ctx, hooks)

    print(f"\n极客数码智能客服已启动（当前买家：{user_id} {user['name']} / {user['tier']}）")
    print("命令：/switch 切换买家 | /resume 恢复中断请求 | /clear 清空当前会话 | /reset 重置演示数据库 | exit 退出\n")

    while True:
        try:
            user_input = input(f"买家({user_id}) > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            break

        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit", "q"):
            print("再见！")
            break
        if user_input == "/switch":
            user_id = _pick_user()
            context, tool_ctx, user = _load_or_create_session(user_id)
            context = _resume_pending(client, model, context, tool_ctx, hooks)
            print(f"\n已切换买家：{user_id} {user['name']} ({user['tier']})\n")
            continue
        if user_input == "/resume":
            context = _resume_pending(client, model, context, tool_ctx, hooks)
            continue
        if user_input == "/clear":
            memory.clear_session(CLI_SESSION_ID, user_id)
            context, tool_ctx, user = _load_or_create_session(user_id)
            print("\n当前买家会话已清空。\n")
            continue
        if user_input == "/reset":
            db.init_db(reset=True)
            context, tool_ctx, user = _load_or_create_session(user_id)
            print("\n演示数据库已重置，会话已刷新。\n")
            continue

        run_id = uuid.uuid4().hex
        next_context = copy.deepcopy(context)
        reply = run_agent_turn(
            client=client,
            model=model,
            context=next_context,
            tool_ctx=tool_ctx,
            user_input=user_input,
            on_tool_event=_print_tool_event,
            hooks=hooks,
            run_id=run_id,
        )
        memory.publish_run(run_id, user_id, CLI_SESSION_ID, next_context)
        context = next_context

        print(f"\n客服 > {reply}\n")
        rec = recorder.last_record
        if rec:
            print(
                f"  [Telemetry] 耗时: {rec['latency_ms']}ms | "
                f"Tokens: in={rec['prompt_tokens']} (cache {rec['cache_hit_rate'] * 100:.0f}%) / out={rec['completion_tokens']} | "
                f"预估成本: ¥{rec['cost_cny']:.5f}\n"
            )


if __name__ == "__main__":
    main()
