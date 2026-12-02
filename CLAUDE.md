# CLAUDE.md — 仓库代理指令维护手册

本文件定义任何编码代理（AI Agent）在本仓库中协作开发时必须遵守的完整操作协议。

---

## 一、会话启动协议（每次开工前必做）
在修改任何代码之前，必须按以下顺序完成上下文对齐：
1. 阅读 `AGENTS.md` 与 `DESIGN.md`，确认全局四层架构、核心接口契约与 6 条工程红线。
2. 阅读 `progress.md` 最新一条记录，了解上次会话完成了什么、当前停在哪个位置。
3. 阅读 `feature-list.json`，检查目标 Feature 的 `depends_on` 是否已全部 `passes: true`。
4. 运行启动自检脚本（或在 PowerShell 直接跑基线测试）确认当前代码库健康：
   ```bash
   bash init.sh
   ```
   ```powershell
   D:\Anaconda3\python.exe -m unittest discover -s tests -v
   ```

---

## 二、开发与协作规则
1. **用户主导，单步推进**
   - 每一步做什么由项目负责人（用户）明确指定；未经用户指示，不得擅自跨 Feature 批量实现后续里程碑。
   - 若发现当前步骤存在架构歧义或多种设计取舍，先简要给出方案对比并征询确认，再动代码。
2. **最小化与高可读变更**
   - 本项目定位为“纯手搓学习 + 作品集”，代码必须保持清晰、直观、注释讲清设计意图（尤其是 AI PM / FDE 关注的风控、状态、成本考量）。
   - 不引入重型 Agent 框架（如 LangChain / LangGraph / CrewAI 等），保持依赖极简（`openai` + `python-dotenv` + 标准库；M4 WebUI 时再按需评估轻量前端库）。
3. **严格的业务与安全边界**
   - 修改 `sandbox/policy.py` 或新增写操作工具时，必须同步编写正反两面测试（正常路径 + 越权/超额/非法状态/注入拦截路径）。
   - 严禁在回复模板或日志脱敏输出中向买家暴露内部风控标签（如 `is_high_risk` / “羊毛党”）。
   - 严禁将真实 `.env`、API Key 写入代码、测试或文档。

---

## 三、功能验收与文档维护规则
1. **禁止篡改验收标准**：在实现过程中，不得为了“让测试通过”而私自删除或放宽 `feature-list.json` 中的 `acceptance_criteria`。如需调整需求，必须经用户同意后显式更新。
2. **每次任务结束后的收尾三步**：
   - **验证**：运行全部单元测试（及新增的 Eval/集成脚本），记录真实通过数与耗时。
   - **更新 `feature-list.json`**：仅当某 Feature 所有验收条件均满足时，将其 `status` 改为 `"done"`、`passes` 改为 `true`，并补充实际涉及的 `files` 列表。
   - **更新 `progress.md`**：在文件顶部新增一条结构化会话记录（日期、目标 Feature、完成内容、改动文件、测试结果、遗留项/下一步建议）。

---

## 四、环境与工具约定
- **操作系统**：Windows（PowerShell）
- **Python 解释器**：优先使用 `D:\Anaconda3\python.exe`（Python 3.13，已安装 `openai` 与 `python-dotenv`）或 `uv run`（Python 3.12）。
- **默认模型协议**：OpenAI 兼容接口（默认 DeepSeek `https://api.deepseek.com` / `deepseek-chat`），通过 `.env` 配置 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`。
