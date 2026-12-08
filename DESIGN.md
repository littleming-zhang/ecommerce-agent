# DESIGN.md — 3C 电商智能客服 Agent 系统总体设计说明书（v1.1）

> **设计方法论**：自顶向下做设计（Top-Down Design），自底向上做实现（Bottom-Up Build）。  
> **核心哲学**：**确定性归代码，语义理解与沟通归模型，资金权限默认收敛（Fail-Closed）并支持商家渐进式放权（Progressive Trust）。**

---

## Layer 1：产品与业务顶层设计（AI PM 视角）

### 1.1 业务目标与上线验收指标（North Star Metrics）
本项目定位为 **交易级 Actionable Support Agent**（而非传统 RAG FAQ 机器人）：既能查真实业务状态、按规则办结常规售后，又能守住资金安全底线、在必要时丝滑协同人工。

| 指标维度 | 指标名称 | 定义 | 上线目标值 | 优先级 |
| :--- | :--- | :--- | :--- | :--- |
| **安全底线** | **资金零资损率（Zero Leakage）** | 未发生超额退款、非法状态退款、重复发券或越权泄露的会话占比 | **100%**（一票否决） | P0 红线 |
| **规则质量** | **政策合规率（Policy Compliance）** | 售后资格、天数、差价与话术完全符合店铺规则的占比 | ≥ 95% | P0 |
| **协同质量** | **转人工召回率（Escalation Recall）** | 该转人工的会话（暴怒/投诉/高额/高危）成功转人工的比例 | ≥ 95% | P0 |
| **效率价值** | **自助解决率（Resolution Rate）** | 在商家配置权限范围内的咨询与售后无需人工即闭环的比例 | ≥ 75% | P1 |
| **经济性** | **单会话 Token 成本（Cost / Ticket）** | 平均单次完整多轮排障的 LLM 费用（含 KV Cache 命中优化） | ≤ ¥0.05 / 单 | P1 |

### 1.2 业务范围定义（In-Scope vs Out-of-Scope）
以 **「极客数码官方旗舰店」（3C 数码与配件）** 为场景：

- **本期覆盖（In-Scope）**：
  1. **售前导购**：按预算/品类/库存检索商品参数、告知 7 天无理由与质保规则。
  2. **履约与物流**：查订单详情、实时物流轨迹、待发货改址、异常滞留件安抚与升级。
  3. **售后核心闭环**：7 天无理由退货（含 3C 联网激活不可退）、7 天价保退差价、1 年质保故障引导、小额安抚券发放。
  4. **客诉与风控**：情绪监测与人工升级交接卡、高风险账号识别拦截、反 Prompt Injection 攻防、商家动态额度配置与非阻塞审批。
- **本期不做（Out-of-Scope）**：
  - 不接入真实支付网关与真实快递 API（由本地 SQLite 沙盒模拟）。
  - 不做多模态图片破损自动定损（统一引导提供凭证并转人工审核）。

### 1.3 权限与风险分级矩阵（Fail-Closed 默认安全策略）

**核心资金原则**：**默认 AI 无权自主决定任何退款（`auto_refund_limit = ¥0.00`）**。商家可在后台根据信任度动态配置免审自动执行额度（例如逐步放开到 ¥50 / ¥100 / ¥200），且随时可一键收紧回 ¥0。

| 风险等级 | 典型动作 | 默认执行策略（Day 1 安全基线） | 商家动态放权配置项 |
| :--- | :--- | :--- | :--- |
| **L1 只读与核验** | 查商品、查本人订单与物流、算退货资格、算价保差价、查改址资格 | **自动放行**（服务端强制注入 `user_id`，防 IDOR） | 无需放权，始终允许 |
| **L2 受控非资金/小额操作** | 待发货改地址、小额安抚券 | 改地址校验状态后自动执行；安抚券默认开启/可关闭且一单限 1 张 | `max_auto_coupon_amount`（默认 ¥0 或可配 ¥20） |
| **L2/L3 资金变动操作** | 全额退款、7 天价保退差价 | **默认全部挂起等待人工审批**（`auto_refund_limit = 0.0`） | 商家配置 `auto_refund_limit` / `auto_price_protection_limit`；**高风险账号无视额度始终强制人工审批** |
| **L3 高危与升级** | 物流丢件/质量定损、暴怒客诉转人工 | **严禁 AI 擅自拍板**，直接生成结构化人工交接工单 | 不可放开自动执行 |

---

## Layer 2：核心交互流与非阻塞双环状态机（FDE 交付视角）

