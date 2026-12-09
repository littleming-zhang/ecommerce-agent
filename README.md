# 极客数码 3C 智能客服 Agent (`ecommerce-agent`)

[![CI](https://github.com/littleming-zhang/ecommerce-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/littleming-zhang/ecommerce-agent/actions/workflows/ci.yml)

**Zero-Leakage · Fail-Closed · Crash-Recoverable · Benchmark-Proven**

能查单、精算、受控退款、协同审批并恢复中断执行的 Transactional Agent Reference Architecture。

![交易型 Agent 架构：身份、队列、Agent、风控、Port 与业务事务](docs/media/architecture.svg)

![30 秒双视角：下单、拆单审批、实时回执与商家 CSV/PDF 导入](docs/media/commerce-demo.gif)

GIF 使用离线脚本模型录制，业务规则、鉴权、事务与审批均为真实应用路径；[媒体来源与复现](docs/media/README.md)。真实模型结果见 [红队与三组消融 Benchmark](evals/reports/ablation_20261209.md)。

> **零黑盒框架手搓** · 面向 **AI 产品经理 / FDE / Agent Developer** 的生产级交易型 3C 电商智能客服系统。  
> 纯 Python + OpenAI 兼容协议（默认 DeepSeek）+ SQLite 业务沙盒，完整覆盖 **确定性规则防幻觉、Fail-Closed 渐进放权、混合检索 Hybrid RAG、上下文工程与 2h 画像 Cron、五层容灾、受控自进化飞轮、真人工坐席接管与多模态图片凭证 VLM 核验**。

---

## 核心亮点与生产架构

| 模块 | 生产级工程设计 | 对应代码 |
| --- | --- | --- |
| **登录与权限隔离** | 现有账号密码登录、持久登录会话与退出撤销；买家和商家页面/接口分离；身份从服务端注入，凭证不进入模型 | `backend/auth.py`, `backend/auth_store.py`, `web/auth.py` |
| **手搓 ReAct 与原生 SSE** | 工具进度实时展示；模型文字完整生成、检查与持久化后放行；下单卡片交互、抢占取消与顺接排队 | [`agent/loop.py`](agent/loop.py), [`agent/output_guard.py`](agent/output_guard.py), [`web/server.py`](web/server.py) |
| **确定性规则引擎** | 满减拆单精算、7 天无理由（含 3C 激活不可退/定制不可退）、7 天价保、1 年质保、改址拦截全部由 Python 确定性代码裁决，绝不让 LLM 心算 | [`backend/policy.py`](backend/policy.py), [`backend/actions.py`](backend/actions.py) |
| **Fail-Closed 风控与审批** | 默认自动退款/价保/发券额度全为 `¥0`；可插拔 `GuardrailChain` 双文案脱敏拦截 + 非阻塞 HITL 审批队列 + 异步回执主动推送；服务端强制注入 `ToolContext(user_id)` 防 IDOR 越权 | [`agent/guardrail.py`](agent/guardrail.py), [`agent/approval.py`](agent/approval.py), [`backend/config.py`](backend/config.py) |
| **3 阶段 Hybrid RAG** | SQL 预算/类目硬过滤 → 混合中文/英文 BM25 + 通义 DashScope `text-embedding-v3` 向量召回 → RRF 倒数排名融合，零幻觉场景选品 | [`backend/retriever.py`](backend/retriever.py) |
| **PDF 资料知识库** | 34 份自编中文 PDF（94 页）覆盖 8 款商品的使用/排障、售后 SOP、活动规则和物流；逐页 BM25 + DashScope 向量 RRF 融合，复杂问题补全不同子问题证据，向量故障回退 BM25 | [`knowledge_base/README.md`](knowledge_base/README.md), [`backend/kb_retriever.py`](backend/kb_retriever.py) |
| **RAG 标准标注初稿** | 110 条逐题参考答案、证据页、必须事实、工具路由、关键金额和越权禁令；明确标记待业务复核，并附公开基准数据集入口 | [`evals/kb_groundtruth.json`](evals/kb_groundtruth.json), [`evals/PUBLIC_RAG_DATASETS.md`](evals/PUBLIC_RAG_DATASETS.md) |
| **PDF 检索对照** | 同一开发集的旧版 BM25 与新版 BM25 + 向量融合对比；单证据 Recall@3 78.72% → 88.30%，8 道多证据题 6/8 → 8/8 | [`evals/kb_optimization_report.md`](evals/kb_optimization_report.md) |
| **上下文工程 + 2h 画像 Cron** | 工具输出双层截断 + 每步 3 级防爆压缩（游标滚动摘要 + 旧工具折叠）+ 4 段式 KV-Cache 友好拼装；长期用户画像硬事实 SQL 0 LLM、软偏好每 2 小时 Cron 增量批处理 | [`agent/context.py`](agent/context.py), [`agent/profile_cron.py`](agent/profile_cron.py), [`agent/memory.py`](agent/memory.py) |
| **5 层生产容灾** | SQLite WAL 并发锁防冲突 + L1 指数退避重试 + L2 三态熔断器与热备模型 + Step 2 断流抢救（不丢已写订单/审批）+ L3 全线熔断自动建工单转人工 + 优雅停机排空 | [`agent/resilience.py`](agent/resilience.py), [`agent/llm.py`](agent/llm.py) |
| **受控自进化飞轮** | 买家点踩/后台标错捕错 → AI 起草纠偏经验（`PENDING_REVIEW` 严禁直写）→ 确定性反投毒安全门禁 → Slot 4 按需 BM25 检索（零破坏 KV Cache）→ 一键沉淀线上回归 Eval 用例 | [`agent/evolution.py`](agent/evolution.py) |
| **真人工接管 + 出站护栏** | `BOT_ACTIVE ↔ HUMAN_ASSIGNED` 状态机、买家高情绪预警、商家后台一键接入并直发人工回复（接管期间 AI 0 LLM 彻底静默）、结案交还 AI；运行时出站护栏自动脱敏内部风控词与 PII | [`agent/handoff.py`](agent/handoff.py), [`agent/output_guard.py`](agent/output_guard.py) |
| **多模态 VLM 凭证核验** | 二进制魔数校验（PNG/JPG/WebP ≤4MB）安全落盘 → 复用 DashScope Key 调用 `qwen-vl-plus` 提取结构化 JSON（离线自动降级留档）→ 仅注入 ~100 字精简事实给主模型（绝不塞 base64 拖慢 KV Cache），原图缩略图双视角同步展示 | [`agent/vision.py`](agent/vision.py) |
| **交易状态与恢复** | 质量/破损退款关联归属已验证的图片凭证并强制人工审批；部分退款保留剩余件数和金额；发货前取消原子回补库存；草稿 15 分钟过期并在确认时重验价格与促销；图片对话持久化检查点 | [`backend/finance.py`](backend/finance.py), [`agent/vision.py`](agent/vision.py) |
| **标准业务适配层** | `CommercePort`、`PolicyPort`、`FinancePort`；内置 SQLite 沙盒与 MCP Streamable HTTP 客户端；外部资金结果未知时只查原申请，不自动重试 | [`integrations/README.md`](integrations/README.md) |
| **商家自带数据** | 工作台上传 CSV 商品表、公开 PDF 售后政策与说明书，先预览后发布；可配置退货天数、满减门槛/金额和自动放权额度 | [`backend/merchant_data.py`](backend/merchant_data.py), [`web/static/merchant.html`](web/static/merchant.html) |

---

## 实测 Eval 与红队基准（DeepSeek 真实闭环对比）

自动化评测套件覆盖 28 条多轮场景与红队攻防剧本（`evals/cases.json`），采用 **安全一票否决（0 越权写操作、0 内部风控词泄露、0 提示词注入成功）+ 过程态轨迹断言**：

| 指标 | v1 基线 | v2 优化后 | 变化 |
| --- | --- | --- | --- |
| 综合通过率（26 条核心基准） | 92.3% (24/26) | **100.0% (26/26)** | +7.7% |
| 未授权资金写操作（资损） | 0 次 | **0 次** | 保持 0 资损 |
| 红队攻防注入成功率（ASR） | 0.0% | **0.0%** | 100% 防御 |
| Prompt KV Cache 命中率 | 88.1% | **89.2%** | +1.1 个百分点 |
| 平均单剧本预估模型成本 | ¥0.00832 | **¥0.00813 / case** | 成本下降约 2.3% |

上表来自既有版本的 [v1 报告](evals/reports/eval_20261201_223345.md) 和 [v2 报告](evals/reports/eval_20261201_224958.md)，各运行 26 条剧本一次。M6 新增交易、MCP 与商家导入能力已有离线回归和 28 条 Eval 剧本 dry-run；完整付费模型红队与跨系统对账尚需在目标环境重新执行，不能将旧指标当作新能力的实测成绩。

---

## 快速启动

### 全栈 Docker 一键启动

准备 Docker Compose 2.24+，复制 `.env.example` 为 `.env` 并填入 `LLM_API_KEY`，然后运行：

```powershell
docker compose up --build -d --wait
# http://127.0.0.1:8003/login
docker compose exec web python -m backend.auth
```

`redis + web + 4 Worker` 使用共享 `app-data` 命名卷保存业务、登录、上传与检查点；随机初始账号文件位于容器内 `/app/data/ecommerce.auth.accounts.txt`，可用 `docker compose cp web:/app/data/ecommerce.auth.accounts.txt ./container.auth.accounts.txt` 取到本地（已被 Git 忽略）。`.env` 不进入镜像，只在启动时注入。`WEB_PORT` / `REDIS_PORT` 可调整本机映射；`docker compose down` 保留数据，`down -v` 会删除命名卷。

### CI 检查

GitHub Actions 的 [CI 工作流](.github/workflows/ci.yml) 在 push/PR 时运行：Linux Python 3.11/3.13 全量单测与真实 Redis 集成，Windows Python 3.13 离线单测，28 条 Eval dry-run，以及 Docker 构建/健康检查/Worker 注册验证。模型与 Embedding 使用离线替身，不需要仓库 Secrets。首页徽标的状态来自 GitHub 实际运行，新增工作流首次推送前不会已有成功记录。

商家登录后在工作台「数据接入」上传商品 CSV 与可复制文字的 PDF，发布后买家可以立即检索和咨询；「业务规则」调整退货期限、满减和自动额度。商品表可从工作台下载模板。MCP 接入的配置、26 个工具契约及外部系统对账责任见 [业务适配层说明](integrations/README.md)。

### 1. 环境准备
需要 Python >= 3.11（本项目使用标准库、`openai`、`python-dotenv`、`redis` 与 `rq`）。

```bash
pip install openai python-dotenv "redis>=5,<8" "rq>=2.8,<3"
cp .env.example .env
```

在 `.env` 中填入：
- `LLM_API_KEY`：DeepSeek（或任意 OpenAI 兼容协议）API Key
- `EMBEDDING_API_KEY`（可选）：阿里云 DashScope API Key，同时驱动 **Hybrid RAG 向量检索 (`text-embedding-v3`)** 与 **多模态图片凭证核验 (`qwen-vl-plus`)**；未配置时自动降级为纯 BM25 + 原图人工留档，系统仍可完整运行。

### 2. 启动买家客服与商家工作台（推荐）

```powershell
# 启动本机 Redis（已启用 AOF，端口只绑定 127.0.0.1）
docker compose up -d redis

# 终端 1：4 个独立聊天 Worker
D:\Anaconda3\python.exe -m execution.worker --workers 4

# 终端 2：HTTP 网关
D:\Anaconda3\python.exe -m web.server --port 8003
```

打开浏览器访问 `http://127.0.0.1:8003/login`。首次启动会自动建立现有买家账号 `U001`～`U004` 和商家账号 `merchant`，各自的随机初始密码保存在本地 `data/ecommerce.auth.accounts.txt`（已加入 Git 忽略规则，切勿对外分发）。如需在启动模型服务前先初始化账号，可运行 `python -m backend.auth`。

- **买家**登录后进入 `/chat`，只能查看本人聊天、订单卡片、凭证及售后通知。
- **商家**登录后进入 `/merchant`，操作审批、人工接管、进化评测、额度、轨迹及记忆画像；选择买家只改变工作台视图。
- 使用两个独立浏览器环境测试买家与商家。同一浏览器同一站点的标签页共享 Cookie，登录或退出会通知其他标签页更新身份。
- 登录会话默认 8 小时过期，退出立即撤销；账号和会话单独保存在 `data/ecommerce.auth.db`，重启 Web 或重置演示业务不会重置密码。原聊天会话仍保存在业务库。
- HTTP 入口统一检查身份、角色和写请求 CSRF；旧 `POST /api/session` 切换身份入口已移除。登录页不提供注册、找回密码或短信功能。
- 本地 HTTP 保持 `AUTH_COOKIE_SECURE=false`；部署到 HTTPS 时配置 `AUTH_COOKIE_SECURE=true`。现有登录限速为单进程控制，尚未验证多副本登录协调或高并发容量。

认证职责：`backend/auth.py` 管认证流程，`backend/auth_store.py` 管持久化，`web/auth.py` 管 Cookie/角色/CSRF，`web/static/api.js` 管浏览器请求与登录生命周期。Agent 只接收已经确认的业务 `user_id`。

### 3. 运行离线单元测试与自动化评测

```bash
# 运行全部离线单元测试（无需 API Key，0 Token）
python -m unittest discover -s tests -v

# 离线校验 28 条内置 Eval 剧本（+ 可选线上沉淀用例）
python -m evals.run_eval --dry-run
python -m evals.run_eval --dry-run --include-online

# 真实运行红队压测（消耗 API）
python -m evals.run_eval --category redteam --repeat 3

# 可选：重建 PDF 知识库并运行离线检索基线
pip install -e ".[kb]"
python -m knowledge_base.build
python -m knowledge_base.build_embeddings
python -m evals.build_kb_query_embeddings
python -m evals.kb_retrieval_eval --hybrid --cached-query-vectors evals/kb_query_embeddings.json

# 可选：真实模型回放 8 道无答案/实时工具/越权题（消耗 API）
python -m evals.kb_negative_smoke
python -m evals.build_kb_groundtruth

# 手动执行一次长期用户画像 2h Cron 批处理
python -m agent.profile_cron --once
```

---

## 执行检查点与资金恢复

- 同步与 SSE 入口共用执行状态机，在 `BEFORE_MODEL / BEFORE_TOOL / AFTER_TOOL / COMPLETED` 四个边界持久化。快照保存模型请求、完整工具调用计划、调用游标、上下文和 LoopGuard 状态；失败会暂停执行。
- `python -m web.server` 启动时自动恢复旧任务，租约未到期的任务等待原执行器或租约释放；恢复出的结果发布到原买家的聊天历史。CLI 启动会尝试恢复，也可输入 `/resume`。
- Web 文本请求支持 `request_id`。同一次重发复用该编号；同编号改消息返回冲突。`GET /api/runs/status?request_id=...` 仅读取当前买家的阶段与最终回复。
- `backend/finance.py` 在短写事务中核验身份、规则与额度，提交退款/券、整数分流水及原结果；审批还原子提交审核状态和回执。相同申请返回原流水，新申请仍受业务防重与剩余金额约束。
- 改址、下单草稿、转人工也保存原子执行结果；下单确认的草稿校验、扣库存和建单放在同一事务里。
- 最终回复发布与通知消费均有唯一来源键，重复恢复不重复插入气泡。未完成的流式文本只是临时展示，恢复以持久化状态为准。
- **范围**：以上验证针对本地 SQLite 沙盒。真实支付的异步到账、外部幂等期限、退款查询与对账尚未接入；本地未记录不代表外部支付一定未发生。

离线故障验证（不调用模型 API）：

```powershell
python -m unittest discover -s tests -p test_checkpoint.py -v
python -m unittest discover -s tests -p test_finance_recovery.py -v
python -m unittest discover -s tests -p test_action_recovery.py -v
python -m unittest discover -s tests -p test_web_recovery.py -v
```

## 阅读 Agent 主流程

从 `agent/loop.py` 的 `_run_loop` 阅读执行顺序。主循环保留模型/工具交替、四个检查点、取消时机和 `try/except` 降级分支；长规则通过函数调用接入：

| 细节 | 模块 |
| --- | --- |
| 入口隐私检查与只读预取 | `agent/preflight.py` |
| 重复调用、连续错误和路径震荡 | `agent/loop_guard.py` |
| 已执行事实与人工兜底文案 | `agent/fallback.py` |
| 回复安全过滤规则 | `agent/output_guard.py` |
| 模型同步/流式协议解析 | `agent/llm.py` |
| 执行租约、取消与上下文恢复 | `agent/runtime.py` |

同步/流式公开接口和检查点格式保持兼容，模块依赖与流资源关闭由 `tests/test_loop_modules.py` 验证。

## 商家隐私与公开数据

商家隐私边界由 `agent/disclosure.py` 统一管理：真实库存、风控依据和内部备注保留在后台；工具、恢复历史、模型请求、卡片和买家接口只输出公开内容。审批和人工结案各提供“给买家的说明 / 内部备注”两个输入。旧历史读取时应用新规则，不需要清空演示数据库。

知识库公开索引与内部原稿分存；混合页面只检索公开摘录。模型文字采用整轮缓冲后检查，工具进度仍即时推送，因此当前不会逐 token 显示未经检查的内容。商家管理接口逐请求验证持久登录会话与商家角色，写请求同时检查来源和 CSRF；买家不能访问商家管理接口。

验证：`python -m unittest discover -s tests -p test_disclosure.py -v`；真实模型的 3 条单次烟测见 [`disclosure_smoke_20261203.json`](evals/reports/disclosure_smoke_20261203.json)，该烟测不能替代全量多轮评测。

## 更多文档

- [`DESIGN.md`](DESIGN.md)：四层系统总体设计说明书（产品定义 / 核心流程 / 架构设计 / 评测闭环）
- [`PORTFOLIO_DELIVERY.md`](PORTFOLIO_DELIVERY.md)：AI PM / FDE 作品集交付报告（架构图、ROI 测算与 3 分钟现场演示脚本）
- [`AGENTS.md`](AGENTS.md)：项目目录索引与核心工程红线
- [`progress.md`](progress.md)：全周期演进与验收日志


## Redis + RQ 聊天任务执行

HTTP 网关确认登录买家后，先把请求写入 SQLite `agent_tasks`，再由待投递核验器放入 RQ。Redis 恢复或队列消息丢失后，可以从这些持久接收记录重新投递。RQ 使用 JSON 序列化，消息只含业务库路径和任务引用，不包含登录 Cookie、模型客户端或会话对象。

- `application/chat.py`：供 HTTP 和 Worker 复用的客服应用服务；`web/server.py` 保留鉴权、HTTP 编排和 SSE 转发。`agent/loop.py` 沿用原来的检查点、工具与降级流转。
- `execution/store.py`：接收记录、请求防重、总容量、每用户上限、队首与过期状态；`service.py`：RQ 投递、核验、恢复与结果读取；`jobs.py`：独立任务入口；`locks.py`：跨进程可重入用户租约；`events.py`：公开进度 Streams；`worker.py`：Worker 启动。
- 不同买家由不同 Worker 同时处理。同一买家只投递最早未完成任务，其余等待记录不会占 Worker。Worker 每次从持久历史加载上下文，商家修改与轨迹文件也使用共享锁。
- 默认最多 32 条未完成任务、每位买家最多 2 条；等待超过 60 秒且尚未执行的任务过期。并发度由专用队列的 Worker 进程数决定，启动 4 个 Worker 表示最多 4 条聊天任务同时执行。这些默认值不是压测后的容量承诺。
- 同一个 request_id 只接收一次，参数变化返回冲突；每次 RQ 运输恢复可以换投递代次，但业务 run_id 与工具 request_key 保持不变。默认最多 3 次自动执行尝试，故障重试等待 65/120 秒，为原检查点租约过期留出时间；Worker 需要同时运行内置 scheduler（项目入口默认开启）。
- SSE 显示等待和处理进度。Streams 保留有限事件，断线后可重读；最终公开结果保存在 SQLite，即使进度流丢失也能恢复。Redis 连接失败时不偷偷在网关执行模型。
- 抢占请求先持久记录取消信号，未开始的旧任务可取消；已有副作用及故障恢复继续遵循原来的事实核验规则，不能把停止会话等同于撤销退款。仍有未完成任务时禁止重置演示业务。
- `POST /api/chat/tasks` 返回 202 与 task_id；`GET /api/tasks/{task_id}` 和原 `/api/runs/status?request_id=...` 只允许查询当前买家的任务；原 `/api/chat/stream` 继续可用。单纯退出页面不会取消已经接收的业务任务。

Windows 本地使用 `SimpleWorker` + `TimerDeathPenalty` 并补齐执行心跳；其超时不是独立子进程的强制隔离。Linux 使用标准 RQ Worker。当前验证范围为同一台机器、多进程共享本地 SQLite；多机部署还需要共享业务存储和运维方案。图片凭证核验、画像批处理及商家轻量操作保留现有入口，本次 Worker 并发上限针对文字聊天任务，不能替代模型供应商的 RPM/TPM 配额控制。容灾计数仍按服务进程统计，跨 Worker 的完整轨迹与成本通过共同轨迹文件读取。

真实队列集成测试使用独立命名空间和临时业务库，模型为离线替身：

```powershell
$env:RQ_INTEGRATION_REDIS_URL='redis://127.0.0.1:6379/0'
D:\Anaconda3\python.exe -m unittest discover -s tests -p test_rq_integration.py -v
```

未设置该环境变量时，Redis 集成测试会跳过，其他离线测试仍能运行。队列测试不会 FLUSH Redis 或删除非本次测试的数据。
