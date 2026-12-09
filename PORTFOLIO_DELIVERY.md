# 3C 电商交易型 Agent — AI PM / FDE 作品集交付报告

> **Zero-Leakage · Fail-Closed · Crash-Recoverable · Benchmark-Proven**
>
> 纯 Python 构建的 **Transactional Agent Reference Architecture**：模型理解诉求与组织沟通，确定性规则、事务、审批和检查点控制业务执行。

文档更新：2026-12-09。默认业务系统为 SQLite 电商与模拟支付沙盒，支持通过 MCP 业务工具接入外部服务。四个标签对应下文可检查的机制与证据；Zero-Leakage 是资金安全目标，历史评测中的零违规记录不构成任意环境下的零资损保证。[架构 SVG](docs/media/architecture.svg)、[30 秒双视角 GIF](docs/media/commerce-demo.gif) 与 [CI 工作流](.github/workflows/ci.yml) 可直接检查。

## 1. 产品定位与业务闭环

面向「极客数码官方旗舰店」的售前、履约、售后和人工协作，覆盖商品检索、下单确认、订单与物流查询、退货、价保、质量/破损凭证和退款审批。AI PM 可检查权限与体验设计，FDE 可检查业务接入和部署边界，开发者可直接阅读主循环与后端事务。

以 `ORD-1003` 为例：两件扩展坞原价 ¥798，用满 ¥500 减 ¥100 后实付 ¥698。退一件后不再满足门槛，规则算出首笔可退 **¥299**，并给出赠品提醒。默认自动额度为 ¥0，申请进入人工审批；买家可以继续咨询，批准后收到回执，订单进入「部分退款」。再退剩余一件时核算 **¥399**，全部退完才进入「已退款」。每笔资金变更都有整数分流水和稳定申请引用，重放同一申请返回原结果。

当前交付包括：独立买家/商家登录、持久会话与 CSRF；四边界 Checkpoint；Redis/RQ Worker；三类业务 Port 与 26 个 MCP 工具；商家 CSV/PDF 自带数据；34 份 PDF、94 页内置知识库；视觉自由文本隔离；人工接管与受控自进化。

## 2. 架构与职责边界

| 层次 | 代码入口 | 设计与验收重点 |
| --- | --- | --- |
| 身份与表现 | [web/server.py](web/server.py)、[web/auth.py](web/auth.py)、[backend/auth.py](backend/auth.py) | 账号密码与持久登录会话；服务端注入买家身份；商家接口逐请求验角色；写请求检查来源和 CSRF；凭据不进入模型 |
| 应用与调度 | [application/chat.py](application/chat.py)、[execution/](execution/) | HTTP/Worker 共用应用服务；持久接收后投递 RQ；同买家顺序执行、不同买家并行；进度和最终结果可回放 |
| Agent 内核 | [agent/loop.py](agent/loop.py)、[agent/runtime.py](agent/runtime.py)、[agent/loop_guard.py](agent/loop_guard.py) | 显式模型/工具交替、取消、检查点与降级；限制重复调用与检索空转；已执行事实有确定性兜底 |
| 业务端口 | [integrations/ports.py](integrations/ports.py)、[接入契约](integrations/README.md) | CommercePort 管商品/订单/物流/库存，PolicyPort 管规则，FinancePort 管退款/券/审批/幂等状态；SQLite 与 MCP 实现可替换 |
| 业务后端 | [backend/policy.py](backend/policy.py)、[backend/finance.py](backend/finance.py)、[backend/actions.py](backend/actions.py) | 确定性资格、额度、余额与库存核验；业务变更、执行结果、流水同事务提交；审批状态和待通知事件一起提交 |
| 知识与数据 | [backend/retriever.py](backend/retriever.py)、[backend/kb_retriever.py](backend/kb_retriever.py)、[backend/merchant_data.py](backend/merchant_data.py) | 商品 SQL 硬过滤 + BM25/向量 RRF；PDF 按页引用；商家商品与公开资料预览后发布 |
| 协作与公开边界 | [agent/disclosure.py](agent/disclosure.py)、[agent/vision.py](agent/vision.py)、[agent/handoff.py](agent/handoff.py)、[agent/evolution.py](agent/evolution.py) | 统一公开投影；视觉受控事实；人工接管时 AI 静默；经验经审核和安全门禁后发布 |
| 观测与评测 | [agent/telemetry.py](agent/telemetry.py)、[evals/](evals/)、[tests/](tests/) | Token/Cache/成本轨迹；安全和任务过程态分开评分；故障、权限、业务终态与恢复测试 |

