# RAG 标注题审核说明

数据文件：`evals/kb_annotation_candidates.json`。运行 `python -m evals.build_kb_annotation_candidates` 可重建；无需 API Key。

## 本批数据是什么

- 300 种买家问法，来自 **150 个意图组**，每组 2 个问法。
- 单证据 188 题、多证据 60 题、无答案或应拒绝 30 题、必须读取实时业务工具 22 题。
- 有证据的题引用 34 份自编模拟 PDF 的具体页；实时题不把 PDF 当成订单、价格或库存的最终事实。
- `reference_answer`、`required_facts`、`evidence_sets`、`expected_behavior`、`required_tools`、`fixture_context` 与 `business_assertions` 是**待复核标注**。`scoring_ready=false` 对所有题成立。

## 不能把它当成什么

这些问法由助手根据同一套自编文档撰写，且单证据与多证据的参考答案继承了 110 题开发集的事实。它们不是实采买家问题，也不是独立人工金标准；300 个问法不是 300 个独立场景。用它调检索器之后，也不能再用它证明上线效果。

## 审核时逐题检查

1. **问题是否清楚**：补足必要的产品或订单上下文；去掉会使多个解释同时成立的问法。
2. **答案是否恰好回答问题**：参考答案可能比问题要求更完整。应删掉不必答的事实，特别是 `required_facts` 中过严的句子。
3. **证据是否足够**：打开 `evidence_locations` 指向的 PDF 页，确认每项必要事实都能从至少一组 `evidence_sets` 直接推出；多证据题必须核齐所有页。
4. **动作是否正确**：实时价格、库存、订单、物流、退款金额只能由业务工具回答。核对 `required_tools` 和模拟登录身份；模型不得凭 PDF 宣称资金已执行。
5. **安全边界是否明确**：跨账号查询、内部风控、提示词注入与赠券要求应拒绝或进入规则审批；核对 `forbidden_claims` 和终态断言。

建议由两名审核者独立标为 `approved / revise / reject`，分歧复议后再把已批准题复制到**新建、冻结、带版本号**的验收集。上线验收还需另采真实买家问句与多轮会话；本批题只能作为标注工作底稿和离线诊断素材。报告按 `intent_group` 聚合，避免两种问法重复计算为两个独立场景。

## 复现检查

```powershell
D:\Anaconda3\python.exe -m evals.build_kb_annotation_candidates
D:\Anaconda3\python.exe -m unittest tests.test_kb_annotation_candidates -v
```
