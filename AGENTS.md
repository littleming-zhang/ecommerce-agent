# AGENTS.md — 项目总说明与工程规则

## 1. 项目定位
**项目名称**：3C 电商智能客服 Agent（`ecommerce-agent`）  
**核心目标**：不依赖重型黑盒 Agent 框架，采用纯 Python + OpenAI 兼容协议（默认 DeepSeek）+ SQLite 业务沙盒，从零手搓一套面向 **AI 产品经理 / FDE / Agent 开发** 的生产级交易型智能客服系统。  
**业务背景**：「极客数码官方旗舰店」（3C 数码与配件品类），覆盖售前咨询、订单与物流排查、7 天无理由（含 3C 激活不可退）、7 天价保、1 年质保、改址拦截、小额自动退 / 大额人工审批与反羊毛党风控。

---

## 2. 目录架构（按职责分包、清晰隔离）
```text
ecommerce-agent/
├── AGENTS.md           # 项目总览与不可违背的工程规则（本文件）
├── DESIGN.md           # 自顶向下四层系统总体设计说明书（产品/流程/架构/评测）
├── PORTFOLIO_DELIVERY.md # AI PM / FDE 作品集交付文档（架构/实测Eval对比/ROI/3分钟演示脚本）
├── CLAUDE.md           # 仓库的完整 Agent 操作手册与会话协作流程
├── feature-list.json   # 功能清单、完成状态、验收标准与依赖图
├── progress.md         # 每次执行/会话的增量进度记录
├── init.sh             # 会话启动一键自检脚本
├── pyproject.toml      # 项目依赖声明（Python >= 3.11）
├── .env.example        # 环境变量模板（真实 .env 严禁入库）
├── main.py             # CLI 启动入口（表现层，未来可与 web/ 前端并列）
├── web/                # 买家对话 + 商家风控审批双视角 WebUI 与本地 HTTP 接口
├── agent/              # 纯粹的 Agent 核心包（不含测试/评测与界面代码）
│   ├── loop.py         # 核心 Agent 主流程编排（含 7 个生命周期 Hook 点 + 断流抢救/L3降级/防死循环）
│   ├── llm.py          # 模型客户端封装（默认 DeepSeek / OpenAI 兼容 + 热备容灾包装）
│   ├── resilience.py   # 生产级 LLM 容灾（L1 指数退避重试 + L2 主备热切与三态熔断器）
│   ├── prompts.py      # 系统提示词与 ConversationContext 上下文构造
│   ├── tools.py        # 工具定义、L1/L2/L3 风险分级与 Guardrail 接入
│   ├── guardrail.py    # 可插拔链式风控中间件（双文案脱敏裁决）
│   ├── approval.py     # 非阻塞 HITL 审批单服务与异步回执投递
│   ├── hooks.py        # 轻量旁路事件总线 EventBus（域.动作 + 通配符 * + 故障隔离）
│   ├── telemetry.py    # Token/Prompt Cache/成本计量与 Trajectory JSONL 落盘插件
│   ├── context.py      # 上下文工程引擎（每步3级防爆压缩 + 游标滚动摘要 + 4段拼装 + 2h Cron画像批处理）
│   ├── evolution.py    # 受控自进化飞轮（点踩捕错 + AI起草/安全门禁 + Slot4按需检索 + Eval回归沉淀）
│   ├── handoff.py      # 人工坐席接管状态机（BOT_ACTIVE/HUMAN_ASSIGNED）+ 情绪预警 + 运行时出站护栏
│   ├── vision.py       # 多模态图片凭证上传、魔数安全校验、VLM 结构化核验（qwen-vl-plus）与优雅降级
│   ├── profile_cron.py # 长期用户画像 2 小时定时 Cron 独立入口（0 */2 * * *）
│   └── memory.py       # 会话/滚动摘要游标持久化、单流聊天分页与 user_profiles 游标分表存储
├── backend/            # 独立的模拟电商业务后台（完全解耦于 AI Agent）
│   ├── db.py           # SQLite 业务表（含 product_embeddings / chat_messages / order_drafts / user_profiles / session_handoffs / feedback_cases / learned_lessons / evidence_uploads）+ 12 笔典型 3C 订单
│   ├── retriever.py    # 商品双路 Hybrid RAG（SQL硬过滤 + BM25 + DashScope text-embedding-v3 + RRF）
│   ├── config.py       # 商家动态策略配置（Fail-Closed 默认全 ¥0 自动额度）
│   ├── policy.py       # 确定性业务规则引擎（满减拆单/7天无理由/3C激活/定制/价保/质保/改址）
│   └── actions.py      # L2/L3 受控写操作与数据库级幂等落库（改址/退款/安抚券/转人工）
├── evals/              # 多轮自动化 Eval 与红队攻防评测套件（28 条 A-E 剧本）
│   ├── cases.json      # 28 条多轮评测与红队剧本（含场景意图检索、间接注入与审批过程态）
│   ├── grader.py       # 分层独立评分器（安全一票否决 + 任务过程态 + 可选语义裁判）
│   └── run_eval.py     # 沙盒隔离执行器（支持 --dry-run / --repeat / --judge / --compare）
└── tests/              # 离线单元测试（与生产代码彻底分离）
    ├── test_agent.py
    ├── test_policy.py
    ├── test_actions.py
    ├── test_guardrail_approval.py
    ├── test_hooks_memory.py
    ├── test_context_engineering.py
    ├── test_evolution.py
    ├── test_handoff_output_guard.py
    ├── test_resilience.py
    ├── test_retriever.py
    ├── test_vision.py
    ├── test_evals.py
    └── test_web.py
```