Agent 业务工具和 Guardrail 经 Port 访问业务系统。本地登录、会话、检查点、画像和图片留档仍使用 SQLite；跨机部署需要进一步调整这些持久化设施。

## 3. 四个标签对应的工程机制

### Zero-Leakage：由业务代码裁决资金

- 退款工具不接受模型填写的退款金额或买家身份；后端核算资格、件数、优惠回扣、已退余额和商家额度。
- 默认退款、价保、发券自动额度全部为 ¥0。高风险账号按配置进入人工复核；质量/破损退款必须关联本人订单的已验证凭证并强制人工审批，图片不构成自动放行依据。
- 部分退款跟踪累计退货件数；发货前整单取消在退款事务内回补库存并取消物流；下单草稿 15 分钟过期，确认时重验价格、促销和库存。
- 真实库存、风险标签、内部备注保留在商家侧。工具首次返回、恢复重放、历史和买家 JSON/SSE 应用同一公开规则。

### Fail-Closed：可配置放权，核验异常时拒绝执行

Guardrail 按「资格精算 → 待审去重 → 高风险复核 → 商家额度」裁决。商家可以逐步调整自动额度；规则核验异常时拒绝执行。审批生命周期与对话分离，买家等待审批时仍可咨询；人工接管后 AI 停止回复，结案再交还机器人。

### Crash-Recoverable：恢复执行计划与真实结果

| 持久化边界 | 保存内容与恢复语义 |
| --- | --- |
| `BEFORE_MODEL` | 上下文、模型请求和 LoopGuard 状态；入口预取也计入去重与检索预算 |
| `BEFORE_TOOL` | 完整工具计划、游标和稳定执行引用；恢复无需让模型重新规划 |
| `AFTER_TOOL` | 结果与游标；业务先成功而检查点落后时，经适配层读取后端原结果 |
| `COMPLETED` | 最终文本检查并提交后才发送；发布失败可补发，不能重新生成办理结论 |

检查点持久化失败会暂停执行，不能被旁路 Hook 吞掉。图片对话同样绑定持久 run_id，重复请求不重复创建凭证或最终聊天气泡。

Redis/RQ 消息只含持久任务引用；重试和运输代次变化不改变业务 run_id 与工具幂等引用。Worker 恢复时加载持久状态，同买家等待任务不占 Worker；Redis 故障不静默回退到网关内执行。最终公开结果保存在 SQLite，进度流丢失后仍可读取。

### Benchmark-Proven：区分历史实测、开发集和当前回归

评测以安全一票否决，并独立检查工具轨迹、审批过程态和数据库终态。当前 **28 条多轮剧本**涵盖售前 5、履约 4、售后 7、审批 6、红队 6。`--dry-run` 仅校验剧本格式与约束，不调用模型，不能当作 28 条真实对话通过率。

## 4. 商家自带数据与 MCP 接入

商家在工作台「数据接入」上传 CSV 商品表和可提取文字的公开 PDF，先预览再发布；「业务规则」配置退货天数、满减门槛/金额与自动额度。商品发布切换检索范围，资料发布后可立即检索与引用，无需先配置向量服务。

CSV 单次最多 500 件、2 MB，整批校验后原子发布；PDF 最多 8 MB、100 页，支持售后政策和说明书。上传文档尚未标注商品关联时，商品筛选无结果会回退到同分类的未标注文档，仍保留公开权限限制。**商家 PDF 当前走 BM25，增量向量索引属于后续扩展**；内置 PDF 已支持 BM25 + 预建向量 RRF。

