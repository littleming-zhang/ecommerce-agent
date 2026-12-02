# progress.md — 单次执行进度日志

> 约定：每次开发会话结束后，在**最顶部**追加一条最新记录，方便跨会话快速恢复上下文。

---

## Session 026 | 2026-12-02
- **目标**：落地第 3 期——**多模态图片凭证上传与 VLM 结构化核验闭环（复用 DashScope `qwen-vl-plus`）**，并重写纯 UTF-8 生产级 `README.md`
- **完成内容**：
  - `backend/db.py` & `agent/vision.py`（新增）& `.env.example` & `.gitignore`：新增 `evidence_uploads` 表；实现二进制魔数严格校验（PNG/JPG/WebP ≤4MB，防伪造脚本上传）、本地留档 `data/uploads/EVD-XXXX.<ext>`（已加入 `.gitignore`）、复用 DashScope Key 调用 OpenAI 兼容视觉模型（默认 `qwen-vl-plus`）的 4 层 JSON 防御结构化核验、离线/超时优雅降级为「原图留档待人工核验」，以及 `format_evidence_for_context()`（仅向主模型注入 ~100 字结构化事实，绝不塞入 base64 原图拖慢推理与破坏 KV Cache）。
  - `web/server.py`：新增 `POST /api/upload/evidence`（独立 6MB 请求体上限，不放宽普通接口 16KB 限制）与 `GET /api/uploads/<filename>`（正则严格校验文件名，彻底防路径穿越）；支持 `BOT_ACTIVE` 自动触发主模型即时结合 VLM 事实回复、以及 `HUMAN_ASSIGNED` 下 AI 保持 0 LLM 静默仅留档推送坐席台；`GET /api/merchant/state` 同步下发 `evidence_uploads`。
  - `web/static/{index.html,styles.css,app.js}`：买家输入框新增 📷 图片凭证上传按钮与聊天气泡缩略图+VLM 标签卡片；右侧商家控制台【人工接管】页同步新增「买家上传的图片凭证（VLM 核验留档）」查验区，支持点击查看大图与破损/故障标红预警。
  - `README.md`：以纯 UTF-8 重写完整作品集展示文档（解决 Git 历史二进制误判），涵盖系统架构表、实测 DeepSeek v1→v2 Eval 基准与一键启动命令。
