#!/usr/bin/env bash
# Standalone S4 for the final lightnovel bot.
# Oracle Linux / RHEL / Rocky (dnf) or Debian/Ubuntu (apt). x86_64 and aarch64.
#
# Does not use Docker. Uses the Google Chrome already installed by the WTR
# start script when it is on PATH, otherwise installs Google Chrome Stable.
# Display :100, VNC 5902, noVNC 6081 — WTR keeps :99 / 5901 / 6080.
#
#   chmod +x "Start lightnovel crawler.sh"
#   ./"Start lightnovel crawler.sh"
#
# Works from an empty folder: put just this script in it and run it. Missing
# project files are downloaded from GitHub (GITHUB_ZIP_URL), and any value not
# yet in ./s4.env (SERVER_ID, TEST_BOT, BOT_TOKEN, DB_PASSWORD, TZ) is asked for
# once and saved. Later runs do not ask again. This script never reads .env.
#   FORCE_UPDATE=1 ./"Start lightnovel crawler.sh"   re-downloads code files
#   (s4.env and data/ are never overwritten).
# Host/port/name/user are hardcoded in main.py when left unset.
#
# Put this bot in its own folder under $HOME (e.g. ~/lightnovel-s4), not mixed
# into the WTR app.py directory. Uses .venv-s4 so it will not overwrite WTR's .venv.
#
# First run installs. Later runs only start Xvfb, VNC, noVNC and main.py.
set -euo pipefail
cd "$(dirname "$0")"

VENV_PY="./.venv-s4/bin/python"
ENV_FILE="./s4.env"
MARKER="./data/.s4_setup_done"
DISPLAY_NUM="${DISPLAY_NUM:-100}"
SCREEN_W="${S4_SCREEN_W:-1280}"
SCREEN_H="${S4_SCREEN_H:-720}"
VNC_PORT="${VNC_PORT:-5902}"
NOVNC_PORT="${NOVNC_PORT:-6081}"
export SOLVE_TOKEN_FILE="${SOLVE_TOKEN_FILE:-$PWD/data/solve-tokens.txt}"
mkdir -p "$(dirname "$SOLVE_TOKEN_FILE")"
NOVNC_DIR="${NOVNC_DIR:-${HOME}/noVNC}"
CLOUDFLARED_BIN_PATH="${HOME}/bin/cloudflared"
CONFIG_FILE="./lncrawl-s4-config.json"
ARCH="$(uname -m)"
GITHUB_ZIP_URL="${GITHUB_ZIP_URL:-https://github.com/patrick-mulinge/final-lightnovel-bot/archive/refs/heads/main.zip}"
IS_INTERACTIVE=0
if [[ -t 0 && -t 1 ]]; then IS_INTERACTIVE=1; fi

info() { echo "[*] $*"; }
ok()   { echo "[+] $*"; }
warn() { echo "[!] $*"; }
err()  { echo "[x] $*" >&2; }

pkg_install() {
  if command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y "$@"
  elif command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "$@"
  else
    err "Need dnf or apt-get."
    exit 1
  fi
}

chrome_installed() {
  command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1
}

