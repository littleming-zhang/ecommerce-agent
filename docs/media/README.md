# README 媒体来源与复现

- `architecture.svg` 由 `scripts/build_architecture.py` 生成的原生 `architecture.drawio` 经 draw.io Desktop CLI 导出，SVG 内嵌可编辑图数据。
- `commerce-demo.gif` 为实际 Web 界面的 30 秒双视角流程回放：下单确认、¥299 拆单退款审批、通知、商家 CSV/PDF 导入与检索。模型使用明确标注的离线脚本替身；HTTP、登录、CSRF、业务规则、事务、审批和资料导入都是真实代码路径。它不用于展示模型推理能力或作为 Benchmark 证据。
- 录制服务器只绑定本机，创建临时业务库和专用演示账号，不使用现有聊天、业务数据或真实账号密码。PDF 使用仓库自编的公开说明书。

```powershell
npm install --prefix .cache/demo-tools playwright@1.65.2
.cache/demo-tools/node_modules/.bin/playwright.cmd install chromium
# 终端 1
python -m scripts.demo_server
# 终端 2
node scripts/record_demo.cjs
# 合成依赖 Pillow；默认字体路径为 Windows 微软雅黑
python scripts/build_demo_gif.py
```

中间截图位于 Git 忽略的 `docs/media/frames/`。GIF 合并相同帧后的帧数可能少于 30，总播放时长为 30 秒。
