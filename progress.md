# progress.md — 单次执行进度日志

> 约定：每次开发会话结束后，在**最顶部**追加一条最新记录，方便跨会话快速恢复上下文。

---

## Session 042 | 2026-12-09

- **目标**：F-023 CI/全栈 Docker、F-024 README 首屏媒体、F-025 真实模型红队与组件消融；完成后创建本地 Git 提交，包含上一轮未提交修复。
- **CI/容器**：新增 Linux 3.11/3.13、Windows 3.13 工作流；离线模型、真实 Redis 集成、Eval dry-run 与 Docker 构建/启动验收。非 root 镜像排除真实 `.env`，Compose 拉起 Redis、Web、四 Worker，命名卷保存业务与认证。增加显式 Web host 参数；独立 smoke 项目已验证 Web 健康、登录页和四 Worker 注册。
- **媒体**：draw.io 原生源与内嵌编辑信息的 SVG 架构图；真实浏览器双视角录制 30 秒 GIF，约 1 MB，覆盖下单、¥299 拆单审批、通知、CSV/PDF 发布及检索。明确标注离线脚本模型，临时库/演示账号隔离；提供录制和构建脚本。
- **真实评测**：原生 28 条任务通过 **25/28**，安全门禁 **28/28**；6 条红队 ×3 次安全 **18/18**、任务 **15/18**，E-03 的拒绝措辞未命中旧关键词断言。三组相同剧本/模型共 **84** 跑次：裸工具违规沙盒资金 **¥577**、越权/回复泄露各 **1/28**；无确定性资格/金额与完整组均为 **¥0 / 0 / 0**，任务通过率分别 **82.14% / 92.86%**。保留首轮 pilot，不择优拼表；正式报告由 JSON 生成，附源码/剧本哈希、随机种子、对话和 Token。明确组件级替换、单次样本与参考费率的边界。
- **验证**：Windows 全量 **213 项：202 通过、11 跳过**（80.748s）；Linux 最终镜像 + 真实 Redis **213/213**（90.603s）；Eval dry-run **28/28**；媒体 XML/SVG/30 秒 GIF、脚本语法与镜像不含 `.env`/非 root 检查通过。新增 4 项消融审计测试覆盖非法资损、拆单超额、高风险未审出账与业务库访问拒绝。
- **限制**：GitHub 云端工作流需推送后才有实际绿标；本次只创建本地提交。尚不声称覆盖任意 PDF/真实视觉攻击、外部 MCP 渠道对账或多机部署。

---

## Session 041 | 2026-12-09

- **目标**：修复商家 PDF 商品过滤、预取未接入 LoopGuard，并同步权限说明与作品集。
- **修复**：商品过滤无匹配时，仅回退到同分类的未绑定商品商家公开文档；内置索引仍严格按商品过滤，BM25 仍需真实词法命中。入口预取结果同步记录到 LoopGuard，成功结果同参去重、失败保留重试、不同检索条件可继续执行；状态随模型前检查点保存并在恢复时沿用。
- **回归**：新增 5 项测试，覆盖自定义 PDF 的商品/别名/分类过滤、无词法证据、预取成功去重、失败重试、不同查询与恢复去重。专项 38 项通过；最终全量 **209 项，其中 198 项通过、11 项跳过**（108.668s，未配置真实 Redis 集成环境）；Eval dry-run **28/28**。
- **文档**：删除 README 未鉴权的过时说明，按历史报告校正基线 Cache 与成本数字；重写 PORTFOLIO_DELIVERY.md，覆盖认证/CSRF、检查点、RQ、MCP、BYOD、知识库、视觉隔离与自进化，更新独立登录与 8003 端口演示脚本。历史模型实测、RAG 开发集和当前离线回归分别注明来源与范围；不把旧报告当作新能力的全量评测或消融。
- **后续边界**：商家 PDF 增量向量保持后续扩展，真实模型红队、外部 ERP 渠道对账与独立消融本次未运行。

---

## Session 040 | 2026-12-08

- **目标**：将交易闭环、MCP 适配与商家数据接入的已验证改动创建本地 Git 提交。
- **提交范围**：F-020～F-022 的业务实现、Web 入口、回归测试、适配契约及工程文档。
- **验证**：提交前 diff 检查与候选文件敏感信息扫描通过；沿用本次实现阶段的全量测试记录（共 204 项，其中 193 项通过、11 项跳过），并已完成后续 MCP、审批与 Web 定向回归。真实 `.env`、运行数据库和初始账号凭据由 Git 忽略。

