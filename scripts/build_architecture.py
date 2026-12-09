"""生成原生 draw.io 架构源文件；SVG 由 draw.io Desktop CLI 导出。"""
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, ElementTree

root = Element('mxGraphModel', dx='1400', dy='760', grid='0', page='0', background='#f8fafc')
cells = SubElement(root, 'root')
SubElement(cells, 'mxCell', id='0')
SubElement(cells, 'mxCell', id='1', parent='0')


def box(key, text, x, y, w=200, h=100, fill='#ffffff', stroke='#cbd5e1', font=18):
    cell = SubElement(cells, 'mxCell', id=key, value=text, vertex='1', parent='1',
        style=f'rounded=1;arcSize=12;whiteSpace=wrap;html=0;fillColor={fill};strokeColor={stroke};fontColor=#0f172a;fontFamily=Microsoft YaHei;fontSize={font};spacing=12;')
    SubElement(cell, 'mxGeometry', x=str(x), y=str(y), width=str(w), height=str(h), attrib={'as': 'geometry'})


def edge(key, source, target, label=''):
    cell = SubElement(cells, 'mxCell', id=key, value=label, edge='1', parent='1', source=source, target=target,
        style='edgeStyle=orthogonalEdgeStyle;rounded=1;strokeColor=#64748b;strokeWidth=2;endArrow=block;fontSize=13;fontFamily=Microsoft YaHei;labelBackgroundColor=#f8fafc;')
    SubElement(cell, 'mxGeometry', relative='1', attrib={'as': 'geometry'})


box('title', 'TRANSACTIONAL COMMERCE AGENT', 30, 15, 1290, 65, '#0f172a', '#0f172a', 29)
cells.find("mxCell[@id='title']").set('style', 'rounded=1;fillColor=#0f172a;strokeColor=#0f172a;fontColor=#ffffff;fontFamily=Microsoft YaHei;fontSize=29;')
box('slogan', 'Zero-Leakage  ·  Fail-Closed  ·  Crash-Recoverable  ·  Benchmark-Proven', 30, 90, 1290, 45, '#e2e8f0', '#e2e8f0', 17)
box('buyer', '买家对话\n订单 · 退款 · 凭证', 30, 185, 175, 90)
box('merchant', '商家工作台\n审批 · CSV / PDF', 30, 340, 175, 90)
box('auth', 'HTTP + Auth\n登录 · 角色 · CSRF', 265, 200, 205, 100, '#eff6ff', '#93c5fd')
box('rq', 'Redis + RQ\n持久接收 · 用户顺序', 535, 200, 205, 100, '#eff6ff', '#93c5fd')
box('loop', 'Agent Loop\n模型 ⇄ 工具 · 容灾', 805, 200, 205, 100, '#ecfeff', '#67e8f9')
box('guard', 'Guardrail + HITL\n规则 → 额度 → 审批', 1075, 200, 245, 100, '#fef3c7', '#fbbf24')
box('check', 'Checkpoint\n四边界持久化\n模型前 · 工具前后 · 完成', 535, 405, 205, 110, '#ecfeff', '#67e8f9', 16)
box('rag', '知识与上下文\nRAG · 引用 · Slot 4', 805, 405, 205, 110)
box('ports', 'Commerce / Policy / Finance\nSQLite Adapter | MCP 26 tools', 1075, 405, 245, 110, '#f0fdf4', '#86efac', 16)
box('finance', '业务事务与资金流水\n确定性精算 · 幂等 · 库存\n外部结果未知 → 查询与对账', 805, 605, 515, 105, '#f0fdf4', '#86efac')
box('eval', '独立评测沙盒\n红队 · 消融 · 资损审计\nCI / 离线回归 / 故障恢复', 265, 605, 475, 105, '#f1f5f9', '#94a3b8')
edge('e1', 'buyer', 'auth')
edge('e2', 'merchant', 'auth')
edge('e3', 'auth', 'rq', '任务引用')
edge('e4', 'rq', 'loop')
edge('e5', 'loop', 'guard', '工具计划')
edge('e6', 'loop', 'check', '先提交再执行')
edge('e7', 'loop', 'rag', '公开证据')
edge('e8', 'guard', 'ports', '服务端身份与执行引用')
edge('e9', 'ports', 'finance', '原子变更 / 原结果核验')
edge('e10', 'eval', 'finance', '审计真实终态')
checkpoint_edge = cells.find("mxCell[@id='e6']")
checkpoint_edge.set('style', checkpoint_edge.get('style') + 'exitX=0.25;exitY=1;entryX=0.5;entryY=0;')
Path('docs/media').mkdir(parents=True, exist_ok=True)
ElementTree(root).write('docs/media/architecture.drawio', encoding='utf-8', xml_declaration=True)
