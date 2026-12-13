#!/usr/bin/env bash
# Stops only the S4 bot and its own display/VNC/noVNC. Never touches WTR (:99).
cd "$(dirname "$0")"
DIR="$(pwd)"
stop_pid() { [[ -n "$1" ]] && kill -0 "$1" 2>/dev/null && { kill "$1"; sleep 2; kill -0 "$1" 2>/dev/null && kill -9 "$1"; }; }

[[ -f data/s4.pid ]] && stop_pid "$(cat data/s4.pid)"; rm -f data/s4.pid
# any leftover copy started from this folder's venv
for p in $(pgrep -f "$DIR/.venv-s4/bin/python.* main.py|\./\.venv-s4/bin/python -u main.py"); do stop_pid "$p"; done
if [[ "$1" == "--all" ]]; then
  # the tunnel is kept on a plain stop so the solve link survives a bot restart
  pkill -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:6081" 2>/dev/null
  rm -f data/tunnel.json
  pkill -f "websockify.*127.0.0.1:6081" 2>/dev/null
  pkill -f "x0vncserver -display :100" 2>/dev/null
  pkill -f "Xvfb :100" 2>/dev/null
fi
echo "S4 bot stopped. Still running (if any):"; pgrep -af "main.py|Xvfb :100" || echo "  nothing"