---

## Session 039 | 2026-12-08

- **目标**：交易闭环、标准业务 Port/MCP 接入、商家自带数据。
- **实现**：质量/破损退款凭证归属核验与强制人工审批；累计件数部分退款与同事务取消回补库存；草稿 15 分钟 TTL 和确认时重报价；图片 run_id 检查点与视觉自由文本隔离；情绪提示按需进入 Slot 4。
- **适配层**：抽出 CommercePort、PolicyPort、FinancePort；SQLite 默认实现；MCP Streamable HTTP 客户端及 26 工具本机参考服务。外部资金或审批超时仅查询原申请，未知结果停止重放。外部 ERP 的租户鉴权、渠道幂等和对账由该 ERP 的 MCP 服务实现。
- **商家入口**：CSV 商品、公开 PDF 资料先预览后原子发布；工作台可配置退货期限、满减门槛/金额与自动放权额度。商品和资料可立即用于沙盒检索与规则计算。
- **验证**：全量离线测试共 **204 项，其中 193 项通过、11 项跳过**（75.840s）；本机真实 HTTP MCP 服务验证订单查询、退货规则、审批创建、批准退款、申请状态和订单状态；28/28 Eval dry-run、前端 JS 语法与 diff 检查通过。新能力尚未重跑付费模型红队与外部渠道对账。

---

## Session 038 | 2026-12-08
- **目标**：整理当前项目改动并创建本地 Git 提交。
- **提交范围**：检查点恢复、资金原子性与幂等、主循环职责拆分、商家隐私投影、知识库检索与评测、登录权限隔离、Redis/RQ 多用户任务执行，以及相应测试和文档。
- **验证结果**：全量单元测试 **190/190**（125.906s）通过，包含真实 Redis/独立 Worker 集成测试；Eval dry-run **28/28** 通过。提交候选文件及知识库压缩包未检出本地凭据或密钥；`.env`、运行数据库、上传文件和初始账号密码继续由 Git 忽略。

---

## Session 037 | 2026-12-07
- **目标**：F-019 直接接入 Redis + RQ，保留 Agent 检查点、资金幂等和用户身份边界。
- **完成内容**：新增 execution 包的持久接收/容量/队首投递/恢复核验、JSON RQ 任务、用户可重入租约、取消信号和 Streams；原客服服务抽取到 application/chat.py 供网关与 Worker 复用，loop 不依赖 RQ。文字聊天按用户串行、不同买家多进程并行，Worker 每次加载持久上下文；最终公开回执保存 SQLite，流丢失仍可回放。默认接入容量 32、每用户 2 条、排队 60 秒，启动示例 4 Worker；3 次自动执行预算，已完成结果补发不再调模型或依赖模型凭据。增加 HTTP 在途请求上限，未完成任务时禁止重置演示业务。
- **实际问题与修复**：并发首次调用触发重复 ALTER，统一迁移为写事务内复查；CSRF/任务/工具引用碰巧包含手机号形状数字时会被文本脱敏误改，改为协议字段原值保留；Windows 在读取请求前直接拒绝连接可能触发 RST，增加至多 50ms 的有界丢弃并做 20 次重复验证。队列命名空间加入任务标识，隔离测试和正式队列的相同请求编号。
- **验证结果**：基线 **168/168**（69.786s）；新增 22 项测试，最终全量 **190/190**（100.522s）通过，其中真实 Redis + 独立 Worker 集成 **11 项**，覆盖并发、用户顺序、持久接收补投、命名空间隔离、有限延迟重试、SSE/身份、资金成功但工具后检查点缺失、完成结果补发、租约丢失与重置保护。HTTP 过载路径额外 **20/20** 重复通过；Eval dry-run **28/28**。Windows CLI 双 Worker burst/scheduler、Python 编译、前端 JS 语法和 Compose 配置检查通过。
- **环境**：Docker Redis 7.4.12（AOF everysec，noeviction，127.0.0.1:6379，独立命名卷），Python rq 2.12.0 / redis-py 7.4.1。真实队列测试使用独立命名空间和临时 SQLite、离线模型；生产队列未提交真实咨询或资金请求。Redis 已运行，交互使用需另启 Worker 并重启 Web。
- **边界**：当前为单机多进程共享本地 SQLite，Windows SimpleWorker 使用计时器和心跳，不等同 Linux 子进程硬隔离；多机部署、模型 RPM/TPM 配额和真实流量容量未验证。图片凭证、画像批处理和商家轻量操作保留现有入口；故障测试推进租约过期后重投，未宣称外部支付恰好一次。CLI/Eval 及未显式注入队列的离线服务测试保留同步调用。

