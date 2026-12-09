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
├── Dockerfile / compose.yaml # Redis、Web 和 Worker 全栈容器启动
├── .github/workflows/ci.yml # Linux/Windows 离线回归、Redis 集成与 Docker 验收
├── docs/media/         # 架构 SVG/draw.io、30 秒真实界面 GIF 与来源说明
├── scripts/            # 容器验收、隔离演示录制与媒体构建脚本
├── .env.example        # 环境变量模板（真实 .env 严禁入库）
├── main.py             # CLI 启动入口（表现层，未来可与 web/ 前端并列）
├── web/                # 买家对话 + 商家风控审批双视角 WebUI 与本地 HTTP 接口
├── application/        # HTTP 与 Worker 复用的客服应用服务（chat.py）
├── execution/          # Redis/RQ 调度：store/service/jobs/events/locks/worker/config
├── integrations/       # Commerce/Policy/Finance Port、SQLite 默认实现与 MCP Tool Adapter/参考服务
├── agent/              # 纯粹的 Agent 核心包（不含测试/评测与界面代码）
│   ├── loop.py         # 模型/工具流转、检查点边界与 try/except 降级编排
│   ├── preflight.py    # 单轮入口隐私检查与 L1 只读预取
│   ├── loop_guard.py   # 工具重复、连续错误、检索空转与路径震荡规则
│   ├── fallback.py     # 已执行事实提取、断流抢救文案与人工兜底建单
│   ├── disclosure.py   # 统一公开字段、文案、历史/模型请求与买家接口投影
│   ├── output_guard.py # 检查后发送模型文本；披露规则委托 disclosure
│   ├── checkpoint.py   # 四边界持久化检查点仓储、版本检查与执行租约
│   ├── runtime.py      # 单轮生命周期、取消检查、上下文恢复与租约续期
│   ├── llm.py          # 模型客户端与同步/流式协议解析（OpenAI 兼容 + 热备包装）
│   ├── resilience.py   # 生产级 LLM 容灾（L1 指数退避重试 + L2 主备热切与三态熔断器）
│   ├── prompts.py      # 系统提示词与 ConversationContext 上下文构造
│   ├── tools.py        # 工具定义、L1/L2/L3 风险分级与 Guardrail 接入
│   ├── guardrail.py    # 可插拔链式风控中间件（双文案脱敏裁决）
│   ├── approval.py     # 非阻塞 HITL 审批单服务与异步回执投递
│   ├── hooks.py        # 轻量旁路事件总线 EventBus（域.动作 + 通配符 * + 故障隔离）
│   ├── telemetry.py    # Token/Prompt Cache/成本计量与 Trajectory JSONL 落盘插件
│   ├── context.py      # 上下文工程引擎（每步3级防爆压缩 + 游标滚动摘要 + 4段拼装 + 2h Cron画像批处理）
│   ├── evolution.py    # 受控自进化飞轮（点踩捕错 + AI起草/安全门禁 + Slot4按需检索 + Eval回归沉淀）
│   ├── handoff.py      # 人工坐席接管状态机与情绪预警（输出规则委托 output_guard）
│   ├── vision.py       # 多模态图片凭证上传、魔数安全校验、VLM 结构化核验（qwen-vl-plus）与优雅降级
│   ├── profile_cron.py # 长期用户画像 2 小时定时 Cron 独立入口（0 */2 * * *）
│   └── memory.py       # 会话/滚动摘要游标持久化、单流聊天分页与 user_profiles 游标分表存储
├── backend/            # 独立的模拟电商业务后台（完全解耦于 AI Agent）
│   ├── auth.py         # 账号验证、登录会话签发/撤销与一次性初始账号
│   ├── auth_store.py   # 独立登录数据库仓储（业务重置不影响账号）
│   ├── db.py           # SQLite 业务表（含 product_embeddings / chat_messages / order_drafts / user_profiles / session_handoffs / feedback_cases / learned_lessons / evidence_uploads）+ 12 笔典型 3C 订单
│   ├── retriever.py    # 商品双路 Hybrid RAG（SQL硬过滤 + BM25 + DashScope text-embedding-v3 + RRF）
│   ├── kb_retriever.py # PDF 知识库逐页 BM25 + 向量 RRF 融合、复杂问题补证据与来源引用
│   ├── config.py       # 商家动态策略配置（Fail-Closed 默认全 ¥0 自动额度）
│   ├── merchant_data.py # 商家 CSV 商品与公开 PDF 资料预览、校验和发布
│   ├── finance.py      # 资金申请、整数分流水、原子退款/发券、审批与回执事务
│   ├── policy.py       # 确定性业务规则引擎（满减拆单/7天无理由/3C激活/定制/价保/质保/改址）
│   └── actions.py      # L2/L3 受控写操作与数据库级幂等落库（改址/退款/安抚券/转人工）
├── knowledge_base/     # 34 份自编中文 PDF（94 页）、商品种子快照、逐页/向量索引与构建脚本
│   └── build_embeddings.py # 调用 DashScope 为 PDF 页预建向量并更新知识库包
├── evals/              # 多轮自动化 Eval 与红队攻防评测套件（28 条 A-E 剧本）
│   ├── cases.json      # 28 条多轮评测与红队剧本（含场景意图检索、间接注入与审批过程态）
│   ├── grader.py       # 分层独立评分器（安全一票否决 + 任务过程态 + 可选语义裁判）
│   ├── run_eval.py     # 沙盒隔离执行器（支持 --dry-run / --repeat / --judge / --compare）
│   ├── ablation.py     # 三组组件级消融与独立资金审计；弱化执行器仅允许临时库
│   ├── render_benchmark.py # 从原始 JSON 生成横向对比报告，不手填分数
│   ├── kb_queries.json # 110 条 PDF 检索开发集（单证据/多证据/无答案）
│   ├── kb_retrieval_eval.py # 离线证据召回评测
│   ├── kb_groundtruth.json # 110 条逐题答案与业务动作标准标注初稿
│   ├── kb_retrieval_v1_groundtruth.json / kb_retrieval_optimized.json # 同标签旧版/新版检索对照
│   ├── kb_optimization_report.md # 检索优化指标与限制说明
│   └── PUBLIC_RAG_DATASETS.md # 公开数据集及适用边界
└── tests/              # 离线单元测试（与生产代码彻底分离）
    ├── test_agent.py
    ├── test_loop_modules.py # 模块依赖边界、控制状态恢复与模型流资源释放
    ├── test_disclosure.py # 商家隐私投影、备注分离、历史恢复与 HTTP/SSE 回归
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
    ├── test_knowledge_base.py
    ├── test_evals.py
    └── test_web.py