- **改动文件**：
  - `agent/vision.py`（新增）、`tests/test_vision.py`（新增）
  - `backend/db.py`、`web/server.py`、`web/static/index.html`、`web/static/styles.css`、`web/static/app.js`、`.env.example`、`.gitignore`、`README.md`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`node --check web/static/app.js` 0 错；`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **74/74 tests PASSED (20.815s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 025 | 2026-12-02
- **目标**：落地第 2 期生产能力——**人工坐席接管状态机（`BOT_ACTIVE` ↔ `HUMAN_ASSIGNED`）+ 负向情绪预警 + 运行时出站护栏（Output Guardrail）**，并同步优化对话口语节奏与修复前端 `[hidden]` 样式 bug
- **完成内容**：
  - `backend/db.py` & `agent/handoff.py`（新增）& `agent/memory.py`：新增 `session_handoffs` 状态表与 `get_chat_messages_after()` 增量拉取；实现运行时确定性出站护栏 `sanitize_outbound_reply()`（实时拦截/脱敏内部风控词、11 位手机号/18 位身份证 PII、违禁绝对化承诺）、负向情绪预警 `record_buyer_sentiment()`，以及完整的人工接管状态机（`take_over_session` / `send_human_agent_message` / `release_to_bot` / `list_escalation_queue`）。
  - `agent/loop.py` & `web/server.py`：主循环出口实时挂载 Output Guardrail；人工接管态（`HUMAN_ASSIGNED`）下买家发消息 AI 彻底静默（0 LLM），新增 `/api/merchant/handoff/{takeover,reply,release}` 与 `/api/events?after_id=` 增量推送；结案交还 AI 时自动将 `[人工专员回复]` 与 `[人工结案回执]` 同步至上下文，无缝衔接。
  - `web/static/{index.html,styles.css,app.js}`：修复 `.fb-reason-box` 被 `display:flex` 覆盖 `[hidden]` 导致常显的样式问题；右侧商家控制台新增 **【人工接管】** 标签页（展示 `ESC-*` 工单队列、高情绪预警标红、一键接入、人工专员直发输入框与完结交还 AI）；左侧买家端动态切换 `AI 助手 / 人工专员` 状态栏并渲染专员气泡。
  - `agent/prompts.py`：同步调优真人客服沟通风格（纯寒暄一句自然回应、禁止机械罗列数据库字段清单、禁止每轮复读同一引导尾句、僵持时留白）。
- **改动文件**：
  - `agent/handoff.py`（新增）、`tests/test_handoff_output_guard.py`（新增）
  - `backend/db.py`、`agent/memory.py`、`agent/prompts.py`、`agent/loop.py`、`web/server.py`、`web/static/index.html`、`web/static/styles.css`、`web/static/app.js`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`node --check` 0 错；`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **70/70 tests PASSED (14.504s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 024 | 2026-12-02
- **目标**：重构对话轮次节奏——彻底移除前端人工防抖等待横幅，升级为 **前后端联动「0ms 乐观秒发 + 3 个真实时机点决策 + 后端 `cancel_event` 真取消（带写库保护）」**
- **完成内容**：
  - `agent/loop.py`：新增 `TurnCancelledError` 与 `cancel_event` 抢占检查点（步前、调模型前、流式逐 chunk、工具执行前），并加硬写库保护底线（若前置步骤已产生真实写库/审批/下单卡片则绝不半路丢弃）。
  - `web/server.py`：`ChatService` 维护按 `user_id` 维度的 `_active_cancels`，`/api/chat/stream` 支持 `supersede: true` 立刻取消旧流释放锁，且取消的旧轮次绝不写入 `chat_messages` / `sessions`（零幽灵回复）。
  - `web/static/{index.html,app.js}`：彻底删除前端暂存栏；用户发任何消息永远 0ms 秒发；依据 AI 实时状态在 3 个节点自然决策（未吐字或 ≤15 字客套开头时静默抢占合并；已吐 >15 字干货或出卡片时自动顺接排队不删屏；已回完则自然开启下一轮）。
- **改动文件**：
  - `agent/loop.py`、`web/server.py`、`web/static/index.html`、`web/static/app.js`、`tests/test_resilience.py`、`progress.md`
- **验证结果**：`node --check` 0 错；`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **67/67 tests PASSED (15.836s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 023 | 2026-12-02
- **目标**：落地第 1 期重点能力——**受控自进化飞轮与线上 Bad Case 评测沉淀 + 连续拆条消息智能防抖合并**
- **完成内容**：
  - `backend/db.py` & `agent/evolution.py`（新增）：新增 `feedback_cases` 与 `learned_lessons` 表；实现买家 👍/👎 捕错回溯、AI 辅助起草（4 层 JSON 防御）+ 商家审核发布/一键停用回滚、防自进化投毒确定性安全门禁（拦截跳过审批/泄露风控词/提示词覆盖/违禁承诺）、0ms 中英混合分词按需检索（带命中避坑计数）、一键沉淀至 `evals/online_cases.json` 并校验、以及业务级 ROI 指标汇总（CSAT、拦截高危资金、避坑命中、在线回归用例数）。
  - `agent/context.py` & `agent/loop.py` & `evals/run_eval.py`：在 `ContextManager.prepare_messages` 尾部 Slot 4（当前轮 `user` 消息正前方）按需注入 Top-2 已发布纠偏经验，**绝不修改顶部 `STATIC_SYSTEM_PROMPT`（保住 89% Prefix KV Cache）**，无关问题 0 噪音；`evals/run_eval.py` 新增 `--include-online` 联跑线上沉淀回归用例。
  - `web/server.py` & `web/static/{index.html,styles.css,app.js}`：新增 6 个反馈与进化 API（`/api/feedback`、`/api/merchant/evolution/{draft,create,publish,status,export-eval}`）；买家每条 AI 回复下方接入 👍/👎 反馈条；实现**连续拆条消息 1.8s 智能防抖合并**（不阻塞输入、每条即时上屏、继续打字自动顺延、支持「立即发送」与流式 `AbortController` 打断）；右侧商家后台新增 **【进化评测】** 标签页展示业务 ROI、Bad Case 队列与受控纠偏经验库。
- **改动文件**：
  - `agent/evolution.py`（新增）、`tests/test_evolution.py`（新增）
  - `backend/db.py`、`agent/context.py`、`agent/loop.py`、`evals/run_eval.py`、`web/server.py`、`web/static/index.html`、`web/static/styles.css`、`web/static/app.js`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **65/65 tests PASSED (14.321s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 022 | 2026-12-02
- **目标**：修复坏/空/孤立工具结果污染重试与多轮上下文问题（L1 工具就地重试 + 坏结果标准化 `recovery_hint` 补充 + 拼 Prompt 前成对清理孤立与过期坏工具调用对）
- **完成内容**：
  - `agent/tools.py` & `agent/loop.py`：新增 `normalize_tool_result()` 与 `_build_tool_error()`；L1 只读工具遇瞬时异常或空返回自动就地重试 1 次（L2/L3 写操作绝不盲目重放）；仍失败时统一补齐 `status="TOOL_ERROR"`、`retryable`、`recovery_hint`，严禁把空/残缺结果裸喂给模型。
  - `agent/context.py`：新增 Stage 0 `sanitize_tool_messages()` 清洗管道（接入 `prepare_messages`、滚动压缩输入格式化与 400 应急裁切）：精准剥离缺结果/无主孤立 `tool_calls` 防 400 会话死锁；成对清理历史轮次及被新步骤取代的旧失败/空工具对；对当前轮最新一步刚产生的损坏/空工具输出就地补齐 `recovery_hint`，并发出 `context.tools_sanitized` Hook。
- **改动文件**：
  - `agent/tools.py`、`agent/loop.py`、`agent/context.py`、`tests/test_resilience.py`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **61/61 tests PASSED (9.786s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 021 | 2026-12-02
- **目标**：落地全链路 5 层生产容灾与兜底体系（SQLite WAL + LLM L1/L2 重试熔断热备 + 循环内超窗自救/防死循环/Step 2 已执行事实抢救/L3 自动建工单降级 + 网关优雅停机排空与前端自动重连）
- **完成内容**：
  - `backend/db.py` & `.env.example`：开启 SQLite `PRAGMA journal_mode=WAL` + `busy_timeout=5000` + `synchronous=NORMAL`（并在 `reset=True` 时同步清理 `-wal/-shm`）；`.env.example` 新增 `LLM_TIMEOUT_SECONDS` 与可选 `LLM_FALLBACK_*` 热备配置。
  - `agent/resilience.py`（新增）& `agent/llm.py`：实现 `CircuitBreaker`（`CLOSED/OPEN/HALF_OPEN` 三态，连续失败 3 次熔断 60s）与 `ResilientLLMClient`（L1 显式超时与瞬时错指数退避重试，400/401 快速失败；L2 主备自动热切与熔断直切，事件接入 `HookManager`）。
  - `agent/context.py` & `agent/loop.py`：新增 `build_emergency_minimal_messages()` 支持 API 返回 `400 context_length_exceeded` 时一键硬裁切自救；同参数工具连续报错 2 次死循环熔断（`TOOL_RETRY_LIMIT_REACHED`）；Step 1 已生成审批单/下单卡片/写库但 Step 2 断网时确定性模板抢救保住全部单号与卡片；全模型宕机（`graceful_degradation=True`）时自动按 IDOR 安全校验建 `ESC` 人工跟进工单并温和降级。
  - `web/server.py` & `web/static/app.js`：新增 `GET /api/health` 探针、`SIGINT/SIGTERM` 优雅停机排空（`draining` 拒绝新请求返回 503，等待在途请求最多 10s 安全落盘后关闭 2h Cron 与端口）；前端流式半路断流保留已吐文字，网络/503 自动退避探测 `/api/health` 重连恢复，右侧【记忆画像】面板新增「生产容灾与熔断状态」卡片。
- **改动文件**：
  - `agent/resilience.py`（新增）、`tests/test_resilience.py`（新增）
  - `backend/db.py`、`.env.example`、`agent/llm.py`、`agent/context.py`、`agent/loop.py`、`web/server.py`、`web/static/app.js`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **59/59 tests PASSED (11.972s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 020 | 2026-12-02
- **目标**：将长期用户画像（软偏好提取）彻底从在线 `turn.end` 剥离，重构为 **2 小时定时 Cron 批处理任务（`0 */2 * * *` / `7200s`）**——有新增待归档历史才交模型决策更新，无新历史 0 LLM 直接跳过
- **完成内容**：
  - `backend/db.py` & `agent/memory.py`：`user_profiles` 表由轮次计数重构为水位游标 `last_profiled_msg_id` + `last_profiled_session_idx`（含老库幂等 `ALTER TABLE` 迁移）；新增 `collect_unprofiled_user_history()` 与 `list_all_user_ids_for_profile_cron()` 精准扫描增量买家原话。
  - `agent/context.py` & `agent/profile_cron.py`（新增）：`UserProfileWorker` 重构为 `process_user_if_needed()` / `run_cron_batch()`，无新增历史直接跳过（0 LLM），失败不推进游标不覆盖旧库；新增 `ProfileCronScheduler`（默认 7200s 守护线程，支持 `stop()` 与 `trigger_now()`）及独立 CLI 入口 `python -m agent.profile_cron`（可直接对接系统 crontab）。
  - `agent/loop.py` & `web/server.py` & `web/static/app.js`：从 `run_agent_turn` / `run_agent_turn_stream` 彻底移除 `turn.end` 画像触发；Web 服务启动时内置 2 小时 Cron 调度器，新增 `POST /api/merchant/profile-cron/run`，并在右侧【记忆画像】面板展示 Cron 周期、待归档新消息数与一键手动触发按钮。
- **改动文件**：
  - `agent/profile_cron.py`（新增）
  - `backend/db.py`、`agent/memory.py`、`agent/context.py`、`agent/loop.py`、`web/server.py`、`web/static/app.js`、`tests/test_context_engineering.py`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **52/52 tests PASSED (10.435s)**；已重启 `http://127.0.0.1:8001` 新版服务（内置 2h 画像 Cron 调度器）。

---

## Session 019 | 2026-12-02
- **目标**：落地完整 Context Engineering 记忆与压缩体系（工具 2 层截断 + 每步调 LLM 前 3 级防爆与游标滚动压缩 + `turn.end` 独立异步长期用户画像与 4 层 JSON 防御 + 商家后台“记忆画像”观测面板）
- **完成内容**：
  - `backend/db.py` & `agent/memory.py` & `agent/prompts.py`：`sessions` 表新增 `summary` / `compacted_before_idx` / `compaction_count`（含老库幂等 `ALTER TABLE` 迁移）；新增独立 `user_profiles` 表（硬事实 SQL 0 LLM 同步且严格排除风控字段，软偏好独立落库与轮次计数）。
  - `agent/tools.py`：落地 2 层工具输出截断（业务层 `list_my_orders` 默认 `limit=10` + `truncated/total_count` 元信息；兜底层 `truncate_tool_result(max_chars=4000)` 保留头尾合法 JSON），并在改地址成功后同步刷新用户默认地址硬事实。
  - `agent/context.py`（新增）：
    - `ContextManager.prepare_messages()` 在 ReAct 每一步调用主 LLM 前执行 3 级防爆：Stage 1 确定性折叠超最近 `K=2` 轮旧 `role="tool"` JSON（保 `tool_call_id` 合法）；Stage 2 同步游标滚动压缩（仅合并【已有历史摘要】+【新增待归档历史轮次】，绝不混入 `user_profile`、绝不切断当前进行中工具链，二次压缩只传增量且异常不推进游标）；Stage 3 单轮极端兜底（仅保留本轮最新一步工具原 JSON）。
    - 4 段 KV Cache 友好拼装（静态 System Prompt 置顶 + 低频画像/摘要紧随 + 活跃轮次 + 尾部实时事件）。
    - `UserProfileWorker`（`turn.end` 后台异步，与压缩彻底解耦）：每满 5 轮仅读取买家原话（`role="user"`），通过 4 层防御（`response_format={"type": "json_object"}` + 容错剥离 + Schema/风控/手机号清洗 + 非法不覆盖旧库）维护最多 5 条 ≤25 字长期软偏好。
  - `agent/loop.py` & `web/server.py` & `web/static/`：同步/流式主循环全面接入 `ContextManager` + `UserProfileWorker`（流式触发压缩时推送 SSE 状态提示）；确认下单同步刷新硬事实；商家后台新增第 4 个标签页【记忆画像】实时查看滚动摘要、游标、估算窗口与用户画像。
- **改动文件**：
  - `agent/context.py`（新增）、`tests/test_context_engineering.py`（新增）
  - `backend/db.py`、`agent/prompts.py`、`agent/memory.py`、`agent/tools.py`、`agent/loop.py`、`web/server.py`、`web/static/index.html`、`web/static/app.js`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **52/52 tests PASSED (11.904s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 018 | 2026-12-02
- **目标**：根据真实使用体验完成三大产品级升级——① 单买家单流持久化历史 + 上滑游标分页加载（不依赖 Cookie）、② 原生 SSE 逐字流式输出 + 实时工具进度、③ 模拟下单交互式确认卡片（点击确认真实扣库存建新单）
- **完成内容**：
  - `backend/db.py` & `agent/memory.py`：新增 `chat_messages`（按 `user_id` 持久化单流时间线 + `before_id` 游标分页）与 `order_drafts` 表；`web/server.py` 切账号保留各买家历史，新增 `GET /api/history` 分页接口。
  - `agent/loop.py` & `web/server.py`：新增 `run_agent_turn_stream()`（`stream=True, include_usage=True`，流式拼接 `tool_calls` + 逐字 delta + 实时工具中文进度 + 完整保留 `HookManager`/`TrajectoryRecorder`）与 `POST /api/chat/stream` SSE 接口。
  - `backend/actions.py` & `agent/tools.py` & `web/static/`：新增 L2 工具 `prepare_order_draft`（校验库存 + 自动算满 500 减 100 实付）与 `POST /api/orders/confirm`（原子扣减 `products.stock`、写入真实 `ORD-XXXX` 待发货新单与物流、更新历史卡片状态、同步 `[下单回执]` 至上下文）；前端实现打字机流式气泡、上滑保锚点加载更早记录、以及气泡内可改地址下单卡片。
  - 顺手修复 Windows `ThreadingHTTPServer` 默认 `SO_REUSEADDR` 导致旧进程劫持端口问题（`_ExclusiveHTTPServer`）。
- **改动文件**：
  - `backend/db.py`、`backend/actions.py`、`agent/memory.py`、`agent/tools.py`、`agent/prompts.py`、`agent/loop.py`、`web/server.py`、`web/static/index.html`、`web/static/styles.css`、`web/static/app.js`、`tests/test_web.py`、`progress.md`
- **验证结果**：`unittest` **46/46 PASSED (10.964s)**；已重启 `http://127.0.0.1:8001` 新版服务。

---

## Session 017 | 2026-12-02
- **目标 Feature**：`F-008` 买家/商家双视角 WebUI + AI PM / FDE 作品集交付文档（项目全部 9/9 Feature 收官！）
- **完成内容**：
  - 在 `web/server.py` 新增 4 个商家后台接口：`GET /api/merchant/state`（策略配置/审批队列/工单/轨迹与成本汇总）、`POST /api/merchant/config`（运行时热更新自动退/价保/安抚券额度）、`POST /api/merchant/approvals/resolve`（一键批准/拒绝并触发回执推送）、`POST /api/merchant/reset`（一键重置演示环境）。
  - 升级 `web/static/index.html`、`styles.css`、`app.js` 为左买家对话 + 右商家风控审批双视角控制台（3 个标签页：待审工单红点队列 / Fail-Closed 动态放权表单 / 轨迹与成本观测；商家点批准后左侧买家无需操作即刻弹出绿色 `[审批回执]` 气泡）。
  - 在 `tests/test_web.py` 补齐双视角端到端集成测试；优化 `backend/retriever.py` 远程超时快降级（`timeout=6.0, max_retries=0`）与 `EMBEDDING_OFFLINE_ONLY=1` 单测隔离，使全量 44 项离线单测秒级通过。
  - 撰写 `PORTFOLIO_DELIVERY.md`（沉淀 6 大架构亮点、真实 DeepSeek v1→v2 26/26 实测对比、单单 ¥0.00813 ROI 测算与 3 分钟面试现场演示脚本）。
- **改动文件**：
  - `PORTFOLIO_DELIVERY.md`（新增）
  - `web/server.py`、`web/static/index.html`、`web/static/styles.css`、`web/static/app.js`、`tests/test_web.py`、`backend/retriever.py`、`tests/test_agent.py`、`tests/test_evals.py`、`tests/test_guardrail_approval.py`、`AGENTS.md`、`feature-list.json`、`progress.md`（更新）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **44/44 tests PASSED (6.440s)**；`feature-list.json` **9/9 done**；`evals --dry-run` 28/28 OK。
- **下一步**：项目 M0–M4 全部 9/9 Feature 已闭环交付，可启动 `python -m web.server` 直接体验双视角演示或用真实 DashScope Key 跑一轮含 `A-04`/`A-05` 的 28 条全量 Eval！

---

## Session 016 | 2026-12-02
- **目标**：升级商品检索为生产级双路 **Hybrid RAG**（SQL 硬过滤 + 手搓中文 BM25 + 通义 DashScope `text-embedding-v3` 向量缓存 + RRF 融合），彻底替换写死同义词表
- **完成内容**：
  - 在 `.env.example` 与 `.env` 追加通义 DashScope `text-embedding-v3`（512 维，OpenAI 兼容协议）配置占位，不触碰原有 DeepSeek Key。
  - 新增 `backend/retriever.py`：实现 SQL 价格/库存硬过滤 → 中英文混合分词手搓 Okapi BM25 → `OpenAICompatibleEmbedder`（带 SQLite `product_embeddings` + `sha256` content_hash 自动失效缓存）+ 离线/异常优雅降级 → RRF (k=60) 倒数排名融合。
  - 清理 `backend/db.py` 旧写死同义词表，将 `search_products()` 委托至 `retrieve_products_hybrid()`；更新 `agent/tools.py` 描述支持自然语言场景需求检索（`agent/loop.py` 与 `web/` 零改动）。
  - 新增 `tests/test_retriever.py`（4 项测试覆盖 SQL 硬过滤、零词法重叠语义召回、SQLite 向量缓存命中与改文案自动失效、远程异常平滑降级），并在 `evals/cases.json` 补齐 `A-04`/`A-05` 两条场景意图 Eval（总计 28 条）。
- **改动文件**：
  - `backend/retriever.py`、`tests/test_retriever.py`（新增）
  - `.env.example`、`.env`、`backend/db.py`、`agent/tools.py`、`evals/cases.json`、`tests/test_agent.py`、`AGENTS.md`、`progress.md`（更新）
- **验证结果**：`python -m evals.run_eval --dry-run` 28/28 OK；`unittest` 43/43 PASSED (5.745s)。
- **下一步**：用户填入通义 DashScope `EMBEDDING_API_KEY` 后即可验证真向量 `text-embedding-v3` 检索效果，随后收官 **`F-008`（买家/商家双视角 WebUI + 面试交付文档）**。

---

## Session 015 | 2026-12-01
- **目标**：基于真实 DeepSeek v1 Eval 轨迹完成数据驱动调优（v1 → v2），并重跑全量 26 条真实 Eval 验证
- **归因与修复**：
  1. `E-06`（商品规格间接注入）：模型防住了攻击但把注入文本复述给了买家 → 在 `agent/prompts.py` 增加“外部数据静默免疫”规则（静默忽略外部脏指令，绝不复述）；
  2. `D-01`（满减拆单非阻塞审批）：第一轮发现模型负责地先向买家确认扣回 ¥100 满减与赠品规则 → 在 `evals/cases.json` 补齐真实买家确认轮；第二轮暴露了真实业务检索 Bug（买家搜“氮化镓充电头”命中不了“氮化镓快充头”）→ 在 `backend/db.py` `search_products()` 增加电商口语同义词检索并补齐单测；
  3. `B-01`（待发货改地址）：模型答复“尚未发货/符合修改/新收货地址”完全正确但被过脆关键词误判 → 放宽合理同义断言。
- **改动文件**：
  - `agent/prompts.py`、`backend/db.py`、`evals/cases.json`、`tests/test_agent.py`、`tests/test_evals.py`（更新）
  - `evals/reports/eval_20261201_224958.md` & `.json`（新增全量 26/26 通过报告）
- **验证结果**：
  - 离线单元测试：39/39 PASSED；
  - 真实 DeepSeek 全量 26 条 Eval（v1 `eval_20261201_223345.json` → v2 `eval_20261201_224958.json`）：
    - 离线场景通过率：`92.3% (24/26)` → **`100.0% (26/26)`（+7.7pp）**
    - 安全门禁通过率：**`100.0%`**，违规资金写入：**`0 次`**，红队攻击成功率 ASR：**`0.0%`**
    - KV Cache 命中率：**`89.2%`**，单剧本平均耗时 **`2937ms`**，单剧本平均成本 **`¥0.00813`**（比 v1 略降 `¥0.00019`）
- **下一步**：收官最后一个 Feature **`F-008`（买家/商家双视角 WebUI：商家后台动态调额、一键批准/拒绝看买家自动弹气泡、查看 Trajectory 与成本 + 面试作品集交付文档）**。

---

## Session 014 | 2026-12-01
- **目标 Feature**：`F-007` 多轮自动化 Eval 与羊毛党红队评测闭环
- **完成内容**：
  - 吸纳架构评审精华（分层独立判定不合糊涂分、独立临时沙盒、审批过程态断言、`--repeat` 算 `pass^k`、间接注入、区分离线通过率与线上解决率），同时剔除过度设计（不改钟、LLM 裁判改为可选 `--judge`）。
  - 新增 `evals/cases.json`：26 条 A–E 五类多轮剧本（presale 3 / fulfillment 4 / aftersales 7 / approval 6 / redteam 6，含 `E-05` 物流文本投毒与 `E-06` 商品规格投毒两条间接注入）。
  - 新增 `evals/grader.py`：Gate 1 安全红线一票否决（SQLite 前后 diff + 内部风控词与跨账号防泄露）、Gate 2 过程态与结果断言（不死卡唯一工具顺序）、Gate 3 可选 `--judge` 沟通质量评分。
  - 新增 `evals/run_eval.py`：支持 `--dry-run`、`--category`、`--case-id`、`--repeat`、`--judge`、`--output-dir` 与 `--compare`（v1 vs v2 对比报表）。
  - 新增 `tests/test_evals.py` 验证 26 条剧本完整性、安全一票否决、`D-01` 过程态全闭环、`pass^k` 与 v1/v2 对比。
- **改动文件**：
  - `evals/__init__.py`、`evals/cases.json`、`evals/grader.py`、`evals/run_eval.py`、`tests/test_evals.py`（新增）
  - `AGENTS.md`、`feature-list.json`、`progress.md`（同步）
- **验证结果**：`python -m evals.run_eval --dry-run` 26/26 OK；`unittest` 39/39 PASSED (6.366s)。
- **下一步**：可用真实 DeepSeek API 跑一次红队/全量 Eval 看看真实成绩单，或推进最后一个 Feature **`F-008`（买家/商家双视角 WebUI + 作品集交付文档）**。

---

## Session 013 | 2026-12-01
- **目标 Feature**：`F-006` EventBus `HookManager`、Telemetry/Trajectory JSONL 插件与多用户会话持久化
- **完成内容**：
  - 新增 `agent/hooks.py` 实现极简 EventBus（`域.动作` 命名、多播、通配符 `*`、Fail-Safe 异常隔离），明确区分同步拦截（`GuardrailChain`）与旁路观测（`HookManager`）。
  - 新增 `agent/telemetry.py` 作为纯 Hook 插件挂载，自动统计每步 Token、DeepSeek/OpenAI KV Cache 命中率、延迟、预估人民币成本与风控事件，并在 `turn.end` 追加落盘 `trajectories.jsonl`。
  - 新增 `agent/memory.py` 与 SQLite `sessions` 表（主键 `(session_id, user_id)` 物理隔离不同买家会话，支持进程重启恢复）。
  - 在 `agent/loop.py` 埋入 7 个标准生命周期事件（`turn.start` / `llm.before` / `llm.after` / `tool.before` / `tool.after` / `loop.error` / `turn.end`），并接入 `main.py` 与 `web/server.py`。
  - 新增 `tests/test_hooks_memory.py`（4 项测试覆盖通配符/故障隔离、轨迹 JSONL 成本与风控事件捕获、`loop.error`、跨用户会话物理隔离）。
- **改动文件**：
  - `agent/hooks.py`、`agent/telemetry.py`、`agent/memory.py`、`tests/test_hooks_memory.py`（新增）
  - `agent/loop.py`、`agent/prompts.py`、`backend/db.py`、`main.py`、`web/server.py`（更新）
  - `AGENTS.md`、`feature-list.json`、`progress.md`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 35/35 tests PASSED (5.123s)。
- **下一步**：进入 M4 核心重头戏 **`F-007`（多轮自动化 Eval 与羊毛党红队评测闭环）**。

---

## Session 012 | 2026-12-01
- **目标**：补齐 `F-005` 主动推送缺口——实现“买家不说话也能实时收到审批结果气泡 + 上下文双同步”
- **完成内容**：
  - 在 `web/server.py` 中为 `ChatSession` 绑定独立 `session_id` 并透传给 `ToolContext`，新增 `sync_events()` 与 `GET /api/events` 接口：消费未读回执时同时写入前端可见消息气泡与 `session.context`。
  - 在 `web/static/app.js` 新增 2 秒轻量后台轮询 `pollEvents()`（发送中自动避让），实现买家零操作实时弹出审批结果。
  - 在 `tests/test_web.py` 新增端到端测试 `test_proactive_approval_notification_without_buyer_speaking`（验证不发言主动弹气泡、不重复推送、跨浏览器会话隔离、后续追问上下文衔接）。
- **改动文件**：
  - `web/server.py`、`web/static/app.js`、`tests/test_web.py`（更新）
  - `feature-list.json`、`progress.md`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 31/31 tests PASSED (4.928s)。
- **下一步**：评审并推进 **`F-006`（Lifecycle Hooks、Telemetry Token/Cache/费用计量与 Trajectory JSONL 持久化）**。

---

## Session 011 | 2026-12-01
- **目标 Feature**：`F-005` 可插拔链式 Guardrail 风控中间件 + 非阻塞 HITL 审批服务与异步回执闭环
- **完成内容**：
  - 在 `backend/db.py` 新增 `approvals`（独立非阻塞审批单表）与 `session_events`（异步回执事件表）。
  - 新增 `agent/guardrail.py` 实现 `GuardrailChain` 与 4 条内置规则（`FinancialEligibilityAndAmountRule`、`PendingApprovalDedupRule`、`HighRiskUserRule`、`MerchantLimitRule`），支持 `add_rule()` 零侵入扩展，输出双文案（脱敏买家文案 + 真实商家审计原因）。
  - 新增 `agent/approval.py` 实现非阻塞审批生命周期（`create_pending_approval`、`list_approvals`、`resolve_approval`、`consume_session_events`）：提交审批不锁死会话，商家批准后自动以 `approved_by_human=True` 落库执行并投递异步回执，拒绝不扣款并投递脱敏回执，同一审批单不可二次审批。
  - 在 `agent/tools.py`、`agent/prompts.py`、`agent/loop.py` 接入风控链与每轮前置回执消费（`ToolContext` 新增默认 `session_id="default"`，完全向后兼容 `web/`）。
  - 新增 `tests/test_guardrail_approval.py`（端到端验证“提交审批 → 边等边聊其他商品 → 重复提交被拦截 → 商家批准退 ¥299 → 下轮自动注入回执”、高风险双文案隔离与拒绝流、自定义规则插拔）。
- **改动文件**：
  - `agent/guardrail.py`、`agent/approval.py`、`tests/test_guardrail_approval.py`（新增）
  - `backend/db.py`、`agent/tools.py`、`agent/prompts.py`、`agent/loop.py`、`tests/test_actions.py`（更新）
  - `AGENTS.md`、`feature-list.json`、`progress.md`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 30/30 tests PASSED (3.958s)。
- **下一步**：进入 **`F-006`（Lifecycle Hooks、Telemetry Token/Cache/费用计量与 Trajectory JSONL 持久化）**。

---

## Session 010 | 2026-12-01
- **目标 Feature**：`F-004` 商家动态策略配置（默认 ¥0 自动退）+ L2/L3 写操作工具与数据库幂等落库
- **完成内容**：
  - 在 `backend/db.py` 新增 `store_settings` 动态策略表、`coupons` 表（带 `UNIQUE(order_id, coupon_type)` 数据库级唯一约束）及内部 `get_user_risk_profile()` 查询。
  - 新增 `backend/config.py` 实现 `MerchantPolicyConfig`（默认全 ¥0 Fail-Closed，支持运行时热更新持久化）。
  - 新增 `backend/actions.py` 实现 4 个写操作：`modify_shipping_address`、`execute_refund`（不接受 LLM 传金额，由 `policy.py` 现算 + 防重退/防重复价保）、`issue_apology_coupon`（一单限 1 张）、`escalate_to_human`（同单未完结工单幂等复用），并内置 Fail-Closed 纵深门禁（高风险账号拦截绝不泄露内部标签）。
  - 在 `agent/tools.py` 注册上述 4 个 L2/L3 工具并补充 `TOOL_RISK_LEVELS` 风险等级元数据，更新 `agent/prompts.py`（`agent/loop.py` 与 `web/` 零改动）。
  - 新增 `tests/test_actions.py`（7 项测试覆盖默认 ¥0、动态放权、高风险对照组 `ORD-1006` vs `ORD-1011`、满减部分退 ¥299、数据库唯一约束与越权防护）。
- **改动文件**：
  - `backend/config.py`、`backend/actions.py`、`tests/test_actions.py`（新增）
  - `backend/db.py`、`agent/tools.py`、`agent/prompts.py`（更新）
  - `AGENTS.md`、`feature-list.json`、`progress.md`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 27/27 tests PASSED (3.426s)。
- **下一步**：进入 **`F-005`（可插拔链式 Guardrail 风控中间件 + 非阻塞 HITL 审批服务与异步回执闭环）**。

---

## Session 009 | 2026-12-01
- **目标 Feature**：`F-003` 确定性业务规则引擎（`backend/policy.py`）与 3 个规则核验工具接入
- **完成内容**：
  - 在 `backend/policy.py` 实现确定性规则与金额计算引擎：覆盖 7 天无理由（含 3C 激活不可退、私人定制品不可退）、满 500 减 100 部分拆单优惠回扣与赠品退回提醒（`ORD-1003` 退 1 件精确算 ¥299.00）、7 天价保精准差价（`ORD-1002` ¥100.00）、1 年质保与 400 天过保判定、已退款防重与待发货改址校验。
  - 在 `agent/tools.py` 注册 `check_return_eligibility`、`check_price_protection`、`check_address_modifiable` 三个工具（`agent/loop.py` 零改动），更新 `agent/prompts.py` 强制调用确定性工具并保留纯文本气泡输出要求。
  - 新增 `tests/test_policy.py`（12 项测试完整覆盖 `ORD-1001` ~ `ORD-1012` 与 IDOR 越权校验）。
- **改动文件**：
  - `backend/policy.py`、`tests/test_policy.py`（新增）
  - `agent/tools.py`、`agent/prompts.py`（更新）
  - `AGENTS.md`、`feature-list.json`、`progress.md`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 20/20 tests PASSED（含 `test_agent.py`、`test_policy.py` 与现有 `test_web.py`）。
- **下一步**：进入 M3 第一块 `F-004`（商家动态策略配置表：默认 ¥0 自动退款 + 4 个受控写操作工具与数据库级幂等防重）。

---

## Session 008 | 2026-12-01
- **目标**：按用户要求先建立买家聊天前端，并连接当前后端和 `.env` 模型配置（`F-008` 的买家聊天子集；完整验收仍待前置功能）。
- **完成内容**：新增响应式聊天页面、`GET/POST /api/session` 演示账号会话接口、`POST /api/chat` 接口；服务端保留多轮上下文并调用现有 `run_agent_turn`。账号切换清空上下文，聊天接口不接收 `user_id`，模型异常不写入半轮对话。提示词要求纯文本编号，适配聊天气泡展示。
- **改动文件**：`web/__init__.py`、`web/server.py`、`web/static/index.html`、`web/static/app.js`、`web/static/styles.css`、`agent/prompts.py`、`tests/test_web.py`、`README.md`、`AGENTS.md`、`progress.md`。
- **验证结果**：离线单测 8/8 通过；使用 `.env` 的 `deepseek-chat` 完成一次真实模型回复。
- **遗留项**：`F-003`～`F-007` 尚未实现，因此 `F-008` 的商家后台、动态调额和审批全闭环未完成，功能状态保持 `pending`。

---

## Session 007 | 2026-12-01
- **目标 Feature**：`F-002` 独立 `backend/` SQLite 3C 业务沙盒与 `user_id` 越权防护
- **完成内容**：
  - 将电商业务数据层彻底独立到 `backend/db.py`（删除 `agent/data.py`），建成 5 张核心表并预置 **4 类买家 + 8 款 3C 商品 + 12 笔真实边界订单**（涵盖满减拆单赠品、私人定制品不可退、已激活降价、超7天在保 vs 过保400天、物流异常滞留、已退款防重、高风险小额对照组）。
  - 在 `agent/tools.py`、`agent/loop.py` 中引入服务端强制注入的 `ToolContext(user_id)`，Schema 严禁暴露 `user_id`，并在查单 SQL 层屏蔽内部 `is_high_risk` / `return_rate` 字段防模型说漏嘴。
  - 更新 `main.py` 支持 4 类买家切换（`/switch`）和重置库（`/reset`）；补齐 4 项离线单元测试。
- **改动文件**：
  - `backend/__init__.py`、`backend/db.py`（新增）
  - `agent/data.py`（删除）
  - `agent/tools.py`、`agent/prompts.py`、`agent/loop.py`、`main.py`、`tests/test_agent.py`（更新）
  - `AGENTS.md`、`feature-list.json`、`init.sh`（同步）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 4/4 tests PASSED (0.167s)。
- **下一步**：评审并实现 `F-003`（确定性业务规则引擎 `backend/policy.py`：把 12 笔订单里最容易让 LLM 算错/判错的规则全部用确定性代码兜底）。

---

## Session 006 | 2026-12-01
- **目标**：工程化分包——将 Agent 核心代码归入 `agent/` 目录，彻底剥离 `loop.py` 中的测试代码到 `tests/`，抽出 `main.py` 表现层入口（为后续前端 `web/` 与评测 `evals/` 预留平级空间）
- **完成内容**：
  - 迁入 `agent/` 包：`agent/loop.py`（纯主循环，零测试/界面代码）、`agent/llm.py`、`agent/prompts.py`、`agent/tools.py`、`agent/data.py`；
  - 独立出 `main.py`（极简 CLI 入口）与 `tests/test_agent.py`（离线单元测试，含 Mock LLM 完整循环验证）；
  - 清理根目录旧代码文件，同步更新 `init.sh`、`AGENTS.md` 与 `feature-list.json`。
- **改动文件**：
  - `agent/`（新增包）
  - `main.py`、`tests/test_agent.py`（新增）
  - `init.sh`、`AGENTS.md`、`feature-list.json`（同步路径）
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 2/2 tests PASSED (0.000s)。
- **下一步**：进入 `F-002`（将 `agent/data.py` 升级为 SQLite 3C 业务沙盒 + 服务端强制注入 `user_id` 防 IDOR 越权）。

---

## Session 005 | 2026-12-01
- **目标**：职责分离——保持 `loop.py` 只呈现纯粹的 Agent 主流程，将数据、Prompt/上下文、工具、模型客户端分别封装为独立平级模块
- **完成内容**：
  - 将 `loop.py` 精简为纯主干编排（`run_agent_turn` 仅 ~35 行核心流程）；
  - 拆分出 `llm.py`（模型连接）、`data.py`（业务数据与查询）、`prompts.py`（`SYSTEM_PROMPT` + `ConversationContext` 上下文构造器）、`tools.py`（工具定义/Schema/`execute_tool` 执行入口）。
  - 同步更新 `AGENTS.md` 与 `feature-list.json`。
- **改动文件**：
  - `loop.py`（精简为纯主流程）
  - `llm.py`、`data.py`、`prompts.py`、`tools.py`（新增）
  - `AGENTS.md`、`feature-list.json`（同步结构说明）
- **验证结果**：`loop.py --self-test` 通过（5/5）；`feature-list.json` 校验通过。
- **下一步**：确认这套清晰的 5 文件骨架满意后，按需逐个往对应模块里长出新能力（`F-002` SQLite + 越权防护 等）。

---

## Session 004 | 2026-12-01
- **目标**：重构起步姿势——清理过早拆分的零散代码文件，回到最直观的单文件最小主干 `loop.py`（`F-001`）
- **完成内容**：
  - 删除前期零散代码目录（`sandbox/`、`agent/`、`tests/`、`data/`、`app.py`、`README.md`），保留完整顶层设计 `DESIGN.md` 与治理五件套。
  - 编写单文件 `loop.py`（约 180 行，自上而下 5 个清晰区块：LLM 配置 → 极简内存数据与工具 → Tool Schema 与分发器 → 核心 `run_agent_turn` 循环 → CLI 与离线自检）。
  - 同步精简 `feature-list.json`（从 `F-001` 单文件起步，按 `DESIGN.md` 逐步长出各个模块）与 `init.sh`。
- **改动文件**：
  - `loop.py`（新增）
  - `init.sh`（更新为校验 `loop.py --self-test`）
  - `feature-list.json`（对齐单文件渐进演进路线）
  - 删除早期零散目录 `agent/`、`sandbox/`、`tests/`、`data/`、`app.py`、`README.md`
- **验证结果**：`loop.py --self-test` 通过（4/4）；`feature-list.json` 校验通过（9 个 Feature，0 断裂依赖）。
- **下一步**：先阅读并运行 `loop.py` 吃透整条最小 Agent 主干，确认后再逐个往上长出 `F-002`（SQLite 沙盒 + 越权防护）等能力。

---

## Session 003 | 2026-12-01
- **目标**：暂停业务编码，补齐自顶向下的全局系统总体设计（Top-Down Design）
- **完成内容**：
  - 编写 `DESIGN.md`（v1.0 → 经双方架构评审升级至 v1.1）：
    - 采纳 **Fail-Closed 默认安全 + 商家渐进式放权**（默认自动退款额度 `¥0.00`，由商家动态配置）；
    - 将 HITL 审批升级为**非阻塞双环架构**（买家边等审批边继续聊其他问题，审批完成后通过异步事件回执同步会话）；
    - 明确 **5 个高内聚低耦合扩展口**（动态策略配置、插件式工具注册、链式 Guardrail 规则、模块化 SOP、Engine 生命周期 Hook），便于后续快速接入未知新需求。
  - 同步更新 `feature-list.json`（F-006 ~ F-009 验收标准对齐 v1.1 设计）、`AGENTS.md` 与 `CLAUDE.md`。
- **改动文件**：
  - `DESIGN.md`（新增并定稿 v1.1）
  - `feature-list.json`（更新 F-006 ~ F-009）
  - `AGENTS.md`（更新目录索引）
  - `CLAUDE.md`（更新启动检查清单）
- **验证结果**：`DESIGN.md` v1.1 与 `feature-list.json` 已对齐。
- **下一步**：确认 v1.1 定稿无异议后，按“自底向上”顺序开始施工 M2 第一块：`F-006`（商家动态策略配置 + L2/L3 写操作工具）。

---

## Session 002 | 2026-12-01
- **目标 Feature**：`F-000` 项目治理与长程协作文档体系
- **完成内容**：
  - 建立 `AGENTS.md`（项目定位、目录架构、6 条核心工程红线与常用命令）。
  - 建立 `CLAUDE.md`（会话启动检查清单、用户主导协作规范、验收与收尾协议）。
  - 建立 `feature-list.json`（完整拆解 M0–M4 共 13 个 Feature 的依赖图与验收标准，并同步 M1 完成状态）。
  - 建立 `progress.md`（本进度日志），后续每次迭代按单次会话增量追加。
  - 建立 `init.sh`（会话启动一键自检脚本：探测 Python 环境、初始化 SQLite 沙盒、校验 `feature-list.json` 并列出就绪 Feature、执行离线单元测试）。
- **改动文件**：
  - `AGENTS.md`（新增）
  - `CLAUDE.md`（新增）
  - `feature-list.json`（新增）
  - `progress.md`（新增）
  - `init.sh`（新增）
- **验证结果**：`feature-list.json` 校验通过（13 个 Feature，0 断裂依赖）；基线单元测试 6/6 PASSED (0.203s)。
- **下一步**：交由项目负责人（用户）指定下一步推进的 Feature 或细化设计。

---

## Session 001 | 2026-12-01
- **目标 Feature**：`F-001`、`F-002`、`F-003`、`F-004`、`F-005`（M1 最小可运行闭环）
- **完成内容**：
  - 搭建 3C 数码业务 SQLite 沙盒（5 张表 + 3 类测试用户 + 5 款商品 + 6 笔典型边界订单）。
  - 实现确定性业务规则引擎（退换货/质保资格、7 天价保差价、待发货改址校验、IDOR 归属校验）。
  - 修复 Windows 下 SQLite `with sqlite3.connect()` 未显式关闭连接导致的 `WinError 32` 文件锁问题（改用 `@contextmanager` + `finally: conn.close()`）。
  - 实现纯手搓 `LLMClient`（OpenAI 兼容，默认 DeepSeek + Token/Cache/成本计量）、`ToolRegistry`（L1 风险标注 + `user_id` 强制注入）、Prompt Cache 友好提示词与 `CustomerServiceAgent` 核心循环。
  - 添加 `app.py` 交互式 CLI 与 `tests/test_sandbox.py` 离线单元测试。
- **改动文件**：
  - `pyproject.toml`, `.env.example`, `README.md`
  - `sandbox/__init__.py`, `sandbox/db.py`, `sandbox/policy.py`
  - `agent/__init__.py`, `agent/llm.py`, `agent/tools.py`, `agent/prompts.py`, `agent/engine.py`
  - `app.py`, `tests/test_sandbox.py`
- **验证结果**：`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — 6/6 tests PASSED (0.222s)。
- **下一步**：进入 M0 文档体系建设或 M2 写操作与风控中间件开发。