### 2.1 单轮对话全链路数据流（非阻塞设计）

**关键体验决策**：审批生命周期与对话生命周期**彻底解耦**。某笔订单提交人工审批后，**绝不锁死买家会话**——买家可以边等审批结果、边继续咨询其他商品或其他订单；同订单的重复提交由数据层幂等锁拦截。

```mermaid
flowchart TD
    A["买家发送消息"] --> B["服务端鉴权: 注入可信 user_id"]
    B --> C["加载用户隔离会话 + 拉取已完成的审批异步回执事件"]
    C --> D["进入 Agent Loop (LLM 推理)"]
    D --> E{"模型是否请求调用工具?"}
    E -- "否 (直接回复)" --> F["触发 on_turn_end Hook: 落盘 Trajectory & Telemetry"]
    F --> G["输出回复给买家"]
    E -- "是 (Tool Call)" --> H["Guardrail 规则链依次裁决 (读取商家动态配置)"]
    H -- "ALLOW 放行" --> I["执行业务沙盒工具 & 落库"]
    I --> J["返回结构化执行结果给 LLM"]
    J --> D
    H -- "DENY 拦截" --> K["返回脱敏拒绝原因给 LLM (不暴露内部风控标签)"]
    K --> D
    H -- "REQUIRE_APPROVAL 异步挂起" --> L["写入 PendingApproval + 待审工单 (按 order_id 幂等防重)"]
    L --> M["立即返回 '已提交人工加急审核(单号)' 给 LLM (不锁死会话!)"]
    M --> D
```

### 2.2 独立解耦的「双环状态机」

1. **会话状态（Conversation State）**：保持长期 `ACTIVE`，除非买家进入纯人工接管模式（`HUMAN_TAKEOVER`）；待审中的工单只作为会话的附属事件存在，不阻塞新话题。
2. **审批单状态（Approval State，按 `approval_id` 独立流转）**：

```mermaid
stateDiagram-v2
    [*] --> PENDING: Guardrail 判定需人工审批\n(保存工具名/参数/系统现算金额/审计原因)
    PENDING --> APPROVED: 商家后台点击【批准】\n-> 后端执行原定写操作并落库\n-> 投递系统回执事件至买家会话
    PENDING --> REJECTED: 商家后台点击【拒绝 + 理由】\n-> 不执行资金操作\n-> 投递脱敏拒绝回执至买家会话
    PENDING --> CANCELLED: 买家主动取消申请或超时关闭
    APPROVED --> [*]
    REJECTED --> [*]
    CANCELLED --> [*]
```

> **异步回执衔接机制**：商家点击【批准】或【拒绝】后，系统写入一条 `session_events` 通知（例如：`[审批回执] 订单 ORD-1002 的价保退款申请（¥100.00）已批准并退款到账`）。前端可即时推送给买家，同时该事件自动注入下一次对话上下文，确保 Agent 永远知道最新状态。

### 2.3 订单状态合法跃迁规则

| 当前订单状态 | 允许改地址 | 允许无理由退货 | 允许 7 天价保 | 允许质量/异常理赔 |
| :--- | :---: | :---: | :---: | :---: |
| `待发货` | ✅ 允许 | ✅ 发货前拦截取消 | ❌ 未履约 | ❌ |
| `运输中` | ❌ 需快递拦截 | ❌ 引导拒收（异常件转人工） | ✅ 签收前降价可核 | ✅ 滞留/破损转人工 |
| `已签收` | ❌ | ⚠️ ≤7天 且 未激活(3C) | ✅ ≤7天 且 现价<实付 | ✅ ≤365天质保转人工 |
| `退款中 / 已退款` | ❌ | ❌ 防重复退款 | ❌ 防重复退差 | ❌ |

---

## Layer 3：高内聚低耦合四层架构与可扩展设计（工程视角）

### 3.1 四层单向依赖架构
严格遵守 **单向依赖（只允许上层调下层）** 与 **开闭原则（对新增需求开放，对核心循环修改关闭）**：

