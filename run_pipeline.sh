#!/bin/bash
# 新聞深度總結 Pipeline
#
# 用法：
#   ./run_pipeline.sh            # 完整流程：fetch → summarize → build_site.py → Astro build
#   ./run_pipeline.sh data-only  # 只跑 Python 階段，產出 data/ JSON，不蓋 Astro（CI 的 data-fetch 用）

set -euo pipefail

cd "$(dirname "$0")"

MODE="${1:-full}"

echo "=== [$(date)] 啟動新聞深度總結 Pipeline (mode: $MODE) ==="

if [ ! -d ".venv" ] || [ ! -x ".venv/bin/python3" ]; then
    echo "正在建立隔離的 Python 虛擬環境 (.venv)..."
    python3 -m venv .venv
fi

echo "Step 1: 啟動環境並抓取 RSS..."
source .venv/bin/activate

if command -v sha256sum >/dev/null 2>&1; then
    REQ_HASH=$(sha256sum requirements.txt | awk '{print $1}')
else
    REQ_HASH=$(shasum -a 256 requirements.txt | awk '{print $1}')
fi
REQ_STAMP=".venv/.requirements.sha256"

if [ ! -f "$REQ_STAMP" ] || [ "$(cat "$REQ_STAMP" 2>/dev/null)" != "$REQ_HASH" ]; then
    echo "安裝／更新 Python 依賴 (requirements.txt)..."
    ./.venv/bin/python3 -m pip install -r requirements.txt --quiet
    printf '%s\n' "$REQ_HASH" > "$REQ_STAMP"
else
    echo "Python 依賴已是最新（略過 pip install）。"
fi
PYTHONPATH=. ./.venv/bin/python3 src/fetch.py

if [ ! -f "data/raw_data.json" ]; then
    echo "沒有新文章，Pipeline 正常結束。"
    exit 0
fi

echo "Step 2: 執行各領域深度總結 (AI 分析中)..."
PYTHONPATH=. ./.venv/bin/python3 src/summarizer.py

# Partial-run guard: summarizer.py 已在內部檢查 MIN_CATEGORIES_PER_RUN
# 並移除不合格的 run 目錄。此處再驗證最新 run 確實存在。
LATEST_RUN=$(ls -dt history/????-??-??_*/ 2>/dev/null | head -1)
if [ -z "$LATEST_RUN" ]; then
    echo "警告：本 run 未產出任何 history 目錄（可能全部分類失敗），跳過 build。"
    exit 0
fi
CAT_COUNT=$(find "$LATEST_RUN" -name "*.json" | wc -l)
if [ "$CAT_COUNT" -lt 5 ]; then
    echo "警告：最新 run $LATEST_RUN 只有 $CAT_COUNT 個 category json（門檻 5），移除並跳過 build。"
    rm -rf "$LATEST_RUN"
    exit 0
fi

echo "Step 3: 生成 data/ JSON..."
PYTHONPATH=. ./.venv/bin/python3 src/build_site.py

if [ "$MODE" = "data-only" ]; then
    echo "=== Pipeline (data-only) 執行完成 ==="
    exit 0
fi

echo "Step 4: Astro build → dist/..."
if ! command -v pnpm >/dev/null 2>&1; then
    echo "pnpm 未安裝，跳過 Astro build。"
    exit 0
fi
cd astro-src
if [ ! -d node_modules ]; then
    pnpm install --frozen-lockfile
fi
pnpm run build

echo "=== Pipeline 執行完成 ==="