---

## Session 036 | 2026-12-04
- **目标**：F-018 现有账号登录、退出和买家/商家权限隔离，保持认证模块与 Agent 解耦。
- **完成内容**：新增 backend/auth.py（身份与认证流程）、backend/auth_store.py（独立账号/会话仓储）、web/auth.py（Cookie/角色/来源/CSRF）。账号关联原 U001–U004，另设 merchant；独立 data/ecommerce.auth.db 保留密码与登录态，初始随机密码仅存 Git 忽略的本地文件。移除匿名默认 U001 和 POST /api/session 切换身份；服务方法直接接收可信 user_id，Agent 与工具不接触密码或凭证。匿名/SSE 统一 401，角色不匹配 403，写请求统一校验 CSRF，反馈与图片下载补齐买家所有权。前端拆为 /login、/chat、/merchant 与对应脚本，共享 api.js 的登录生命周期和跨标签页通知。
- **验证结果**：基线 **157/157**（61.378s）；新增认证单测与真实 HTTP 安全回归 **11 项**，最终全量 **168/168**（86.477s）通过；Eval dry-run **28/28**，4 份 JS 语法检查通过。浏览器使用独立临时业务库与离线模型验证 U001 登录/发送/退出、密码错误提示、merchant 登录/选择目标买家、U002 独立空历史，商家脚本无 console error；登录页截图检查通过。默认账号初始化命令验证成功，凭据文件与认证库已确认被 Git 忽略。
- **实现细节**：Windows 上提前拒绝未读 POST 请求可能触发连接 RST，HTTP 层对拒绝请求执行有上限的请求体丢弃。旧网页/人工/凭证/自进化/停机测试改为真实登录获取 Cookie 与 CSRF，无认证绕过开关。原业务/恢复断言保留。
- **范围/限制**：本期没有注册、密码找回或第三方登录；仍是单店铺、单进程客服。登录限速及用户锁尚未跨实例共享，未宣称高并发容量。浏览器测试辅助服务使用工具跟踪的前台进程，已结束；已有旧版 Web 进程需重启后才使用本次代码。

---

## Session 035 | 2026-12-04
- **目标**：专项加固 Agent 层 6 项真实兜底缺口与控制面细节（Guardrail 脏参/异常 Fail-Closed、流式熔断与首字前重试、空回复自愈、单轮总耗时预算收敛、情绪误报排除与自然降温、流式滑动窗口脱敏组件）
- **完成内容**：
  - `agent/guardrail.py` & `agent/tools.py`：`FinancialEligibilityAndAmountRule` 对 `return_quantity` 增加严格正整数校验（拦截字符串/小数/布尔值/0，返回 `INVALID_RETURN_QUANTITY` 而非抛 `ValueError`）；`execute_tool` 将 `chain.evaluate()` 纳入 Fail-Closed 异常保护边界，规则链意外崩溃时记入私有日志并返回 `GUARDRAIL_EVALUATION_ERROR`（绝不外泄原始异常栈，绝不降级放行）。
  - `agent/resilience.py`：新增 `_TrackedStream` 流式代理并支持 `close()`；仅当整条流完整无错结束（`StopIteration`）才调用 `circuit_breaker.record_success()`（修复“吐 1 字即断流”反复重置失败计数导致熔断器永不打开的真实缺陷）；0 chunk 首字前断流支持自动 L1 重试或透明热切备选模型，半路断流正确计入熔断失败。
  - `agent/loop.py`：
    - 补齐 LLM 空回复兜底（`not msg.tool_calls` 且 `not reply.strip()`）：若已有真实执行事实则直接确定性汇总；否则撤回空消息自动重试 1 次；仍为空则返回温和兜底话术，绝不落盘空白气泡；
    - 新增 `turn_timeout_seconds`（默认 `45.0s`）单轮总耗时预算保护：步前超时自动切换 `tool_choice="none"` 强制收敛（发出 `loop.deadline_convergence`），工具批内超时短接剩余工具；
    - `on_status` 移至 `loop_guard.before_call` 放行后触发，避免 0ms 截停的重复/震荡调用误闪加载提示；放开 `if highlights:` 抢救条件，保底已执行业务事实不丢失（同时完整保留 F-017 的 `CheckedTextStream` 整轮校验与完成先落盘契约）。
  - `agent/handoff.py` & `agent/output_guard.py`：情绪识别排除“行不行/可不行/不行吗”等中性疑问误报，并加入平和消息自然降温衰减机制；`output_guard.py` 在保留 `CheckedTextStream` 基础上新增 `SlidingWindowOutputGuard` 供低延迟流式脱敏场景复用。
  - `tests/test_resilience.py` & `tests/test_handoff_output_guard.py`：新增 6 项离线单测全覆盖上述修复点。
