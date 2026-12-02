#!/usr/bin/env bash
# init.sh — 每次会话启动一键自检脚本

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

echo "=================================================="
echo "  ecommerce-agent 会话启动自检 (init.sh)"
echo "=================================================="

resolve_python() {
  if [[ -n "${PYTHON_BIN:-}" ]] && command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "$PYTHON_BIN"
    return
  fi
  for candidate in \
    "/d/Anaconda3/python.exe" \
    "D:/Anaconda3/python.exe" \
    "/mnt/d/Anaconda3/python.exe" \
    "python3" \
    "python"; do
    if command -v "$candidate" >/dev/null 2>&1 || [[ -x "$candidate" ]]; then
      if "$candidate" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >/dev/null 2>&1; then
        echo "$candidate"
        return
      fi
    fi
  done
  return 1
}

if ! PY_CMD="$(resolve_python)"; then
  echo "[ERROR] 未找到 Python >= 3.11。"
  exit 1
fi

echo "[1/5] Python 解释器: $PY_CMD ($("$PY_CMD" --version 2>&1))"

if ! "$PY_CMD" -c "import openai, dotenv" >/dev/null 2>&1; then
  echo "[ERROR] 缺少 openai / python-dotenv，请执行 uv sync 或 pip install openai python-dotenv"
  exit 1
fi

if [[ -f ".env" ]]; then
  echo "[2/5] 环境变量文件: .env 已存在"
else
  echo "[2/5] [提示] 尚未创建 .env（真实对话前请执行: cp .env.example .env 并填入 LLM_API_KEY）"
fi

echo "[3/5] 初始化/校验 backend SQLite 沙盒..."
$PY_CMD -c "from backend import db; print('      DB 就绪:', db.init_db(reset=False))"

echo "[4/5] 校验 feature-list.json 进度..."
$PY_CMD - <<'PY'
import json
from pathlib import Path

data = json.loads(Path("feature-list.json").read_text(encoding="utf-8"))
features = data["features"]
by_id = {f["id"]: f for f in features}
done = [f for f in features if f.get("passes")]
pending = [f for f in features if not f.get("passes")]
ready = [
    f for f in pending
    if all(by_id[d].get("passes") for d in f.get("depends_on", []))
]
print(f"      进度: {len(done)}/{len(features)} 已通过 | {len(pending)} 待开发")
for f in ready:
    print(f"      就绪 Feature: [{f['id']}][{f['milestone']}] {f['title']}")
PY

echo "[5/5] 运行离线单元测试 (tests/)..."
$PY_CMD -m unittest discover -s tests -v

echo "=================================================="
echo "  init.sh 自检通过！"
echo "=================================================="