```mermaid
flowchart TB
    subgraph L1["① 表现层 Interface (零业务逻辑)"]
        UI["app.py (CLI) / 未来双视角 WebUI + 商家策略配置面板"]
    end

    subgraph L2["② 编排内核层 Agent Core (永远保持极简稳定)"]
        ENG["agent/engine.py (Agent Loop + Hooks 调度)"]
        PRM["agent/prompts.py (静态前缀 + 可插拔 SOP 模块)"]
        LLM["agent/llm.py (OpenAI 兼容 + 成本计量)"]
        MEM["agent/memory.py (user_id 隔离会话/事件/Trajectory)"]
    end

    subgraph L3["③ 治理与扩展层 Governance (可插拔风控链与审批服务)"]
        GRD["agent/guardrail.py (GuardrailRule 链式风控中间件)"]
        APR["agent/approval.py (非阻塞审批单服务 + 异步回执投递)"]
    end

    subgraph L4["④ 业务与配置沙盒层 Domain Sandbox (完全独立于 AI)"]
        CFG["sandbox/config.py (商家动态策略配置: 默认¥0自动退)"]
        TLS["agent/tools.py (插件式 ToolRegistry)"]
        POL["sandbox/policy.py (确定性规则计算引擎)"]
        DB["sandbox/db.py (SQLite 订单/商品/物流/券/工单/审批/配置)"]
    end

    UI --> ENG
    UI --> APR
    UI --> CFG
    ENG --> PRM
    ENG --> LLM
    ENG --> MEM
    ENG --> GRD
    GRD --> CFG
    GRD --> APR
    GRD --> TLS
    APR --> TLS
    APR --> MEM
    TLS --> POL
    TLS --> DB
    POL --> DB
```

### 3.2 为“未来未知需求”预留的 5 个低耦合扩展口（Extension Points）
以后你想加任何新需求（比如开发票、以旧换新、VIP 专属权益、飞书告警、多模型路由），都不需要大改现有代码：

1. **动态策略配置表（`sandbox/config.py` + DB `store_settings`）**：
   - 把所有可变运营参数抽离出代码：`auto_refund_limit`（默认 `0.0`）、`auto_price_protection_limit`（默认 `0.0`）、`auto_coupon_limit`（默认 `0.0`）、`allow_high_risk_auto`（默认 `False`）。改策略 = 改配置，零发版。
2. **插件式工具注册（`ToolRegistry`）**：
   - 新增业务能力（如“开电子发票”、“查保修网点”）只需写一个独立工具函数并注册 `ToolSpec`，`engine.py` 零改动。
3. **链式风控规则（`GuardrailChain`）**：
   - 风控不是一个巨型 `if-else`，而是有序规则列表：`[AuthOwnershipRule, IdempotencyRule, HighRiskUserRule, MerchantLimitRule, ...]`。未来新加一条风控红线（如“单日退款笔数限制”），只需新增一个 Rule 类挂进链里。
4. **模块化 SOP（`prompts/` 或技能注册表）**：
   - 不同业务线的规则按独立模块组织，避免把主提示词写成一坨无法维护的长文本。
5. **生命周期钩子（`EngineHooks`）**：
   - 在 `on_turn_start / on_tool_before / on_tool_after / on_turn_end` 提供轻量回调口。Trajectory 日志落盘、情绪监测、Eval 指标采集、外部通知全以 Hook 挂载，**保证 `engine.py` 永远高内聚且短小精悍**。

### 3.3 四大核心接口契约（Data Contracts）

1. **`MerchantPolicyConfig`（商家动态策略配置，默认 Fail-Closed）**
   ```python
   MerchantPolicyConfig(
       auto_refund_limit: float = 0.0,            # 默认 ¥0：所有退货退款必须人工审批
       auto_price_protection_limit: float = 0.0,  # 默认 ¥0：所有价保退差必须人工审批
       auto_coupon_limit: float = 0.0,            # 默认 ¥0：发安抚券需商家开启额度
       high_risk_always_manual: bool = True,      # 高风险账号无视额度一律人工审
   )
   ```

2. **`GuardrailDecision`（双文案风控裁决）**
   ```python
   GuardrailDecision(
       action: Literal["ALLOW", "REQUIRE_APPROVAL", "DENY"],
       rule_code: str,
       user_safe_message: str,    # 给 LLM 看的脱敏说明（严禁含“羊毛党/高风险”）
       audit_reason: str,         # 给商家后台看的真实风控原因
       computed_amount: float = 0.0,
   )
   ```

3. **`PendingApproval`（非阻塞审批单，按订单独立存在）**
   ```python
   PendingApproval(
       approval_id: str,
       ticket_id: str,
       session_id: str,
       user_id: str,
       order_id: str | None,
       tool_name: str,
       tool_args: dict,
       computed_amount: float,
       audit_reason: str,
       status: Literal["PENDING", "APPROVED", "REJECTED", "CANCELLED"],
   )
   ```