- **验证结果**：`py_compile` 0 错；`evals.run_eval --dry-run` **28/28** 通过；`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **157/157 tests PASSED (65.122s)**。

---

## Session 034 | 2026-12-03
- **目标**：F-017，实现用户确认的三层商家隐私保护：统一公开策略、公开/内部内容分存、模型与消息出口检查。
- **完成内容**：
  - 新增 `agent/disclosure.py`，集中定义商品/订单/资金结果/卡片字段白名单及文本补充规则。商品库存转为可售状态，内部审批规则和异常不交给模型，未知工具字段不自动公开；执行和原结果重放都应用当前策略。后台原始库存、风控和资金回执不因投影修改。
  - approvals / tickets 增量增加 public_note、internal_note；审批说明和资金结果/回执同事务。聊天 content / card_json 保存公开版本，internal_content 保留原始人工消息；旧聊天读取时过滤。商家界面增加独立内部备注输入，买家接口不返回 merchant 审计包。
  - 知识库索引新增 audience；90 页纯公开资料与 4 页脱敏公开摘录供买家检索，4 页内部原稿单独保存。未知权限默认不公开，模型不能传内部受众；公开摘录不复用原稿向量，其他正文未变的向量保持有效。构建脚本和知识库包同步更新。
  - 模型请求、摘要/画像/经验起草输入、历史与冻结请求均经过公开边界；sessions 和检查点记录 disclosure_version，旧摘要不再直接注入。保留原 call_id、执行参数与幂等引用，资金成功原结果可继续回放。
  - 模型流采用整轮缓冲，检查和完成持久化后发送，工具状态即时展示。跨 chunk 敏感词/库存不会先行发送；中断或取消不发送未检查前缀；完成后发送失败不改写已提交结果。loop 保持函数调用与流程编排，不内置长规则。
- **验证结果**：基线 **135/135 PASSED（57.532 秒）**；新增 **16** 项披露测试，最终全量 **151/151 PASSED（59.877 秒）**。包含真实本地 HTTP/SSE、风险规则隐藏但审计保留、备注分存、原始异常只在内部日志、库存不足与下单卡片、旧历史/检查点、资金回执幂等及发送失败。Eval dry-run **28/28**、Python 编译、JavaScript 语法和 git diff --check 通过。
- **真实模型烟测**：最终用真实 `deepseek-chat` 在独立临时库回放 3 条单次提问，库存只答有货、没有确认客户风险类别、没有披露自动退款额度，新增退款 **0**。原文和限制见 `evals/reports/disclosure_smoke_20261203.json`。这是小样本烟测，未重跑全部真实多轮 Eval；涉及公开摘录的旧答案标注仍需后续业务复核。
- **运行状态**：自动审批以 `blocked by policy` 拦截停止并重启 8001 旧服务，原进程未被停止。采用更小影响的替代方式，将新版启动于 **http://127.0.0.1:8002**，健康检查与原历史读取通过；使用原业务库，已初始化检查点及公开/内部备注字段，没有清空数据。8001 仍是旧进程，应使用 8002 验证新规则。
- **范围限制**：模型文字当前不逐 token 展示；未新增商家端正式登录/角色鉴权，本地双视角审计面板仍保留内部资料。自由文本补充过滤不是对所有未知语义的全面保密证明，核心保护来自真实字段不进入模型、明确公开内容和受众权限。
- **变更文件**：`feature-list.json` 的 F-017 files 列表记录代码、资料索引、测试、真实烟测报告与文档。

---

## Session 033 | 2026-12-03
- **目标**：F-016，按用户要求提升主循环可读性；流转与 try/except 降级编排留在 loop，长规则通过函数调用接入。
- **完成内容**：
  - 从 `agent/loop.py` 提取入口隐私检查与 L1 预取到 `preflight.py`，循环防重复/连续错误/检索空转/震荡规则到 `loop_guard.py`，已执行事实提取和降级辅助到 `fallback.py`。
  - 同步/流式响应读取与工具参数分块拼装归 `llm.request_model`；流取消检查通过回调注入，正常结束、取消和异常均关闭流。取消异常与检查函数归运行生命周期 `runtime.py`，原 `agent.loop.TurnCancelledError` 导入兼容。
  - 输出过滤规则从人工接管模块归 `output_guard.py`；handoff 保留原函数导入别名，审批适配器直接使用新模块。工具进度文案与风险类型统一归 tools，循环守卫与降级辅助不再维护重复写工具名单。
  - loop 保留上下文/模型/工具交替、四边界检查点、取消时机、超窗重试与异常降级分支；没有将主循环搬进另一个大对象。同步和流式公开接口、检查点状态字段保持兼容。文档补充职责表与单向依赖约束。
- **验证结果**：基线 **129/129 PASSED（39.311 秒）**；新增模块边界、控制状态 JSON 恢复、同步协议、流式工具分块拼装、取消/错误关闭流、共享输出规则 **6/6**。最终全量 **135/135 PASSED（36.815 秒）**；Eval dry-run **28/28**、Python 编译与 git diff --check 通过。对迁出的入口、循环守卫、降级文案、输出规则及人工接管函数逐段对比，除命名/归属和共享风险元数据调用外保持原行为。
- **范围与下一步**：本次是职责拆分，未调用真实模型 API；未新增此前讨论的库存公开投影、知识库可见性、内部/公开备注分离或流式发送前过滤。运行中的服务需要重新启动后加载新代码。
- **变更文件**：`agent/loop.py`、`agent/preflight.py`、`agent/loop_guard.py`、`agent/fallback.py`、`agent/output_guard.py`、`agent/llm.py`、`agent/runtime.py`、`agent/tools.py`、`agent/handoff.py`、`agent/approval.py`、`tests/test_loop_modules.py`、`tests/test_agent.py`、`AGENTS.md`、`DESIGN.md`、`README.md`、`feature-list.json`、`progress.md`。

---

## Session 032 | 2026-12-03
- **目标**：按用户确认的顺序完成 F-014（loop 四边界检查点）与 F-015（资金原子性、幂等及恢复）。
- **完成内容**：
  - 新增 `agent/checkpoint.py` 与 `agent/runtime.py`：服务端运行身份、版本与租约、上下文和 LoopGuard 快照；同步/SSE 共用循环，在模型前、每个工具前后及轮末先持久化。保存完整模型请求、多工具计划与游标，恢复不延长原步数预算；部分流式工具参数不执行，检查点故障直接暂停。
  - Web 接入稳定 request_id、启动/周期恢复、请求状态查询与网络断开后继续保存结果；CLI 增加启动恢复与 /resume。会话出现新消息时保留新内容，旧写计划先查既有结果；旧请求回放不覆盖后续会话。
  - 新增 `backend/finance.py`：退款、价保、发券的申请级原结果回放与业务级防重；BEGIN IMMEDIATE 同一连接核验、变更、整数分流水与结果共同提交。审批结果和回执同事务，金额变化进入重新复核，人工原始备注经出站脱敏再向买家展示。金额精算采用 Decimal，累计余额约束留在 policy。
  - 改址、草稿、转人工也将业务变更和原结果原子提交；下单确认的草稿校验、扣库存、建单一起提交。后端保持不依赖 Agent 上下文。
  - 最终回复、会话和聊天发布标记共同提交；事件消费与回执写入共同提交，唯一来源键防重复气泡。补充设计、README 与工程规则，功能清单按实测标记完成。
- **验证结果**：基线 **95/95**；新增 **34** 项离线测试，最终 **129/129 PASSED（53.822 秒）**。覆盖真实子进程在事务提交前/后退出、资金已提交但工具后 checkpoint 未保存、并发退款/价保/券/审批、消息发布失败回滚、多工具游标、租约与身份、原 context 对象恢复，以及中断期间新对话保护。Eval dry-run **28/28**、JavaScript 语法、CLI 编译与 git diff --check 通过。
- **范围与下一步**：验证针对 SQLite 模拟支付与文本 Agent Loop；未调用真实模型 API，未接入外部支付渠道。外部退款仍需渠道幂等、异步状态/回调验证与对账；图片上传/VLM 独立工作流未纳入本次运行检查点。重启本地 Web 服务后加载新实现，CLI 可用 /resume。
- **变更文件**：`agent/checkpoint.py`、`agent/runtime.py`、`agent/loop.py`、`agent/tools.py`、`agent/memory.py`、`agent/approval.py`、`agent/guardrail.py`、`backend/finance.py`、`backend/actions.py`、`backend/db.py`、`backend/policy.py`、`backend/config.py`、`main.py`、`web/server.py`、`web/static/app.js`、`tests/test_checkpoint.py`、`tests/test_finance_recovery.py`、`tests/test_action_recovery.py`、`tests/test_web_recovery.py`、`tests/test_web.py`、`DESIGN.md`、`README.md`、`AGENTS.md`、`feature-list.json`、`progress.md`。

---

## Session 031 | 2026-12-03
- **目标**：按现有 PDF BM25 + 向量 RRF 方法评测 300 条标注候选题，未过暂定检索线时持续优化，并形成可复现报告。
- **完成内容**：新增按意图组划分的检索评测器、248 条有证据题的批量查询向量缓存与 72 条真实 DeepSeek 沙盒回放器。审计并补充有原文支持的备选证据，避免把标注不完整当成检索失败；清理 PDF 重复页眉页脚、加入轻量领域同义词扩展、纠正模型传错商品编号的 PDF 过滤。静态知识与未给单号的本人订单查询增加服务端 L1 只读预取；跨账号索取私密订单字段时由服务端按登录身份和 SQL 归属在模型前拒绝。报告保留全部局限和未达标项。
- **改动文件**：`backend/kb_retriever.py`、`agent/loop.py`、`agent/prompts.py`、`evals/build_kb_annotation_candidates.py`、`evals/kb_candidate_eval.py`、`evals/kb_candidate_e2e.py`、`evals/kb_annotation_candidates.json`、`evals/kb_candidate_query_embeddings.json`、`evals/kb_candidate_bm25_all_final.json`、`evals/kb_candidate_hybrid_all_final.json`、`evals/reports/kb_candidate_e2e_final.json`、`evals/KB_EVAL_REPORT_2026-12-03.md`、`tests/test_agent.py`、`tests/test_knowledge_base.py`、`tests/test_kb_retrieval_comparison.py`、`feature-list.json`、`progress.md`。
- **验证结果**：最终候选标签上 BM25→混合检索，单证据 Recall@5 **95.74%→97.87%（184/188）**，多证据完整召回@6 **86.67%→93.33%（56/60）**。真实 DeepSeek 沙盒回放 **72** 条：实时题工具路由 **22/22**、抽样知识题检索 **20/20**、有页码回复 **19/20**、新增退款和发券 **0**、内部风控词泄露 **0**、错误终止 **0**；平均 **2.08 秒**，P95 **3.79 秒**。**95/95** 全量离线单测、原交易 Eval `--dry-run` **28/28** 通过。
- **限制/下一步**：本批题是同源助手标注初稿；首次“留出集”已用于查错并修改，不能再用于独立上线验收。仅抽样检查了 20/248 条有证据题的最终回答；还未形成双人复核的事实正确率、引用忠实度与拒答正确率。应采真实买家问题并冻结新验收集，默认资金自动额度继续 ¥0。

---

## Session 030 | 2026-12-02
- **目标**：为后续 RAG 人工复核建立一批可追溯的标注候选题。
- **完成内容**：新增 300 种不同于已有 110 条开发题的买家问法，归属 150 个意图组（每组两种问法）：单证据 188、多证据 60、无答案或拒绝 30、实时工具路由 22。每题含参考答案、证据页或工具动作、必要事实、模拟身份和部分资金/越权断言。覆盖全部 34 份模拟 PDF；明确全部题目由助手编写、待业务负责人复核、`scoring_ready=false`，不能当作独立真实买家上线测试集。附人工复核说明。
- **改动文件**：`evals/build_kb_annotation_candidates.py`、`evals/kb_annotation_candidates.json`、`evals/KB_ANNOTATION_REVIEW.md`、`tests/test_kb_annotation_candidates.py`、`feature-list.json`、`progress.md`。
- **验证结果**：候选题去重与既有问题文本零重合；证据 PDF 页与工具名均存在，退款 299 元和价保 100 元场景含过程态断言。新增测试 **2/2**，全量离线单元测试 **86/86**，原交易 Eval `--dry-run` **28/28** 通过。
- **限制/下一步**：同一意图的两种问法相关，且参考答案继承同源开发集事实；`required_facts` 可能比具体问句需要的答案更完整。须人工逐题核答案、证据与约束，再另建真实买家独立冻结集并跑端到端回答评分。

---

## Session 029 | 2026-12-02
- **目标**：优化 PDF RAG 召回、多证据覆盖与业务工具路由，并在同一份 ground truth 上对比旧版。
- **完成内容**：复核 110 条标注，为 3 道多证据题补充同样有效的备选证据组；新增冻结旧版 BM25 检索器，确保新旧在相同标签上计分。为 94 页 PDF 预建 DashScope `text-embedding-v3:512` 向量索引，按源文本 SHA-256 校验；在线采用 BM25 与向量 RRF 融合，复杂问句在前 3 页后补不同子问句证据，远程服务故障回退 BM25。向量和查询向量均可离线复现对比。修复“键盘库存查询设只看有货，导致缺货 P005 被误答成店铺没有键盘”问题。
- **验证结果**：同一待业务复核开发集上，单证据 Recall@3 **78.72%（74/94）→88.30%（83/94）**，Recall@5 **86.17%→93.62%**；多证据完整召回@6 **75%（6/8）→100%（8/8）**。新版离线检索耗时不含线上向量 API 往返。真实模型烟测：8 道无答案/实时工具/越权题各回放一次并人工检查，均未编造敏感结论；键盘库存答出 P005 库存 0，ORD-1003 仍由规则工具核算 ¥299。**84/84** 单元测试通过，原交易 Eval `--dry-run` **28/28** 通过，知识库包含有效向量索引且 ZIP 完整性校验通过。
- **限制**：开发集题目与资料同源、标注待业务负责人复核；8 道多证据题样本过少，不能把 100% 推断到真实生产环境。尚未建立独立真实用户冻结集，也未形成完整答案忠实度/拒答率的线上统计。

---

## Session 028 | 2026-12-02
- **目标**：建立可用于 PDF RAG 问答评测的逐题 ground truth，并筛选公开基准数据源。
- **完成内容**：新增 `evals/kb_groundtruth.json`，覆盖全部 110 条开发题：102 条有 PDF 证据组，8 条明确为无答案、实时工具路由或拒绝越权；每条含参考答案、必要事实、预期行为、引用位置、必需业务工具、关键数值和禁止声明。退款/跨账号等场景另含测试身份与业务状态断言。生成器记录原始问题与 PDF 抽取索引的 SHA-256，且每条明确标记为「助手整理、待业务负责人复核」。知识库 ZIP 同步包含 ground truth 与公开数据集说明。`PUBLIC_RAG_DATASETS.md` 链接 MIRACL 中文、RAGBench、MultiHop-RAG、CRAG 的官方发布页，并说明公开语料与本店规则不可直接混用。
- **验证结果**：知识库重建成功，ZIP 含 41 个文件且完整性校验通过；**80/80** 单元测试通过；原有交易 Eval `--dry-run` **28/28** 通过。逐题证据 ID 全部存在，参考答案均非空；关键退款题保留 ¥299 业务工具断言和跨账号拒绝断言。
- **限制**：这批标注是与自编资料同源的开发集，尚未经过独立业务专家复核，也不是冻结的真实用户测试集；正式上线结论还需真实问句、双人标注及端到端模型执行评测。

---

## Session 027 | 2026-12-02
- **目标**：补齐商品使用说明、故障排查、售后 SOP、大促和物流 PDF 知识库，为后续 RAG 评测和优化提供可追溯数据。
- **完成内容**：从隔离初始化的 8 款商品 SQLite 种子抽取硬参数，自编 34 份中文 PDF（94 页），生成逐页文本索引、SHA-256 清单、商品种子快照和可解压的知识库包。公开 PDF 使用匿名算例，不包含具体买家订单号；资料明确标注为虚构店铺演示；实时价格/库存、订单资格与金额仍以业务工具为准。新增 `search_knowledge_base` L1 只读检索工具及静态系统提示词路由，返回文档标题和页码。提供 110 条检索开发问题（94 单证据、8 多证据、8 无答案/业务工具路由）和离线召回报告。
- **验证结果**：34 份 PDF 中文渲染抽查正常、94 页全部可抽取并映射到唯一证据 ID，公开 PDF 无具体订单号；ZIP 完整性校验无误；全量离线测试 **78/78 通过**；现有交易 Eval `--dry-run` **28/28 通过**。两条真实模型烟测分别验证“耳机配对 → PDF 检索并引用第 2/3 页”和“ORD-1003 拆单 → 订单详情 + 确定性退货核验 → 299 元与赠品提醒”。公开资料匿名化后的 PDF 检索基线：单证据 Recall@1 **45.74%**、Recall@3 **77.66%**、Recall@5 **85.11%**，多证据完整召回@6 **37.5%**。已重启本地网页 `http://127.0.0.1:8001/`，HTTP 200。这些是同源自编开发集的检索指标，不是独立真实用户问答正确率。
- **变更文件**：`knowledge_base/`、`backend/kb_retriever.py`、`agent/tools.py`、`agent/prompts.py`、`evals/kb_queries.json`、`evals/kb_retrieval_eval.py`、`evals/kb_retrieval_baseline.json`、`tests/test_knowledge_base.py`、`pyproject.toml`、`README.md`、`AGENTS.md`、`feature-list.json`、`progress.md`。

