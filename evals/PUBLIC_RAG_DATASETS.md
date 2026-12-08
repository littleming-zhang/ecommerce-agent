# 可用的公开 RAG 评测数据

以下为原始发布方的项目页。它们适合测通用能力，**不能直接检验本店的 7 天规则、¥299 拆单、账号权限或审批状态**；这些仍须使用本项目的 ground truth。

| 数据集 | 可借鉴的能力 | 与本项目的关系 | 官方来源 |
| --- | --- | --- | --- |
| MIRACL 中文 | 中文检索、查询与相关文档标签（qrels） | 可比较 BM25、向量及重排器的中文召回；语料不是本店 PDF | [project-miracl/miracl](https://github.com/project-miracl/miracl) |
| RAGBench | 问题、上下文、答案及忠实度等组件标注；含使用手册/客服类子集 | 可借鉴答案忠实度与引用评测形式；不能复用为店铺政策真值 | [Galileo 数据集卡](https://huggingface.co/datasets/galileo-ai/ragbench) |
| MultiHop-RAG | 多文档证据与多跳问答 | 可测多页证据聚合；其新闻语料与 3C 售后不同 | [yixuantt/MultiHop-RAG](https://github.com/yixuantt/MultiHop-RAG) |
| CRAG | 事实问答、动态信息与模拟搜索 API | 可借鉴“查不到时承认未知”和工具路由；不含本店订单规则 | [facebookresearch/CRAG](https://github.com/facebookresearch/CRAG) |

公开数据须连同其**对应原始语料**一起评测。把公开问题直接拿来问本店 34 份 PDF，因语料不匹配而得到的低分没有解释价值。引用或再分发前，应在各官方页面核对数据及其上游语料的许可条款。

本项目的本地资料：`kb_groundtruth.json` 是 110 条逐题的**开发集标注初稿**，含证据页、语义参考答案、必要事实、实时工具、精确值和禁止声明。题目与文档同源，且参考答案尚待业务负责人复核；正式对外报告应另建脱敏真实问句的冻结测试集。