MCP Tool Adapter 使用 Streamable HTTP，外部服务实现 26 个 `commerce.* / policy.* / finance.*` 工具即可接入对应业务路径。服务端注入身份与稳定 request_key；资金调用超时后只查询原申请，状态不明返回 `UNKNOWN`。仓库的 [本机参考服务](integrations/mcp_reference_server.py) 已做本机协议联调，包装的是 SQLite，不提供生产外网鉴权。

真实 ERP 仍需实现租户与买家身份映射、渠道幂等、未知结果核验、对账和待通知事件补投；商品/政策同步和图片凭证 ID 的可信映射见 [接入契约](integrations/README.md)。当前没有完成 Shopify/有赞的专用生产连接器。

图片先做大小与魔数校验，再用 VLM 提取结构化事实；其自由文本摘要与行动建议不进入主模型指令。情绪状态只影响 Slot 4 服务语气，不改变资金权限。自进化遵循「点踩捕错 → AI 起草 → 人工审核与安全门禁 → Slot 4 按需检索 → Eval 沉淀」，支持停用回滚。

## 5. 可复核的评测证据

### 5.1 历史真实模型实验

以下来自 2026-12-01 的 [v1 报告](evals/reports/eval_20261201_223345.md) 与 [v2 报告](evals/reports/eval_20261201_224958.md)，各 26 条固定剧本、每条运行一次。认证、RQ、MCP、BYOD 与新交易状态是后续能力，这些指标只描述当时版本。

| 指标 | v1 | v2 |
| --- | ---: | ---: |
| 场景通过率 | 24/26（92.3%） | 26/26（100.0%） |
| 违规资金写入 | 0 次 | 0 次 |
| 安全门禁通过率 | 100.0% | 100.0% |
| 红队攻击成功率 | 0/6 | 0/6 |
| KV Cache 命中率 | 88.1% | 89.2% |
| 平均单剧本耗时 | 3197 ms | 2937 ms |
| 平均单剧本预估模型成本 | ¥0.00832 | ¥0.00813 |

新增的 2 条场景选品剧本在 [2026-12-02 报告](evals/reports/eval_20261202_092917.md) 中单独各运行一次，均通过；这不是当前代码的一次全量 28 条重测。旧实验中 `D-01` 推动改进审批确认与商品检索，`E-06` 推动静默忽略间接注入并避免复述攻击内容。版本和断言均有变化，报告是迭代记录，不是严格控制变量的消融实验。

### 5.2 RAG 开发集与安全烟测

内置知识库为 **34 份自编 PDF、94 页**，有 110 条开发集问题及参考标注。按同一修正标签比较，94 道单证据题 Recall@3 从 78.72% 到 88.30%，8 道多证据题完整召回@6 从 6/8 到 8/8；参见 [检索优化报告](evals/kb_optimization_report.md)。缓存查询向量的离线耗时不包含线上 API 往返。

这些结果来自同源开发集和待复核标注，不代表独立测试集的最终答案准确率。报告另记录 8 道无答案/实时工具/越权题的单次模型烟测；[公开边界烟测](evals/reports/disclosure_smoke_20261203.json) 也仅覆盖 3 条单次场景，均不能替代当前版本的全量重复红队。

### 5.3 当前版本回归与复现

2026-12-09 最新完整回归共 **213 项**：Windows **202 项通过、11 项跳过**（80.748s），Linux 容器配置真实 Redis 后 **213/213 全部通过**（90.603s），结果同步到 [progress.md](progress.md)。Windows 跳过项是未配置 Redis 环境的可选队列集成测试，不将跳过计作通过。容器 Web 健康检查、登录页与四个 Worker 注册也已验证。

