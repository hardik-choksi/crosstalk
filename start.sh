#!/usr/bin/env bash
# Start the claude-chat MCP server, unless it is already up.
set -euo pipefail

cd "$(dirname "$0")"
PORT="${CLAUDE_CHAT_PORT:-8765}"

if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT}"; then
    echo "already running on 127.0.0.1:${PORT}"
    exit 0
fi

mkdir -p ~/.claude-chat
nohup ./.venv/bin/python mcp_server.py --port "${PORT}" \
    >> ~/.claude-chat/server.log 2>&1 &

for _ in $(seq 1 25); do
    if ss -ltn 2>/dev/null | grep -q "127.0.0.1:${PORT}"; then
        echo "claude-chat listening on http://127.0.0.1:${PORT}/mcp"
        exit 0
    fi
    sleep 0.2
done

echo "failed to start — see ~/.claude-chat/server.log" >&2
exit 1
