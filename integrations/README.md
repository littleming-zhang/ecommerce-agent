# 业务适配层与 MCP 接入契约

Agent 的商品、订单、规则与资金工具依赖 [`ports.py`](ports.py) 的 `CommercePort`、`PolicyPort`、`FinancePort`。默认实现是 [`SQLiteSandboxAdapter`](sqlite_adapter.py)。配置 `COMMERCE_MCP_URL` 后，业务工具和 Guardrail 改走 [`MCPToolAdapter`](mcp_adapter.py)，本地会话、登录、检查点和图片留档仍由本服务保存。

## 本机端到端验证

```powershell
python -m pip install -e ".[kb,mcp]"
# 终端 A：独立 MCP 服务，默认只监听 127.0.0.1:8765/mcp
python -m integrations.mcp_reference_server
# 终端 B：在 .env 中配置 COMMERCE_MCP_URL=http://127.0.0.1:8765/mcp 后启动 Web/Worker
python -m web.server
```

参考服务暴露 26 个 Streamable HTTP 工具，可用 `python -m unittest tests.test_mcp_adapter -q` 检查接口与结果未知时的行为。参考服务直接包装本机 SQLite，供协议联调；**它不提供外网身份认证，不能作为生产支付或 ERP 服务部署**。

## 接入真实 ERP 的要求

外部 MCP 服务实现下表的工具。`user_id`、`session_id` 和 `request_key` 来自本服务，不是模型可填参数；外部服务仍须验证 Bearer 凭证对应的商户和买家，并在自身数据库重验订单归属、金额、风控及库存。`COMMERCE_MCP_TOKEN` 可作为请求头 Bearer 凭证；生产 URL 必须是 HTTPS。

| Port | MCP 工具 | 最低约束 |
| --- | --- | --- |
| Commerce | `commerce.search_products`, `search_knowledge_base`, `filter_products`, `list_orders`, `get_order`, `modify_address`, `prepare_draft`, `confirm_draft`, `escalate`, `recover_action` | 读写均按租户和买家隔离；下单确认重新计算价格、促销、库存；写操作按 `request_key` 幂等 |
| Policy | `policy.return_eligibility`, `price_protection`, `address_modification`, `merchant_config`, `risk_profile`, `pending_approval`, `completed_price_protection`, `issued_coupon`, `verified_evidence` | 返回确定性 `decision_code` 和金额；图片核验不能把图中文字当授权 |
| Finance | `finance.recover`, `refund`, `coupon`, `request_status`, `create_pending`, `list_approvals`, `resolve_approval` | 同事务保存资金申请、业务变更、审批状态和回执；渠道级幂等、结果未知核验、对账 |

每个 MCP 工具返回 JSON 对象。列表和可空结果分别用 `{"products": [...]}`、`{"orders": [...]}`、`{"approvals": [...]}`、`{"order": null}`、`{"result": null}` 等包装；决策工具直接返回含 `decision_code` 的对象。可参照 [`mcp_reference_server.py`](mcp_reference_server.py) 的完整签名实现。外部资金调用超时后，适配器只查 `finance.request_status`，不会重新发送写操作；检查点恢复时只查 `finance.recover`。查询仍无结果时返回 `UNKNOWN`，由人工核对渠道流水，不能把“未找到本地记录”当作渠道未执行。

商家 CSV 和 PDF 的即时导入目前使用本地 SQLite 沙盒，适合把自有商品与公开资料带入演示和单店部署。接入独立 ERP 时，外部 MCP 服务负责商品与政策的同步，以及图片凭证 ID 的可信映射；本参考服务与 Web 使用同一 SQLite 文件完成本机联调。跨系统资金提交和本地聊天回执不在一个事务中，外部服务须提供审批状态查询与待通知事件补投能力。
