#!/usr/bin/env bash
# Runs the TEST bot in text-to-speech-only mode on a small server.
# No browser, no crawler, no Docker. Downloads the project from a git branch.
#
#   ./"Start tts test.sh"           install/update and start in the background
#   ./"Start tts test.sh" stop      stop it
#   ./"Start tts test.sh" status    is it running, and how much memory it uses
#   ./"Start tts test.sh" logs      follow the log
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
HERE="$PWD"
ENV_FILE="$HERE/tts-test.env"
APP_DIR="$HERE/app"
VENV="$HERE/.venv-tts"
PID_FILE="$HERE/tts-test.pid"
LOG_FILE="$HERE/tts-test.log"

info() { echo "[tts] $*"; }
warn() { echo "[!] $*"; }
die()  { echo "[x] $*" >&2; exit 1; }

running() { [[ -f "$PID_FILE" ]] && kill -0 "$(cat "$PID_FILE")" 2>/dev/null; }

stop_bot() {
  if running; then
    local pid; pid="$(cat "$PID_FILE")"
    kill "$pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -9 "$pid" 2>/dev/null || true
    info "Stopped."
  else
    info "Not running."
  fi
  rm -f "$PID_FILE"
}

case "${1:-start}" in
  stop)   stop_bot; exit 0 ;;
  status)
    if running; then
      pid="$(cat "$PID_FILE")"
      info "Running (pid $pid), memory: $(ps -o rss= -p "$pid" | awk '{printf "%.0f MB", $1/1024}')"
      free -m | sed -n '1,3p'
    else info "Not running."; fi
    exit 0 ;;
  logs)   exec tail -n 80 -f "$LOG_FILE" ;;
  start)  ;;
  *)      die "Unknown option: $1" ;;
esac

[[ -f "$ENV_FILE" ]] || die "Missing $ENV_FILE. Copy tts-test.env.example to tts-test.env and fill it in."
chmod 600 "$ENV_FILE" 2>/dev/null || true
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

[[ -n "${BOT_TOKEN:-}" ]]   || die "BOT_TOKEN is empty in tts-test.env (use a separate test bot)."
[[ -n "${DB_PASSWORD:-}" ]] || die "DB_PASSWORD is empty in tts-test.env."
[[ -n "${REPO_URL:-}" ]]    || die "REPO_URL is empty in tts-test.env."
REPO_BRANCH="${REPO_BRANCH:-test-tts}"
DB_TABLE_PREFIX="${DB_TABLE_PREFIX:-ttst_}"
[[ "$DB_TABLE_PREFIX" =~ ^[a-z][a-z0-9_]{0,20}_$ ]] || die "DB_TABLE_PREFIX must look like ttst_"
[[ "$DB_TABLE_PREFIX" != "s4t_" ]] || warn "s4t_ is used by the browser trial bot. A different prefix keeps this test separate."

if running; then info "Already running. Use: $0 stop"; exit 0; fi

pkg_install() {
  if command -v dnf >/dev/null 2>&1; then sudo dnf install -y "$@"
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -y && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
  else die "Need dnf or apt-get."; fi
}

# ---- tools ----
command -v git >/dev/null 2>&1 || pkg_install git
PY=""
for c in python3.12 python3.11 python3.10; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done
if [[ -z "$PY" ]]; then
  info "Installing Python 3.11 (the bot needs 3.10 or newer)"
  if command -v dnf >/dev/null 2>&1; then pkg_install python3.11 python3.11-pip
  else pkg_install python3 python3-venv python3-pip; fi
  for c in python3.11 python3; do command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }; done
fi
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' \
  || die "Python 3.10+ is required, found: $("$PY" --version 2>&1)"

# ---- project from the test branch ----
if [[ -d "$APP_DIR/.git" ]]; then
  info "Updating project ($REPO_BRANCH)"
  git -C "$APP_DIR" remote set-url origin "$REPO_URL"
  git -C "$APP_DIR" fetch --depth 1 origin "$REPO_BRANCH"
  git -C "$APP_DIR" checkout -q -B "$REPO_BRANCH" FETCH_HEAD
  git -C "$APP_DIR" reset --hard -q FETCH_HEAD
