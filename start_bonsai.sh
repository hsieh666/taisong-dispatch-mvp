#!/usr/bin/env bash
set -euo pipefail

ASSETS_DIR="${LINE_BENCH_ASSETS:-/home/hsieh666/line_bench}"
BIN="${ASSETS_DIR}/engines/prism/llama-prism-b12232-f702476/llama-server"
MODEL="${ASSETS_DIR}/models/bonsai-27b/Bonsai-27B-Q1_0.gguf"
MMPROJ="${ASSETS_DIR}/models/bonsai-27b/Bonsai-27B-mmproj-Q8_0.gguf"
PORT="${BONSAI_PORT:-8088}"

for f in "$BIN" "$MODEL" "$MMPROJ"; do
  if [[ ! -f "$f" ]]; then
    echo "找不到本機模型檔案：$f" >&2
    exit 1
  fi
done

echo "============================================================"
echo " 啟動本機 1-bit Bonsai 27B（RTX 4050 Vulkan0，純本機離線）"
echo " 位址：http://127.0.0.1:${PORT}（供台崧看板自動連線）"
echo " 按 Ctrl+C 即可關閉並立即釋放全部顯存。"
echo "============================================================"

export LD_LIBRARY_PATH="$(dirname "$BIN"):${LD_LIBRARY_PATH:-}"
exec "$BIN" \
  --model "$MODEL" \
  --mmproj "$MMPROJ" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --alias bonsai-27b \
  --ctx-size 4096 \
  --parallel 1 \
  --device Vulkan0 \
  --n-gpu-layers all \
  --no-mmproj-offload \
  --no-context-shift \
  --flash-attn on \
  --cache-type-k q8_0 \
  --cache-type-v q8_0 \
  --image-max-tokens 1024 \
  --ubatch-size 512 \
  --jinja \
  --no-webui
