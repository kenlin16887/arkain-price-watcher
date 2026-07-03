#!/usr/bin/env bash
# Arkain Price Watcher — 一鍵環境初始化
# 在 Arkain workspace terminal 執行:
#   bash setup.sh

set -euo pipefail

echo "========================================"
echo "  Arkain Price Watcher — 環境初始化"
echo "========================================"

# ── 1. Python venv ──────────────────────────────────────────────────────

if [ ! -d /workspace/venv ]; then
    echo ""
    echo "[1/4] 建立 Python venv..."
    python3 -m venv /workspace/venv
else
    echo "[1/4] Python venv 已存在，跳過"
fi

source /workspace/venv/bin/activate

# ── 2. pip 依賴 ─────────────────────────────────────────────────────────

echo ""
echo "[2/4] 安裝 pip 依賴..."
pip install --quiet --upgrade pip
pip install --quiet \
    playwright \
    httpx \
    beautifulsoup4

# ── 3. Playwright Chromium ──────────────────────────────────────────────

echo ""
echo "[3/4] 安裝 Playwright Chromium..."
python3 -m playwright install chromium

# ── 4. 複製檔案 ─────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
echo ""
echo "[4/4] 複製設定檔..."
echo "來源: $SCRIPT_DIR"
echo "目標: /workspace/"

cp "$SCRIPT_DIR/products.json" /workspace/products.json 2>/dev/null || echo "  ⚠️ products.json 不存在，略過"
cp "$SCRIPT_DIR/price_watcher.py" /workspace/price_watcher.py
chmod +x /workspace/price_watcher.py

echo ""
echo "========================================"
echo "  ✅ 初始化完成"
echo "========================================"
echo ""
echo "用法:"
echo "  source /workspace/venv/bin/activate"
echo "  python /workspace/price_watcher.py"
echo "  python /workspace/price_watcher.py --headless=false  # debug 模式"
echo "  python /workspace/price_watcher.py --init-db         # 僅初始化 DB"
echo ""
echo "編輯商品:"
echo "  nano /workspace/products.json"
echo ""