else
  info "Downloading project ($REPO_BRANCH)"
  rm -rf "$APP_DIR"
  git clone --depth 1 --single-branch --branch "$REPO_BRANCH" "$REPO_URL" "$APP_DIR"
fi
# Keep the token out of the stored git config.
git -C "$APP_DIR" remote set-url origin "$(echo "$REPO_URL" | sed -E 's#(https?://)[^@/]+@#\1#')" 2>/dev/null || true

MAIN="$APP_DIR/main.py"
[[ -f "$MAIN" ]] || MAIN="$(find "$APP_DIR" -maxdepth 2 -name main.py -not -path '*/.git/*' | head -1)"
[[ -n "$MAIN" && -f "$MAIN" ]] || die "main.py not found in the downloaded project."
[[ -f "$(dirname "$MAIN")/tts_core.py" ]] || die "tts_core.py is not in the branch next to main.py."
SRC_DIR="$(dirname "$MAIN")"

# ---- python packages: only what /tts needs (no crawler, no browser) ----
if [[ ! -x "$VENV/bin/python" ]]; then
  info "Creating virtual environment"
  "$PY" -m venv "$VENV"
fi
PKGS="psycopg2-binary pyTelegramBotAPI requests edge-tts beautifulsoup4"
if [[ ! -f "$VENV/.pkgs" ]] || [[ "$(cat "$VENV/.pkgs")" != "$PKGS" ]]; then
  info "Installing packages (small, no compiler needed)"
  "$VENV/bin/python" -m pip install --no-cache-dir --upgrade pip >/dev/null
  # shellcheck disable=SC2086
  "$VENV/bin/python" -m pip install --no-cache-dir $PKGS
  echo "$PKGS" > "$VENV/.pkgs"
fi

# ---- memory check ----
avail_mb="$(free -m | awk '/^Mem:/{print $7}')"
swap_mb="$(free -m | awk '/^Swap:/{print $2}')"
info "Free memory: ${avail_mb} MB, swap: ${swap_mb} MB"
if [[ "${swap_mb:-0}" -lt 512 && "${avail_mb:-0}" -lt 700 ]]; then
  warn "Little memory and no swap. Reading a big EPUB could get the bot killed."
  warn "Add 1 GB of swap:  sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile"
fi

# ---- start ----
export TEST_BOT=1 TTS_ONLY=1 SERVER_ID=s4 DB_TABLE_PREFIX
# LOCAL_BOT_API_URL comes from tts-test.env. Do not clear it.
# It must be a different bot token from the live bot: logOut is per token,
# but two programs must never poll the live token.
export LNCRAWL_S4=""                   # not the browser deployment
export PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_ARENA_MAX=2
info "Limits: active=${TTS_MAX_ACTIVE:-1} per_file=${TTS_MAX_PER_FILE:-50} per_request=${TTS_MAX_CHAPTERS:-200} daily_chapters=${TTS_DAILY_CHAPTERS:-40} daily_tasks=${TTS_DAILY_TASKS:-0} epub_mb=${TTS_MAX_FILE_MB:-20}"
if [[ -n "${LOCAL_BOT_API_URL:-}" ]]; then
  info "Local Bot API: ${LOCAL_BOT_API_URL} (audio send up to 2000 MB)."
  info "EPUB download: the file must be visible on this machine (same host, LOCAL_API_FILE_ROOT, or LOCAL_FILE_BASE_URL)."
else
  info "No LOCAL_BOT_API_URL. Cloud limits: EPUB download 20 MB, audio send 50 MB."
fi
cd "$SRC_DIR"
: > "$LOG_FILE"
nohup "$VENV/bin/python" main.py >> "$LOG_FILE" 2>&1 &
echo $! > "$PID_FILE"
sleep 6
if running; then
  info "Started (pid $(cat "$PID_FILE")). Log: $LOG_FILE"
  info "Check it:  $0 status    |    $0 logs"
  grep -E "TEST mode|TTS\]|MODE\]" "$LOG_FILE" | head -5 || true
else
  warn "It stopped right away. Last log lines:"
  tail -n 25 "$LOG_FILE"
  rm -f "$PID_FILE"
  exit 1
fi