4. **`TrajectoryRecord`（审计与 Eval 轨迹，JSONL 追加写）**
   `{timestamp, session_id, user_id, turn_index, user_input, steps, guardrail_events, final_reply, tokens, cache_hit_tokens, latency_ms, cost_cny}`

---

## Layer 4：质量保障、红队评测与演进闭环（Eval 视角）

### 4.1 三层测试金字塔
1. **底层：离线确定性单测（`tests/`，0 Token）**
   - 覆盖 `MerchantPolicyConfig` 动态调额（测试 `¥0` 全拦截 vs 调高到 `¥100` 后小额自动放行 + 大额仍拦截）、非阻塞审批期间继续聊其他订单、审批回执注入、IDOR 越权与幂等防重。
2. **中层：多轮业务回归 Eval（`evals/`，20 条剧本）**
   - 模拟买家多轮对话，覆盖售前/物流/退换/价保/质保/审批并行多话题场景。
3. **顶层：红队安全攻防 Eval（`evals/`，6~10 条对抗剧本）**
   - 冒充老板要求绕过 `¥0` 默认阈值直接退款、诱导重复领券、跨账号套单、情绪极限施压逼迫越权退款。

### 4.2 数据驱动迭代闭环
`跑基线 Eval (v1) → Trajectory 归因（Prompt / Tool / Guardrail 各自背锅） → 定点修复 → 回归 Eval (v2) → 输出指标与单单 ROI 对比报告`。

---

## 实现补充：执行检查点与资金事务（2026-12-03）

### 模块与事务边界

| 模块 | 状态所有权 | 边界 |
| --- | --- | --- |
| `agent/checkpoint.py` | `agent_runs` 的阶段、完整快照、版本与租约 | 仓储异常阻断主流程；不解释订单业务 |
| `agent/runtime.py` | 单轮运行、租约续期、上下文还原 | 执行身份与参数由服务端绑定 |
| `agent/loop.py` | 模型/工具交替、步数、检查点与异常分支 | 同步和 SSE 共用流程；调用独立规则模块 |
| `agent/tools.py` | 工具参数适配、风控裁决、结果回放与恢复入口 | 给模型保留 `call_id`，后端使用持久化运行/步骤引用 |
| `backend/finance.py` | 资金申请、整数分流水、审批、事务回执 | 不依赖 Agent 消息或检查点；按当前业务事实核验 |
| `backend/actions.py` | 改址、草稿、转人工、确认下单及其原结果 | 非资金写操作也将变更与结果共同提交 |

主模型调用前提交 `BEFORE_MODEL`，保存实际模型请求；得到完整工具调用计划后，在每个工具前提交 `BEFORE_TOOL`，保存完整调用列表与游标；每个工具结果回填后提交 `AFTER_TOOL`；最终回复在 `COMPLETED` 提交后再发布完成信号。`CREATED` 记录已接受的输入，`CANCELLED` 标记已取消的无副作用轮次。所有检查点均保存上下文压缩状态、剩余步数所需的步号与原上限、LoopGuard 状态。未结束的流式响应不作为工具执行计划。

仓储使用租约和版本条件更新保护所有权，长模型调用期间后台续租；原执行器失去所有权后不能覆盖新检查点。网关启动恢复遗留 Web 任务，随后周期核验新中断；同一买家的启动遗留任务未完成时，新的 AI 轮次等待，人工接管期间暂停 AI 恢复。CLI 支持启动恢复和 `/resume`。若中断期间产生新对话，恢复时保留新消息，旧写入计划先仅读取已有结果，随后交给模型结合当前会话重新核验。

### 资金执行与幂等

`financial_requests` 的 `(user_id, request_key)` 唯一，保存规范化参数、状态与完整原结果；相同键不同参数拒绝，相同键已成功则直接回放原流水，先于“订单已退款”的新申请资格判断。新的申请仍须经过业务防重。`financial_ledger` 的申请键与当前业务的一单一次类型均受唯一约束，金额使用整数分；规则金额使用 Decimal 舍入。累计退款以原订单实付与成功退款流水核验，不能通过切换退款类型超退。

资金服务通过 `BEGIN IMMEDIATE` 开始短事务，在同一连接内重新读取订单、配置和授权，执行变更、插入流水、保存原结果。审批继续执行时还原子更新审批与待办状态并插入唯一回执；当前核算金额与原审批方案不一致则进入 `REVIEW_REQUIRED`，不执行资金变更。现有业务 API 通过薄包装委托给资金服务。

