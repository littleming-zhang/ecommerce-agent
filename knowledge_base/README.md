# PDF 知识库与商品数据

本目录是**自行编写的虚构店铺演示资料**。公开 PDF 中的金额示例均为匿名算例，不含具体买家订单号。商品硬参数来自隔离初始化的 SQLite 种子，不读取或重置运行中的业务库；商品实时价格、库存、订单状态、售后资格和退款金额必须查询业务系统。

| 分类 | PDF 数 | 页数 | 内容 |
| --- | ---: | ---: | --- |
| 商品使用说明 | 8 | 24 | 8 款商品的参数、连接、维护与兼容 |
| 故障排查 | 8 | 16 | 8 款商品的排查步骤和售后凭证 |
| 售后 SOP | 10 | 30 | 身份核验、无理由、激活、定制、价保、拆单、质保、改址、审批、幂等 |
| 活动规则 | 5 | 15 | 当前演示满 500 减 100、拆单、赠品、价保、库存与下单确认 |
| 物流履约 | 3 | 9 | 状态、异常滞留、改址与拒收 |
| **合计** | **34** | **94** | 每页为一个可定位的检索单元 |

## 数据组织

- `pdfs/<分类>/<文档ID>.pdf`：可读原始文档。每个 PDF 页与一个 `section_id` 一一对应。
- `index/manifest.json`：文档 ID、分类、相关商品、页数、SHA-256、来源与路径。
- `index/chunks.jsonl`：从 PDF **实际抽取**的逐页文本、页码、标题和引用标识。
- `index/embeddings.json`：使用现有 DashScope `text-embedding-v3` 为 94 页预建的向量索引，按源文本 SHA-256 校验有效性。在线融合 BM25 与向量排名；API 故障时回退 BM25。
- `catalog/products_seed_snapshot.json`：8 款商品的 SQLite 种子快照。价格与库存仅是构建时的种子数据。
- `../evals/kb_queries.json`：94 条单证据题、8 条多证据题、8 条无答案/需业务工具题，共 110 条，附预期证据页 ID。
- `../evals/kb_groundtruth.json`：110 条逐题评测标注，含可接受证据组、语义参考答案、必需事实、工具调用、精确值、禁止声明及部分订单沙盒身份/终态断言；由助手整理，待业务负责人复核。
- `../evals/kb_retrieval_baseline.json`：离线检索基线。仅衡量证据召回，不代表回答正确或资金安全。
- `../evals/kb_retrieval_v1_groundtruth.json` 与 `../evals/kb_retrieval_optimized.json`：使用**同一套修正后的可接受证据组**做旧版/新版对比。
- `../evals/kb_optimization_report.md`：对比说明及解释范围。
- `knowledge_base_bundle.zip`：上述 PDF、索引、商品快照、问题集、ground truth 初稿及公开数据集说明的打包交付。

## 重建和评测

```powershell
pip install -e ".[kb]"
python -m knowledge_base.build
python -m knowledge_base.build_embeddings  # 首次建立或 PDF 更新后重建向量
python -m evals.build_kb_groundtruth
python -m evals.build_kb_query_embeddings  # 仅为离线评测缓存问题向量
python -m evals.kb_retrieval_eval --legacy --output evals/kb_retrieval_v1_groundtruth.json
python -m evals.kb_retrieval_eval --hybrid --cached-query-vectors evals/kb_query_embeddings.json
```

构建 PDF 需要本机 `C:\Windows\Fonts\simhei.ttf` 以嵌入中文字体。运行时检索读取已生成的 `index/chunks.jsonl` 与可选向量索引，不依赖 PDF 解析库。`search_knowledge_base` 作为 L1 只读工具接入 Agent；业务决策仍由 `backend/policy.py` 和受控工具执行。PDF 更新后若向量索引哈希不匹配，运行时回退 BM25，并应重建向量。

## 后续评测原则

这 110 条是与资料一起编写的**开发集**，可用于检索回归和错误定位，不可宣称为独立线上真实用户集。`kb_groundtruth.json` 是可复核的标准标注**初稿**，不是已经过业务专家签字的金标准。正式比较 RAG 改进效果时，另行采集真实脱敏问句并冻结未参与调参的测试集；分别测证据召回、引用准确、拒答/路由、订单金额正确和越权写操作。公开数据集及适用边界见 `../evals/PUBLIC_RAG_DATASETS.md`。
## 资料受众与隐私边界

`index/chunks.jsonl` 是商家维护的原始索引，包含 audience 标记。`index/public_chunks.jsonl` 保存 90 页纯公开资料和 4 页公开摘录；`index/internal_chunks.jsonl` 保留 4 页包含执行策略的内部原稿。默认检索只面向 public，未标记权限的记录不对买家开放；工具不向模型暴露 audience 参数。

公开摘录删除自动放行额度等内部策略，仍保留原资料页码供核对。摘录文本不复用原稿向量，其排名使用词法证据。原始 PDF 和完整知识库包是商家维护资料，不能整体作为买家下载附件发布；买家工具不返回原稿路径。构建器会重新生成受众索引，无需调用模型。