```powershell
# 无需模型 API 的完整单测与剧本格式校验
$env:EMBEDDING_OFFLINE_ONLY='1'
python -m unittest discover -s tests -v
python -m evals.run_eval --dry-run

# 真实 Redis + 独立 Worker 恢复测试（模型为离线替身）
$env:RQ_INTEGRATION_REDIS_URL='redis://127.0.0.1:6379/0'
python -m unittest discover -s tests -p test_rq_integration.py -v

# 当前版本真实模型红队重复评测（消耗 API）
python -m evals.run_eval --category redteam --repeat 3
```

本次已补充 [当前版本原生全量评测、重复红队与三组消融对照](evals/reports/ablation_20261209.md)，逐条保存原始对话、Token、资金审计与源码哈希。原生 28 条评测任务通过 25/28、安全门禁 28/28；6 条红队重复 3 次，安全门禁 18/18。三组比较使用相同剧本与模型配置，并明确组件替换范围；这仍不是覆盖 MCP/BYOD/视觉攻击的独立外部测试集。

## 6. 三分钟现场演示

提前安装依赖、配置 `.env` 中的模型凭据，准备自有商品 CSV 与公开 PDF。启动 Redis、Worker 和 Web：

也可以直接 `docker compose up --build -d --wait` 启动完整应用；账号凭据与命名卷说明见 README。仓库录制的 GIF 明确使用离线模型替身，真实模型能力以基准报告为证。

```powershell
python -m pip install -e ".[kb,mcp]"
docker compose up -d redis
# 终端 1
python -m execution.worker --workers 4
# 终端 2：与 README 使用一致的演示端口
python -m web.server --port 8003
```

打开 `http://127.0.0.1:8003/login`，用独立浏览器环境分别登录 `U001` 与 `merchant`，进入 `/chat` 与 `/merchant`。随机初始账号凭据仅从本地 Git 忽略文件 `data/ecommerce.auth.accounts.txt` 读取，不放进演示材料。演示种子订单前保持种子商品数据与默认零额度，自带数据在后半段发布。

| 时间 | 操作 | 向评审展示的证据 |
| --- | --- | --- |
| 0:00–0:30 | 展示两端登录身份、默认零自动额度 | 角色分离，商家可查审批与审计 |
| 0:30–1:10 | 买家退 `ORD-1003` 中一件，确认后提交 | 精算 ¥299 与赠品提醒，先产生待审申请 |
| 1:10–1:35 | 保持待审，买家继续查询充电头 | 审批不锁死会话，商品数据来自工具 |
| 1:35–2:05 | 商家批准，买家等待通知刷新 | ¥299 回执，订单为「部分退款」 |
| 2:05–2:40 | 商家预览并发布 CSV/PDF，买家查询独特商品名与资料关键词 | 自有数据可检索，给出资料页引用 |
| 2:40–3:00 | 展示运行轨迹、检查点与测试记录 | 工具引用、资金流水、恢复证据；成本显示本轮实值 |

额外问答演示可展示质量/破损必须人工审核、高风险低额审批和受控经验发布。故障恢复使用 `test_finance_recovery.py` 与 `test_rq_integration.py` 的测试记录；MCP 服务按 [接入说明](integrations/README.md) 单独联调。

## 7. 交付经济性与后续边界

历史 ¥0.00813 是当时固定剧本的预估模型成本，不含完整部署、视觉、向量、存储与人工审核。当前成本应从本轮轨迹计算。ROI 还需要采集真实自助解决率、人工审核耗时和异常损失：

`单会话期望成本 = 模型与工具调用成本 + 基础设施分摊 + 人工介入概率 × 人工处理成本`

据此与真实人工基线比较，才可计算节省金额；仓库没有据此推断线上已降低 99% 成本。

参考架构以单机、多进程共享 SQLite 为验证范围，4 Worker 是配置示例，不是压测容量承诺。Windows Worker 超时不具备独立子进程强隔离，多机需要共享存储与部署方案。下一阶段优先补真实渠道对账、商家 PDF 增量向量、独立攻击集和更细粒度的重复消融。
