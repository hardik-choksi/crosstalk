#!/usr/bin/env bash
# Start the crosstalk MCP server, unless it is already up.
set -euo pipefail

cd "$(dirname "$0")"
PORT="${CROSSTALK_PORT:-8765}"

if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT}"; then
    echo "already running on 127.0.0.1:${PORT}"
    exit 0
fi

mkdir -p ~/.crosstalk
nohup ./.venv/bin/python mcp_server.py --port "${PORT}" \
    >> ~/.crosstalk/server.log 2>&1 &

for _ in $(seq 1 25); do
    if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT}"; then
        echo "crosstalk listening on http://127.0.0.1:${PORT}/mcp"
        exit 0
    fi
    sleep 0.2
done

echo "failed to start — see ~/.crosstalk/server.log" >&2
exit 1