ensure_chrome() {
  if chrome_installed; then
    ok "Google Chrome: $(command -v google-chrome || command -v google-chrome-stable)"
    return
  fi
  info "Installing Google Chrome Stable..."
  local tmp
  tmp="$(mktemp --suffix=.rpm)"
  case "$ARCH" in
    x86_64|amd64)
      if command -v dnf >/dev/null 2>&1; then
        curl -fL "https://dl.google.com/linux/direct/google-chrome-stable_current_x86_64.rpm" -o "$tmp"
        sudo dnf install -y "$tmp" || true
      else
        curl -fL "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb" -o "${tmp}.deb"
        sudo apt-get install -y "${tmp}.deb" || sudo dpkg -i "${tmp}.deb" || true
        sudo apt-get install -f -y || true
      fi
      ;;
    aarch64|arm64)
      if ! command -v dnf >/dev/null 2>&1; then
        err "ARM Chrome install in this script expects dnf (Oracle Linux)."
        exit 1
      fi
      if curl -fL "https://dl.google.com/linux/direct/google-chrome-stable_current_aarch64.rpm" -o "$tmp"; then
        sudo dnf install -y "$tmp" || true
      elif curl -fL "https://dl.google.com/linux/direct/google-chrome-stable_current_arm64.rpm" -o "$tmp"; then
        sudo dnf install -y "$tmp" || true
      else
        err "Chrome ARM package download failed."
        exit 1
      fi
      ;;
    *)
      err "Unsupported arch: $ARCH"
      exit 1
      ;;
  esac
  rm -f "$tmp" "${tmp}.deb"
  chrome_installed || { err "Chrome install failed"; exit 1; }
  ok "Google Chrome installed."
}

ensure_cloudflared() {
  if command -v cloudflared >/dev/null 2>&1; then
    ok "cloudflared: $(command -v cloudflared)"
    return
  fi
  if [[ -x "$CLOUDFLARED_BIN_PATH" ]]; then
    ok "cloudflared: $CLOUDFLARED_BIN_PATH"
    return
  fi
  mkdir -p "${HOME}/bin"
  local url
  case "$ARCH" in
    x86_64|amd64) url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64" ;;
    aarch64|arm64) url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64" ;;
    *) warn "No cloudflared build for $ARCH"; return ;;
  esac
  curl -fL "$url" -o "$CLOUDFLARED_BIN_PATH"
  chmod +x "$CLOUDFLARED_BIN_PATH"
  ok "cloudflared installed."
}

ensure_novnc() {
  if [[ -f "$NOVNC_DIR/vnc.html" ]]; then
    ok "noVNC: $NOVNC_DIR"
    return
  fi
  info "Installing noVNC..."
  local tmp
  tmp="$(mktemp -d)"
  curl -fL "https://github.com/novnc/noVNC/archive/refs/tags/v1.5.0.tar.gz" -o "$tmp/novnc.tgz"
  tar -xzf "$tmp/novnc.tgz" -C "$tmp"
  rm -rf "$NOVNC_DIR"
  mv "$tmp"/noVNC-* "$NOVNC_DIR"
  rm -rf "$tmp"
  ok "noVNC installed."
}

start_xvfb() {
  if pgrep -f "Xvfb :${DISPLAY_NUM}" >/dev/null 2>&1; then
    ok "Xvfb :${DISPLAY_NUM} already running."
    return
  fi
  info "Starting Xvfb :${DISPLAY_NUM}"
  nohup Xvfb ":${DISPLAY_NUM}" -screen 0 ${SCREEN_W}x${SCREEN_H}x24 -ac +extension GLX +render -noreset \
    >>"${HOME}/xvfb-s4.log" 2>&1 &
  sleep 1
}

start_fitter() {
  # No window manager runs on Xvfb, so Chrome opens at its default size in a
  # corner. This loop stretches every Chrome window to fill the whole screen.
  if ! command -v xdotool >/dev/null 2>&1; then
    info "Installing xdotool (to fit the browser window to the screen)"
    if command -v dnf >/dev/null 2>&1; then sudo dnf install -y xdotool >/dev/null 2>&1 || true
    else sudo apt-get install -y xdotool >/dev/null 2>&1 || true; fi
  fi
  if ! command -v xdotool >/dev/null 2>&1; then
    warn "xdotool not available: the solve window may stay small."
    return
  fi
  if pgrep -f "s4-window-fit" >/dev/null 2>&1; then return; fi
  local fit="${HOME}/s4-window-fit.sh"
  cat > "$fit" <<FIT
#!/usr/bin/env bash
# s4-window-fit: stretch Chrome windows to the virtual screen
export DISPLAY=:${DISPLAY_NUM}
while true; do
  for w in \$(xdotool search --onlyvisible --class chrom 2>/dev/null); do
    g=\$(xdotool getwindowgeometry \$w 2>/dev/null | awk '/Geometry/{print \$2}')
    if [ "\$g" != "${SCREEN_W}x${SCREEN_H}" ]; then
      xdotool windowmove \$w 0 0 windowsize \$w ${SCREEN_W} ${SCREEN_H} 2>/dev/null
    fi
  done
  sleep 1
done
FIT
  chmod +x "$fit"
  nohup "$fit" >/dev/null 2>&1 &
}

