#!/usr/bin/env bash
# =============================================================================
#  deploy/install.sh - install or update social-portal on Debian 12/13.
#  Run as root inside the container, from the cloned repository:
#      bash /opt/social-portal/deploy/install.sh
#  The Proxmox script (deploy/proxmox/social-portal-lxc.sh) does this for you,
#  and runs it again on --reprovision after pulling the newest code.
#
#  Optional settings (environment variables):
#    PORTAL_PORT       port to listen on   [80, or 443 with HTTPS; kept on updates]
#    PORTAL_TLS_CERT   certificate chain (PEM) to serve HTTPS with - copied into
#    PORTAL_TLS_KEY    /etc/social-portal/tls together with its private key
#    PORTAL_TLS=0      switch HTTPS off again
# =============================================================================
set -Eeuo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DATA_DIR="${DATA_DIR:-/var/lib/social-portal}"
CONF_DIR="${CONF_DIR:-/etc/social-portal}"
SERVICE_USER="${SERVICE_USER:-social-portal}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
BIN_DIR="${BIN_DIR:-/usr/local/bin}"
SKIP_APT="${SKIP_APT:-0}"          # 1 = don't install Debian packages (testing)
SKIP_SYSTEMD="${SKIP_SYSTEMD:-0}"  # 1 = don't touch systemd (testing)
ENV_FILE="$CONF_DIR/portal.env"
VENV="$APP_DIR/.venv"

if [[ -t 1 ]]; then C1=$'\e[1;36m' CW=$'\e[33m' CE=$'\e[31m' C0=$'\e[0m'; else C1='' CW='' CE='' C0=''; fi
log()  { printf '%s==>%s %s\n' "$C1" "$C0" "$*"; }
warn() { printf '%s!!  %s%s\n' "$CW" "$*" "$C0" >&2; }
die()  { printf '%sxx  %s%s\n' "$CE" "$*" "$C0" >&2; exit 1; }
trap 'die "install.sh failed at line $LINENO: $BASH_COMMAND"' ERR

[[ $EUID -eq 0 ]] || die "run this as root"
[[ -f "$APP_DIR/social_portal/__init__.py" && -f "$APP_DIR/requirements.txt" ]] \
  || die "$APP_DIR doesn't look like the social-portal repository"

# --- packages -------------------------------------------------------------------------
if [[ "$SKIP_APT" != 1 ]]; then
  log "Installing system packages (Python, ffmpeg)"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends \
    python3 python3-venv ffmpeg ca-certificates tzdata curl sqlite3 git >/dev/null
fi
command -v ffprobe >/dev/null || die "ffprobe is missing (apt install ffmpeg)"

# --- service user and folders ---------------------------------------------------------
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  log "Creating the service user '$SERVICE_USER'"
  useradd --system --home-dir "$DATA_DIR" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0750 "$DATA_DIR"
install -d -m 0755 "$CONF_DIR"

# --- Python environment ---------------------------------------------------------------
py_version() { "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])'; }
if [[ -x "$VENV/bin/python" ]] && [[ "$(py_version "$VENV/bin/python")" != "$(py_version python3)" ]]; then
  log "Python was upgraded - rebuilding the virtual environment"
  rm -rf "$VENV"
fi
if [[ ! -x "$VENV/bin/python" ]]; then
  log "Creating the Python environment in $VENV"
  python3 -m venv "$VENV"
fi
log "Installing Python packages (pinned in requirements.txt)"
"$VENV/bin/pip" install -q --disable-pip-version-check --upgrade pip
"$VENV/bin/pip" install -q --disable-pip-version-check -r "$APP_DIR/requirements.txt"

# --- configuration ----------------------------------------------------------------------
set_env() {  # set_env KEY VALUE - replace or append a line in the env file
  local key=$1 value=$2 tmp
  tmp=$(mktemp)
  if grep -q "^${key}=" "$ENV_FILE"; then
    awk -v k="$key" -v v="$value" 'BEGIN { FS = OFS = "=" } $1 == k { print k "=" v; next } { print }' "$ENV_FILE" >"$tmp"
  else
    cat "$ENV_FILE" >"$tmp"
    printf '%s=%s\n' "$key" "$value" >>"$tmp"
  fi
  cat "$tmp" >"$ENV_FILE"
  rm -f "$tmp"
}
get_env() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1; }

if [[ ! -f "$ENV_FILE" ]]; then
  log "Writing $ENV_FILE"
  sed "s|^PORTAL_DATA_DIR=.*|PORTAL_DATA_DIR=${DATA_DIR}|" "$APP_DIR/deploy/portal.env.example" >"$ENV_FILE"
