#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8090}"

echo "============================================================"
echo " 桃園台崧物流｜內網派車看板 MVP（先取號再貼 LINE）"
echo " 網址：http://${HOST}:${PORT}"
echo " 若要讓同區網手機／電腦連線，請執行：HOST=0.0.0.0 ./start_mvp.sh"
echo "============================================================"

if [[ -n "${LINE_RELAY_URL:-}" && -n "${LINE_RELAY_KEY:-}" ]]; then
  echo " LINE 收件匣：已設定中繼站，每 ${LINE_POLL_SECONDS:-10} 秒自動拉取"
fi

# 必須單一程序：LINE 中繼站拉取是程式內唯一的背景執行緒，多個 worker 會重複拉取。
exec "${DIR}/.venv/bin/uvicorn" app.main:app --app-dir "${DIR}" --host "${HOST}" --port "${PORT}" --workers 1
