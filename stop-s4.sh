#!/usr/bin/env bash
# Stops only the S4 bot and its own display/VNC/noVNC. Never touches WTR (:99).
cd "$(dirname "$0")"
DIR="$(pwd)"
stop_pid() { [[ -n "$1" ]] && kill -0 "$1" 2>/dev/null && { kill "$1"; sleep 2; kill -0 "$1" 2>/dev/null && kill -9 "$1"; }; }

# the main process (data/s4.pid) and every extra slot (data/s4-N.pid)
for f in data/s4.pid data/s4-*.pid; do
  [[ -f "$f" ]] && stop_pid "$(cat "$f")"; rm -f "$f"
done
# any leftover copy started from this folder's venv
for p in $(pgrep -f "$DIR/.venv-s4/bin/python.* main.py|\./\.venv-s4/bin/python -u main.py|\.venv-s4/bin/python -u $DIR/main.py"); do stop_pid "$p"; done
if [[ "$1" == "--all" ]]; then
  # the tunnel is kept on a plain stop so the solve link survives a bot restart
  pkill -f "cloudflared tunnel --no-autoupdate --url http://127.0.0.1:6081" 2>/dev/null
  rm -f data/tunnel.json
  pkill -f "websockify.*127.0.0.1:6081" 2>/dev/null
  pkill -f "x0vncserver -display :100" 2>/dev/null
  pkill -f "s4-window-fit" 2>/dev/null
  pkill -f "Xvfb :100" 2>/dev/null
fi
# Chrome children outlive main.py and keep the profile locked ("browser exited immediately").
# Only Chrome whose --user-data-dir is inside this folder; WTR's Chrome is untouched.
pkill -f "chrome.*--user-data-dir=${DIR}/" 2>/dev/null
sleep 1
find "$DIR/data" "$DIR/slots" -maxdepth 5 \( -name SingletonLock -o -name SingletonSocket -o -name SingletonCookie \) -delete 2>/dev/null
echo "S4 bot stopped. Still running (if any):"; pgrep -af "main.py|Xvfb :100" || echo "  nothing"
