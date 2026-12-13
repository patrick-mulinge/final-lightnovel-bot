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
# Required in ./s4.env (this script never reads .env):
#   BOT_TOKEN of the TEST bot
#   DB_PASSWORD
# Optional: SERVER_ID=s4  TEST_BOT=1  DB_SCHEMA=s4test  TZ=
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
VNC_PORT="${VNC_PORT:-5902}"
NOVNC_PORT="${NOVNC_PORT:-6081}"
NOVNC_DIR="${NOVNC_DIR:-${HOME}/noVNC}"
CLOUDFLARED_BIN_PATH="${HOME}/bin/cloudflared"
CONFIG_FILE="./lncrawl-s4-config.json"
ARCH="$(uname -m)"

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
  nohup Xvfb ":${DISPLAY_NUM}" -screen 0 1280x720x24 -ac +extension GLX +render -noreset \
    >>"${HOME}/xvfb-s4.log" 2>&1 &
  sleep 1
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
    ok "noVNC already on ${NOVNC_PORT}"
    return
  fi
  info "Starting websockify on ${NOVNC_PORT}"
  nohup "$VENV_PY" -m websockify --web "$NOVNC_DIR" \
    "127.0.0.1:${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" \
    >>"${HOME}/websockify-s4.log" 2>&1 &
  sleep 1
}

load_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    if [[ -f ./s4.env.example ]]; then
      cp ./s4.env.example "$ENV_FILE"
      chmod 600 "$ENV_FILE" || true
    fi
    err "Created $ENV_FILE from the example. Fill in BOT_TOKEN and DB_PASSWORD, then run again."
    exit 1
  fi
  # Do not inherit the other bot's secrets from the shell.
  unset BOT_TOKEN BOT_TOKENn WTR_BOT_TOKEN PATIOR_BOT_TOKEN CHAPTER_DATABASE_URL DB_PASSWORD || true
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
  export TEST_BOT=1
  export DB_SCHEMA="${DB_SCHEMA:-s4test}"
  export SERVER_ID="${SERVER_ID:-s4}"
  export CHAPTER_DATABASE_URL=""
  # Host/port/name/user stay empty so main.py uses its hardcoded defaults.
  if [[ -z "${BOT_TOKEN:-}" || -z "${DB_PASSWORD:-}" ]]; then
    err "s4.env must set BOT_TOKEN and DB_PASSWORD only."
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

mkdir -p data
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
export NOVNC_PORT VNC_PORT
export CLOUDFLARED_BIN="${CLOUDFLARED_BIN:-$(command -v cloudflared || echo "$CLOUDFLARED_BIN_PATH")}"
unset MOZ_HEADLESS || true
if [[ -z "${TZ:-}" ]]; then
  warn "TZ is not set. Set TZ in .env to the timezone of this VPS IP before blaming Cloudflare."
fi

start_xvfb
start_vnc
start_websockify

# Do not kill WTR's Chrome. Only stop a previous copy of this bot.
if pgrep -f '[.]venv/bin/python main.py' >/dev/null 2>&1; then
  warn "An existing main.py is running. Not starting a second one."
  pgrep -af 'main.py' || true
  exit 0
fi

echo
echo "S4  DISPLAY=$DISPLAY  VNC=127.0.0.1:${VNC_PORT}  noVNC=127.0.0.1:${NOVNC_PORT}"
echo "Chrome binary, separate profile. WTR display :99 is not used."
echo

LOG_FILE="${HOME}/lightnovel-s4.log"
nohup "$VENV_PY" -u main.py >>"$LOG_FILE" 2>&1 &
echo $! > data/s4.pid
sleep 1
if kill -0 "$(cat data/s4.pid)" 2>/dev/null; then
  ok "Started PID $(cat data/s4.pid)"
  echo "tail -f $LOG_FILE"
else
  err "main.py exited immediately. See $LOG_FILE"
  exit 1
fi