start_vnc() {
  if ss -ltn 2>/dev/null | grep -q ":${VNC_PORT} "; then
    ok "VNC already on ${VNC_PORT}"
    return
  fi
  info "Starting x0vncserver on ${VNC_PORT}"
  nohup x0vncserver -display ":${DISPLAY_NUM}" -rfbport "${VNC_PORT}" -SecurityTypes None \
    >>"${HOME}/vnc-s4.log" 2>&1 &
  sleep 1
}

start_websockify() {
  if ss -ltn 2>/dev/null | grep -q ":${NOVNC_PORT} "; then
    ok "noVNC already on ${NOVNC_PORT} (if it was started before token support, run ./stop-s4.sh --all first)"
    return
  fi
  info "Starting websockify on ${NOVNC_PORT}"
  : > "$SOLVE_TOKEN_FILE"   # no token = no way in. The bot adds one per solve.
  nohup "$VENV_PY" -m websockify --web "$NOVNC_DIR" \
    --token-plugin TokenFile --token-source "$SOLVE_TOKEN_FILE" \
    "127.0.0.1:${NOVNC_PORT}" \
    >>"${HOME}/websockify-s4.log" 2>&1 &
  sleep 1
}

dotenv_get() {
  [[ -f "$ENV_FILE" ]] || return 0
  local raw
  raw="$(grep -E "^${1}=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2- || true)"
  # Values are stored single-quoted so the file can be sourced safely.
  if [[ "$raw" == \'*\' ]]; then raw="${raw:1:${#raw}-2}"; raw="${raw//\'\\\'\'/\'}"; fi
  printf '%s' "$raw"
}

dotenv_set() {
  # Single-quote the value (a ' becomes '\'') so passwords with & | $ \ survive
  # both this file's awk and the later "source s4.env".
  local key="$1" value="$2" tmp quoted
  quoted="'${value//\'/\'\\\'\'}'"
  tmp="$(mktemp)"
  touch "$ENV_FILE"
  if grep -qE "^${key}=" "$ENV_FILE" 2>/dev/null; then
    K="$key" V="$quoted" awk '
      index($0, ENVIRON["K"] "=") == 1 { print ENVIRON["K"] "=" ENVIRON["V"]; next }
      { print }' "$ENV_FILE" >"$tmp"
    mv "$tmp" "$ENV_FILE"
  else
    echo "${key}=${quoted}" >>"$ENV_FILE"
    rm -f "$tmp"
  fi
  chmod 600 "$ENV_FILE" 2>/dev/null || true
}

# ask_env KEY "question" "default" [secret]
# Skips when KEY is already in s4.env. Non-interactive: uses the default or fails.
ask_env() {
  local key="$1" question="$2" default="${3-}" secret="${4-}" answer=""
  if [[ -n "$(dotenv_get "$key")" ]]; then return; fi
  if [[ "$IS_INTERACTIVE" -eq 1 ]]; then
    if [[ "$secret" == "secret" ]]; then
      read -r -s -p "$question: " answer || true
      echo
    elif [[ -n "$default" ]]; then
      read -r -p "$question [$default]: " answer || true
      answer="${answer:-$default}"
    else
      read -r -p "$question: " answer || true
    fi
    answer="$(printf '%s' "$answer" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  else
    answer="$default"
  fi
  if [[ -n "$answer" ]]; then dotenv_set "$key" "$answer"; fi
}

project_ok() {
  [[ -f main.py && -f s4_browser.py && -d lightnovel-crawler-dev/lncrawl ]]
}

ensure_project() {
  if project_ok && [[ "${FORCE_UPDATE:-0}" != "1" ]]; then
    ok "Project files found."
    return
  fi
  info "Downloading project from GitHub..."
  command -v curl >/dev/null 2>&1 || pkg_install curl
  local tmpzip tmpdir inner
  tmpzip="$(mktemp)"
  tmpdir="$(mktemp -d)"
  if ! curl -fsSL "$GITHUB_ZIP_URL" -o "$tmpzip"; then
    err "Download failed: $GITHUB_ZIP_URL"
    exit 1
  fi
  if command -v unzip >/dev/null 2>&1; then
    unzip -q "$tmpzip" -d "$tmpdir"
  else
    python3 -m zipfile -e "$tmpzip" "$tmpdir"
  fi
  inner="$(find "$tmpdir" -mindepth 1 -maxdepth 1 -type d | head -1)"
  [[ -n "$inner" ]] || { err "Empty archive"; exit 1; }
  if [[ "${FORCE_UPDATE:-0}" == "1" ]]; then
    cp -R "$inner"/. .
  else
    cp -Rn "$inner"/. . 2>/dev/null || cp -R --update=none "$inner"/. .
  fi
  rm -rf "$tmpzip" "$tmpdir"
  project_ok || { err "Download incomplete. Is the branch name right? $GITHUB_ZIP_URL"; exit 1; }
  ok "Project downloaded."
}

ensure_env() {
  [[ -f "$ENV_FILE" ]] || { touch "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
  local tz_default=""
  if command -v timedatectl >/dev/null 2>&1; then
    tz_default="$(timedatectl show -p Timezone --value 2>/dev/null || true)"
  fi
  echo
  info "Checking s4.env (asks only for values that are missing)..."
  ask_env SERVER_ID "SERVER_ID (s4 = main bot that polls Telegram, s5 = extra retry worker)" "s4"
  ask_env TEST_BOT "TEST_BOT (1 = separate s4t_ test tables, 0 = the live queue)" "1"
  ask_env BOT_TOKEN "BOT_TOKEN (Telegram bot token)" "" secret
  ask_env DB_PASSWORD "DB_PASSWORD (task queue Postgres)" "" secret
  ask_env TZ "TZ (timezone of THIS VPS's IP, e.g. Africa/Nairobi)" "$tz_default"
  local help_default="@novelsfinder"
  [[ "$(dotenv_get TEST_BOT)" == "0" ]] || help_default="off"
  ask_env SOLVE_HELP_CHAT "SOLVE_HELP_CHAT (group asked to solve Cloudflare checks, 'off' to disable)" "$help_default"
  ask_env S4_SLOTS "S4_SLOTS (bot processes on this VPS, 1-8; each one downloads 1 task at a time)" "2"
  if [[ "$(dotenv_get TEST_BOT)" != "0" && -z "$(dotenv_get DB_TABLE_PREFIX)" ]]; then
    dotenv_set DB_TABLE_PREFIX "s4t_"
  fi
}

load_env() {
  # Do not inherit the other bot's secrets from the shell.
  unset BOT_TOKEN BOT_TOKENn WTR_BOT_TOKEN PATIOR_BOT_TOKEN CHAPTER_DATABASE_URL DB_PASSWORD || true
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
  export TEST_BOT="${TEST_BOT:-1}"
  export DB_TABLE_PREFIX="${DB_TABLE_PREFIX:-s4t_}"
  export SERVER_ID="${SERVER_ID:-s4}"
  export S4_SLOTS="${S4_SLOTS:-1}"
  if [[ "$TEST_BOT" != "0" ]]; then export CHAPTER_DATABASE_URL=""; fi
  # Host/port/name/user stay empty so main.py uses its hardcoded defaults.
  if [[ -z "${BOT_TOKEN:-}" || -z "${DB_PASSWORD:-}" ]]; then
    err "s4.env needs BOT_TOKEN and DB_PASSWORD. Run again in a terminal to be asked, or edit s4.env."
    exit 1
  fi
  if [[ "$SERVER_ID" != "s4" ]]; then
    warn "SERVER_ID is '$SERVER_ID', not s4."
  fi
}

first_time_setup() {
  info "Installing packages..."
  if command -v dnf >/dev/null 2>&1; then
    pkg_install git curl ca-certificates python3.11 python3.11-pip python3.11-devel \
      gcc gcc-c++ make \
      xorg-x11-server-Xvfb tigervnc-server mesa-libGL \
      iproute
  else
    pkg_install git curl ca-certificates python3 python3-venv python3-dev \
      build-essential \
      xvfb tigervnc-scraping-server \
      iproute2
  fi
  ensure_chrome
  ensure_novnc
  ensure_cloudflared
  if [[ ! -x "$VENV_PY" ]]; then
    info "Creating .venv-s4 (separate from WTR's .venv)"
    if command -v python3.11 >/dev/null 2>&1; then
      python3.11 -m venv .venv-s4
    else
      python3 -m venv .venv-s4
    fi
  fi
  "$VENV_PY" -m pip install --upgrade pip setuptools wheel
  "$VENV_PY" -m pip install ./lightnovel-crawler-dev
  [[ -f "psycopg2-binary==2.9.11.txt" ]] && "$VENV_PY" -m pip install -r "psycopg2-binary==2.9.11.txt"
  [[ -f "pyTelegramBotAPI==4.29.1.txt" ]] && "$VENV_PY" -m pip install -r "pyTelegramBotAPI==4.29.1.txt"
  [[ -f requests.txt ]] && "$VENV_PY" -m pip install -r requests.txt
  "$VENV_PY" -m pip install 'websockify>=0.11'
  local wheel="${CFSOLVE_WHEEL:-}"
  if [[ -z "$wheel" ]]; then
    wheel="$(ls -1t "${HOME}/cfsolve-wheels"/cfsolve_python-*.whl 2>/dev/null | head -1 || true)"
  fi
  if [[ -n "$wheel" && -f "$wheel" ]]; then
    info "Installing cfsolve wheel $wheel"
    "$VENV_PY" -m pip install --force-reinstall --no-index "$wheel"
  else
    warn "No cfsolve wheel found. S4 will skip cfsolve and use Chrome only."
  fi
  mkdir -p data/lncrawl data/chrome-profile-s4 novels
  touch "$MARKER"
  ok "Setup complete."
}

ensure_project
mkdir -p data
ensure_env
load_env
if [[ ! -f "$MARKER" || ! -x "$VENV_PY" ]]; then
  first_time_setup
else
  ok "Setup already done."
  chrome_installed || ensure_chrome
fi

export DISPLAY=":${DISPLAY_NUM}"
export LNCRAWL_S4=1
export LNCRAWL_CONFIG="${LNCRAWL_CONFIG:-$PWD/$CONFIG_FILE}"
export LNCRAWL_DATA_PATH="${LNCRAWL_DATA_PATH:-$PWD/data/lncrawl}"
# The crawler reads DATABASE_URL from the shell. A Postgres URL left over from
# another app on this VPS makes it try to create a database and fail.
# Pin it to a private SQLite file in this folder.
mkdir -p "$LNCRAWL_DATA_PATH"
export DATABASE_URL="sqlite:///${LNCRAWL_DATA_PATH}/sqlite.db"
# The crawler also saves its resolved settings back into the config file, and a
# saved database.url beats the environment. Overwrite it every start.
patch_config() {  # patch_config <config file> <database url>
  "$VENV_PY" - "$1" "$2" <<'PY'
import json, sys
path, url = sys.argv[1], sys.argv[2]
data = json.load(open(path))
data.setdefault("database", {})["url"] = url
json.dump(data, open(path, "w"), indent=2)
PY
}
patch_config "$LNCRAWL_CONFIG" "$DATABASE_URL"
export NOVNC_PORT VNC_PORT
export CLOUDFLARED_BIN="${CLOUDFLARED_BIN:-$(command -v cloudflared || echo "$CLOUDFLARED_BIN_PATH")}"
unset MOZ_HEADLESS || true
if [[ -z "${TZ:-}" ]]; then
  warn "TZ is not set. Set TZ in .env to the timezone of this VPS IP before blaming Cloudflare."
fi

start_xvfb
start_fitter
start_vnc
start_websockify

# ---- Bot processes ("slots") on this VPS ---------------------------------------------
# Slot 1 is the main process (SERVER_ID as in s4.env; on s4 it also polls Telegram).
# Slots 2..N are extra workers named <SERVER_ID>-2, -3, ... Every slot downloads one task
# at a time and has its own data folder, SQLite file and Chrome profile, so tasks never share
# settings or browser state. They share this VPS's display and noVNC link, and a lock makes
# sure only one Cloudflare window is open at a time (the others wait their turn).
# Do not kill WTR's Chrome. Only stop previous copies of this bot.
BASE_SERVER_ID="$SERVER_ID"
PROJECT_DIR="$PWD"
SLOTS="${S4_SLOTS:-1}"
if ! [[ "$SLOTS" =~ ^[0-9]+$ ]] || (( SLOTS < 1 || SLOTS > 8 )); then
  warn "S4_SLOTS='$SLOTS' is not a number from 1 to 8. Using 1."
  SLOTS=1
fi
export SOLVE_LOCK_FILE="${SOLVE_LOCK_FILE:-$PROJECT_DIR/data/solve-window.lock}"
export SERVER_GROUP="${SERVER_GROUP:-$BASE_SERVER_ID}"

echo
echo "S4  DISPLAY=$DISPLAY  VNC=127.0.0.1:${VNC_PORT}  noVNC=127.0.0.1:${NOVNC_PORT}  slots=${SLOTS}"
echo "Chrome binary, separate profile. WTR display :99 is not used."
echo

start_slot() {
  local n="$1" sid dir log pidfile
  if (( n == 1 )); then
    sid="$BASE_SERVER_ID"; dir="$PROJECT_DIR"
    log="${HOME}/lightnovel-s4.log"; pidfile="$PROJECT_DIR/data/s4.pid"
  else
    sid="${BASE_SERVER_ID}-${n}"; dir="$PROJECT_DIR/slots/$n"
    log="${HOME}/lightnovel-s4-${n}.log"; pidfile="$PROJECT_DIR/data/s4-${n}.pid"
  fi
  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    warn "Slot $n ($sid) is already running (PID $(cat "$pidfile")). Not starting a second copy."
    return 0
  fi
  (
    export SERVER_ID="$sid"
    if (( n > 1 )); then
      mkdir -p "$dir/lncrawl" "$dir/data" "$dir/novels"
      export LNCRAWL_DATA_PATH="$dir/lncrawl"
      export DATABASE_URL="sqlite:///${LNCRAWL_DATA_PATH}/sqlite.db"
      export LNCRAWL_CONFIG="$dir/lncrawl-s4-config.json"
      cp "$PROJECT_DIR/$CONFIG_FILE" "$LNCRAWL_CONFIG"
      patch_config "$LNCRAWL_CONFIG" "$DATABASE_URL"
    fi
    cd "$dir"
    nohup "$PROJECT_DIR/.venv-s4/bin/python" -u "$PROJECT_DIR/main.py" >>"$log" 2>&1 &
    echo $! > "$pidfile"
  )
  sleep 1
  if kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    ok "Slot $n started as $sid, PID $(cat "$pidfile")   tail -f $log"
  else
    err "Slot $n ($sid) exited immediately. See $log"
    return 1
  fi
}

failed=0
for ((slot = 1; slot <= SLOTS; slot++)); do
  start_slot "$slot" || failed=1
done
exit "$failed"