fi
if [[ -n "${PORTAL_TLS_CERT:-}" || -n "${PORTAL_TLS_KEY:-}" ]]; then
  [[ -r "${PORTAL_TLS_CERT:-}" && -r "${PORTAL_TLS_KEY:-}" ]] || die "PORTAL_TLS_CERT and PORTAL_TLS_KEY must both be readable files"
  install -d -m 0750 -g "$SERVICE_USER" "$CONF_DIR/tls"
  if [[ "$(realpath "$PORTAL_TLS_CERT")" != "$CONF_DIR/tls/fullchain.pem" ]]; then
    install -m 0640 -g "$SERVICE_USER" "$PORTAL_TLS_CERT" "$CONF_DIR/tls/fullchain.pem"
    install -m 0640 -g "$SERVICE_USER" "$PORTAL_TLS_KEY" "$CONF_DIR/tls/key.pem"
  fi
  set_env PORTAL_TLS_CERT "$CONF_DIR/tls/fullchain.pem"
  set_env PORTAL_TLS_KEY "$CONF_DIR/tls/key.pem"
  if [[ -z "${PORTAL_PORT:-}" && "$(get_env PORTAL_PORT)" == 80 ]]; then PORTAL_PORT=443; fi
  log "HTTPS on with the certificate in $CONF_DIR/tls"
fi
if [[ "${PORTAL_TLS:-}" == 0 ]]; then
  set_env PORTAL_TLS_CERT ""
  set_env PORTAL_TLS_KEY ""
  if [[ -z "${PORTAL_PORT:-}" && "$(get_env PORTAL_PORT)" == 443 ]]; then PORTAL_PORT=80; fi
fi
if [[ -n "${PORTAL_PORT:-}" ]]; then
  [[ "$PORTAL_PORT" =~ ^[0-9]+$ && "$PORTAL_PORT" -ge 1 && "$PORTAL_PORT" -le 65535 ]] || die "PORTAL_PORT must be a port number"
  set_env PORTAL_PORT "$PORTAL_PORT"
fi
chown "root:$SERVICE_USER" "$ENV_FILE"
chmod 0640 "$ENV_FILE"

# --- command line wrapper ------------------------------------------------------------------
cat >"$BIN_DIR/social-portal" <<EOF
#!/bin/sh
# social-portal command line (runs as the service user). Try: social-portal --help
umask 077
set -a
. "$ENV_FILE"
set +a
export PYTHONPATH="$APP_DIR"
cd "$DATA_DIR" || exit 1
if [ "\$(id -u)" = 0 ]; then
  exec runuser -u "$SERVICE_USER" -- "$VENV/bin/python" -m social_portal "\$@"
fi
exec "$VENV/bin/python" -m social_portal "\$@"
EOF
chmod 0755 "$BIN_DIR/social-portal"
"$BIN_DIR/social-portal" init

# --- systemd -----------------------------------------------------------------------------------
port=$(get_env PORTAL_PORT)
scheme=http; [[ -n "$(get_env PORTAL_TLS_CERT)" ]] && scheme=https
if [[ "$SKIP_SYSTEMD" != 1 ]]; then
  rewrite() { sed -e "s|/opt/social-portal|${APP_DIR}|g" -e "s|/var/lib/social-portal|${DATA_DIR}|g" \
                  -e "s|/etc/social-portal|${CONF_DIR}|g" -e "s|=social-portal$|=${SERVICE_USER}|" "$1"; }
  rewrite "$APP_DIR/deploy/systemd/social-portal.service" >"$UNIT_DIR/social-portal.service"
  install -d "$UNIT_DIR/social-portal.service.d"
  rewrite "$APP_DIR/deploy/systemd/hardening.conf" >"$UNIT_DIR/social-portal.service.d/hardening.conf"
  systemctl daemon-reload
  systemctl enable -q social-portal
  log "Starting the portal"
  systemctl restart social-portal

  healthy() {
    local i
    for ((i = 0; i < 30; i++)); do
      curl -fsSk -o /dev/null "${scheme}://127.0.0.1:${port}/healthz" && return 0
      systemctl is-failed -q social-portal && return 1
      sleep 1
    done
    return 1
  }
  if ! healthy; then
    if [[ "$(systemctl show -p ExecMainStatus --value social-portal)" == 226 ]]; then
      warn "this container can't provide the extra sandboxing - running without it"
      rm -f "$UNIT_DIR/social-portal.service.d/hardening.conf"
      systemctl daemon-reload
      systemctl restart social-portal
      healthy || { journalctl -u social-portal -n 40 --no-pager >&2 || true; die "the portal didn't start"; }
    else
      journalctl -u social-portal -n 40 --no-pager >&2 || true
      die "the portal didn't start - see the log above (journalctl -u social-portal)"
    fi
  fi
fi

code=$("$BIN_DIR/social-portal" setup-code)
log "social-portal is running on ${scheme} port ${port}"
if [[ "$code" != already* ]]; then
  printf '    Setup code for the first login: %s\n' "$code"
fi