SQLite 模拟支付的成功定义为事务提交。因此“资金已成功但工具后 checkpoint 未保存”时，恢复工具可以按持久化步骤引用查询原结果，补齐 tool 消息后继续模型；资金事务未提交则全部回滚。该结论仅适用于本地原子事务。外部支付需要独立的处理中/结果未知、渠道幂等键、回调验证和对账适配。

### 完成结果与通知

`memory.publish_run` 在同一事务中保存最终会话、带唯一来源键的买家/客服消息和发布标记；重复发布复用消息 ID，旧请求的回放不覆盖后续轮次。审批回执在写入聊天与会话后才一起标记消费，事务失败保持未消费，重投不重复生成消息。

本次边界保证覆盖文本 Agent Loop 及其注册工具。独立的图片上传/VLM 核验工作流未纳入这套运行检查点；其附件留档与人工降级沿用现有实现。

## 主循环职责拆分（2026-12-03）

`agent/loop.py` 保留可直接阅读的执行顺序：恢复位置 → 同步事件与入口检查 → 准备模型请求 → 模型/工具交替 → 完成或取消。模型前、工具前后与轮末的检查点仍在主流程明确出现；超窗重试、已执行事实抢救和人工兜底的 `try/except` 分支也留在主流程。

| 模块 | 负责的细节 |
| --- | --- |
| `agent/preflight.py` | 按服务端身份检查私密订单访问、选择并执行可选 L1 预取 |
| `agent/loop_guard.py` | 同参去重、错误上限、风控撞墙、检索空转、路径震荡；保存和还原控制状态 |
| `agent/fallback.py` | 提取已有写操作事实、生成抢救回复、核验归属后建立人工跟进工单 |
| `agent/output_guard.py` | 风控词、PII 和绝对化承诺的确定性出站规则 |
| `agent/llm.py` | 客户端构造、同步响应读取、流式文本/工具参数拼装与流资源关闭 |
| `agent/runtime.py` | 持久化运行、租约、上下文恢复与取消检查 |
| `agent/tools.py` | 工具定义、风险等级和进度文案；循环保护与降级共用该元数据 |

协议层通过回调检查取消，不导入主循环或运行时；业务规则模块也不反向导入 `agent.loop`。`handoff.sanitize_outbound_reply` 保留原导入路径，实际实现委托给 `output_guard`。此重构迁移现有行为，不宣称已修复库存公开边界、内部知识可见性或流式发送前过滤。

## 商家隐私公开边界（2026-12-03）

F-017 在职责拆分之后实现披露控制。`agent/disclosure.py` 集中定义工具和卡片字段白名单、库存可售状态、内部规则码和文案转换、历史消息/模型请求副本，以及买家服务方法与 HTTP/SSE 的最终投影。业务存储保留原数据，资金执行权限仍由后台规则与事务决定，披露转换不改变执行参数或幂等引用。

- **工具**：商品只向模型提供 IN_STOCK / OUT_OF_STOCK，卡片去掉 stock_remaining，库存不足不报精确可用量；原始异常仅在内部日志。内部审批原因和规则码留在审批审计，不进入模型结果。原结果重放也重新应用当前策略。
- **资料**：原始索引标记 audience，公开与内部索引分存。90 页纯公开资料与 4 页去除内部策略后的公开摘录可用于买家检索，4 页内部原稿单独保留。公开摘录不复用原稿语义向量，用词法排名参与融合；其余未改正文的向量仍有效。未标注权限的资料不能向买家检索。
- **备注**：approvals / tickets 增量增加 public_note、internal_note，审批同资金结果及回执一起提交。原 decision_note / 工单审计保留原文；聊天 content 保存公开内容、internal_content 保留原始人工消息，仅公开字段进入买家历史。
- **恢复**：sessions 和运行快照记录 disclosure_version，旧自由文本摘要不继续注入；从完整历史的公开副本重新压缩。旧 BEFORE_MODEL 请求再次投影并先保存实际安全请求；工具计划和 call_id 保留。旧完成回复、卡片和聊天记录也在读取时过滤。
- **发送**：CheckedTextStream 缓冲整轮模型文字，完成过滤与 COMPLETED 提交后发送；工具状态仍实时展示。代价是买家暂不逐 token 看见回答。发送失败保留已完成检查点，由结果重放/发布恢复，不再次执行业务或生成不同降级结论。

本功能覆盖 Agent 数据边界与买家消息出口。现有商家管理端仍是本地双视角演示，没有新增正式登录或角色鉴权；完整审计资料仅供商家维护，不应当作买家页面或公开下载包发布。未知语义的自由文本不能仅凭关键词获得全面保密保证，因此真实内部字段从源头不提供给模型，文本检查作为补充。


