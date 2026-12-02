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