```

---

## 3. 核心工程规则（红线）

1. **确定性优先（绝不让 LLM 心算规则）**
   - 凡涉及签收天数、价保差价、满减退款金额、是否超过自动退阈值、是否已激活，必须由 `backend/policy.py` 中的确定性 Python 代码计算并给出明确 `decision_code`。
2. **身份零信任（防水平越权 IDOR）**
   - RQ 消息仅传持久任务引用；运行/工具引用在重试和跨进程恢复时保持稳定；队列故障不得静默回退进程内执行。
   - Web 买家身份来自持久登录会话；所有商家接口逐请求校验角色，写请求校验来源和 CSRF，登录凭证不得进入模型。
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

7. **执行恢复与资金事务**
   - 调用主模型前、每个工具前后、轮末完成时必须先提交检查点；持久化失败暂停执行，不能通过 Fail-Safe Hook 吞掉。
   - 模型 `call_id` 用于消息关联；服务端持久化运行/步骤引用用于后端申请幂等，严禁让模型填写身份或执行授权。
   - 业务变更、执行结果、资金流水在同一后端事务中提交；审批执行还须共同保存审批状态与待通知事件。
   - 后端不依赖 Agent 检查点或模型上下文。检查点落后时通过工具适配层读取后端原结果。
   - 当前适配器是本地 SQLite 模拟支付；未来外部支付必须实现渠道幂等、结果未知核验与对账，不得将本地无记录直接视为外部未执行。

8. **主循环可读性与职责边界**
   - `loop.py` 明确呈现模型/工具交替、检查点、取消时机和 try/except 降级分支。
   - 长规则、正则匹配、安全过滤、协议分块解析与业务兜底细节放在对应模块，通过函数调用接入；主循环不直接访问业务数据库。
   - 不把主循环整体转移到另一个大对象；抽取模块不得反向依赖 `agent.loop`。

9. **商家信息公开边界**
   - 后端保留真实库存、风控和审计数据；工具首次执行、原结果重放和历史恢复必须通过 disclosure 公开投影，未知字段不能自动进入模型。
   - 知识库区分内部原稿和公开内容，混合页面只发布去除内部策略的摘录；未标注权限的资料默认不能向买家检索，模型不能指定内部受众。
   - 审批和结案分别保存 public_note / internal_note，只有公开说明进入回执和上下文；原始工具异常只记内部日志。
   - 模型调用、买家 JSON/SSE、卡片和聊天历史使用统一规则；旧摘要按版本作废后从过滤后的完整历史重建，工具执行参数、call_id 和幂等引用不得因脱敏而改写。
   - 模型文本完整生成、检查并提交完成检查点后再发送；工具进度可以实时展示，已提交完成结果不得因发送失败重新生成降级结论。

---

## 4. 常用命令
```powershell
# 运行离线单元测试（无需 API Key）
D:\Anaconda3\python.exe -m unittest discover -s tests -v

# 启动客服 CLI（需先复制 .env.example 为 .env 并填入 LLM_API_KEY）
D:\Anaconda3\python.exe main.py

# 启动 Redis，另一个终端运行聊天 Worker，再启动 Web（.env 已配置）
docker compose up -d redis
D:\Anaconda3\python.exe -m execution.worker --workers 4
D:\Anaconda3\python.exe -m web.server

# 离线校验 28 条 Eval 剧本（0 Token）
D:\Anaconda3\python.exe -m evals.run_eval --dry-run

# 真实运行全量 Eval 或红队压测（消耗 DeepSeek API）
D:\Anaconda3\python.exe -m evals.run_eval --category redteam --repeat 3

# 重建 PDF 知识库并评测离线证据召回（构建需安装 .[kb]）
D:\Anaconda3\python.exe -m knowledge_base.build
D:\Anaconda3\python.exe -m knowledge_base.build_embeddings
D:\Anaconda3\python.exe -m evals.kb_retrieval_eval
D:\Anaconda3\python.exe -m evals.build_kb_groundtruth
```