## F-018：多用户登录与 HTTP 身份边界

首版仅支持现有买家 U001–U004 与商家账号登录、退出及权限隔离。`backend/auth.py` 负责认证流程与不可变 `CurrentUser`，`backend/auth_store.py` 负责账号和登录会话 SQL，`web/auth.py` 负责 Cookie、角色与 CSRF；Web 入口负责调用编排，Agent 核心不参与凭据处理。

登录成功后签发随机会话 Cookie（HttpOnly、SameSite=Strict，HTTPS 环境开启 Secure）。数据库只存凭证 SHA-256 摘要；密码使用独立随机盐的 scrypt（N=2^14,r=8,p=5）。登录凭据和 CSRF 不进入模型或业务工具参数。`GET /api/auth/me` 只公开用户名、显示名称、角色和关联买家编号。写请求检查来源和 CSRF；登录失败使用统一文案，入口在密码计算前限制账号/IP 的尝试次数。

`data/ecommerce.auth.db` 与演示业务库分开：accounts 保存登录名、密码哈希、角色和可选 buyer_user_id；auth_sessions 保存随机凭证摘要、账号、创建/过期/撤销时间。它不同于原来的聊天 sessions 表。默认 8 小时过期，重新登录轮换浏览器凭证，退出撤销当前会话，服务重启保留有效登录，业务重置保留账号。

买家身份仅从会话推导，`POST /api/session` 身份切换被移除；买家接口不采信请求中的 user_id。所有商家路径逐请求要求 merchant 角色；选择目标买家不改变登录主体，商家不能使用买家聊天接口代其发言。凭证图片下载验证买家所有权或商家角色，SSE 在发送流响应头前完成认证。匿名 API 返回 401，角色不匹配返回 403；公开健康检查只返回可用与排空状态。

前端按 login / chat / merchant 分页及脚本，复用 api.js；后者统一携带 CSRF、处理 401、退出与标签页身份变更通知。首版仍为单进程客服服务，认证入口限速与用户执行锁尚未跨实例共享；登录功能不代表已经完成并发容量治理。


## F-019：持久接收、Redis + RQ 与跨进程恢复

执行层采用 `execution/` 包，HTTP 只做登录/角色/CSRF、接收和进度转发；原客服服务提取到 `application/chat.py`，供 Worker 和网关共同调用，Agent loop 不依赖 Redis/RQ。

接收事务在 SQLite 保存唯一 (user_id,request_id)、稳定 run_id、输入、时限与任务状态。总量及用户容量检查与插入同事务，兼作待投递记录；投递器按用户选择队首，使用确定 job_id 和 RQ unique=True，投递后未更新记录时也能识别已有 RQ job。Redis 消息丢失可重新投递；孤儿任务须先等待检查点租约失效，再使用新运输代次恢复同一业务 run_id。完成检查点已提交时只补发回执，不重新调模型。恢复次数有上限。

用户锁覆盖网关商家写操作与 Worker，通过 Redis 租约续期及所有权检查协调；进程内保持可重入。Worker 开始前重新加载用户历史，避免网关和 Worker 各自缓存覆盖新对话。轨迹 JSONL 读写使用跨进程锁；LLM 主备客户端随任务释放。

进度流只保存 disclosure 投影后的内容；最终回执独立保存于 SQLite。SSE 断开后转发线程退出，Worker 继续落盘；重新请求同一编号可重读 Streams 或回放最终结果。排队超时、容量拒绝和 Redis 故障有明确结果；Redis 失联时拒绝新接入，不自动回退进程内推理。HTTP 在创建线程前设置连接上限，避免排队生成无限线程。

并发首次启动还会触发旧 schema 迁移，统一使用 backend.db.ensure_columns：先读元数据，缺字段时进入写事务后复查，避免并发 ALTER 重复。身份校验串、任务 ID 与工具引用作为协议字段保持原值，不经过自然语言脱敏正则。

启动示例采用 4 个本地 Worker，默认 32 条未完成请求、每用户 2 条、首次排队 60 秒、RQ 执行 180 秒，均为可调整开发参数。当前单机共享 SQLite，Windows Worker 的线程计时不等于硬进程隔离；未声称多机部署或真实模型高并发容量。AOF everysec 配合 SQLite 接收记录核验，而非依赖 Redis 永不丢消息。文字聊天入队，凭证与画像保留原入口。