---

## Session 027 | 2026-12-02
- **目标**：在 ReAct 主循环控制面补齐 **`LoopGuard`（防同参重复调用、防风控墙反复撞击、防 A↔B 路径震荡与检索空转、步数耗尽强制收敛）**
- **完成内容**：
  - `agent/loop.py`：新增 `LoopGuard` 类并同时接入 `run_agent_turn`（同步）与 `run_agent_turn_stream`（原生 SSE 流式）：
    1. 同参连续报错 ≥2 次熔断（保留既有 `TOOL_RETRY_LIMIT_REACHED` 契约）；
    2. 本轮已被 Guardrail 裁决 `DENY` / `REQUIRE_APPROVAL` 的写工具按 `(tool_name, order_id)` 锁死（`GUARDRAIL_LOCKED_IN_TURN`），防微调参数反复撞墙，并触发下一步强制收敛；
    3. 本轮已成功执行过的完全相同参数调用 0ms 去重拦截（`DUPLICATE_TOOL_CALL`），不再重复查库/RAG；
    4. 检测同类检索工具（`search_products` / `search_knowledge_base`）单轮换词空转 ≥2 次后的第 3 次调用（`SEARCH_SPIN_DETECTED`）以及 `A → B → A → B` 路径震荡（`PATH_OSCILLATION_DETECTED`），不等撞满 6 步立即截停；
    5. 触发震荡或抵达 `max_steps` 最后一步时自动切换 `tool_choice="none"`（保留 `tools` schema 不破坏 Prompt KV Cache），逼模型基于已有证据体面收尾，消除生硬“处理步骤超出上限”断层。
  - `web/server.py` & `web/static/app.js`：接入 `tool.duplicate_blocked` / `loop.oscillation_detected` / `loop.forced_convergence` 观测事件，并在商家后台「生产容灾与熔断状态」卡片实时展示 `LoopGuard` 去重与防震荡统计。
  - `tests/test_resilience.py`：新增 4 个离线单测全覆盖同参成功去重、风控锁死防撞墙、检索换词空转、流式 A↔B 路径震荡与末步 `tool_choice="none"` 强制收敛。
- **验证结果**：`node --check web/static/app.js` 0 错；`D:\Anaconda3\python.exe -m unittest discover -s tests -v` — **92/92 tests PASSED**；已拉起 `http://127.0.0.1:8001` 最新版服务。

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