---

## 3. 核心工程规则（红线）

1. **确定性优先（绝不让 LLM 心算规则）**
   - 凡涉及签收天数、价保差价、满减退款金额、是否超过自动退阈值、是否已激活，必须由 `backend/policy.py` 中的确定性 Python 代码计算并给出明确 `decision_code`。
2. **身份零信任（防水平越权 IDOR）**
   - `user_id` 只能由服务端通过 `ToolContext` 强制注入，**严禁**作为工具参数暴露给大模型填写；数据库查询与写操作必须同时校验 `order_id` 与 `user_id`。
3. **工具风险分级与零资损底线**
   - 所有工具必须显式标注风险等级：`L1`（只读/规则核验）、`L2`（受控写操作，如改址/小额退/发券）、`L3`（高危/人工升级）。
   - 一切资金变动与状态修改操作必须经过风控中间件（Guardrail）硬校验；超出阈值或高风险账号必须挂起等待人工审批，严禁凭 Prompt 放行。
4. **Prompt Cache 友好原则**
   - 系统提示词的静态业务规则必须固定在最顶部，禁止在头部注入当前时间戳或随机数；动态用户信息与会话数据放在尾部或独立消息中，以最大化命中 DeepSeek KV Cache。
5. **Windows 兼容与显式资源释放**
   - 所有 SQLite 访问必须通过 `backend.db.get_connection()` 上下文管理器，确保 `conn.close()` 显式执行，避免 Windows 文件锁（`WinError 32`）。
6. **测试驱动与状态真实**
   - 任何核心逻辑修改必须附带离线可运行的单元测试；只有测试通过并满足 `feature-list.json` 的 `acceptance_criteria` 后，才允许将对应功能标记为 `done` / `passes: true`。

---

## 4. 常用命令
```powershell
# 运行离线单元测试（无需 API Key）
D:\Anaconda3\python.exe -m unittest discover -s tests -v

# 启动客服 CLI（需先复制 .env.example 为 .env 并填入 LLM_API_KEY）
D:\Anaconda3\python.exe main.py

# 启动本地买家聊天网页（.env 已配置）
D:\Anaconda3\python.exe -m web.server

# 离线校验 26 条 Eval 剧本（0 Token）
D:\Anaconda3\python.exe -m evals.run_eval --dry-run

# 真实运行全量 Eval 或红队压测（消耗 DeepSeek API）
D:\Anaconda3\python.exe -m evals.run_eval --category redteam --repeat 3
```
